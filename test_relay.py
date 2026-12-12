#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""Tests of the relay with scripted players on this machine (M1, M4, M5).

    python test_relay.py [-v] [name ...]

Each test runs a relay and fake players over UDP on 127.0.0.1, at 200 steps
a second so 1000 steps take 5 s, some with simulated loss and jitter. The
lockstep tests pass when every player applied exactly the relay's steps,
all checksums agree, and the relay saw the desyncs and leaves it should
(and no others); the lobby tests check who ends up in which game, when it
starts, and how it ends.
"""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P
from relay import Relay, serve
from fakeplayer import FakePlayer, SUM_EVERY, ask, register
from stats import load_games

VERBOSE = "-v" in sys.argv
RATE = 200


async def session(specs, countdown=0.3, steps=0, drop=0.5, seed=0x1234ABCD, games=None, before=None,
                  after=None):
    """specs: one dict per player (FakePlayer's arguments, plus at: seconds
    before it says HELLO, matches, lobby_timeout). before(relay) runs once
    the relay listens (and may change specs), after(relay) once the players
    are done, before the relay stops. Returns relay, players (and after's
    answer as relay.after)."""
    relay = Relay(games=games, countdown=countdown, rate=RATE, steps=steps, drop=drop, seed=seed,
                  quiet=not VERBOSE)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay))
    await relay.ready.wait()
    if before:
        await before(relay, specs)
    players = []
    for i, s in enumerate(specs):
        s = dict(s)
        at, matches, lt = s.pop("at", 0), s.pop("matches", 1), s.pop("lobby_timeout", 10.0)
        p = FakePlayer(s.pop("name", f"P{i}"), script_seed=i, quiet=not VERBOSE, **s)
        p.at, p.n_matches, p.lt = at, matches, lt
        players.append(p)

    async def go(p):
        await asyncio.sleep(p.at)
        p.joined_at = time.monotonic()
        await p.run("127.0.0.1", relay.port, p.n_matches, p.lt)

    await asyncio.gather(*(go(p) for p in players))
    relay.after = await after(relay) if after else None
    relay.stop.set()
    await asyncio.wait_for(server, 15)
    return relay, players


def same_game(g, players, skip=()):
    """Every staying player applied every step of game g, agrees on every
    checksum, and got the END."""
    problems, ref = [], None
    for i, p in enumerate(players):
        if i in skip:
            continue
        m = p.matches[0] if p.matches else None
        if m is None:
            problems.append(f"P{i} played no game")
            continue
        if m["rows"] != g.history:
            k = next((j for j, (a, b) in enumerate(zip(m["rows"], g.history)) if a != b), len(m["rows"]))
            problems.append(f"P{i} applied {len(m['rows'])} of {len(g.history)} steps, first difference at {k}")
        if m["end"] is None:
            problems.append(f"P{i} never got the END")
        if ref is None:
            ref = m["sums"]
        elif m["sums"] != ref:
            problems.append(f"P{i}'s checksums differ from the first player's")
    return problems


def one_game(relay):
    return [] if len(relay.games) == 1 else [f"{len(relay.games)} games, expected 1"]


def no_desyncs(g):
    return [f"desyncs {g.desyncs}"] if g.desyncs else []


# --- lockstep (M1), through a lobby now ------------------------------------------
async def t_two_clean():
    relay, ps = await session([{}, {}], steps=1000)
    return one_game(relay) or same_game(relay.games[0], ps) + no_desyncs(relay.games[0])


async def t_two_lossy():
    relay, ps = await session([{"loss": 0.10, "jitter": 0.02}] * 2, steps=1000)
    return one_game(relay) or same_game(relay.games[0], ps) + no_desyncs(relay.games[0])


async def t_four_lossy():
    relay, ps = await session([{"loss": 0.20, "jitter": 0.03}] * 4, steps=1000, countdown=5)
    if one_game(relay):
        return one_game(relay)
    g = relay.games[0]
    out = same_game(g, ps) + no_desyncs(g)
    if g.started_at - g.counting_from > 2:
        out.append(f"four players waited {g.started_at - g.counting_from:.1f} s: a full lobby starts at once")
    return out


async def t_desync_found():
    relay, ps = await session([{"loss": 0.05}, {"loss": 0.05, "corrupt_at": 300}, {"loss": 0.05}],
                              steps=600, countdown=0.5)
    if one_game(relay):
        return one_game(relay)
    g = relay.games[0]
    want = 300 - 300 % SUM_EVERY + (SUM_EVERY if 300 % SUM_EVERY else 0)
    slot = ps[1].matches[0]["slot"]                 # slots go in the order HELLOs arrive
    out = []
    if not g.desyncs:
        out.append("the relay saw no desync")
    elif g.desyncs[0] != (want, 1 << slot):
        out.append(f"first desync {g.desyncs[0]}, expected ({want}, slot {slot})")
    if not any(p.matches[0]["desyncs"] for p in (ps[0], ps[2])):
        out.append("the players were not told")
    return out


async def t_leave():
    relay, ps = await session([{"loss": 0.05}, {"loss": 0.05}, {"loss": 0.05, "leave_at": 300}],
                              steps=800, countdown=0.5)
    if one_game(relay):
        return one_game(relay)
    g = relay.games[0]
    out = same_game(g, ps, skip={2})
    s = ps[2].matches[0]["slot"] if ps[2].matches else ps[2].slot
    gone = [row[s] == P.ABSENT for row in g.history]
    if True not in gone:
        return out + [f"slot {s} (P2) never became ABSENT"]
    k = gone.index(True)
    if not all(gone[k:]):
        out.append(f"slot {s} came back")
    for i in (0, 1):
        if not (ps[i].sim.present >> s) & 1 == 0:
            out.append(f"P{i} still has slot {s}")
    return out + no_desyncs(g)


# --- lobbies (M4) ---------------------------------------------------------------
async def t_countdown():
    """Two start the countdown; a third joins during it and does not restart
    it; all three play; the lobby showed the names and the seconds left."""
    relay, ps = await session([{}, {}, {"at": 0.6}], countdown=1.0, steps=300)
    if one_game(relay):
        return one_game(relay)
    g, out = relay.games[0], []
    waited = g.started_at - g.counting_from
    if not 0.9 <= waited <= 1.4:
        out.append(f"the game started {waited:.2f} s after the second player, expected 1.0")
    if bin(g.mask_at_start).count("1") != 3:
        out.append(f"players at the start {g.mask_at_start:04b}, expected three")
    seen = [l for l in ps[0].matches[0]["lobbies"] if l[0] == P.LOBBY_COUNTDOWN]
    if not seen:
        out.append("P0 never saw the countdown")
    elif not any(set(n for n in l[2] if n) == {"P0", "P1", "P2"} for l in seen):
        out.append(f"P0's lobby never listed all three: {seen[-1]}")
    if [n for n in ps[0].matches[0]["names"] if n] != sorted(["P0", "P1", "P2"], key=lambda n: g.names.index(n)):
        out.append(f"START's names {ps[0].matches[0]['names']}")
    return out + same_game(g, ps)


async def t_groups():
    """Two in group AB12, two by quick match: two games, never mixed."""
    relay, ps = await session([{"group": "AB12"}, {}, {"group": "AB12"}, {}], steps=300, countdown=0.4)
    if len(relay.games) != 2:
        return [f"{len(relay.games)} games, expected 2"]
    out = []
    by_group = {g.group: sorted(n for n in g.names if n) for g in relay.games}
    if by_group.get("AB12") != ["P0", "P2"] or by_group.get("") != ["P1", "P3"]:
        out.append(f"games {by_group}")
    return out


async def t_lobby_leave():
    """P1 goes quiet in the lobby: the countdown stops; P2 comes later and
    starts it again; P0 and P2 play."""
    relay, ps = await session([{}, {"lobby_timeout": 0.15}, {"at": 1.5}], countdown=1.0, steps=200)
    if one_game(relay):
        return one_game(relay)
    g, out = relay.games[0], []
    if sorted(n for n in g.names if n) != ["P0", "P2"]:
        out.append(f"players {g.names}, expected P0 and P2")
    if g.counting_from < ps[2].joined_at:
        out.append("the countdown did not start again with P2")
    return out


async def t_result_ends():
    """No step limit: the players' RESULT at step 300 ends the game, with
    their scores, and every player gets END (round over)."""
    relay, ps = await session([{"result_at": 300}, {"result_at": 300}, {"result_at": 300}], countdown=0.4)
    if one_game(relay):
        return one_game(relay)
    g, out = relay.games[0], []
    if g.end_reason != P.END_ROUND:
        out.append(f"the game ended with {g.end_reason}, expected round over")
    elif g.result[2] != ps[0].sim.score_at_result:
        out.append(f"result {g.result}, the players' scores {ps[0].sim.score_at_result}")
    if not 300 <= len(g.history) <= 300 + RATE:
        out.append(f"{len(g.history)} steps: the game did not end soon after the result")
    if any(p.matches[0]["end"] != P.END_ROUND for p in ps):
        out.append(f"ends {[p.matches[0]['end'] for p in ps]}")
    return out


async def t_rejoin():
    """After a match the players say HELLO again and play a second one."""
    relay, ps = await session([{"result_at": 150, "matches": 2}] * 2, countdown=0.3)
    out = []
    if len(relay.games) != 2:
        out.append(f"{len(relay.games)} games, expected 2")
    if any(len(p.matches) != 2 for p in ps):
        out.append(f"matches played {[len(p.matches) for p in ps]}")
    return out


async def t_late_joiner():
    """A quick-match player who comes while a public game runs gets a lobby
    of its own (waiting, alone), not a place in the game."""
    relay, ps = await session([{"result_at": 600}, {"result_at": 600}, {"at": 1.2, "lobby_timeout": 1.0}],
                              countdown=0.3)
    out = one_game(relay)
    if ps[2].matches:
        out.append("the late player got into a game")
    lob = ps[2].lobbies
    if not lob or lob[-1][0] != P.LOBBY_WAITING or [n for n in lob[-1][2] if n] != ["P2"]:
        out.append(f"the late player's lobby {lob[-1:] if lob else None}")
    return out


# --- names, statistics, games (M5) ---------------------------------------------
async def t_stats():
    """A and B register and play with their tokens, C as a guest; the agreed
    match is recorded for A and B only, with their score and the win; the
    leaderboard comes back over UDP with the asker's own line."""
    async def before(relay, specs):
        for s, name in zip(specs, ("A", "B")):
            s["token"] = await register("127.0.0.1", relay.port, name)

    async def after(relay):
        for g in relay.games:                       # recorded once its ENDs are out
            await g.done.wait()
        return await ask("127.0.0.1", relay.port, P.query(0, "B"), (P.PAGE,))

    relay, ps = await session([{"name": "A", "result_at": 300}, {"name": "B", "result_at": 300},
                               {"name": "C", "result_at": 300}], countdown=0.5, before=before, after=after)
    out = one_game(relay)
    if out:
        return out
    g = relay.games[0]
    if g.end_reason != P.END_ROUND:
        return [f"the game ended with {g.end_reason}"]
    _, winner, score, _ = g.result
    board = relay.stats.board(P.ARENA)
    names = sorted(r[1] for r in board)
    if names != ["A", "B"]:
        out.append(f"recorded {names}, expected A and B (C is a guest)")
    for r in board:
        slot = g.names.index(r[1])
        if (r[2], r[3], r[4]) != (1, int(slot == winner), score[slot]):
            out.append(f"{r[1]}: matches {r[2]} wins {r[3]} score {r[4]}, expected 1, {int(slot == winner)}, {score[slot]}")
    t, f = relay.after
    if t != P.PAGE:
        out.append("no PAGE for the QUERY")
    elif [r[1] for r in f["rows"]] != [r[1] for r in board] or not f["own"] or f["own"][1] != "B":
        out.append(f"PAGE {f}")
    return out


