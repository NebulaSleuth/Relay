#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""A scripted arena player: what a C64 does on the network, in Python.

    python fakeplayer.py [--relay 127.0.0.1:6465] [--name BOT] [--group CODE]
                         [--loss 0.1] [--jitter 0.02] [--leave-at N]
                         [--corrupt-at N] [--result-at N] [--matches N]
                         [--wait SECONDS] [--stick BYTE] [--input 1|2|4]

Joins the relay (a lobby: QUICK MATCH, or --group's), waits for START,
sends a joystick byte (from its own random script) every step, applies the
relay's steps strictly in order to a small deterministic stand-in for the
game (Sim), and reports a state checksum every SUM_EVERY steps. At
--result-at its round is over: it sends RESULT (the Sim's scores) until
END. --matches plays that many games, back to a lobby after each; --wait
is how long it waits in a lobby for a game (default 30 s, 0: for ever).
--stick sends that byte every step instead (X-Racer: 0x40, MP_BOT, hands
the car to the game's own AI on every machine). --input is the game's
input size (protocol version 5): the stick byte, then random bytes.
--loss drops that share of packets both ways and --jitter delays
incoming ones by up to that many seconds, to exercise the relay's resends.
--leave-at stops answering at that step; --corrupt-at changes its own state
there, to check that the relay notices.
"""
import argparse
import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P

SUM_EVERY = 25
UP, DOWN, LEFT, RIGHT, FIRE = 1, 2, 4, 8, 16


class Sim:
    """A stand-in for the game's step: 16-bit maths only, like the 6510's."""

    def __init__(self, seed, mask, size=1):
        self.size = size                      # input bytes a player (the first: the stick)
        self.rng = (seed & 0xFFFF) or 1
        self.present = mask
        self.x = [(seed >> (8 * i)) & 0xFF for i in range(P.MAX_PLAYERS)]
        self.y = [((seed >> (8 * i)) * 7) & 0x3FF for i in range(P.MAX_PLAYERS)]
        self.score = [0] * P.MAX_PLAYERS
        self.step = 0

    def next_random(self):                    # 16-bit xorshift
        r = self.rng
        r ^= (r << 7) & 0xFFFF
        r ^= r >> 9
        r ^= (r << 8) & 0xFFFF
        self.rng = r
        return r

    def apply(self, row):
        n = self.size
        for i in range(P.MAX_PLAYERS):
            v, more = row[i * n], row[i * n + 1:i * n + n]
            if not self.present >> i & 1:
                continue
            if v == P.ABSENT:
                self.present &= ~(1 << i)
                continue
            dx = (v & RIGHT and 3) - (v & LEFT and 3)
            dy = (v & DOWN and 3) - (v & UP and 3)
            self.x[i] = (self.x[i] + dx) & 0x3FF
            self.y[i] = (self.y[i] + dy + sum(more)) & 0x3FF     # (the other bytes count too)
            if v & FIRE and self.next_random() & 7 == 0:
                self.score[i] = (self.score[i] + 1) & 0xFFFF
        self.step += 1

    def checksum(self):
        s = self.rng ^ self.present
        for i in range(P.MAX_PLAYERS):
            s = ((s << 1) | (s >> 15)) & 0xFFFF
            s = (s + self.x[i] + (self.y[i] << 3) + self.score[i]) & 0xFFFF
        return s


def winner(score):
    """As the C64 picks it: the slot with the most, 255 when that is shared (a draw)."""
    best = max(score)
    return score.index(best) if score.count(best) == 1 else 255


class FakePlayer(asyncio.DatagramProtocol):
    def __init__(self, name="BOT", loss=0.0, jitter=0.0, leave_at=None, corrupt_at=None,
                 script_seed=None, quiet=False, sums=True, group="", result_at=None, token=b"",
                 game=P.ARENA, version=P.VERSION, stick=None, size=1):
        self.report_sums = sums
        self.size = size                      # the game's input size (version 5)
        self.more = bytes(size - 1)           # the input after the stick byte
        self.stick = stick                    # a fixed stick byte, else the random script
        self.version, self.cookie = version, b""   # (version 4: the latest CHALLENGE's cookie)
        self.challenges = 0
        self.token, self.game = token, game
        self.group, self.result_at = group, result_at
        self.lobbies = []                     # every LOBBY heard: (state, seconds, names)
        self.names = None                     # START's
        self.end_reason = None
        self.name, self.loss, self.jitter = name, loss, jitter
        self.leave_at, self.corrupt_at = leave_at, corrupt_at
        self.script = random.Random(script_seed)
        self.quiet = quiet
        self.slot = None
        self.started = asyncio.Event()
        self.ended = asyncio.Event()
        self.sim = None
        self.pending = {}                     # step -> row, not yet applied
        self.sums = {}                        # step -> checksum after that step
        self.last_sum = None                  # (step, sum) to report
        self.rows = []                        # every row applied, for checking
        self.desyncs = []
        self.joystick = 0
        self.refused = None
        self.transport = None

    def say(self, text):
        if not self.quiet:
            print(f"[{self.name}] {text}", flush=True)

    def connection_made(self, transport):
        self.transport = transport

    def send(self, data):
        if random.random() >= self.loss:
            self.transport.sendto(data)

    def datagram_received(self, data, addr):
        if self.loss and random.random() < self.loss:
            return
        if self.jitter:
            asyncio.get_running_loop().call_later(random.random() * self.jitter, self.handle, data)
        else:
            self.handle(data)

    def handle(self, data):
        t, f = P.parse(data)
        self.heard = asyncio.get_running_loop().time()
        if t == P.CHALLENGE:                  # the address check: the next HELLO carries it
            self.cookie = f["cookie"]
            self.challenges += 1
        elif t == P.WELCOME and self.slot is None:
            self.slot = f["slot"]
            self.say(f"slot {self.slot}")
        elif t == P.REFUSED:
            self.refused = f["reason"]
            self.ended.set()
        elif t == P.LOBBY and self.sim is None:
            self.lobbies.append((f["state"], f["seconds"], f["names"]))
        elif t == P.START and self.sim is None:
            self.sim = Sim(f["seed"], f["mask"], f["size"] if self.version >= 5 else 1)
            self.slot = f["slot"]
            self.rate = f["rate"]
            self.names = f["names"]
            self.start_mask = f["mask"]
            self.say(f"start, seed {f['seed']:08X}, players {f['mask']:04b}")
            self.started.set()
        elif t == P.STEPS and self.sim is not None:
            first = P.unwrap(self.sim.step, f["first"])
            for i, row in enumerate(f["rows"]):
                if first + i >= self.sim.step:
                    self.pending[first + i] = row
            while self.sim.step in self.pending:
                if self.leave_at is not None and self.sim.step >= self.leave_at:
                    break
                row = self.pending.pop(self.sim.step)
                self.sim.apply(row)
                if self.sim.step == self.result_at:
                    self.sim.score_at_result = tuple(s & 0xFF for s in self.sim.score)
                self.rows.append(row)
                if self.corrupt_at is not None and self.sim.step == self.corrupt_at:
                    self.sim.x[0] ^= 1
                s = self.sim.step - 1             # the step just applied
                if s % SUM_EVERY == 0:
                    self.sums[s] = self.sim.checksum()
                    self.last_sum = (s, self.sums[s])
        elif t == P.DESYNC:
            if (f["step"], f["mask"]) not in self.desyncs:
                self.desyncs.append((f["step"], f["mask"]))
                self.say(f"DESYNC at step {f['step']}, slots {f['mask']:04b}")
        elif t == P.END and self.sim is not None:
            self.end_reason = f["reason"]
            self.ended.set()

    def reset(self):
        """Ready for another match (after END: back to a lobby)."""
        self.slot = self.sim = self.names = self.end_reason = None
        self.started, self.ended = asyncio.Event(), asyncio.Event()
        self.pending, self.sums, self.rows, self.desyncs, self.lobbies = {}, {}, [], [], []
        self.last_sum = None

    def record(self):
        return {"slot": self.slot, "names": self.names, "rows": self.rows, "sums": self.sums,
                "end": self.end_reason, "lobbies": self.lobbies, "desyncs": self.desyncs,
                "mask": getattr(self, "start_mask", None)}

    async def run(self, host, port, matches=1, lobby_timeout=30.0):
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(lambda: self, remote_addr=(host, port))
        self.matches = []
        for m in range(matches):
            if m:
                self.reset()
            if not await self.match(loop, lobby_timeout):
                break
            self.matches.append(self.record())
        if self.transport:
            self.transport.close()

    async def match(self, loop, lobby_timeout):
        """One lobby and its game; False when it never started."""
        give_up = loop.time() + lobby_timeout
        while not self.started.is_set() and not self.ended.is_set():   # the lobby
            if loop.time() > give_up:
                self.say("no game started")
                return False
            self.send(P.hello(self.name, self.group, self.token, self.game, self.version, self.cookie,
                              self.size))
            try:
                await asyncio.wait_for(asyncio.shield(self.started.wait()), 0.25)
            except asyncio.TimeoutError:
                pass
        if self.refused is not None:
            return False
        period = 1 / self.rate
        t = self.heard = loop.time()
        while not self.ended.is_set():
            if loop.time() - self.heard > 2.0:     # the END may have been lost
                self.say("relay silent, stopping")
                break
            if self.leave_at is not None and self.sim.step >= self.leave_at:
                self.say(f"leaving at step {self.sim.step}")
                break
            if self.stick is not None:
                self.joystick = self.stick
            elif self.script.random() < 0.1:     # a new joystick position now and then
                self.joystick = self.script.randrange(32)
                self.more = bytes(self.script.randrange(256) for _ in range(self.size - 1))
            ss, sv = self.last_sum if self.last_sum and self.report_sums else (P.NO_SUM, 0)
            self.send(P.input_msg(self.sim.step, bytes([self.joystick]) + self.more, ss, sv))
            if self.result_at is not None and self.sim.step >= self.result_at:
                k = self.sim.score_at_result
                self.send(P.result(self.result_at, winner(k), k))
            t += period
            await asyncio.sleep(max(0, t - loop.time()))
        return True


class _Ask(asyncio.DatagramProtocol):
    def __init__(self, want):
        self.want, self.answer = want, asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        t, f = P.parse(data)
        if t in self.want and not self.answer.done():
            self.answer.set_result((t, f))


async def ask(host, port, msg, want, tries=5, local=None):
    """One request (REGISTER, QUERY, a lone HELLO, REQUEST) and its answer:
    (type, fields), or (None, None) when none of the tries got one. local:
    the (host, port) to send from. A version 4 request answered with
    CHALLENGE is sent again with its cookie (as a C64 does), unless the
    caller wants the CHALLENGE itself."""
    t0, f0 = P.parse(msg)
    auto = P.CHALLENGE not in want and f0 is not None and f0.get("v", 0) >= 4
    loop = asyncio.get_running_loop()
    tr, pr = await loop.create_datagram_endpoint(lambda: _Ask(tuple(want) + ((P.CHALLENGE,) if auto else ())),
                                                 remote_addr=(host, port), local_addr=local)
    try:
        n = 0
        while n < tries:
            tr.sendto(msg)
            try:
                t, f = await asyncio.wait_for(asyncio.shield(pr.answer), 1.2)
            except asyncio.TimeoutError:
                n += 1
                continue
            if t == P.CHALLENGE and auto:
                msg = P.with_cookie(msg, f["cookie"])
                pr.answer = loop.create_future()
                auto = False                        # (a second CHALLENGE: the caller sees it)
                pr.want = tuple(want) + (P.CHALLENGE,)
                continue
            return t, f
        return None, None
    finally:
        tr.close()


async def request(host, port, game, title, players, rate, delay, tries=5, version=P.VERSION, size=1):
    """REQUEST (with the address check): STATUS or REFUSED, or (None, None)."""
    return await ask(host, port, P.request(game, title, players, rate, delay, version, size=size),
                     (P.STATUS, P.REFUSED), tries)


async def register(host, port, name, version=P.VERSION):
    """name's token (bytes), or None when taken."""
    t, f = await ask(host, port, P.register(name, version), (P.KEY,))
    return f["token"] if t == P.KEY and f["status"] == P.KEY_OK else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--relay", default="127.0.0.1:6465")
    ap.add_argument("--name", default="BOT")
    ap.add_argument("--loss", type=float, default=0.0)
    ap.add_argument("--jitter", type=float, default=0.0)
    ap.add_argument("--leave-at", type=int)
    ap.add_argument("--corrupt-at", type=int)
    ap.add_argument("--group", default="", help="a group code (default: quick match)")
    ap.add_argument("--game", default=P.ARENA)
    ap.add_argument("--token", default="", help="the name's token, hex (default: a guest)")
    ap.add_argument("--result-at", type=int, help="the round ends at this step: send RESULT")
    ap.add_argument("--matches", type=int, default=1)
    ap.add_argument("--stick", type=lambda v: int(v, 0),
                    help="send this stick byte every step instead of random ones "
                         "(X-Racer: 0x40, its own AI drives the car)")
    ap.add_argument("--wait", type=float, default=30.0,
                    help="seconds in a lobby before giving up (0: for ever)")
    ap.add_argument("--version", type=int, default=P.VERSION, choices=P.VERSIONS,
                    help="the protocol version to speak (3: as the games shipped before the address check)")
    ap.add_argument("--input", type=int, default=1, choices=P.INPUT_SIZES,
                    help="the game's input size, bytes a step (version 5)")
    ap.add_argument("--no-sums", action="store_true",
                    help="report no checksums (playing with real C64s: this Sim is not their game)")
    a = ap.parse_args()
    host, port = a.relay.rsplit(":", 1)
    p = FakePlayer(a.name, a.loss, a.jitter, a.leave_at, a.corrupt_at, sums=not a.no_sums,
                   group=a.group, result_at=a.result_at, token=bytes.fromhex(a.token), game=a.game,
                   version=a.version, stick=a.stick, size=a.input)
    asyncio.run(p.run(host, int(port), a.matches, a.wait or float("inf")))
    if p.sim:
        print(f"[{p.name}] applied {p.sim.step} steps, checksum {p.sim.checksum():04X}, "
              f"desyncs {len(p.desyncs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
