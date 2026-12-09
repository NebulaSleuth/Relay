#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The arena relay: lobbies, and lockstep for 2-4 C64s with the relay as the
clock.

    python relay.py [--port 6465] [--countdown 20] [--rate 25] [--delay 2]
                    [--steps 0] [--log DIR]

A player says HELLO with a name and a group code (none for QUICK MATCH)
and goes into a lobby: the group's, or the first public one with room.
With two players in a lobby a countdown starts (--countdown seconds; a
third or fourth player does not restart it); at 0, or as soon as four are
in, the lobby's game starts. A game sends START (seed, players, names) and
from then on makes one step every 1/rate seconds from each player's latest
input (ABSENT for one who has left); every tick each player gets the steps
from the one it asks for next. Players report state checksums (DESYNC when
they differ) and, when the round is over, its RESULT; when the players
agree the game ends (END) and they go back to a lobby with a new HELLO.
A player silent for --drop seconds has left. --steps ends every game after
that many steps (tests; 0: when the round is over). Each game's log and
replay go to --log. notes/arena.md sections 1.6 and 6 have the protocol.
"""
import argparse
import asyncio
import collections
import itertools
import json
import random
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P

END_REPEATS, END_EVERY = 10, 0.2        # the END, sent 10 times 0.2 s apart
LOBBY_EVERY = 0.5                       # a LOBBY to each player this often
RESULT_WAIT = 3.0                       # after the first RESULT, seconds to wait for the rest
MAX_ROUND_STEPS = 25 * 60 * 4           # a round is 3 minutes; past 4, the game ends


class Player:
    def __init__(self, addr, slot, name):
        self.addr, self.slot, self.name = addr, slot, name
        self.input = 0
        self.next = 0                  # first step it does not hold
        self.heard = time.monotonic()
        self.started = False           # its first INPUT came (it has START)
        self.gone_at = None            # first step it is ABSENT
        self.behind_max = 0
        self.sent = self.received = 0
        self.result = None


class Lobby:
    def __init__(self, server, group):
        self.server, self.group = server, group      # group "" = public
        self.players = {}              # addr -> Player
        self.deadline = None           # when the countdown ends
        self.counting_from = None      # when it started (tests)
        self.next_lobby = 0

    def names(self):
        out = [None] * P.MAX_PLAYERS
        for p in self.players.values():
            out[p.slot] = p.name
        return out

    def mask(self):
        return sum(1 << p.slot for p in self.players.values())

    def add(self, addr, name):
        used = {p.slot for p in self.players.values()}
        slot = min(s for s in range(P.MAX_PLAYERS) if s not in used)
        p = Player(addr, slot, name)
        self.players[addr] = p
        if len(self.players) >= self.server.min_players and self.deadline is None:
            self.counting_from = time.monotonic()
            self.deadline = self.counting_from + self.server.countdown
        self.next_lobby = 0                          # tell everyone at once
        return p

    def remove(self, addr, why):
        p = self.players.pop(addr)
        self.server.log("lobby_leave", group=self.group, name=p.name, why=why)
        if len(self.players) < self.server.min_players:
            self.deadline = None
        self.next_lobby = 0

    def tick(self, now):
        """Drop the silent, tell the rest; True when the game should start."""
        for addr, p in list(self.players.items()):
            if now - p.heard > self.server.drop:
                self.remove(addr, "silent")
        if len(self.players) >= P.MAX_PLAYERS or (self.deadline is not None and now >= self.deadline):
            return True
        if now >= self.next_lobby:
            if self.deadline is None:
                state, left = P.LOBBY_WAITING, 0
            else:
                state, left = P.LOBBY_COUNTDOWN, max(0, round(self.deadline - now + 0.49))
            msg = P.lobby(self.group, state, left, self.mask(), self.names())
            for p in self.players.values():
                self.server.send(p, msg)
            self.next_lobby = now + LOBBY_EVERY
        return False


class Game:
    """One match: the lockstep of M1-M3, for the lobby's players."""

    def __init__(self, server, gid, players, seed):
        self.server, self.gid = server, gid
        self.rate, self.delay, self.limit = server.rate, server.delay, server.steps
        self.seed = seed
        self.players = {p.addr: p for p in players}
        for p in players:
            p.heard = time.monotonic()
        self.mask_at_start = sum(1 << p.slot for p in players)
        self.names = [None] * P.MAX_PLAYERS
        for p in players:
            self.names[p.slot] = p.name
        self.history = []              # every step's row
        self.sums = collections.defaultdict(dict)   # step -> {slot: sum}
        self.desyncs = []
        self.decided = set()           # steps whose checksums were compared
        self.result = None             # the agreed RESULT, when there is one
        self.end_reason = None
        self.first_result_at = None
        self.done = asyncio.Event()
        self.log_file = self.replay_file = None
        if server.log_dir:
            stamp = f"{server.stamp}-g{gid}"
            self.log_file = open(Path(server.log_dir) / f"arena-{stamp}.log", "w", encoding="utf-8")
            self.replay_file = open(Path(server.log_dir) / f"arena-{stamp}.replay", "w", encoding="utf-8")

    def log(self, event, quiet=False, **kw):
        kw = {"t": round(time.monotonic(), 3), "event": event, **kw}
        if self.log_file:
            self.log_file.write(json.dumps(kw) + "\n")
        self.server.log(event, quiet=quiet, game=self.gid, **{k: v for k, v in kw.items() if k not in ("t", "event")})

    def mask(self):
        m = 0
        for p in self.players.values():
            if p.gone_at is None:
                m |= 1 << p.slot
        return m

    def start_msg(self, p):
        return P.start(self.seed, self.mask_at_start, self.rate, self.delay, p.slot, self.names)

    # --- from the players -----------------------------------------------------
    def on_hello(self, p):
        if not p.started:                           # its START was lost
            self.server.send(p, self.start_msg(p))

    def on_input(self, p, f):
        p.started = True
        p.input = f["input"]
        n = P.unwrap(p.next, f["next"])
        if n > p.next:
            p.next = min(n, len(self.history))
        if f["sum_step"] != P.NO_SUM:
            s = P.unwrap(len(self.history), f["sum_step"])
            if 0 <= s < len(self.history) and s not in self.decided and p.slot not in self.sums[s]:
                self.sums[s][p.slot] = f["sum"]
                self.log("sum", slot=p.slot, step=s, sum=f["sum"], quiet=True)
                self.check_sums(s)

    def on_result(self, p, f):
        if p.result is not None or self.end_reason:
            return
        p.result = (P.unwrap(len(self.history), f["step"]), f["winner"], tuple(f["kills"]), tuple(f["deaths"]))
        self.log("result_from", slot=p.slot, step=p.result[0], winner=p.result[1], kills=p.result[2])
        if self.first_result_at is None:
            self.first_result_at = time.monotonic()
        self.check_results()

    def check_results(self, timeout=False):
        here = [p for p in self.players.values() if p.gone_at is None]
        got = [p.result for p in here if p.result is not None]
        if not got or (len(got) < len(here) and not timeout):
            return
        counts = collections.Counter(got)
        best, n = counts.most_common(1)[0]
        if len(counts) == 1 and (n == len(here) or timeout):
            self.result = best
            self.end_reason = P.END_ROUND
            step, winner, kills, deaths = best
            self.log("result", step=step, winner=self.names[winner] if winner < P.MAX_PLAYERS else None,
                     kills={self.names[s]: kills[s] for s in range(P.MAX_PLAYERS) if self.names[s]},
                     reported=len(got), players=len(here))
        else:
            self.end_reason = P.END_MISMATCH
            self.log("result_mismatch", results=[list(map(str, r)) for r in got])

    def check_sums(self, s):
        expect = [q.slot for q in self.players.values() if q.gone_at is None or q.gone_at > s]
        got = self.sums[s]
        if not all(slot in got for slot in expect):
            return
        counts = collections.Counter(got.values())
        majority, _ = counts.most_common(1)[0]
        if len(counts) > 1:
            bad = 0
            for slot, v in got.items():
                if v != majority:
                    bad |= 1 << slot
            self.desyncs.append((s, bad))
            self.log("desync", step=s, sums={k: f"{v:04X}" for k, v in sorted(got.items())}, mask=bad)
            for q in self.players.values():
                if q.gone_at is None:
                    self.server.send(q, P.desync(s, bad))
        del self.sums[s]
        self.decided.add(s)

    def leave(self, p, why):
        if p.gone_at is not None:
            return
        p.gone_at = len(self.history)
        self.log("leave", slot=p.slot, step=p.gone_at, why=why)
        for s in list(self.sums):                   # steps that waited for its sum
            self.check_sums(s)
        if self.first_result_at is not None:
            self.check_results()

    # --- the clock ------------------------------------------------------------
    def tick(self):
        """Make the next step and send every player what it lacks."""
        now = time.monotonic()
        for p in self.players.values():
            if p.gone_at is None and now - p.heard > self.server.drop:
                self.leave(p, "silent")
        row = [P.ABSENT] * P.MAX_PLAYERS
        for p in self.players.values():
            if p.gone_at is None:
                row[p.slot] = p.input & 0x7F if p.input != P.ABSENT else 0
        self.history.append(tuple(row))
        if self.replay_file:
            self.replay_file.write(bytes(row).hex() + "\n")
        n = len(self.history)
        for p in self.players.values():
            if p.gone_at is not None:
                continue
            if not p.started:                       # START may have been lost
                self.server.send(p, self.start_msg(p))
            first = p.next
            p.behind_max = max(p.behind_max, n - first)
            rows = self.history[first:first + P.MAX_STEPS_PER_PACKET]
            if rows:
                self.server.send(p, P.steps(first, rows))

    async def run(self):
        loop = asyncio.get_running_loop()
        m = self.mask_at_start
        self.log("start", seed=f"{self.seed:08X}", players=m, rate=self.rate, delay=self.delay,
                 names=[n for n in self.names if n])
        if self.replay_file:
            self.replay_file.write(json.dumps({"seed": self.seed, "players": m, "rate": self.rate,
                                               "delay": self.delay, "names": self.names}) + "\n")
        for p in self.players.values():
            self.server.send(p, self.start_msg(p))
        period = 1 / self.rate
        t = loop.time()
        while True:
            self.tick()
            if self.end_reason:
                break
            if self.first_result_at is not None and time.monotonic() - self.first_result_at > RESULT_WAIT:
                self.check_results(timeout=True)
                if self.end_reason:
                    break
            if self.limit and len(self.history) >= self.limit:
                self.end_reason = P.END_STOPPED
                break
            if len(self.history) >= MAX_ROUND_STEPS:
                self.end_reason = P.END_TOO_LONG
                break
            if all(p.gone_at is not None for p in self.players.values()):
                self.log("empty", step=len(self.history))
                self.end_reason = P.END_STOPPED
                break
            t += period
            await asyncio.sleep(max(0, t - loop.time()))
        # let late players catch up on the last steps, then end
        end_by = loop.time() + 1.0
        while loop.time() < end_by and any(p.next < len(self.history) and p.gone_at is None
                                           for p in self.players.values()):
            for p in self.players.values():
                if p.gone_at is None and p.next < len(self.history):
                    self.server.send(p, P.steps(p.next, self.history[p.next:p.next + P.MAX_STEPS_PER_PACKET]))
            await asyncio.sleep(period)
        # END over 2 s: a datagram can be lost, and a C64 that misses the only
        # END just stops with no word why (the C64U, 2026-12-07); a second
        # END changes nothing on a player that has it
        for _ in range(END_REPEATS):
            for p in self.players.values():
                if p.gone_at is None:
                    self.server.send(p, P.end(self.end_reason))
            await asyncio.sleep(END_EVERY)
        self.report()
        self.done.set()

    def report(self):
        for p in sorted(self.players.values(), key=lambda q: q.slot):
            self.log("player", slot=p.slot, name=p.name, held=p.next, behind_max=p.behind_max,
                     sent=p.sent, received=p.received, gone_at=p.gone_at)
        self.log("end", steps=len(self.history), desyncs=len(self.desyncs), reason=self.end_reason)
        for f in (self.log_file, self.replay_file):
            if f:
                f.close()