async def t_draw():
    """A round that ends level (no kills by step 1) has winner 255: both
    players are recorded with the match and neither with a win."""
    async def before(relay, specs):
        for s, name in zip(specs, ("A", "B")):
            s["token"] = await register("127.0.0.1", relay.port, name)

    async def after(relay):
        for g in relay.games:
            await g.done.wait()

    relay, ps = await session([{"name": "A", "result_at": 1}, {"name": "B", "result_at": 1}],
                              countdown=0.5, before=before, after=after)
    out = one_game(relay)
    if out:
        return out
    g = relay.games[0]
    if g.end_reason != P.END_ROUND or g.result[1] != 255:
        return [f"the game ended with {g.end_reason}, result {g.result}"]
    board = relay.stats.board(P.ARENA)
    if sorted((r[1], r[2], r[3]) for r in board) != [("A", 1, 0), ("B", 1, 0)]:
        out.append(f"board {board}, expected A and B with 1 match and no win")
    return out


async def t_taken():
    """A registered name: a HELLO without its token, or with another, is
    refused; registering it again says taken; with its token it plays."""
    async def before(relay, specs):
        tok = await register("127.0.0.1", relay.port, "ACE")
        specs[0]["token"] = tok
        relay.tries = [
            await ask("127.0.0.1", relay.port, P.hello("ACE"), (P.REFUSED, P.WELCOME)),
            await ask("127.0.0.1", relay.port, P.hello("ACE", token=b"12345678"), (P.REFUSED, P.WELCOME)),
            await ask("127.0.0.1", relay.port, P.register("ACE"), (P.KEY,))]
    relay, ps = await session([{"name": "ACE"}, {"name": "BOB"}], steps=100, before=before)
    out = one_game(relay)
    (t1, f1), (t2, f2), (t3, f3) = relay.tries
    if t1 != P.REFUSED or f1["reason"] != P.REFUSE_TAKEN:
        out.append(f"HELLO without the token: {t1} {f1}")
    if t2 != P.REFUSED or f2["reason"] != P.REFUSE_TAKEN:
        out.append(f"HELLO with another token: {t2} {f2}")
    if t3 != P.KEY or f3["status"] != P.KEY_TAKEN:
        out.append(f"REGISTER again: {t3} {f3}")
    return out


