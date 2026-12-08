#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""Tests of the arena relay with scripted players on this machine (M1).

    python test_relay.py [-v]

Each test runs a relay and fake players over UDP on 127.0.0.1, at 200 steps
a second so 1000 steps take 5 s, with simulated loss and jitter. A test
passes when every player applied exactly the relay's steps, all checksums
agree, and the relay saw the desyncs and leaves it should (and no others).
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P
from relay import Relay, serve
from fakeplayer import FakePlayer, SUM_EVERY

VERBOSE = "-v" in sys.argv
RATE = 200


async def game(n, steps, loss=0.0, jitter=0.0, leave=None, corrupt=None, drop=0.5):
    relay = Relay(players=n, rate=RATE, steps=steps, drop=drop, seed=0x1234ABCD, quiet=not VERBOSE)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay))
    await relay.ready.wait()
    players = [FakePlayer(f"P{i}", loss, jitter, script_seed=i, quiet=not VERBOSE,
                          leave_at=(leave or {}).get(i), corrupt_at=(corrupt or {}).get(i))
               for i in range(n)]
    await asyncio.gather(*(p.run("127.0.0.1", relay.port) for p in players))
    await asyncio.wait_for(server, 10)
    return relay, players


def same_game(relay, players, skip=()):
    """Every staying player applied every step and agrees on every checksum."""
    problems = []
    ref = None
    for i, p in enumerate(players):
        if i in skip:
            continue
        if p.rows != relay.history:
            k = next((j for j, (a, b) in enumerate(zip(p.rows, relay.history)) if a != b), len(p.rows))
            problems.append(f"P{i} applied {len(p.rows)} of {len(relay.history)} steps, first difference at {k}")
        if not p.ended.is_set():
            problems.append(f"P{i} never got the END")
        if ref is None:
            ref = p.sums
        elif p.sums != ref:
            problems.append(f"P{i}'s checksums differ from P0's")
    return problems


async def t_two_clean():
    relay, ps = await game(2, 1000)
    return same_game(relay, ps) + ([f"desyncs {relay.desyncs}"] if relay.desyncs else [])


async def t_two_lossy():
    relay, ps = await game(2, 1000, loss=0.10, jitter=0.02)
    behind = max(p.behind_max for p in relay.players.values())
    if VERBOSE:
        print(f"    most steps a player was behind: {behind}")
    return same_game(relay, ps) + ([f"desyncs {relay.desyncs}"] if relay.desyncs else [])


async def t_four_lossy():
    relay, ps = await game(4, 1000, loss=0.20, jitter=0.03)
    return same_game(relay, ps) + ([f"desyncs {relay.desyncs}"] if relay.desyncs else [])


async def t_desync_found():
    relay, ps = await game(3, 600, loss=0.05, corrupt={1: 300})
    want = 300 - 300 % SUM_EVERY + (SUM_EVERY if 300 % SUM_EVERY else 0)
    out = []
    if not relay.desyncs:
        out.append("the relay saw no desync")
    elif relay.desyncs[0] != (want, 1 << ps[1].slot):     # slots go in the order HELLOs arrive
        out.append(f"first desync {relay.desyncs[0]}, expected ({want}, slot {ps[1].slot})")
    if not any(p.desyncs for p in (ps[0], ps[2])):
        out.append("the players were not told")
    return out


async def t_leave():
    relay, ps = await game(3, 800, loss=0.05, leave={2: 300})
    out = same_game(relay, ps, skip={2})
    s = ps[2].slot                              # P2's slot: the order HELLOs arrived in
    gone = [row[s] == P.ABSENT for row in relay.history]
    if True not in gone:
        return out + [f"slot {s} (P2) never became ABSENT"]
    k = gone.index(True)
    if not all(gone[k:]):
        out.append(f"slot {s} came back")
    if VERBOSE:
        print(f"    slot {s} ABSENT from step {k}")
    for i in (0, 1):
        if not (ps[i].sim.present >> s) & 1 == 0:
            out.append(f"P{i} still has slot {s}")
    return out + ([f"desyncs {relay.desyncs}"] if relay.desyncs else [])


TESTS = [t_two_clean, t_two_lossy, t_four_lossy, t_desync_found, t_leave]


def main():
    failed = 0
    for t in TESTS:
        problems = asyncio.run(t())
        print(f"{t.__name__[2:]:16} {'PASS' if not problems else 'FAIL'}", flush=True)
        for p in problems:
            print(f"    {p}")
        failed += bool(problems)
    print(f"{len(TESTS) - failed} of {len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
