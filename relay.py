#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The arena relay: lockstep for 2-4 C64s, with the relay as the clock.

    python relay.py [--port 6465] [--players 2] [--rate 25] [--delay 2]
                    [--steps 0] [--log DIR]

Players join with HELLO and get a slot. When --players have joined, the
relay sends START (seed, players, rate) and from then on makes one step
every 1/rate seconds: each present player's most recent input, or ABSENT
($FF) for one who has left. Every tick each player gets the steps from the
one it asks for next (its last INPUT) to the newest, at most 16, so a lost
packet costs nothing but a late step. Players report state checksums; a
step whose checksums differ is logged and announced (DESYNC). A player
silent for --drop seconds has left. --steps ends the round after that many
steps (0: never). The session's log and a replay (seed and every step) go
to --log. notes/arena.md section 1.6 has the protocol.
"""
import argparse
import asyncio
import collections
import json
import random
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P

END_REPEATS, END_EVERY = 10, 0.2        # the END, sent 10 times 0.2 s apart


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


class Relay(asyncio.DatagramProtocol):
    def __init__(self, players=2, rate=25, delay=2, steps=0, drop=3.0, seed=None,
                 log_dir=None, quiet=False):
        self.needed, self.rate, self.delay, self.limit, self.drop = players, rate, delay, steps, drop
        self.seed = random.getrandbits(32) if seed is None else seed
        self.quiet = quiet
        self.players = {}              # addr -> Player
        self.state = "lobby"
        self.history = []              # every step's row
        self.sums = collections.defaultdict(dict)   # step -> {slot: sum}
        self.desyncs = []
        self.decided = set()           # steps whose checksums were compared
        self.done = asyncio.Event()
        self.ready = asyncio.Event()             # bound; .port is the port
        self.transport = None
        self.log_file = self.replay_file = None
        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            self.log_file = open(Path(log_dir) / f"arena-{stamp}.log", "w", encoding="utf-8")
            self.replay_file = open(Path(log_dir) / f"arena-{stamp}.replay", "w", encoding="utf-8")

    # --- plumbing -------------------------------------------------------------
    def log(self, event, quiet=False, **kw):
        kw = {"t": round(time.monotonic(), 3), "event": event, **kw}
        if self.log_file:
            self.log_file.write(json.dumps(kw) + "\n")
        if not self.quiet and not quiet:
            print(" ".join(f"{k}={v}" for k, v in kw.items() if k != "t"), flush=True)

    def send(self, p, data):
        p.sent += 1
        self.transport.sendto(data, p.addr)

    def connection_made(self, transport):
        self.transport = transport

    def error_received(self, exc):
        self.log("socket_error", error=str(exc))

    def mask(self):
        m = 0
        for p in self.players.values():
            if p.gone_at is None:
                m |= 1 << p.slot
        return m

    # --- receiving ------------------------------------------------------------
    def datagram_received(self, data, addr):
        t, f = P.parse(data)
        p = self.players.get(addr)
        if p:
            p.heard = time.monotonic()
            p.received += 1
        if t == P.HELLO:
            self.on_hello(addr, f, p)
        elif t == P.INPUT and p and p.gone_at is None:
            self.on_input(p, f)
        elif t == P.BYE and p and p.gone_at is None:
            self.leave(p, "bye")

    def on_hello(self, addr, f, p):
        if f["version"] != P.VERSION:
            self.transport.sendto(P.refused(P.REFUSE_VERSION), addr)
            return
        if p:                                       # a repeated HELLO
            self.transport.sendto(P.welcome(p.slot, P.MAX_PLAYERS), addr)
            return
        if self.state != "lobby":
            self.transport.sendto(P.refused(P.REFUSE_RUNNING), addr)
            return
        used = {q.slot for q in self.players.values()}
        free = [s for s in range(P.MAX_PLAYERS) if s not in used]
        if not free or len(self.players) >= self.needed:
            self.transport.sendto(P.refused(P.REFUSE_FULL), addr)
            return
        p = Player(addr, free[0], f["name"])
        self.players[addr] = p
        self.log("join", slot=p.slot, name=p.name, addr=f"{addr[0]}:{addr[1]}")
        self.send(p, P.welcome(p.slot, P.MAX_PLAYERS))
        if len(self.players) == self.needed:
            self.begin()

    def on_input(self, p, f):
        if self.state != "running":
            return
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
                    self.send(q, P.desync(s, bad))
        del self.sums[s]
        self.decided.add(s)

    # --- the game -------------------------------------------------------------
    def begin(self):
        self.state = "running"
        m = self.mask()
        self.log("start", seed=f"{self.seed:08X}", players=m, rate=self.rate, delay=self.delay)
        if self.replay_file:
            self.replay_file.write(json.dumps({"seed": self.seed, "players": m, "rate": self.rate,
                                               "delay": self.delay}) + "\n")
        for p in self.players.values():
            self.send(p, P.start(self.seed, m, self.rate, self.delay, p.slot))

    def leave(self, p, why):
        p.gone_at = len(self.history)
        self.log("leave", slot=p.slot, step=p.gone_at, why=why)
        for s in list(self.sums):                   # steps that waited for its sum
            self.check_sums(s)

    def tick(self):
        """Make the next step and send every player what it lacks."""
        now = time.monotonic()
        for p in self.players.values():
            if p.gone_at is None and now - p.heard > self.drop:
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
                self.send(p, P.start(self.seed, self.mask_at_start, self.rate, self.delay, p.slot))
            first = p.next
            p.behind_max = max(p.behind_max, n - first)
            rows = self.history[first:first + P.MAX_STEPS_PER_PACKET]
            if rows:
                self.send(p, P.steps(first, rows))

    async def run(self):
        loop = asyncio.get_running_loop()
        lobby_next = 0
        while self.state == "lobby":
            if loop.time() >= lobby_next:
                for p in self.players.values():
                    self.send(p, P.lobby(self.mask(), self.needed))
                lobby_next = loop.time() + 0.5
            await asyncio.sleep(0.02)
        self.mask_at_start = self.mask()
        period = 1 / self.rate
        t = loop.time()
        while True:
            self.tick()
            if self.limit and len(self.history) >= self.limit:
                break
            if all(p.gone_at is not None for p in self.players.values()):
                self.log("empty", step=len(self.history))
                break
            t += period
            await asyncio.sleep(max(0, t - loop.time()))
        # let late players catch up on the last steps, then end
        end_by = loop.time() + 1.0
        while loop.time() < end_by and any(p.next < len(self.history) and p.gone_at is None
                                           for p in self.players.values()):
            for p in self.players.values():
                if p.gone_at is None and p.next < len(self.history):
                    self.send(p, P.steps(p.next, self.history[p.next:p.next + P.MAX_STEPS_PER_PACKET]))
            await asyncio.sleep(period)
        # END over 2 s: a datagram can be lost, and a C64 that misses the only
        # END just stops with no word why (the C64U, 2026-12-07); a second
        # END changes nothing on a player that has it
        for _ in range(END_REPEATS):
            for p in self.players.values():
                if p.gone_at is None:
                    self.send(p, P.end(P.END_ROUND))
            await asyncio.sleep(END_EVERY)
        self.report()
        self.done.set()

    def report(self):
        for p in sorted(self.players.values(), key=lambda q: q.slot):
            self.log("player", slot=p.slot, name=p.name, held=p.next, behind_max=p.behind_max,
                     sent=p.sent, received=p.received, gone_at=p.gone_at)
        self.log("end", steps=len(self.history), desyncs=len(self.desyncs))
        for f in (self.log_file, self.replay_file):
            if f:
                f.close()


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


async def serve(host, port, relay=None, **kw):
    relay = relay or Relay(**kw)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    no_udp_connreset(sock)
    sock.bind((host, port))
    transport, _ = await loop.create_datagram_endpoint(lambda: relay, sock=sock)
    relay.port = transport.get_extra_info("sockname")[1]
    relay.ready.set()
    try:
        await relay.run()
    finally:
        transport.close()
    return relay


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=6465)
    ap.add_argument("--players", type=int, default=2, choices=range(1, P.MAX_PLAYERS + 1))
    ap.add_argument("--rate", type=int, default=25, help="steps a second (1-255)")
    ap.add_argument("--delay", type=int, default=2, help="steps a C64 buffers before it plays")
    ap.add_argument("--steps", type=int, default=0, help="end the round after this many steps")
    ap.add_argument("--drop", type=float, default=3.0, help="seconds of silence before a player has left")
    ap.add_argument("--seed", type=lambda s: int(s, 0))
    ap.add_argument("--log", default=str(Path(__file__).resolve().parent / "logs"))
    a = ap.parse_args()
    print(f"arena relay on UDP {a.host}:{a.port}, waiting for {a.players} players")
    relay = asyncio.run(serve(a.host, a.port, players=a.players, rate=a.rate, delay=a.delay,
                              steps=a.steps, drop=a.drop, seed=a.seed, log_dir=a.log))
    return 1 if relay.desyncs else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