async def t_two_games():
    """Two games on one relay: each game's players play their own game, with
    its own settings, and the statistics stay apart."""
    games = {**load_games(), "DUEL": {"title": "Duel", "players": [2, 2], "rate": 25, "delay": 2,
                                      "countdown": 20, "max_minutes": 1, "score": "POINTS", "other": "MISSES",
                                      "rank": ["wins", "score"]}}

    async def before(relay, specs):
        for s, name in zip(specs, ("A1", "A2", "D1", "D2")):
            s["token"] = await register("127.0.0.1", relay.port, name)
    relay, ps = await session([{"name": "A1", "result_at": 200}, {"name": "A2", "result_at": 200},
                               {"name": "D1", "game": "DUEL", "result_at": 200},
                               {"name": "D2", "game": "DUEL", "result_at": 200}],
                              countdown=0.4, games=games, before=before)
    out = []
    by_game = {g.game: sorted(n for n in g.names if n) for g in relay.games}
    if by_game != {"ARNA": ["A1", "A2"], "DUEL": ["D1", "D2"]}:
        out.append(f"games {by_game}")
    for game, want in (("ARNA", ["A1", "A2"]), ("DUEL", ["D1", "D2"])):
        got = sorted(r[1] for r in relay.stats.board(game))
        if got != want:
            out.append(f"{game}'s board {got}, expected {want}")
    return out