class Relay(asyncio.DatagramProtocol):
    """Every lobby and game, on one socket."""

    def __init__(self, countdown=20.0, rate=25, delay=2, steps=0, drop=3.0, seed=None,
                 min_players=2, log_dir=None, quiet=False):
        self.countdown, self.rate, self.delay, self.steps, self.drop = countdown, rate, delay, steps, drop
        self.seed, self.min_players, self.quiet = seed, min_players, quiet
        self.log_dir = log_dir
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self.lobbies = []
        self.games = []                # every game, running or done (tests look at them)
        self.where = {}                # addr -> Lobby or Game
        self.gids = itertools.count(1)
        self.ready = asyncio.Event()   # bound; .port is the port
        self.stop = asyncio.Event()
        self.transport = None
        self.log_file = None
        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            self.log_file = open(Path(log_dir) / f"arena-{self.stamp}-server.log", "w", encoding="utf-8")

    def log(self, event, quiet=False, **kw):
        kw = {"t": round(time.monotonic(), 3), "event": event, **kw}
        if self.log_file and event != "sum":
            self.log_file.write(json.dumps(kw) + "\n")
            self.log_file.flush()
        if not self.quiet and not quiet:
            print(" ".join(f"{k}={v}" for k, v in kw.items() if k != "t"), flush=True)

    def send(self, p, data):
        p.sent += 1
        self.transport.sendto(data, p.addr)

    def connection_made(self, transport):
        self.transport = transport

    def error_received(self, exc):
        self.log("socket_error", error=str(exc))

    # --- receiving ------------------------------------------------------------
    def datagram_received(self, data, addr):
        t, f = P.parse(data)
        if t is None:
            return
        at = self.where.get(addr)
        p = at.players.get(addr) if at else None
        if p:
            p.heard = time.monotonic()
            p.received += 1
        if t == P.HELLO:
            self.on_hello(addr, f, at, p)
        elif isinstance(at, Game) and p and p.gone_at is None and not at.done.is_set():
            if t == P.INPUT:
                at.on_input(p, f)
            elif t == P.RESULT:
                at.on_result(p, f)
            elif t == P.BYE:
                at.leave(p, "bye")
        elif isinstance(at, Lobby) and t == P.BYE:
            at.remove(addr, "bye")
            del self.where[addr]

    def on_hello(self, addr, f, at, p):
        if f["version"] != P.VERSION:
            self.transport.sendto(P.refused(P.REFUSE_VERSION), addr)
            return
        if isinstance(at, Game):
            if p.gone_at is None and not at.done.is_set():
                at.on_hello(p)                      # a repeated HELLO in its game
            return                                  # (a new lobby once the game is over)
        if isinstance(at, Lobby):
            self.transport.sendto(P.welcome(p.slot, P.MAX_PLAYERS), addr)
            return
        name, group = P.clean_name(f["name"]), P.clean_group(f["group"])
        if name is None or group is None:
            self.transport.sendto(P.refused(P.REFUSE_NAME), addr)
            return
        lobby = self.lobby_for(group)
        p = lobby.add(addr, name)
        self.where[addr] = lobby
        self.log("join", group=group or "public", slot=p.slot, name=name, addr=f"{addr[0]}:{addr[1]}",
                 players=len(lobby.players))
        self.transport.sendto(P.welcome(p.slot, P.MAX_PLAYERS), addr)

    def lobby_for(self, group):
        for lb in self.lobbies:
            if lb.group == group and len(lb.players) < P.MAX_PLAYERS:
                return lb
        lb = Lobby(self, group)
        self.lobbies.append(lb)
        return lb

    # --- lobbies into games ---------------------------------------------------
    def start_game(self, lobby):
        self.lobbies.remove(lobby)
        players = list(lobby.players.values())
        if len(players) < self.min_players:
            for p in players:                       # (only when the rest went silent at the deadline)
                del self.where[p.addr]
            return
        seed = self.seed if self.seed is not None else random.getrandbits(32)
        g = Game(self, next(self.gids), players, seed)
        g.group, g.counting_from, g.started_at = lobby.group, lobby.counting_from, time.monotonic()
        self.games.append(g)
        for p in players:
            self.where[p.addr] = g
        asyncio.get_running_loop().create_task(self.play(g))

    async def play(self, g):
        try:
            await g.run()
        finally:
            for addr, at in list(self.where.items()):
                if at is g:
                    del self.where[addr]

    async def run(self, until=None):
        """The lobbies' clock; returns when stop is set (or until() is true)."""
        while not self.stop.is_set():
            now = time.monotonic()
            for lb in list(self.lobbies):
                if not lb.players:
                    self.lobbies.remove(lb)
                elif lb.tick(now):
                    self.start_game(lb)
            if until and until(self):
                break
            await asyncio.sleep(0.05)
        for g in self.games:
            await g.done.wait()


