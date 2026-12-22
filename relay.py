#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The C64 game relay: lobbies, names and statistics, and lockstep for 2-4
C64s with the relay as the clock, for any game games.json lists (the arena
first).

    python relay.py [--port 6465] [--games games.json] [--db arena.db]
                    [--registry registry.db] [--countdown S] [--steps 0]
                    [--log DIR]

A player says HELLO with a game, a name (and its token, or none for a
guest) and a group code (none for QUICK MATCH) and goes into a lobby of
that game: the group's, or the first public one with room. Each game's
players, step rate, input delay and countdown come from games.json
(--countdown, --rate and --delay override them all, for tests).
With two players in a lobby a countdown starts (--countdown seconds; a
third or fourth player does not restart it); at 0, or as soon as four are
in, the lobby's game starts. A game sends START (seed, players, names) and
from then on makes one step every 1/rate seconds from each player's latest
input (ABSENT for one who has left); every tick each player gets the steps
from the one it asks for next. Players report state checksums (DESYNC when
they differ) and, when the round is over, its RESULT; when the players
agree the game ends (END) and they go back to a lobby with a new HELLO.
A player silent for --drop seconds has left. --steps ends every game after
that many steps (tests; 0: when the round is over). A match whose results
agreed is recorded in the statistics (--db) for its registered players;
REGISTER gives a new name its token, QUERY a page of a game's leaderboard,
GAMES the games with a leaderboard, RESET removes a name's results (the
relay manager, client/relaymgr.inc). --web serves the same as web pages
(web.py): the leaderboards, and for a player logged in with its name and
token, rename, reset and its VICX.ID.
A third-party game asks to be registered with REQUEST and is pending until
the operator approves it (registry.py; the relay reads the registry every
--refresh seconds): a pending game plays only in GROUP lobbies, unrecorded.
Each game's log and replay go to --log. docs/relay.md (from Arena's notes/arena.md, sections 1.6 and 6)
has the protocol.
"""
import argparse
import asyncio
import collections
import hashlib
import hmac
import itertools
import json
import random
import secrets
import socket
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P
from registry import DEFAULTS, Registry, check_settings
from stats import Stats, load_games

END_REPEATS, END_EVERY = 10, 0.2        # the END, sent 10 times 0.2 s apart
LOBBY_EVERY = 0.5                       # a LOBBY to each player this often
RESULT_WAIT = 3.0                       # after the first RESULT, seconds to wait for the rest
REGISTER_EVERY = 1.0                    # one REGISTER a second from an address
REQUEST_EVERY = 1.0                     # one REQUEST a second from an IP address (any port)
REGISTRY_TIMEOUT = 0.2                  # the longest the relay waits for a lock on registry.db
STATUS_OF = {"approved": P.STATUS_REGISTERED, "pending": P.STATUS_PENDING, "new": P.STATUS_PENDING,
             "denied": P.STATUS_DENIED, "bad": P.STATUS_BAD, "full": P.STATUS_FULL}


class Player:
    def __init__(self, addr, slot, name, registered=False, version=P.VERSION, size=1):
        self.addr, self.slot, self.name, self.registered = addr, slot, name, registered
        self.version = version         # its HELLO's (START has the input size from 5 on)
        self.input = bytes(size)       # its latest input (the game's input size)
        self.next = 0                  # first step it does not hold
        self.heard = time.monotonic()
        self.started = False           # its first INPUT came (it has START)
        self.gone_at = None            # first step it is ABSENT
        self.behind_max = 0
        self.sent = self.received = 0
        self.result = None


class Lobby:
    def __init__(self, server, game, group):
        self.server, self.game, self.group = server, game, group     # group "" = public
        self.cfg = server.cfg(game)
        self.ranked = game in server.catalog       # (a pending game's matches are not recorded)
        self.min_players = self.cfg["players"][0]
        self.max_players = min(self.cfg["players"][1], P.MAX_PLAYERS)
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

    def add(self, addr, name, registered, version=P.VERSION):
        used = {p.slot for p in self.players.values()}
        slot = min(s for s in range(P.MAX_PLAYERS) if s not in used)
        p = Player(addr, slot, name, registered, version, self.cfg.get("input", 1))
        self.players[addr] = p
        if len(self.players) >= self.min_players and self.deadline is None:
            self.counting_from = time.monotonic()
            self.deadline = self.counting_from + self.cfg["countdown"]
        self.next_lobby = 0                          # tell everyone at once
        return p

    def remove(self, addr, why):
        p = self.players.pop(addr)
        self.server.where.pop(addr, None)            # (so it can HELLO again)
        self.server.log("lobby_leave", group=self.group, name=p.name, why=why)
        if len(self.players) < self.min_players:
            self.deadline = None
        self.next_lobby = 0

    def tick(self, now):
        """Drop the silent, tell the rest; True when the game should start."""
        for addr, p in list(self.players.items()):
            if now - p.heard > self.server.drop:
                self.remove(addr, "silent")
        if len(self.players) >= self.max_players or (self.deadline is not None and now >= self.deadline):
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

    def __init__(self, server, gid, game, players, seed, cfg, ranked=True):
        """cfg and ranked: the lobby's, from when it opened, so a match plays
        with the settings of the status it is recorded under."""
        self.server, self.gid, self.game, self.ranked = server, gid, game, ranked
        self.rate, self.delay, self.limit = cfg["rate"], cfg["delay"], server.steps
        self.size = cfg.get("input", 1)                 # input bytes a player a step
        self.per_packet = P.rows_per_packet(self.size)
        self.max_steps = int(cfg["max_minutes"] * 60 * cfg["rate"])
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
        return P.start(self.seed, self.mask_at_start, self.rate, self.delay, p.slot, self.names,
                       self.size if p.version >= 5 else None)

    # --- from the players -----------------------------------------------------
    def on_hello(self, p):
        if not p.started:                           # its START was lost
            self.server.send(p, self.start_msg(p))

    def on_input(self, p, f):
        if len(f["input"]) != self.size:            # (not this game's input size)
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

    def on_result(self, p, f):
        if p.result is not None or self.end_reason:
            return
        p.result = (P.unwrap(len(self.history), f["step"]), f["winner"], tuple(f["score"]), tuple(f["other"]))
        self.log("result_from", slot=p.slot, step=p.result[0], winner=p.result[1], score=p.result[2],
                 other=p.result[3])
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
            step, winner, score, other = best
            self.log("result", step=step, winner=self.names[winner] if winner < P.MAX_PLAYERS else None,
                     score={self.names[s]: score[s] for s in range(P.MAX_PLAYERS) if self.names[s]},
                     other={self.names[s]: other[s] for s in range(P.MAX_PLAYERS) if self.names[s]},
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
        n = self.size
        row = list(P.absent(n) * P.MAX_PLAYERS)
        for p in self.players.values():
            if p.gone_at is None:                   # (the first byte's top bit cleared:
                row[p.slot * n:p.slot * n + n] = p.input            # $FF is ABSENT; a
                b = row[p.slot * n]                                 # live $FF is 0, as in 3/4)
                row[p.slot * n] = 0 if b == P.ABSENT else b & 0x7F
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
            rows = self.history[first:first + self.per_packet]
            if rows:
                self.server.send(p, P.steps(first, rows))

    async def run(self):
        loop = asyncio.get_running_loop()
        m = self.mask_at_start
        self.log("start", seed=f"{self.seed:08X}", players=m, rate=self.rate, delay=self.delay,
                 names=[n for n in self.names if n], **({"input": self.size} if self.size > 1 else {}))
        if self.replay_file:
            self.replay_file.write(json.dumps({"seed": self.seed, "players": m, "rate": self.rate,
                                               "delay": self.delay, "names": self.names,
                                               "input": self.size}) + "\n")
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
            if len(self.history) >= self.max_steps:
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
                    self.server.send(p, P.steps(p.next, self.history[p.next:p.next + self.per_packet]))
            await asyncio.sleep(period)
        # END over 2 s: a datagram can be lost, and a C64 that misses the only
        # END just stops with no word why (the C64U, 2026-12-07); a second
        # END changes nothing on a player that has it
        for _ in range(END_REPEATS):
            for p in self.players.values():
                if p.gone_at is None:
                    self.server.send(p, P.end(self.end_reason))
            await asyncio.sleep(END_EVERY)
        await self.record()
        self.report()
        self.done.set()

    async def record(self):
        """An agreed match into the statistics, for its registered players
        (the statistics' writer does it: the other games go on meanwhile)."""
        if self.end_reason != P.END_ROUND or self.result is None:
            return
        if not self.ranked or self.game not in self.server.catalog:
            self.log("unrecorded", why="the game is not registered" if self.ranked
                     else "the game awaited approval when its lobby opened")
            return
        _, winner, score, other = self.result
        fut = self.server.stats.later("record", self.game, self.group, len(self.history), self.rate, [
            {"name": p.name, "slot": p.slot, "score": score[p.slot], "other": other[p.slot],
             "win": p.slot == winner and p.gone_at is None, "registered": p.registered,
             "steps": p.gone_at if p.gone_at is not None else len(self.history)}
            for p in self.players.values()])
        try:
            mid = await asyncio.wrap_future(fut)
        except sqlite3.Error as e:
            self.log("unrecorded", why=f"the statistics: {e}")
            return
        self.log("recorded", match=mid)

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

    def __init__(self, games=None, db=":memory:", registry=":memory:", refresh=2.0, countdown=None, rate=None,
                 delay=None, steps=0, drop=3.0, seed=None, log_dir=None, quiet=False, max_pending=None,
                 max_per_source=None, request_every=REQUEST_EVERY, v4_only=False):
        self.own = dict(games if games is not None else load_games())  # games.json: the operator's games
        self.catalog = dict(self.own)  # game code -> settings: games.json's and the approved
        self.pending = {}              # game code -> settings: requested, not yet approved
        self.clash = []                # registry codes games.json has too (logged once)
        self.registry_errors = 0       # reads and writes of registry.db that failed (logged)
        self.registry = Registry(registry, timeout=REGISTRY_TIMEOUT)
        self.refresh, self.next_refresh = refresh, 0
        self.limits = {k: v for k, v in (("max_pending", max_pending), ("max_per_source", max_per_source))
                       if v is not None}
        self.request_every = request_every
        self.secret = secrets.token_bytes(16)   # the cookies' key (new each start)
        self.versions = tuple(v for v in P.VERSIONS if v != P.OLD_VERSION) if v4_only else P.VERSIONS
        self.challenges = 0            # CHALLENGEs sent (tests)
        self.overrides = {k: v for k, v in (("countdown", countdown), ("rate", rate), ("delay", delay))
                          if v is not None}
        self.stats = Stats(db, self.catalog)
        self.steps, self.drop, self.seed, self.quiet = steps, drop, seed, quiet
        self.last_register = {}        # addr -> time
        self.last_request = {}         # IP address -> time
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
        self.read_registry()

    def close(self):
        """The databases and the log (once the relay and its games are done)."""
        self.registry.close()
        self.stats.close()
        if self.log_file:
            self.log_file.close()

    def cfg(self, game):
        return {**(self.catalog.get(game) or self.pending[game]), **self.overrides}

    def read_registry(self):
        """The approved and the pending games, as the registry has them now
        (the operator changes it with registry.py while the relay runs). A
        registry that cannot be read (locked, damaged) leaves everything as
        it was, logged; the next refresh tries again. A waiting lobby of a
        game no longer approved or pending is closed (REFUSED 6)."""
        try:
            approved, pending = self.registry.games("approved"), self.registry.games("pending")
        except (sqlite3.Error, ValueError) as e:     # (ValueError: a settings row that is not JSON)
            self.registry_errors += 1
            self.log("registry_error", error=str(e))
            return False
        clash = sorted(c for c in (*approved, *pending) if c in self.own)
        if clash and clash != self.clash:           # (registry.py's --games may be another file)
            self.log("registry_clash", games=clash, why="games.json has these codes; its settings are used")
        self.clash = clash
        catalog = {**{c: s for c, s in approved.items() if c not in self.own}, **self.own}
        if catalog != self.catalog:
            self.log("registry", games=sorted(catalog))
            self.catalog.clear()                    # (in place: Stats holds the same dict)
            self.catalog.update(catalog)
        self.pending = {c: s for c, s in pending.items() if c not in self.catalog}
        for lb in list(self.lobbies):
            if lb.game not in self.catalog and lb.game not in self.pending:
                self.close_lobby(lb, "the game is no longer registered or pending")
            elif self.cfg(lb.game).get("input", 1) != lb.cfg.get("input", 1):
                self.close_lobby(lb, "the game's input size changed", sized=True)
        return True

    def close_lobby(self, lb, why, sized=False):
        """Close a waiting lobby: REFUSED 6, or for a changed input size REFUSED
        8 (2 before version 5), so the players' games say why."""
        for p in lb.players.values():
            code = (P.REFUSE_INPUT if p.version >= 5 else P.REFUSE_VERSION) if sized else P.REFUSE_GAME
            self.transport.sendto(P.refused(code), p.addr)
            self.where.pop(p.addr, None)
        self.lobbies.remove(lb)
        self.log("lobby_closed", game=lb.game, group=lb.group or "public", players=len(lb.players), why=why)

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

    def after(self, fut, then):
        """then(answer), on the loop, once the statistics' writer has done
        fut's change (Stats.later): the relay does not wait for the disk. A
        change that failed is logged and gets no answer (the asker repeats
        its request)."""
        def done(f):
            if f.exception() is not None:
                self.log("stats_error", error=str(f.exception()))
            else:
                then(f.result())

        if fut.done():                              # (a database in memory: done already)
            done(fut)
            return
        loop = asyncio.get_running_loop()

        def from_writer(f):
            try:
                loop.call_soon_threadsafe(done, f)
            except RuntimeError:                    # (the loop closed: the relay has stopped)
                pass
        fut.add_done_callback(from_writer)

    def answer(self, data, addr):
        """An answer that waited for the writer (the relay may have stopped since)."""
        if not self.transport.is_closing():
            self.transport.sendto(data, addr)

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
        elif t == P.REGISTER:
            self.on_register(addr, f)
        elif t == P.QUERY:
            self.on_query(addr, f)
        elif t == P.REQUEST:
            self.on_request(addr, f)
        elif t == P.GAMES:
            self.on_games(addr, f)
        elif t == P.RESET:
            self.on_reset(addr, f)
        elif isinstance(at, Game) and p and p.gone_at is None and not at.done.is_set():
            if t == P.INPUT:
                at.on_input(p, f)
            elif t == P.RESULT:
                at.on_result(p, f)
            elif t == P.BYE:
                at.leave(p, "bye")
        elif isinstance(at, Lobby) and t == P.BYE:
            at.remove(addr, "bye")

    def on_hello(self, addr, f, at, p):
        if f["version"] not in self.versions:
            self.transport.sendto(P.refused(P.REFUSE_VERSION), addr)
            return
        if isinstance(at, Game):
            if p.gone_at is None and not at.done.is_set():
                at.on_hello(p)                      # a repeated HELLO in its game
            return                                  # (a new lobby once the game is over)
        if isinstance(at, Lobby):
            self.transport.sendto(P.welcome(p.slot, P.MAX_PLAYERS, f["version"]), addr)
            return
        if not self.address_ok(addr, f):            # (joining: the address check first)
            return
        game = P.clean_game(f["game"])
        if game not in self.catalog and game not in self.pending:
            self.transport.sendto(P.refused(P.REFUSE_GAME), addr)
            return
        size = self.cfg(game).get("input", 1)
        if f["size"] != size:                       # (built for another input size; before
            why = P.REFUSE_INPUT if f["version"] >= 5 else P.REFUSE_VERSION     # 5: 1 byte)
            self.transport.sendto(P.refused(why), addr)
            return
        name, group = P.clean_name(f["name"]), P.clean_group(f["group"])
        if name is None or group is None:
            self.transport.sendto(P.refused(P.REFUSE_NAME), addr)
            return
        if game not in self.catalog and not group:      # pending: private lobbies only
            self.transport.sendto(P.refused(P.REFUSE_PENDING), addr)
            return
        who = self.stats.check(name, f["token"])
        if who == "taken":
            self.transport.sendto(P.refused(P.REFUSE_TAKEN), addr)
            return
        lobby = self.lobby_for(game, group)
        p = lobby.add(addr, name, who == "ok", f["version"])
        self.where[addr] = lobby
        self.log("join", game=game, group=group or "public", slot=p.slot, name=name,
                 guest=who != "ok", addr=f"{addr[0]}:{addr[1]}", players=len(lobby.players), v=f["v"])
        self.transport.sendto(P.welcome(p.slot, P.MAX_PLAYERS, f["version"]), addr)

    def on_register(self, addr, f):
        if not self.address_ok(addr, f):
            return
        name = P.clean_name(f["name"])
        good = name is not None and name == f["name"].upper()
        if good and "old" in f and self.stats.check(name, f["token"]) == "ok":
            self.transport.sendto(P.key(P.KEY_OK, bytes(f["token"])), addr)
            return                                  # (a RENAME done already, its KEY lost)
        now = time.monotonic()
        if now - self.last_register.get(addr, -REGISTER_EVERY) < REGISTER_EVERY:
            return                                  # (the C64 asks again)
        self.last_register[addr] = now
        if not good:
            self.transport.sendto(P.key(P.KEY_BAD), addr)
            return
        old = P.clean_name(f["old"]) if "old" in f else None
        where = f"{addr[0]}:{addr[1]}"

        def registered(token):
            self.log("register", name=name, ok=token is not None, addr=where)
            self.answer(P.key(P.KEY_OK, token) if token else P.key(P.KEY_TAKEN), addr)

        def renamed(done):
            if done is None:                        # (not its name: a plain REGISTER of the new one)
                self.after(self.stats.later("register", name), registered)
                return
            self.log("rename", old=old, name=name, ok=done, addr=where)
            self.answer(P.key(P.KEY_OK, bytes(f["token"])) if done else P.key(P.KEY_TAKEN), addr)
        if old:                                     # (the KEY once the change is on the disk)
            self.after(self.stats.later("rename", old, bytes(f["token"]), name), renamed)
        else:
            self.after(self.stats.later("register", name), registered)

    def on_query(self, addr, f):
        if not self.address_ok(addr, f):
            return
        game = P.clean_game(f["game"])
        if game not in self.catalog:
            self.transport.sendto(P.refused(P.REFUSE_PENDING if game in self.pending else P.REFUSE_GAME), addr)
            return
        rows, total, own = self.stats.page(game, f["page"], P.clean_name(f["name"]) if f["name"] else None)
        def short(r):
            return None if r is None else (r[0], r[1], r[3], r[4], r[5], r[2])
        self.transport.sendto(P.page(f["page"], total, [short(r) for r in rows], short(own)), addr)

    def game_rows(self):
        """Every game with a leaderboard, by code: (game, title, score,
        other, ranked players)."""
        return [(g, c.get("title", g), c.get("score", "SCORE"), c.get("other", "OTHER"), self.stats.ranked(g))
                for g, c in sorted(self.catalog.items())]

    def on_games(self, addr, f):
        """GAMES: a page of the games with a leaderboard (LIST)."""
        if not self.address_ok(addr, f):
            return
        rows = self.game_rows()
        n = f["page"] * P.LIST_ROWS
        self.transport.sendto(P.game_list(f["page"], len(rows), rows[n:n + P.LIST_ROWS]), addr)

    def on_reset(self, addr, f):
        """RESET: a registered name's results removed, in one game or all
        (CLEARED, smaller than the request). One a second from an address,
        as REGISTER."""
        if not self.address_ok(addr, f):
            return
        now = time.monotonic()
        if now - self.last_register.get(addr, -REGISTER_EVERY) < REGISTER_EVERY:
            return                                  # (the asker repeats it)
        self.last_register[addr] = now
        raw = bytes(f["game"])
        game = None if raw == bytes(P.GAME_LEN) else P.clean_game(raw)
        if raw != bytes(P.GAME_LEN) and game not in self.catalog:
            self.transport.sendto(P.cleared(raw, P.CLEARED_NO_GAME), addr)
            return
        name = P.clean_name(f["name"])

        def cleared(n):
            self.log("reset", name=name, game=game or "all", removed=n, addr=f"{addr[0]}:{addr[1]}")
            self.answer(P.cleared(raw, P.CLEARED_NOT_YOURS) if n is None else P.cleared(raw, P.CLEARED_OK, n), addr)
        if name:
            self.after(self.stats.later("reset", name, bytes(f["token"]), game), cleared)
        else:
            cleared(None)

    def cookie(self, ip, minute=None):
        """The address check's cookie for an IP address: a keyed hash of the
        address and the minute, so the relay stores nothing. Only the
        address's owner sees it, in the CHALLENGE."""
        minute = int(time.time() // 60) if minute is None else minute
        return hmac.new(self.secret, f"{ip}|{minute}".encode(), hashlib.sha256).digest()[:P.COOKIE_LEN]

    def address_ok(self, addr, f):
        """The address check (docs/relay.md 6.13): True when a HELLO,
        REGISTER or QUERY may be served. A version 4 one needs a valid
        cookie, else the relay answers CHALLENGE (9 bytes, smaller than any
        request) and the client repeats it with the cookie. A version 3 one
        is served unchecked while the relay accepts version 3 (REFUSED 2
        with --v4-only)."""
        if f["v"] == P.OLD_VERSION:
            if P.OLD_VERSION in self.versions:
                return True
            self.transport.sendto(P.refused(P.REFUSE_VERSION), addr)
            return False
        if self.cookie_ok(addr[0], f["cookie"]):
            return True
        self.challenges += 1
        self.transport.sendto(P.challenge(self.cookie(addr[0])), addr)
        return False

    def cookie_ok(self, ip, cookie):
        minute = int(time.time() // 60)
        return cookie is not None and any(hmac.compare_digest(bytes(cookie), self.cookie(ip, m))
                                          for m in (minute, minute - 1))

    def on_request(self, addr, f):
        """A game asks to be registered: STATUS (6 bytes, smaller than the
        request) with its code's state. A new code is stored (pending) only
        with a valid cookie: without one the relay answers CHALLENGE (9
        bytes, also smaller than the 34-byte request) and the asker repeats
        the REQUEST with it, so a forged sender cannot fill the pending
        list. One REQUEST a second from an IP address (and one with a
        cookie), whatever its port; at most 3 pending from one address."""
        now, ip = time.monotonic(), addr[0]
        key = (ip, f.get("cookie") is not None)
        if now - self.last_request.get(key, -self.request_every) < self.request_every:
            return                                  # (the asker repeats it)
        self.last_request[key] = now
        if f["version"] not in (4, P.VERSION):
            self.transport.sendto(P.refused(P.REFUSE_VERSION), addr)
            return
        game = P.clean_game(f["game"])
        if game is None or game != bytes(f["game"]).decode("ascii", "replace"):
            self.transport.sendto(P.status(f["game"], P.STATUS_BAD), addr)
            return
        if game in self.own:
            st = "approved"
        else:
            settings = {"title": f["title"], "players": f["players"], "rate": f["rate"], "delay": f["delay"],
                        "input": f["size"]}
            try:
                if (self.registry.get(game) is None and not check_settings({**DEFAULTS, **settings})
                        and not self.cookie_ok(ip, f["cookie"])):
                    self.challenges += 1
                    self.transport.sendto(P.challenge(self.cookie(ip)), addr)
                    return                          # (a new code: the address check first)
                st, settings = self.registry.request(game, settings, f"udp {ip}", **self.limits)
            except (sqlite3.Error, ValueError) as e:
                self.registry_errors += 1
                self.log("registry_error", error=str(e), game=game)
                return                              # (no answer: the asker repeats it)
            if st == "new":
                self.pending[game] = settings
            cached = "approved" if game in self.catalog else "pending" if game in self.pending else "denied"
            if st in ("approved", "pending", "denied") and st != cached:
                self.read_registry()                # (registry.py changed it since the last refresh)
        title = "".join(c if " " <= c <= "~" else "?" for c in f["title"])
        self.log("request", game=game, title=title, status=st, addr=f"{ip}:{addr[1]}")
        self.transport.sendto(P.status(game, STATUS_OF[st]), addr)

    def lobby_for(self, game, group):
        for lb in self.lobbies:
            if (lb.game == game and lb.group == group and len(lb.players) < lb.max_players
                    and lb.cfg.get("input", 1) == self.cfg(game).get("input", 1)):
                return lb
        lb = Lobby(self, game, group)
        self.lobbies.append(lb)
        return lb

    # --- lobbies into games ---------------------------------------------------
    def start_game(self, lobby):
        self.lobbies.remove(lobby)
        players = list(lobby.players.values())
        if len(players) < lobby.min_players:
            for p in players:                       # (only when the rest went silent at the deadline)
                del self.where[p.addr]
            return
        seed = self.seed if self.seed is not None else random.getrandbits(32)
        g = Game(self, next(self.gids), lobby.game, players, seed, lobby.cfg, lobby.ranked)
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
            if now >= self.next_refresh:
                self.read_registry()
                self.next_refresh = now + self.refresh
                for seen, every in ((self.last_request, self.request_every), (self.last_register, REGISTER_EVERY)):
                    for k in [k for k, t in seen.items() if now - t >= every]:
                        del seen[k]                 # (only the limit needs them)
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


async def serve(host, port, relay=None, until=None, web=None, admin=None, admin_from=None, web_proxy=False,
                **kw):
    """The relay on UDP host:port until it stops; web: (host, port) for the
    web pages too (relay.web_port is the port bound); admin: the admin
    password's hash file (web.py admin-password), for the admin pages;
    admin_from: the networks those answer."""
    relay = relay or Relay(**kw)
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    no_udp_connreset(sock)
    sock.bind((host, port))
    transport, _ = await loop.create_datagram_endpoint(lambda: relay, sock=sock)
    relay.port = transport.get_extra_info("sockname")[1]
    pages = None
    try:                                            # (the UDP socket closed if the web's port fails)
        if web:
            from web import ADMIN_FROM, Web
            pages = Web(relay, admin=admin, admin_from=admin_from or ADMIN_FROM, proxy=web_proxy)
            relay.web = pages
            relay.web_port = await pages.start(*web)
        relay.ready.set()
        await relay.run(until)
    finally:
        transport.close()
        if pages:
            pages.close()
    return relay


def web_addr(text):
    """--web's HOST:PORT as (host, port), an IPv6 host in brackets ([::1]:8080);
    None if it is not one."""
    h, _, pt = text.rpartition(":")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return (h, int(pt)) if h and pt.isdigit() else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=6465)
    ap.add_argument("--games", default=str(Path(__file__).resolve().parent / "games.json"))
    ap.add_argument("--db", default=str(Path(__file__).resolve().parent / "arena.db"), help="the statistics")
    ap.add_argument("--registry", default=str(Path(__file__).resolve().parent / "registry.db"),
                    help="the third-party games: requested, approved, denied (registry.py)")
    ap.add_argument("--refresh", type=float, default=2.0, help="seconds between reads of the registry")
    ap.add_argument("--v4-only", action="store_true",
                    help="refuse protocol version 3 (no address check): once the games send version 4 or 5")
    ap.add_argument("--countdown", type=float, help="every game's countdown, seconds (default: games.json's)")
    ap.add_argument("--rate", type=int, help="every game's steps a second (default: games.json's)")
    ap.add_argument("--delay", type=int, help="every game's input delay, steps (default: games.json's)")
    ap.add_argument("--steps", type=int, default=0, help="end every game after this many steps (0: at the round's end)")
    ap.add_argument("--drop", type=float, default=3.0, help="seconds of silence before a player has left")
    ap.add_argument("--seed", type=lambda s: int(s, 0), help="every game's seed (tests)")
    ap.add_argument("--log", default=str(Path(__file__).resolve().parent / "logs"))
    ap.add_argument("--web", metavar="HOST:PORT", help="also serve the web pages (web.py), e.g. 127.0.0.1:8080 "
                    "behind an HTTPS proxy")
    ap.add_argument("--admin", metavar="FILE", help="with --web: the admin pages (/admin), their password's "
                    "hash in FILE (python web.py admin-password FILE)")
    ap.add_argument("--admin-from", metavar="NETS", help="the networks the admin pages answer, comma-separated "
                    "(default: this machine and private networks)")
    ap.add_argument("--web-proxy", action="store_true", help="the web pages are behind an HTTPS proxy on this "
                    "machine: take the visitor's address from its X-Forwarded-For, mark cookies Secure")
    a = ap.parse_args()
    web = None
    if a.web:
        web = web_addr(a.web)
        if not web:
            ap.error("--web: HOST:PORT ([IPv6]:PORT)")
    games = load_games(a.games)
    print(f"relay on UDP {a.host}:{a.port}: games {', '.join(games)}, statistics in {a.db}, "
          f"registry in {a.registry}, protocol {'4 and 5' if a.v4_only else '3, 4 and 5'}")
    relay = Relay(games=games, db=a.db, registry=a.registry, refresh=a.refresh, countdown=a.countdown,
                  rate=a.rate, delay=a.delay, steps=a.steps, drop=a.drop, seed=a.seed, log_dir=a.log,
                  v4_only=a.v4_only)
    try:
        asyncio.run(serve(a.host, a.port, relay=relay, web=web, admin=a.admin, admin_from=a.admin_from,
                          web_proxy=a.web_proxy))
    finally:
        relay.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