async def t_unknown_game():
    async def before(relay, specs):
        relay.tries = await ask("127.0.0.1", relay.port, P.hello("X", game="ZZZZ"), (P.REFUSED, P.WELCOME))
    relay, ps = await session([], before=before)
    t, f = relay.tries
    return [] if t == P.REFUSED and f["reason"] == P.REFUSE_GAME else [f"HELLO for ZZZZ: {t} {f}"]


async def t_rename():
    """RENAME (a REGISTER with the old NAME and its token): to a taken name
    KEY 1; to a free one KEY 0 with the same token, and the profile and its
    results move; a repeat KEY 0 again; with a token not the old name's a
    plain REGISTER of the new name; a bad new name KEY 2."""
    async def before(relay, specs):
        port = relay.port
        tok = await register("127.0.0.1", port, "ACE")
        await register("127.0.0.1", port, "BOB")
        relay.stats.record(P.ARENA, "", 100, 25, [{"name": "ACE", "slot": 0, "score": 3, "other": 1,
                                                    "win": True, "steps": 100, "registered": True}])
        async def ren(new, old, t):
            return (await ask("127.0.0.1", port, P.rename(new, old, t), (P.KEY,)))[1]
        relay.tries = [tok, await ren("BOB", "ACE", tok), await ren("CAT", "ACE", tok),
                       await ren("CAT", "ACE", tok), await ren("DOG", "CAT", bytes(8)),
                       await ren("D G", "CAT", tok)]
    relay, ps = await session([], before=before)
    tok, taken, done, again, other, bad = relay.tries
    out = []
    if taken["status"] != P.KEY_TAKEN:
        out.append(f"to a taken name: {taken}")
    if done["status"] != P.KEY_OK or bytes(done["token"]) != tok:
        out.append(f"rename: {done}")
    if again["status"] != P.KEY_OK or bytes(again["token"]) != tok:
        out.append(f"repeat: {again}")
    if other["status"] != P.KEY_OK or bytes(other["token"]) == tok:
        out.append(f"a token not the old name's: {other}, expected a new registration")
    if bad["status"] != P.KEY_BAD:
        out.append(f"a bad new name: {bad}")
    st = relay.stats
    if (st.check("CAT", tok), st.check("ACE", tok), st.check("BOB", tok)) != ("ok", "guest", "taken"):
        out.append(f"profiles: CAT {st.check('CAT', tok)}, ACE {st.check('ACE', tok)}")
    board = [(r[1], r[2]) for r in st.board(P.ARENA)]
    if board != [("CAT", 1)]:
        out.append(f"board {board}, expected CAT with ACE's match")
    return out