def no_udp_connreset(sock):
    """Windows: a datagram to a player whose socket is gone (a C64 that reset)
    comes back as "port unreachable", which Windows reports as an error on
    this socket, and asyncio's Windows loop then stops reading it: the relay
    would go deaf to everyone. SIO_UDP_CONNRESET turns that report off.
    Python's socket.ioctl does not know the code, so it goes through ctypes."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes
    SIO_UDP_CONNRESET = 0x9800000C
    off, got = wintypes.DWORD(0), wintypes.DWORD(0)
    r = ctypes.windll.ws2_32.WSAIoctl(sock.fileno(), SIO_UDP_CONNRESET, ctypes.byref(off), 4,
                                      None, 0, ctypes.byref(got), None, None)
    if r != 0:
        raise OSError(f"WSAIoctl(SIO_UDP_CONNRESET) failed: {ctypes.windll.ws2_32.WSAGetLastError()}")


async def serve(host, port, relay=None, until=None, **kw):
    relay = relay or Relay(**kw)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    no_udp_connreset(sock)
    sock.bind((host, port))
    transport, _ = await loop.create_datagram_endpoint(lambda: relay, sock=sock)
    relay.port = transport.get_extra_info("sockname")[1]
    relay.ready.set()
    try:
        await relay.run(until)
    finally:
        transport.close()
    return relay


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=6465)
    ap.add_argument("--countdown", type=float, default=20.0, help="seconds from the second player to the start")
    ap.add_argument("--rate", type=int, default=25, help="steps a second (1-255)")
    ap.add_argument("--delay", type=int, default=2, help="steps a C64 buffers before it plays")
    ap.add_argument("--steps", type=int, default=0, help="end every game after this many steps (0: at the round's end)")
    ap.add_argument("--drop", type=float, default=3.0, help="seconds of silence before a player has left")
    ap.add_argument("--seed", type=lambda s: int(s, 0), help="every game's seed (tests)")
    ap.add_argument("--log", default=str(Path(__file__).resolve().parent / "logs"))
    a = ap.parse_args()
    print(f"arena relay on UDP {a.host}:{a.port}: lobbies, {a.countdown:g} s countdown")
    asyncio.run(serve(a.host, a.port, countdown=a.countdown, rate=a.rate, delay=a.delay,
                      steps=a.steps, drop=a.drop, seed=a.seed, log_dir=a.log))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