async def t_lobby_rejoin():
    """A lobby player dropped as silent can say HELLO again from the same
    address and is welcomed into the lobby again."""
    async def before(relay, specs):
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        me = s.getsockname()
        s.close()
        hello = P.hello("SOLO")
        first = await ask("127.0.0.1", relay.port, hello, (P.WELCOME, P.REFUSED), local=me)
        await asyncio.sleep(relay.drop + 0.6)       # silent: dropped from the lobby
        gone = not any(lb.players for lb in relay.lobbies)
        second = await ask("127.0.0.1", relay.port, hello, (P.WELCOME, P.REFUSED), local=me)
        relay.tries = first, gone, second
    relay, ps = await session([], before=before)
    (t1, _), gone, (t2, _) = relay.tries
    out = []
    if t1 != P.WELCOME:
        out.append(f"first HELLO: {t1}")
    if not gone:
        out.append("not dropped from the lobby")
    if t2 != P.WELCOME:
        out.append(f"HELLO after the drop: {t2}, expected WELCOME")
    return out


TESTS = [t_two_clean, t_two_lossy, t_four_lossy, t_desync_found, t_leave,
         t_countdown, t_groups, t_lobby_leave, t_result_ends, t_rejoin, t_late_joiner,
         t_stats, t_draw, t_taken, t_two_games, t_unknown_game,
         t_rename, t_lobby_rejoin]


def main():
    names = [a for a in sys.argv[1:] if not a.startswith("-")]
    tests = [t for t in TESTS if not names or t.__name__[2:] in names]
    failed = 0
    for t in tests:
        problems = asyncio.run(t())
        print(f"{t.__name__[2:]:16} {'PASS' if not problems else 'FAIL'}", flush=True)
        for p in problems:
            print(f"    {p}")
        failed += bool(problems)
    print(f"{len(tests) - failed} of {len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
