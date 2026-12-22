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
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as P
from relay import Relay, serve
from fakeplayer import FakePlayer, SUM_EVERY, ask, register, request
from stats import load_games

VERBOSE = "-v" in sys.argv
RATE = 200
OWN = set(load_games())         # games.json's codes


async def session(specs, countdown=0.3, steps=0, drop=0.5, seed=0x1234ABCD, games=None, before=None,
                  after=None, **relay_kw):
    """specs: one dict per player (FakePlayer's arguments, plus at: seconds
    before it says HELLO, matches, lobby_timeout). before(relay) runs once
    the relay listens (and may change specs), after(relay) once the players
    are done, before the relay stops. Returns relay, players (and after's
    answer as relay.after)."""
    relay_kw.setdefault("request_every", 0)        # (every test asks from 127.0.0.1)
    relay = Relay(games=games, countdown=countdown, rate=RATE, steps=steps, drop=drop, seed=seed,
                  quiet=not VERBOSE, **relay_kw)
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
                              steps=600, countdown=1.5)    # (lossy joins: a CHALLENGE, then the HELLO)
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
                              steps=800, countdown=1.5)    # (lossy joins: a CHALLENGE, then the HELLO)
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


async def t_stats_writer():
    """The statistics in a file: every change is the writer thread's, so the
    relay does not wait for the disk. A and B register, play and are
    recorded; RENAME and RESET are answered. While another program holds
    the file's write lock a change waits in the writer, yet a HELLO's check
    and a QUERY are served and the loop goes on; unlocked, the change is
    done. A change that fails undoes only itself. Closed, the statistics
    are the one file again."""
    out, r = [], {}
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "arena.db")

        async def before(relay, specs):
            for s, name in zip(specs, ("A", "B")):
                s["token"] = r[name] = await register("127.0.0.1", relay.port, name)

        async def after(relay):
            port, st = relay.port, relay.stats
            for g in relay.games:
                await g.done.wait()
            r["thread"] = st.thread is not None
            r["board"] = sorted(x[1] for x in st.board(P.ARENA))
            lock = sqlite3.connect(db, isolation_level=None)
            lock.execute("BEGIN IMMEDIATE")             # another program, writing
            try:
                t0 = time.monotonic()
                r["who"] = st.check("A", r["A"])        # (its "seen" waits too)
                late = st.later("register", "LATE")
                r["page"] = await ask("127.0.0.1", port, P.query(0, "B"), (P.PAGE,))
                await asyncio.sleep(0.3)
                r["locked"] = (late.done(), time.monotonic() - t0)
            finally:
                lock.execute("ROLLBACK")
                lock.close()
            tok = await asyncio.wait_for(asyncio.wrap_future(late), 5)
            r["late"] = tok is not None and st.check("LATE", tok)
            bad = st.later("record", P.ARENA, "", 1, 25, [{"name": "A", "registered": True}])
            r["next"] = await asyncio.wait_for(asyncio.wrap_future(st.later("register", "NEXT")), 5)
            r["bad"] = (type(bad.exception()).__name__, st.db.execute("SELECT COUNT(*) FROM matches").fetchone()[0])
            r["rename"] = await ask("127.0.0.1", port, P.rename("AMY", "A", r["A"]), (P.KEY,))
            r["renamed"] = st.check("AMY", r["A"])
            r["reset"] = await ask("127.0.0.1", port, P.reset(P.ARENA, "AMY", r["A"]), (P.CLEARED,))

        relay, ps = await session([{"name": "A", "result_at": 200}, {"name": "B", "result_at": 200}],
                                  countdown=0.3, before=before, after=after, db=db)
        relay.close()
        r["files"] = sorted(p.name for p in Path(tmp).iterdir())
    if not r["thread"]:
        out.append("a file's statistics have no writer thread")
    if r["board"] != ["A", "B"]:
        out.append(f"recorded {r['board']}, expected A and B")
    if r["who"] != "ok" or r["page"][0] != P.PAGE:
        out.append(f"with the file locked: the check {r['who']}, the QUERY {r['page']}")
    if r["locked"][0] or r["locked"][1] > 2:
        out.append(f"with the file locked: the change done {r['locked'][0]}, the relay took {r['locked'][1]:.1f} s")
    if r["late"] != "ok" or not r["next"]:
        out.append(f"unlocked: LATE {r['late']}, NEXT {r['next']}")
    if r["bad"] != ("KeyError", 1):
        out.append(f"a change that failed: {r['bad']}, expected its KeyError and the one match")
    if r["rename"][0] != P.KEY or r["rename"][1]["status"] != P.KEY_OK or r["renamed"] != "ok":
        out.append(f"RENAME {r['rename']}, AMY {r['renamed']}")
    if r["reset"][1] != {"game": "ARNA", "status": P.CLEARED_OK, "count": 1}:
        out.append(f"RESET {r['reset']}")
    if r["files"] != ["arena.db"]:
        out.append(f"after closing: {r['files']}")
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


# --- registration of third-party games (6.12) ----------------------------------
def status(answer):
    t, f = answer
    return f["status"] if t == P.STATUS else (t, f)


async def t_request():
    """REQUEST: a new code is pending, and stays pending when asked again
    (with other settings too); games.json's codes are registered; a bad
    code or bad settings, bad request; another version REFUSED 2; past the
    pending limit, too many; a denied code denied; an approved one
    registered. Every answer is smaller than the request."""
    async def before(relay, specs):
        port = relay.port
        sizes = {P.STATUS: len(P.status("XXXX", 0)), P.REFUSED: 2,
                 P.CHALLENGE: len(P.challenge(bytes(P.COOKIE_LEN))), None: 0}

        async def req(*a, **kw):                    # (the CHALLENGE too, when one comes)
            want = (P.STATUS, P.REFUSED, P.CHALLENGE)
            msg = P.request(*a, **kw)
            t, f = await ask("127.0.0.1", port, msg, want)
            relay.sizes.append((len(msg), sizes[t]))
            if t == P.CHALLENGE:
                msg = P.with_cookie(msg, f["cookie"])
                t, f = await ask("127.0.0.1", port, msg, want)
                relay.sizes.append((len(msg), sizes[t]))
            return t, f
        relay.sizes = []
        relay.tries = {
            "new": status(await req("TST1", "Test One", (2, 4), 25, 2)),
            "again": status(await req("TST1", "Other", (2, 2), 50, 0)),
            "own": status(await req("ARNA", "Arena", (2, 4), 25, 2)),
            "lower": status(await req("tst2", "Test", (2, 4), 25, 2)),
            "players": status(await req("TST3", "Test", (1, 4), 25, 2)),
            "rate": status(await req("TST4", "Test", (2, 4), 0, 2)),
            "title": status(await req("TST5", "", (2, 4), 25, 2)),
            "version": await req("TST6", "Test", (2, 4), 25, 2, version=P.VERSION + 1),
            "v4": await ask("127.0.0.1", port, P.REQUEST + bytes([P.VERSION + 1]) + bytes(40),
                            (P.STATUS, P.REFUSED)),
            "second": status(await req("TST7", "Test", (2, 2), 25, 2)),
            "full": status(await req("TST8", "Test", (2, 2), 25, 2)),
        }
        relay.registry.decide("TST1", "denied")
        relay.registry.decide("TST7", "approved")
        relay.read_registry()
        relay.tries["denied"] = status(await req("TST1", "Test One", (2, 4), 25, 2))
        relay.tries["approved"] = status(await req("TST7", "Test", (2, 2), 25, 2))
    relay, ps = await session([], before=before, max_pending=2)
    want = {"new": P.STATUS_PENDING, "again": P.STATUS_PENDING, "own": P.STATUS_REGISTERED,
            "lower": P.STATUS_BAD, "players": P.STATUS_BAD, "rate": P.STATUS_BAD, "title": P.STATUS_BAD,
            "version": (P.REFUSED, {"reason": P.REFUSE_VERSION}), "second": P.STATUS_PENDING,
            "v4": (P.REFUSED, {"reason": P.REFUSE_VERSION}),
            "full": P.STATUS_FULL, "denied": P.STATUS_DENIED, "approved": P.STATUS_REGISTERED}
    out = [f"{k}: {relay.tries[k]}, expected {v}" for k, v in want.items() if relay.tries[k] != v]
    s = relay.registry.get("TST1")
    if s and s[1]["title"] != "Test One":
        out.append(f"a second REQUEST changed the pending settings: {s[1]}")
    out += [f"answer of {b} bytes to a request of {a}" for a, b in relay.sizes if b >= a]
    if set(relay.catalog) != {*OWN, "TST7"}:
        out.append(f"catalog {sorted(relay.catalog)}")
    return out


async def t_pending_play():
    """A pending game: a quick-match HELLO and a QUERY get REFUSED 7; two
    registered players in a group play a match with its requested settings,
    and nothing is recorded; an unknown code is still REFUSED 6."""
    async def before(relay, specs):
        port = relay.port
        relay.tries = [await request("127.0.0.1", port, "PEND", "Pending", (2, 3), 25, 1)]
        for s, name in zip(specs, ("A", "B")):
            s["token"] = await register("127.0.0.1", port, name)
        relay.tries += [
            await ask("127.0.0.1", port, P.hello("X", game="PEND"), (P.REFUSED, P.WELCOME)),
            await ask("127.0.0.1", port, P.query(0, game="PEND"), (P.REFUSED, P.PAGE)),
            await ask("127.0.0.1", port, P.hello("X", game="NOPE", group="AB12"), (P.REFUSED, P.WELCOME))]

    async def after(relay):
        for g in relay.games:
            await g.done.wait()
    relay, ps = await session([{"name": "A", "game": "PEND", "group": "AB12", "result_at": 200},
                               {"name": "B", "game": "PEND", "group": "AB12", "result_at": 200}],
                              countdown=0.4, before=before, after=after)
    (t0, f0), (t1, f1), (t2, f2), (t3, f3) = relay.tries
    out = []
    if t0 != P.STATUS or f0["status"] != P.STATUS_PENDING:
        out.append(f"REQUEST: {t0} {f0}")
    if t1 != P.REFUSED or f1["reason"] != P.REFUSE_PENDING:
        out.append(f"quick match for a pending game: {t1} {f1}")
    if t2 != P.REFUSED or f2["reason"] != P.REFUSE_PENDING:
        out.append(f"QUERY for a pending game: {t2} {f2}")
    if t3 != P.REFUSED or f3["reason"] != P.REFUSE_GAME:
        out.append(f"HELLO for an unknown game: {t3} {f3}")
    if len(relay.games) != 1:
        return out + [f"{len(relay.games)} games, expected 1"]
    g = relay.games[0]
    if (g.game, g.group, g.end_reason) != ("PEND", "AB12", P.END_ROUND):
        out.append(f"game {g.game} group {g.group} ended {g.end_reason}")
    if g.delay != 1:
        out.append(f"input delay {g.delay}, expected the requested 1")
    if relay.stats.board("PEND") or relay.stats.db.execute("SELECT COUNT(*) FROM matches").fetchone()[0]:
        out.append("a pending game's match was recorded")
    return out


async def t_request_limits():
    """One REQUEST a second from an IP address, whatever its source port (a
    second one at once is not answered); at most 2 (here) pending from one
    address, then too many; the relay forgets the askers once the second
    is over."""
    async def before(relay, specs):
        a, b = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))

        async def req(sk, code):                    # (one datagram, from a socket that stays open)
            def once():
                sk.settimeout(0.8)
                cookie = b""
                for _ in range(2):                  # (the second time with the CHALLENGE's cookie)
                    sk.sendto(P.request(code, "Test", (2, 2), 25, 2, cookie=cookie), ("127.0.0.1", relay.port))
                    try:
                        t, f = P.parse(sk.recv(64))
                    except socket.timeout:
                        return None
                    if t != P.CHALLENGE:
                        return status((t, f))
                    cookie = f["cookie"]
                return "challenged twice"
            return await asyncio.to_thread(once)
        try:
            r = [await req(a, "LIM1"), await req(a, "LIM2"), await req(b, "LIM2")]
            await asyncio.sleep(1.1)
            r.append(await req(b, "LIM2"))
            await asyncio.sleep(1.1)
            r.append(await req(a, "LIM3"))
            await asyncio.sleep(1.1 + relay.refresh)
            r.append(dict(relay.last_request))
            relay.tries = r
        finally:
            a.close()
            b.close()
    relay, ps = await session([], before=before, request_every=1.0, max_per_source=2, refresh=0.3)
    first, same_port, other_port, later, third, seen = relay.tries
    out = []
    if first != P.STATUS_PENDING:
        out.append(f"first REQUEST: {first}")
    if same_port is not None or other_port is not None:
        out.append(f"a second REQUEST within the second was answered: {same_port} {other_port}")
    if later != P.STATUS_PENDING:
        out.append(f"a REQUEST a second later: {later}")
    if third != P.STATUS_FULL:
        out.append(f"a third pending REQUEST from one address: {third}, expected too many")
    if seen:
        out.append(f"the relay still keeps {seen}")
    return out


async def t_challenge():
    """The address check: a REQUEST for a new code without a cookie gets a
    CHALLENGE (smaller than the request) and stores nothing; with a cookie
    made for another address (a forged sender), or one two minutes old,
    another CHALLENGE and nothing stored; with the CHALLENGE's cookie it is
    pending. A REQUEST for a code the registry has needs no cookie."""
    async def before(relay, specs):
        port = relay.port
        def req(cookie=b"", code="CHAL"):
            return ask("127.0.0.1", port, P.request(code, "Chal", (2, 4), 25, 2, cookie=cookie),
                       (P.STATUS, P.CHALLENGE))
        minute = int(time.time() // 60)
        r = {"bare": await req()}
        r["rows_after_bare"] = relay.registry.get("CHAL")
        r["forged"] = await req(relay.cookie("203.0.113.9"))
        r["old"] = await req(relay.cookie("127.0.0.1", minute - 2))
        r["rows_after_bad"] = relay.registry.get("CHAL")
        r["good"] = await req((r["bare"][1] or {}).get("cookie", b""))
        r["known"] = await req()
        r["own"] = await req(code="ARNA")
        relay.tries = r
    relay, ps = await session([], before=before)
    r, out = relay.tries, []
    for k in ("bare", "forged", "old"):
        if r[k][0] != P.CHALLENGE:
            out.append(f"{k}: {r[k]}, expected CHALLENGE")
    if len(P.challenge(bytes(8))) >= len(P.request("CHAL", "Chal", (2, 4), 25, 2)):
        out.append("CHALLENGE is not smaller than REQUEST")
    if r["rows_after_bare"] or r["rows_after_bad"]:
        out.append("a REQUEST without a valid cookie stored the code")
    for k in ("good", "known"):
        if status(r[k]) != P.STATUS_PENDING:
            out.append(f"{k}: {r[k]}, expected pending")
    if status(r["own"]) != P.STATUS_REGISTERED:
        out.append(f"ARNA: {r['own']}")
    return out


async def t_address_check():
    """Version 4's address check on HELLO, REGISTER, RENAME and QUERY: with
    no cookie, another address's or an old one, only a CHALLENGE (no larger
    than the request) and nothing done (no lobby, no name); with the
    CHALLENGE's cookie each is served. A player in a lobby keeps saying
    HELLO (its keep-alive) with no new CHALLENGE."""
    async def before(relay, specs):
        port, minute = relay.port, int(time.time() // 60)
        def raw(msg, want):
            return ask("127.0.0.1", port, msg, tuple(want) + (P.CHALLENGE,))
        tok = await register("127.0.0.1", port, "OLD")
        msgs = {"hello": (P.hello("NEWBIE"), (P.WELCOME, P.REFUSED)),
                "register": (P.register("FRESH"), (P.KEY,)),
                "rename": (P.rename("RENAMED", "OLD", tok), (P.KEY,)),
                "query": (P.query(0), (P.PAGE, P.REFUSED))}
        def state():                                # (what a served request changes)
            return (sum(len(lb.players) for lb in relay.lobbies),
                    [n for n in ("OLD", "FRESH", "RENAMED") if relay.stats.check(n, bytes(8)) != "guest"])
        r = {}
        for k, (msg, want) in msgs.items():
            was = state()
            bare = await raw(msg, want)
            r[k] = {"bare": bare, "size": len(msg),
                    "forged": await raw(P.with_cookie(msg, relay.cookie("203.0.113.9")), want),
                    "old": await raw(P.with_cookie(msg, relay.cookie("127.0.0.1", minute - 2)), want)}
            r[k]["changed"] = state() != was
            r[k]["good"] = await raw(P.with_cookie(msg, (bare[1] or {}).get("cookie", bytes(8))), want)
        relay.tries = r
        relay.before_play = relay.challenges
    relay, ps = await session([{"lobby_timeout": 1.5}], before=before)
    out, r = [], relay.tries
    served = {"hello": P.WELCOME, "register": P.KEY, "rename": P.KEY, "query": P.PAGE}
    for k, want in served.items():
        x = r[k]
        for case in ("bare", "forged", "old"):
            if x[case][0] != P.CHALLENGE:
                out.append(f"{k} {case}: {x[case]}, expected CHALLENGE")
        if len(P.challenge(bytes(8))) > x["size"]:
            out.append(f"CHALLENGE is larger than {k}")
        if x["changed"]:
            out.append(f"{k} without a valid cookie changed the lobbies or the names")
        if x["good"][0] != want:
            out.append(f"{k} with the cookie: {x['good']}, expected {want}")
    if r["rename"]["good"][0] == P.KEY and relay.stats.check("RENAMED", bytes(8)) == "guest":
        out.append("the RENAME with its cookie did not rename")
    if ps[0].challenges != 1:
        out.append(f"the lobby player was challenged {ps[0].challenges} times, expected once (on joining)")
    return out


async def t_v3():
    """Shipped games (version 3, no cookie) still play, register and query
    while the relay serves version 3; with --v4-only each gets REFUSED 2."""
    async def before(relay, specs):
        port = relay.port
        for s, name in zip(specs, ("V3A", "V3B")):
            s["token"] = await register("127.0.0.1", port, name, version=3)
        relay.tries = [await ask("127.0.0.1", port, P.query(0, "V3A", version=3), (P.PAGE, P.REFUSED, P.CHALLENGE))]

    async def after(relay):
        for g in relay.games:
            await g.done.wait()
    relay, ps = await session([{"name": "V3A", "version": 3, "result_at": 150},
                               {"name": "V3B", "version": 3, "result_at": 150}],
                              countdown=0.4, before=before, after=after)
    out = one_game(relay)
    if not out:
        g = relay.games[0]
        if g.end_reason != P.END_ROUND or sorted(r[1] for r in relay.stats.board(P.ARENA)) != ["V3A", "V3B"]:
            out.append(f"version 3 game: ended {g.end_reason}, board {relay.stats.board(P.ARENA)}")
    if relay.tries[0][0] != P.PAGE or relay.challenges:
        out.append(f"version 3 QUERY: {relay.tries[0]}, challenges {relay.challenges}")

    async def before4(relay, specs):
        port = relay.port
        want = (P.WELCOME, P.REFUSED, P.KEY, P.PAGE, P.CHALLENGE)
        relay.tries = [await ask("127.0.0.1", port, m, want) for m in
                       (P.hello("OLDIE", version=3), P.register("OLDIE", version=3),
                        P.query(0, version=3), P.rename("A", "B", bytes(8), version=3))]
    relay, ps = await session([], before=before4, v4_only=True)
    for (t, f), what in zip(relay.tries, ("HELLO", "REGISTER", "QUERY", "RENAME")):
        if t != P.REFUSED or f["reason"] != P.REFUSE_VERSION:
            out.append(f"--v4-only, version 3 {what}: {t} {f}")
    return out


async def t_lobby_change():
    """Lobbies of games whose status changes while they wait: PEND is
    denied, and its lobby closes with REFUSED 6 and never plays; LATE is
    approved, and its match (opened while pending) plays and is not
    recorded, even for registered names."""
    async def before(relay, specs):
        port = relay.port
        for code in ("PEND", "LATE"):                # (2-4 players: two count down, not start at once)
            await request("127.0.0.1", port, code, code.title(), (2, 4), 25, 2)
        for s, name in zip(specs, ("A", "B", "C", "D")):
            s["token"] = await register("127.0.0.1", port, name)

        async def change():
            await asyncio.sleep(0.6)                # (both lobbies are counting down)
            relay.registry.decide("PEND", "denied")
            relay.registry.decide("LATE", "approved")
            relay.read_registry()
        relay.changer = asyncio.create_task(change())

    async def after(relay):
        for g in relay.games:
            await g.done.wait()
    relay, ps = await session([{"name": "A", "game": "PEND", "group": "G1", "lobby_timeout": 4, "result_at": 150},
                               {"name": "B", "game": "PEND", "group": "G1", "lobby_timeout": 4, "result_at": 150},
                               {"name": "C", "game": "LATE", "group": "G2", "result_at": 150},
                               {"name": "D", "game": "LATE", "group": "G2", "result_at": 150}],
                              countdown=1.5, before=before, after=after)
    out = []
    if [p.refused for p in ps[:2]] != [P.REFUSE_GAME] * 2 or ps[0].matches or ps[1].matches:
        out.append(f"PEND's players: refused {[p.refused for p in ps[:2]]}, matches "
                   f"{[len(p.matches) for p in ps[:2]]}")
    games = [(g.game, g.end_reason) for g in relay.games]
    if games != [("LATE", P.END_ROUND)]:
        return out + [f"games {games}, expected LATE's alone, round over"]
    if relay.stats.board("LATE"):
        out.append("LATE's match, opened while pending, was recorded")
    return out


async def t_registry_broken():
    """registry.db cannot be read for a while (locked, damaged): the relay
    logs it and keeps its games as they were; a game in progress plays on;
    a REQUEST then is not answered (the asker repeats it); afterwards all
    works again."""
    class Broken:
        def __init__(self, reg):
            self.reg, self.broken = reg, False

        def __getattr__(self, name):
            attr = getattr(self.reg, name)
            if self.broken and name in ("games", "request", "get"):
                def fail(*a, **kw):
                    raise sqlite3.OperationalError("database is locked")
                return fail
            return attr

    async def before(relay, specs):
        relay.registry = Broken(relay.registry)

        async def breaking():
            await asyncio.sleep(0.8)                # (the game is running)
            relay.registry.broken = True
            relay.during = await ask("127.0.0.1", relay.port, P.request("NEWG", "New", (2, 2), 25, 2),
                                     (P.STATUS,), tries=1)
            relay.catalog_during = sorted(relay.catalog)
            await asyncio.sleep(0.8)
            relay.registry.broken = False
            relay.after_req = await request("127.0.0.1", relay.port, "NEWG", "New", (2, 2), 25, 2)
        relay.breaker = asyncio.create_task(breaking())

    async def after(relay):
        await relay.breaker
    relay, ps = await session([{}, {}], steps=600, refresh=0.1, before=before, after=after)
    out = one_game(relay) or same_game(relay.games[0], ps)
    if not relay.registry_errors:
        out.append("no registry error was seen")
    if relay.during != (None, None):
        out.append(f"a REQUEST while broken: {relay.during}")
    if relay.catalog_during != sorted(OWN):
        out.append(f"games while broken {relay.catalog_during}")
    if status(relay.after_req) != P.STATUS_PENDING:
        out.append(f"a REQUEST afterwards: {relay.after_req}")
    return out


async def t_approve():
    """The operator's command, on the registry file the relay is using,
    while the relay runs: list, approve (with changed settings, a rank with
    a "fewest" key), deny, add (which needs players, rate and delay), show,
    remove (the code can be requested again); within a refresh the relay
    has it all: the approved game has quick match, its match is recorded,
    QUERY pages its board and stats.py sees its settings; the denied one is
    refused like an unknown game."""
    import stats
    with tempfile.TemporaryDirectory() as tmp:
        reg = str(Path(tmp) / "registry.db")
        here = Path(__file__).resolve().parent

        def cli(*args):
            return subprocess.run([sys.executable, str(here / "registry.py"), "--db", reg, *args],
                                  capture_output=True, text=True)

        async def before(relay, specs):
            port = relay.port
            for code in ("GOOD", "EVIL", "GONE"):
                await request("127.0.0.1", port, code, code.title(), (2, 4), 25, 2)
            for s, name in zip(specs, ("A", "B")):
                s["token"] = await register("127.0.0.1", port, name)
            relay.cli = {
                "list": cli("list", "pending"),
                "approve": cli("approve", "GOOD", "--countdown", "5", "--score", "points",
                               "--rank=score,-other"),
                "deny": cli("deny", "EVIL"),
                "own": cli("approve", "ARNA"),
                "none": cli("approve", "NONE"),
                "add_short": cli("add", "NEWG", "--title", "New"),
                "add": cli("add", "NEWG", "--title", "New", "--players", "2", "2", "--rate", "30", "--delay", "1"),
                "show": cli("show", "GOOD"),
                "remove": cli("remove", "GONE"),
            }
            await asyncio.sleep(relay.refresh + 0.3)
            relay.tries = [
                await ask("127.0.0.1", port, P.request("GOOD", "Good", (2, 4), 25, 2), (P.STATUS,)),
                await ask("127.0.0.1", port, P.hello("X", game="EVIL", group="AB12"), (P.REFUSED, P.WELCOME)),
                await request("127.0.0.1", port, "GONE", "Gone", (2, 4), 25, 2),
                sorted(relay.catalog)]

        async def after(relay):
            for g in relay.games:
                await g.done.wait()
            return (await ask("127.0.0.1", relay.port, P.query(0, game="GOOD"), (P.PAGE, P.REFUSED)),
                    stats.catalog(registry=reg).get("GOOD"))
        relay, ps = await session([{"name": "A", "game": "GOOD", "result_at": 200},
                                   {"name": "B", "game": "GOOD", "result_at": 200}],
                                  countdown=0.4, before=before, after=after, registry=reg, refresh=0.5)
        try:
            out = []
            c = relay.cli
            if "GOOD" not in c["list"].stdout or "EVIL" not in c["list"].stdout:
                out.append(f"list pending: {c['list'].stdout!r} {c['list'].stderr!r}")
            for k in ("approve", "deny", "add", "show", "remove"):
                if c[k].returncode:
                    out.append(f"{k}: {c[k].stderr!r}")
            for k in ("own", "none", "add_short"):
                if c[k].returncode == 0:
                    out.append(f"{k} succeeded: {c[k].stdout!r}")
            if '"-other"' not in c["show"].stdout:
                out.append(f"show GOOD: {c['show'].stdout!r}")
            (t1, f1), (t2, f2), (t3, f3), cat = relay.tries
            if t1 != P.STATUS or f1["status"] != P.STATUS_REGISTERED:
                out.append(f"REQUEST after approval: {t1} {f1}")
            if t2 != P.REFUSED or f2["reason"] != P.REFUSE_GAME:
                out.append(f"HELLO for a denied game: {t2} {f2}")
            if t3 != P.STATUS or f3["status"] != P.STATUS_PENDING:
                out.append(f"REQUEST for a removed code: {t3} {f3}")
            if cat != sorted({*OWN, "GOOD", "NEWG"}):
                out.append(f"games {cat}")
            g = relay.catalog.get("GOOD", {})
            if (g.get("score"), g.get("rank"), g.get("countdown")) != ("POINTS", ["score", "-other"], 5):
                out.append(f"approved settings {g}")
            if len(relay.games) != 1 or relay.games[0].group != "":
                return out + [f"games {[(g.game, g.group) for g in relay.games]}, expected one quick match"]
            if sorted(r[1] for r in relay.stats.board("GOOD")) != ["A", "B"]:
                out.append(f"GOOD's board {relay.stats.board('GOOD')}")
            (tq, fq), from_stats = relay.after
            if tq != P.PAGE or sorted(r[1] for r in fq["rows"]) != ["A", "B"]:
                out.append(f"QUERY for GOOD: {tq} {fq}")
            if not from_stats or from_stats.get("score") != "POINTS":
                out.append(f"stats.py's GOOD {from_stats}")
            return out
        finally:
            relay.close()                           # (so the folder can go)


WIDE = {"title": "Wide", "players": [2, 4], "rate": 50, "delay": 1, "countdown": 1, "max_minutes": 5,
        "score": "X", "other": "Y", "rank": ["wins"]}


async def t_input_size():
    """Protocol 5: a game with 4-byte input plays in lockstep through loss
    (every player's rows the relay's, 16 bytes each, at most 15 rows a STEPS
    and every STEPS within 250 bytes); a player who leaves is $FF 00 00 00
    from that step on; every first byte has its top bit clear and the other
    bytes arrive as sent; START tells the size. A HELLO for another size is
    REFUSED 8, a version 4 HELLO for it REFUSED 2; version 4 and 5 players
    still meet in a 1-byte game, and the version 4 one gets START without
    the size."""
    games = {**load_games(), "WIDE": {**WIDE, "input": 4}}
    sizes = []

    async def before(relay, specs):
        port = relay.port
        send = relay.send

        def watch(p, msg):                          # every STEPS the relay sends
            if msg[:1] == P.STEPS:
                sizes.append((len(msg), msg[3], msg[4]))
            return send(p, msg)
        relay.send = watch
        want = (P.WELCOME, P.REFUSED)
        relay.tries = {
            "size 1": await ask("127.0.0.1", port, P.hello("ONE", game="WIDE", size=1), want),
            "size 2": await ask("127.0.0.1", port, P.hello("TWO", game="WIDE", size=2), want),
            "v4": await ask("127.0.0.1", port, P.hello("FOUR", game="WIDE", version=4), want),
            "arena 4": await ask("127.0.0.1", port, P.hello("ARN", group="XX", size=4), want),
        }
    relay, ps = await session([{"game": "WIDE", "size": 4, "loss": 0.1, "jitter": 0.02},
                               {"game": "WIDE", "size": 4, "loss": 0.1, "jitter": 0.02},
                               {"game": "WIDE", "size": 4, "leave_at": 200}],
                              steps=600, countdown=1.5, games=games, before=before)
    want = {"size 1": (P.REFUSED, {"reason": P.REFUSE_INPUT}), "size 2": (P.REFUSED, {"reason": P.REFUSE_INPUT}),
            "v4": (P.REFUSED, {"reason": P.REFUSE_VERSION}), "arena 4": (P.REFUSED, {"reason": P.REFUSE_INPUT})}
    out = [f"HELLO {k}: {relay.tries[k]}, expected {v}" for k, v in want.items() if relay.tries[k] != v]
    games_ = [g for g in relay.games if g.game == "WIDE"]
    if len(games_) != 1:
        return out + [f"{len(games_)} WIDE games"]
    g = games_[0]
    out += same_game(g, ps, skip={2}) + no_desyncs(g)
    if any(len(row) != 16 for row in g.history):
        out.append(f"rows of {set(len(row) for row in g.history)} bytes")
    s = ps[2].matches[0]["slot"] if ps[2].matches else ps[2].slot
    gone = [bytes(row[4 * s:4 * s + 4]) == bytes([P.ABSENT, 0, 0, 0]) for row in g.history]
    if True not in gone or not all(gone[gone.index(True):]):
        out.append(f"slot {s} (P2) is not $FF 00 00 00 from its leave on")
    for i in range(3):
        if i != s and any(row[4 * i] & 0x80 for row in g.history):
            out.append(f"slot {i}: a first byte with its top bit set")
    if not any(any(row[4 * i + 1:4 * i + 4]) for row in g.history for i in range(4) if i != s):
        out.append("the 2nd-4th bytes never arrived")
    if any(p.sim is None or p.sim.size != 4 for p in ps[:2]):
        out.append("START did not give the input size")
    if not sizes or max(n for n, _, _ in sizes) > P.PACKET_MAX or max(c for _, c, _ in sizes) > 15 \
            or {w for _, _, w in sizes} != {16}:
        out.append(f"STEPS: largest {max(sizes) if sizes else None}, rows {sorted({c for _, c, _ in sizes})[-3:]}, "
                   f"widths {sorted({w for _, _, w in sizes})}")
    if max(c for _, c, _ in sizes) < 15:
        out.append("no STEPS of 15 rows: the loss never made a player catch up")

    # a 1-byte game: version 4 and 5 meet; START with the size only for 5
    relay, ps = await session([{"version": 4}, {"version": 5}], steps=200, countdown=0.3)
    out += one_game(relay) or same_game(relay.games[0], ps) + no_desyncs(relay.games[0])
    g = relay.games[0] if relay.games else None
    if g:
        lens = {p.version: len(g.start_msg(p)) for p in g.players.values()}
        if lens != {4: 41, 5: 42}:
            out.append(f"START lengths by version {lens}, expected 41 (4) and 42 (5)")
    return out


async def t_web_port_taken():
    """serve() with --web on a port already taken raises, and the relay's
    UDP socket is closed (its port can be bound again); --web takes an
    IPv6 [host]:port."""
    out = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.bind(("127.0.0.1", 0))
            udp = sk.getsockname()[1]
        relay = Relay(quiet=True)
        try:
            await asyncio.wait_for(serve("127.0.0.1", udp, relay=relay, web=busy.getsockname()), 10)
            out.append("serve() did not raise")
        except OSError:
            pass
        finally:
            relay.close()
    await asyncio.sleep(0.1)                            # (a transport closes on the loop's next turn)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
        try:
            sk.bind(("127.0.0.1", udp))
        except OSError:
            out.append("the UDP socket stayed open after the web port failed")
    from relay import web_addr
    for text, want in (("[::1]:8080", ("::1", 8080)), ("127.0.0.1:80", ("127.0.0.1", 80)),
                       ("host:x", None), (":80", None), ("[]:80", None)):
        if web_addr(text) != want:
            out.append(f"web_addr({text!r}) = {web_addr(text)}")
    return out


async def t_review_relay():
    """Review fixes in the relay: one-byte H and G datagrams are ignored (the
    relay goes on); a game's input size changed while its lobby waits
    closes the lobby (REFUSED 8) and the next players meet at the new size;
    a live player's $FF input reaches the others as 0, as before version 5."""
    out = [f"parse({d!r}) = {P.parse(d)}" for d in (b"H", b"G") if P.parse(d) != (None, None)]

    async def before(relay, specs):
        port = relay.port
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            for d in (b"H", b"G", b"H\x05"):
                sk.sendto(d, ("127.0.0.1", port))
        await asyncio.sleep(0.1)
        await request("127.0.0.1", port, "CHG1", "Change", (2, 4), 25, 2)
        relay.registry.decide("CHG1", "approved", {"input": 1})
        relay.read_registry()

        async def change():
            await asyncio.sleep(0.6)                # (A and B wait in CHG1's lobby, counting down)
            relay.lobby_cfg = [lb.cfg.get("input", 1) for lb in relay.lobbies if lb.game == "CHG1"]
            relay.registry.decide("CHG1", "approved", {"input": 2})
            relay.read_registry()
        relay.changer = asyncio.create_task(change())
    relay, ps = await session([{"name": "A", "game": "CHG1", "group": "G1", "lobby_timeout": 4},
                               {"name": "B", "game": "CHG1", "group": "G1", "lobby_timeout": 4},
                               {"name": "C", "game": "CHG1", "group": "G1", "size": 2, "at": 1.0},
                               {"name": "D", "game": "CHG1", "group": "G1", "size": 2, "at": 1.0},
                               {"name": "E", "group": "G3", "stick": 0xFF},
                               {"name": "F", "group": "G3"}],
                              steps=200, countdown=1.5, before=before)
    if getattr(relay, "lobby_cfg", None) != [1]:
        out.append(f"CHG1's lobby before the change: input {getattr(relay, 'lobby_cfg', None)}")
    if [p.refused for p in ps[:2]] != [P.REFUSE_INPUT] * 2 or ps[0].matches or ps[1].matches:
        out.append(f"CHG1's first players: refused {[p.refused for p in ps[:2]]}, "
                   f"matches {[len(p.matches) for p in ps[:2]]}")
    chg = [g for g in relay.games if g.game == "CHG1"]
    if len(chg) != 1 or any(len(row) != 8 for row in chg[0].history):
        out.append(f"CHG1 games {len(chg)}, rows {sorted({len(r) for g in chg for r in g.history})}")
    else:
        out += same_game(chg[0], ps[2:4])
    arna = [g for g in relay.games if g.game != "CHG1"]
    if len(arna) != 1:
        return out + [f"{len(arna)} G3 games"]
    g = arna[0]
    out += same_game(g, ps[4:]) + no_desyncs(g)
    s = ps[4].matches[0]["slot"] if ps[4].matches else ps[4].slot
    if any(row[s] for row in g.history):
        out.append(f"E sent $FF: its slot carried {sorted({row[s] for row in g.history})}, expected 0")
    return out


async def t_input_request():
    """The input setting: 1, 2 or 4 (check_settings); a version 5 REQUEST
    stores its size, a version 4 one 1 byte, a size of 3 is a bad request;
    registry.py takes --input; an approved 2-byte game plays with 2-byte
    rows; the admin page keeps the size it shows."""
    import registry as R
    out = [f"check_settings {v!r}: {R.check_settings({**WIDE, 'input': v})!r}"
           for v in (1, 2, 4) if R.check_settings({**WIDE, "input": v})]
    out += [f"check_settings accepts input {v!r}" for v in (0, 3, 8, True, "2")
            if not R.check_settings({**WIDE, "input": v})]

    async def before(relay, specs):
        port = relay.port
        relay.tries = {
            "four": await request("127.0.0.1", port, "REQ4", "Four", (2, 4), 25, 2, size=4),
            "v4": await request("127.0.0.1", port, "REQV", "Old", (2, 4), 25, 2, version=4),
            "three": await request("127.0.0.1", port, "REQ3", "Three", (2, 4), 25, 2, size=3),
        }
        relay.registry.decide("REQ4", "approved", {"input": 2})
        relay.read_registry()
    relay, ps = await session([{"game": "REQ4", "size": 2}, {"game": "REQ4", "size": 2}],
                              steps=200, before=before, max_pending=5)
    t = relay.tries
    if t["four"][0] != P.STATUS or t["v4"][0] != P.STATUS or t["three"] != (P.STATUS, {
            "game": "REQ3", "status": P.STATUS_BAD}):
        out.append(f"requests: {t}")
    got = {c: (relay.registry.get(c) or (None, {}))[1].get("input") for c in ("REQ4", "REQV", "REQ3")}
    if got != {"REQ4": 2, "REQV": 1, "REQ3": None}:
        out.append(f"input in the registry {got}, expected REQ4 2 (approved so), REQV 1, REQ3 none")
    out += one_game(relay)
    if relay.games:
        out += same_game(relay.games[0], ps)
        if any(len(row) != 8 for row in relay.games[0].history):
            out.append("REQ4's rows are not 8 bytes")
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "r.db")
        run = [sys.executable, str(Path(__file__).resolve().parent / "registry.py"), "--db", db]
        a = subprocess.run(run + ["add", "CLIX", "--title", "Cli", "--players", "2", "4", "--rate", "25",
                                  "--delay", "2", "--input", "4"], capture_output=True, text=True)
        b = subprocess.run(run + ["add", "CLIY", "--title", "Cli", "--players", "2", "4", "--rate", "25",
                                  "--delay", "2", "--input", "3"], capture_output=True, text=True)
        lst = subprocess.run(run + ["list"], capture_output=True, text=True).stdout
        if a.returncode or b.returncode == 0 or "input 4" not in lst:
            out.append(f"registry.py --input: {a.returncode} {b.returncode} {lst!r} {a.stderr!r}")
    return out


async def t_request_tool():
    """tools/request.py, the developers' script: its REQUEST is
    protocol.py's, byte for byte; against a running relay it gets past the
    CHALLENGE and stores a new code as pending (exit 0); a games.json code
    is registered; a bad code is refused before anything is sent (exit 2)."""
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here / "tools"))
    import request as tool
    out = []
    cookie = bytes(range(1, 9))
    for args in (("TOOL", "Tool Test", (2, 4), 25, 2, 1, cookie), ("AB12", "x" * 20, (2, 2), 50, 0, 4, bytes(8))):
        mine, theirs = tool.request_msg(*args), P.request(*args[:5], cookie=args[6], size=args[5])
        if mine != theirs:
            out.append(f"request.py's REQUEST {mine.hex()} is not protocol.py's {theirs.hex()}")

    def run(port, *args):
        return subprocess.run([sys.executable, str(here / "tools" / "request.py"), "--relay", f"127.0.0.1:{port}",
                               "--wait", "0.5", *args], capture_output=True, text=True)

    async def before(relay, specs):
        port = relay.port
        relay.runs = {
            "new": await asyncio.to_thread(run, port, "TOOL", "--title", "Tool Test", "--players", "2", "4",
                                           "--rate", "25", "--delay", "2"),
            "own": await asyncio.to_thread(run, port, "ARNA", "--title", "Arena", "--players", "2", "4",
                                           "--rate", "25", "--delay", "2"),
            "bad": await asyncio.to_thread(run, port, "tool", "--title", "Tool", "--players", "2", "4",
                                           "--rate", "25", "--delay", "2"),
        }
    relay, ps = await session([], before=before)
    r = relay.runs
    if r["new"].returncode or "pending" not in r["new"].stdout:
        out.append(f"new code: {r['new'].returncode} {r['new'].stdout!r} {r['new'].stderr!r}")
    if not relay.challenges:
        out.append("no CHALLENGE was sent for the new code")
    s = relay.registry.get("TOOL")
    if not s or s[0] != "pending" or s[1]["title"] != "Tool Test":
        out.append(f"TOOL in the registry: {s}")
    if r["own"].returncode or "registered" not in r["own"].stdout:
        out.append(f"ARNA: {r['own'].returncode} {r['own'].stdout!r} {r['own'].stderr!r}")
    if r["bad"].returncode != 2 or "CODE" not in r["bad"].stderr:
        out.append(f"lower-case code: {r['bad'].returncode} {r['bad'].stderr!r}")
    return out


def rec(relay, game, *names, score=1):
    """A recorded match of game for these registered names (the first wins)."""
    relay.stats.record(game, "", 100, 25, [{"name": n, "slot": i, "score": score, "other": 0, "win": i == 0,
                                            "steps": 100, "registered": True} for i, n in enumerate(names)])


async def t_manager():
    """The relay manager's messages: GAMES pages the games with a
    leaderboard (LIST, 6 a page, ranked players counted); RESET removes a
    name's results in one game or all (CLEARED with the count; a repeat 0),
    only with the name's token (else status 1, nothing removed), an unknown
    game status 2; both are address-checked (a bare one gets CHALLENGE)."""
    games = load_games()
    for i in range(6):                                  # (8 games: two LIST pages)
        games[f"G{i:03d}"] = dict(games["ARNA"], title=f"Game {i}")
    async def before(relay, specs):
        port = relay.port
        ace, bob = await register("127.0.0.1", port, "ACE"), await register("127.0.0.1", port, "BOB")
        rec(relay, "ARNA", "ACE", "BOB")
        rec(relay, "ARNA", "ACE", "BOB")
        rec(relay, "RACR", "ACE")
        def q(msg, want):
            return ask("127.0.0.1", port, msg, want)
        r = {"bare": await ask("127.0.0.1", port, P.games(0), (P.LIST, P.CHALLENGE)),
             "bare_reset": await ask("127.0.0.1", port, P.reset("", "ACE", ace), (P.CLEARED, P.CHALLENGE)),
             "p0": await q(P.games(0), (P.LIST,)), "p1": await q(P.games(1), (P.LIST,)),
             "p2": await q(P.games(2), (P.LIST,))}
        r["wrong"] = await q(P.reset("ARNA", "ACE", bob), (P.CLEARED,))
        await asyncio.sleep(1.05)                       # (one RESET a second from an address)
        r["nogame"] = await q(P.reset("ZZZZ", "ACE", ace), (P.CLEARED,))
        await asyncio.sleep(1.05)
        r["one"] = await q(P.reset("ARNA", "ACE", ace), (P.CLEARED,))
        r["board_after"] = [x[1] for x in relay.stats.board("ARNA")]
        r["racr_after"] = [x[1] for x in relay.stats.board("RACR")]
        await asyncio.sleep(1.05)
        r["again"] = await q(P.reset("ARNA", "ACE", ace), (P.CLEARED,))
        await asyncio.sleep(1.05)
        r["all"] = await q(P.reset("", "ACE", ace), (P.CLEARED,))
        r["racr_all"] = [x[1] for x in relay.stats.board("RACR")]
        r["sizes"] = (len(P.games(0)), len(P.reset("", "A", b"")))
        relay.tries = r
    relay, ps = await session([], before=before, games=games)
    r, out = relay.tries, []
    for k in ("bare", "bare_reset"):
        if r[k][0] != P.CHALLENGE:
            out.append(f"{k}: {r[k]}, expected CHALLENGE")
    if min(r["sizes"]) <= len(P.challenge(bytes(8))):
        out.append(f"CHALLENGE is not smaller than GAMES and RESET {r['sizes']}")
    p0, p1, p2 = (r[k][1] or {} for k in ("p0", "p1", "p2"))
    n = len(OWN) + 6                                    # (games.json's and the 6 added)
    if p0.get("total") != n or len(p0.get("rows", [])) != 6 or len(p1.get("rows", [])) != n - 6 \
            or p2.get("rows"):
        out.append(f"LIST pages: {p0} {p1} {p2}")
    else:
        arna = p0["rows"][0]
        if arna != ("ARNA", "Arena", "KILLS", "DEATHS", 2):
            out.append(f"ARNA's row {arna}")
        if len(P.game_list(0, 8, [arna] * P.LIST_ROWS)) > 240:
            out.append("a full LIST is too big for the C64's buffer")
    if (r["wrong"][1] or {}).get("status") != P.CLEARED_NOT_YOURS:
        out.append(f"another's token: {r['wrong']}")
    if (r["nogame"][1] or {}).get("status") != P.CLEARED_NO_GAME:
        out.append(f"an unknown game: {r['nogame']}")
    if (r["one"][1] or {}) != {"game": "ARNA", "status": 0, "count": 2}:
        out.append(f"reset ARNA: {r['one']}")
    if r["board_after"] != ["BOB"] or r["racr_after"] != ["ACE"]:
        out.append(f"after the ARNA reset: ARNA {r['board_after']}, RACR {r['racr_after']}")
    if (r["again"][1] or {}).get("count") != 0:
        out.append(f"a repeat: {r['again']}")
    if (r["all"][1] or {}) != {"game": "", "status": 0, "count": 1} or r["racr_all"]:
        out.append(f"reset every game: {r['all']}, RACR {r['racr_all']}")
    return out


def http(port, method, path, form=None, cookie=None):
    """(status, headers, body) of one request to the web pages."""
    import http.client
    import urllib.parse
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    body = urllib.parse.urlencode(form).encode() if form is not None else None
    hdr = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else {}
    if cookie:
        hdr["Cookie"] = cookie
    c.request(method, path, body, hdr)
    r = c.getresponse()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
    c.close()
    return out


async def t_web():
    """The web pages: the games and a leaderboard for anyone; a login with
    a wrong token refused, five failures a minute then no more tries; with
    the token, the player's history; a form without the session's check
    refused; reset one game; rename (the results go along); VICX.ID for the
    new name; logout ends the session."""
    relay = Relay(countdown=0.3, rate=RATE, quiet=not VERBOSE, request_every=0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0)))
    await relay.ready.wait()
    tok = relay.stats.register("ACE")
    relay.stats.register("BOB")
    rec(relay, "ARNA", "ACE", "BOB")
    rec(relay, "RACR", "ACE")
    port, out = relay.web_port, []
    loop = asyncio.get_running_loop()

    def on_loop(f, *args):                          # (the database belongs to the relay's thread)
        async def call():
            return f(*args)
        return asyncio.run_coroutine_threadsafe(call(), loop).result(5)

    def names(game):
        return [x[1] for x in on_loop(relay.stats.board, game)]

    def run():
        import re
        st, _, body = http(port, "GET", "/")
        if st != 200 or b"Arena" not in body or b"X-Racer" not in body:
            out.append(f"games page {st}")
        st, _, body = http(port, "GET", "/board?game=ARNA")
        if st != 200 or b"ACE" not in body or b"BOB" not in body:
            out.append(f"board {st}")
        if http(port, "GET", "/board?game=NOPE")[0] != 404:
            out.append("an unknown game's board")
        st, _, body = http(port, "POST", "/login", {"name": "ACE", "token": "00" * 8})
        if b"don&#x27;t match" not in body:
            out.append(f"a wrong token: {st} {body[:200]!r}")
        st, hd, _ = http(port, "POST", "/login", {"name": "ace", "token": tok.hex()})
        ck = hd.get("set-cookie", "").split(";")[0]
        if st != 303 or not ck.startswith("relay_session=") or "HttpOnly" not in hd.get("set-cookie", ""):
            out.append(f"login: {st} {hd}")
            return
        st, _, body = http(port, "GET", "/me", cookie=ck)
        check = re.search(rb"name=check value='([^']+)'", body)
        if st != 200 or not check or b"X-Racer" not in body:
            out.append(f"me: {st}")
            return
        check = check.group(1).decode()
        if http(port, "POST", "/reset", {"game": "ARNA"}, ck)[0] != 403:
            out.append("a form without the check was served")
        if http(port, "POST", "/reset", {"game": "ARNA", "check": check})[0] != 403:
            out.append("a form without the session was served")
        if names("ARNA") != ["ACE", "BOB"]:
            out.append("a refused form changed the board")
        st, hd, _ = http(port, "POST", "/reset", {"game": "ARNA", "check": check}, ck)
        if st != 303 or "n=1" not in hd.get("location", ""):
            out.append(f"reset: {st} {hd.get('location')}")
        if names("ARNA") != ["BOB"]:
            out.append(f"after the reset: {names('ARNA')}")
        st, hd, _ = http(port, "POST", "/rename", {"name": "BOB", "check": check}, ck)
        if "m=taken" not in hd.get("location", ""):
            out.append(f"rename to a taken name: {hd.get('location')}")
        st, hd, _ = http(port, "POST", "/rename", {"name": "CAT", "check": check}, ck)
        if "m=renamed" not in hd.get("location", "") or on_loop(relay.stats.check, "CAT", tok) != "ok":
            out.append(f"rename: {hd.get('location')}")
        if names("RACR") != ["CAT"]:
            out.append("the RACR result did not go with the name")
        st, hd, body = http(port, "GET", "/vicx.id", cookie=ck)
        if body != P.pad("CAT", 8) + tok or "VICX.ID" not in hd.get("content-disposition", ""):
            out.append(f"VICX.ID: {body!r}")
        http(port, "POST", "/logout", {"check": check}, ck)
        if http(port, "GET", "/me", cookie=ck)[0] != 303:
            out.append("the session lived on after logout")
        for _ in range(5):
            http(port, "POST", "/login", {"name": "CAT", "token": "11" * 8})
        st, _, body = http(port, "POST", "/login", {"name": "CAT", "token": tok.hex()})
        if b"Too many" not in body:
            out.append("no limit on failed logins")

    try:
        await asyncio.to_thread(run)
    finally:
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        relay.close()
    return out


async def t_review_web():
    """Review fixes in the web pages: a game title with quotes stays text in
    the Reset button's confirm (no script); a rename reaches every session of
    the player; a player deleted elsewhere loses VICX.ID and the session; a
    match then is not recorded for the deleted name; a non-ASCII form check
    and a request line over 64 KiB get an answer (403, 400), and the pages
    go on."""
    import re
    relay = Relay(countdown=0.3, rate=RATE, quiet=not VERBOSE, request_every=0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0)))
    await relay.ready.wait()
    title = "Jo's '+x+'\\"
    relay.registry.add("QUOT", {"title": title, "players": [2, 4], "rate": 25, "delay": 2})
    relay.read_registry()
    tok = relay.stats.register("ACE")
    rec(relay, "QUOT", "ACE")
    port, out = relay.web_port, []
    loop = asyncio.get_running_loop()

    def on_loop(f, *args):
        async def call():
            return f(*args)
        return asyncio.run_coroutine_threadsafe(call(), loop).result(5)

    def login():
        _, hd, _ = http(port, "POST", "/login", {"name": "ACE", "token": tok.hex()})
        return hd.get("set-cookie", "").split(";")[0]

    def run():
        ck1, ck2 = login(), login()
        st, _, body = http(port, "GET", "/me", cookie=ck1)
        confirm = re.search(rb'onsubmit="return confirm\(([^"]*)\)"', body)
        want = esc_js(f"Remove your {title} history? It cannot be undone.")
        if st != 200 or not confirm or confirm.group(1) != want:
            out.append(f"the title in confirm: {confirm.group(1) if confirm else None!r}, expected {want!r}")
        check = re.search(rb"name=check value='([^']+)'", body).group(1).decode()
        st, hd, _ = http(port, "POST", "/rename", {"name": "ZED", "check": check}, ck1)
        if "m=renamed" not in hd.get("location", ""):
            out.append(f"rename: {hd.get('location')}")
        for i, ck in enumerate((ck1, ck2)):
            if http(port, "GET", "/vicx.id", cookie=ck)[2] != P.pad("ZED", 8) + tok:
                out.append(f"session {i + 1} after the rename: not ZED's VICX.ID")
        on_loop(relay.stats.delete_player, "ZED")
        if http(port, "GET", "/vicx.id", cookie=ck2)[0] != 303 or http(port, "GET", "/me", cookie=ck2)[0] != 303:
            out.append("a deleted player's session still served VICX.ID or /me")
        on_loop(rec, relay, "QUOT", "ZED")
        if on_loop(relay.stats.board, "QUOT"):
            out.append("a match was recorded for a deleted name")
        st, _, body = http(port, "POST", "/register", {"form": "\u00e9t\u00e9"}, "relay_form=abc")
        if st != 403:
            out.append(f"a non-ASCII form check: {st}")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sk:
            try:
                sk.sendall(b"GET /" + b"a" * 70000)
                got = sk.recv(100)
            except OSError as e:                    # (closed while sending: also an answer)
                got = repr(e).encode()
        if not got or (b" 400 " not in got and b"Error" not in got):
            out.append(f"a 70000-byte request line: {got[:60]!r}")
        if http(port, "GET", "/")[0] != 200:
            out.append("the pages stopped answering")

    try:
        await asyncio.to_thread(run)
    finally:
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        relay.close()
    return out


def esc_js(s):
    """web.js's output, as bytes: s as a JSON string, HTML-escaped."""
    import html
    import json
    return html.escape(json.dumps(s), quote=True).encode()


def http_multipart(port, path, fields, files, cookie=None):
    """POST multipart/form-data: (status, headers, body)."""
    import http.client
    b = "----relaytest" + "7" * 10
    parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (fname, data) in files.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                     f"Content-Type: image/png\r\n\r\n".encode() + data + b"\r\n")
    body = b"".join(parts) + f"--{b}--\r\n".encode()
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdr = {"Content-Type": f"multipart/form-data; boundary={b}"}
    if cookie:
        hdr["Cookie"] = cookie
    c.request("POST", path, body, hdr)
    r = c.getresponse()
    out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
    c.close()
    return out


async def t_site():
    """The site: the games page shows the own games' logos; /logo serves
    them as PNG; the Developers page renders the guide (every contents link
    has its heading) and request.py downloads; the registration form needs
    its own check value, stores a new code as pending with its logo and
    contact, refuses a bad logo and bad settings, reports a known code
    without changing it, and limits forms from one address; an approved
    game's logo is served, a pending one's is not."""
    import re
    relay = Relay(countdown=0.3, rate=RATE, quiet=not VERBOSE, request_every=0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0)))
    await relay.ready.wait()
    port, out, loop = relay.web_port, [], asyncio.get_running_loop()
    here = Path(__file__).resolve().parent
    png = (here / "logos" / "ARNA.png").read_bytes()

    def on_loop(f, *args):
        async def call():
            return f(*args)
        return asyncio.run_coroutine_threadsafe(call(), loop).result(5)

    def run():
        st, _, body = http(port, "GET", "/")
        if st != 200 or any(f"/logo?game={g}".encode() not in body for g in OWN):
            out.append(f"games page: {st}")
        st, hd, body = http(port, "GET", "/logo?game=RACR")
        if st != 200 or hd.get("content-type") != "image/png" or not body.startswith(b"\x89PNG"):
            out.append(f"RACR logo: {st} {hd.get('content-type')}")
        if http(port, "GET", "/relay.png")[0] != 200:
            out.append("the site's logo")
        st, hd, body = http(port, "GET", "/docs")
        anchors = set(re.findall(rb"id='([^']+)'", body))
        links = set(re.findall(rb"href='#([^']+)'", body))
        if st != 200 or not links or links - anchors:
            out.append(f"docs: {st}, links without a heading {sorted(links - anchors)[:5]}")
        if b"**" in body or b"](#" in body:
            out.append("docs: Markdown left in the page")
        st, hd, body = http(port, "GET", "/docs/request.py")
        if st != 200 or b"def request_msg" not in body:
            out.append(f"request.py download: {st}")
        if "img-src 'self'" not in hd.get("content-security-policy", ""):
            out.append("CSP without img-src")
        st, _, body = http(port, "GET", "/docs/sdk/relay.inc")
        if st != 200 or b".scope relay" not in body:
            out.append(f"relay.inc download: {st}")
        for bad in ("/docs/sdk/../web.py", "/docs/sdk/%2e%2e/web.py", "/docs/sdk/build.py", "/docs/sdk/"):
            if http(port, "GET", bad)[0] != 404:
                out.append(f"{bad} served")
        st, hd, body = http(port, "GET", "/register")
        ck = hd.get("set-cookie", "").split(";")[0]
        tok = re.search(rb"name=form value='([^']+)'", body)
        if st != 200 or not ck.startswith("relay_form=") or not tok:
            out.append(f"register page: {st} {hd.get('set-cookie')}")
            return
        tok = tok.group(1).decode()
        good = {"form": tok, "code": "logo", "title": "Logo Game", "min": "2", "max": "4", "rate": "25",
                "delay": "2", "input": "2", "contact": "forum: tester"}
        st, _, body = http_multipart(port, "/register", good, {"logo": ("l.png", png)})
        if st != 403:
            out.append(f"a form without its cookie: {st}")
        st, _, body = http_multipart(port, "/register", {**good, "form": "x" * 32}, {"logo": ("l.png", png)}, ck)
        if st != 403:
            out.append(f"a form with another check value: {st}")
        st, _, body = http_multipart(port, "/register", good, {"logo": ("l.png", png)}, ck)
        if b"registered as pending" not in body:
            out.append(f"register: {st} {body[-300:]!r}")
        s = on_loop(relay.registry.get, "LOGO")
        if not s or s[0] != "pending" or on_loop(relay.registry.logo, "LOGO") != png \
                or on_loop(relay.registry.contact, "LOGO") != "forum: tester" or "LOGO" not in relay.pending \
                or s[1].get("input") != 2:
            out.append(f"LOGO in the registry: {s}")
        if http(port, "GET", "/logo?game=LOGO")[0] != 404:
            out.append("a pending game's logo is served")
        st, _, body = http_multipart(port, "/register", {**good, "title": "Other"}, {}, ck)
        if b"awaits approval" not in body or on_loop(relay.registry.get, "LOGO")[1]["title"] != "Logo Game":
            out.append(f"a second request changed LOGO: {body[-200:]!r}")
        st, _, body = http_multipart(port, "/register", {**good, "code": "BADL"}, {"logo": ("l.png", png[:-5])},
                                     ck)
        if b"Logo:" not in body or on_loop(relay.registry.get, "BADL"):
            out.append(f"a cut PNG: {body[-200:]!r}")
        for _ in range(3):
            st, _, body = http_multipart(port, "/register", {**good, "code": "MANY", "min": "1"}, {}, ck)
        if b"Too many" not in body:
            out.append(f"no limit on registration forms: {body[-200:]!r}")
        on_loop(relay.registry.decide, "LOGO", "approved")
        on_loop(relay.read_registry)
        st, hd, body = http(port, "GET", "/logo?game=LOGO")
        if st != 200 or body != png:
            out.append(f"the approved game's logo: {st}")
        if b"/logo?game=LOGO" not in http(port, "GET", "/")[2]:
            out.append("the approved game's card has no logo")

    try:
        await asyncio.to_thread(run)
    finally:
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        relay.close()
    return out


async def t_admin():
    """The admin pages: none without a password file, and none from a
    network outside admin_from (404 both); a wrong password refused, five a
    minute from one address then no more tries; with the password: approve
    a pending game (with changed settings), set and clear its logo, deny,
    remove; rename, reset, new token and delete a player; forms without the
    admin check value refused; logout ends it."""
    import re
    import web as W
    with tempfile.TemporaryDirectory() as tmp:
        pwfile = Path(tmp) / "admin.pw"
        pw = "test-admin-" + "x" * 8
        W.write_credentials(pwfile, "boss", pw)
        out = []
        for admin, frm in ((None, None), (str(pwfile), "10.9.9.0/24")):
            relay = Relay(quiet=True, request_every=0)
            server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0), admin=admin,
                                               admin_from=frm))
            await relay.ready.wait()
            st = (await asyncio.to_thread(http, relay.web_port, "GET", "/admin"))[0]
            if st != 404:
                out.append(f"admin pages with admin={admin} from={frm}: {st}")
            relay.stop.set()
            await asyncio.wait_for(server, 15)
            relay.close()
        relay = Relay(quiet=True, request_every=0)
        server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0), admin=str(pwfile)))
        await relay.ready.wait()
        port, loop = relay.web_port, asyncio.get_running_loop()
        relay.registry.request("PEND", {"title": "Pending", "players": [2, 4], "rate": 25, "delay": 2}, "udp x")
        relay.read_registry()
        tok_a = relay.stats.register("ANN")
        tok_b = relay.stats.register("BEN")
        rec(relay, "ARNA", "ANN", "BEN")
        png = (Path(__file__).resolve().parent / "logos" / "RACR.png").read_bytes()

        def on_loop(f, *args):
            async def call():
                return f(*args)
            return asyncio.run_coroutine_threadsafe(call(), loop).result(5)

        def run():
            if b"Wrong user name" not in http(port, "POST", "/admin/login", {"user": "boss", "password": "nope"})[2]:
                out.append("a wrong password")
            if b"Wrong user name" not in http(port, "POST", "/admin/login", {"user": "other", "password": pw})[2]:
                out.append("a wrong user name")
            st, hd, _ = http(port, "POST", "/admin/login", {"user": "boss", "password": pw})
            ck = hd.get("set-cookie", "").split(";")[0]
            if st != 303 or not ck.startswith("relay_admin=") or "Path=/admin" not in hd.get("set-cookie", ""):
                out.append(f"admin login: {st} {hd}")
                return
            st, _, body = http(port, "GET", "/admin", cookie=ck)
            check = re.search(rb"name=check value='([^']+)'", body)
            if st != 200 or b"PEND" not in body or b"ANN" not in body or not check:
                out.append(f"admin page: {st}")
                return
            check = check.group(1).decode()
            if b"<option value=PEND>" not in body or b"name=title" in body \
                    or b"<option value='' selected>Choose a game" not in body:
                out.append("the admin page: no game chooser, or a game shown before one is chosen")
            body = http(port, "GET", "/admin?game=PEND", cookie=ck)[2]
            if b"<option value=PEND selected>" not in body or b"name=title value='Pending'" not in body:
                out.append("/admin?game=PEND does not show PEND's settings")
            body = http(port, "GET", "/admin?game=ARNA", cookie=ck)[2]
            if b"built in" not in body or b"Arena" not in body or b"action=/admin/game>" in body:
                out.append("/admin?game=ARNA: not shown read-only as built in")
            settings = {"code": "PEND", "title": "Pending Two", "min": "2", "max": "3", "rate": "30", "delay": "1",
                        "countdown": "15", "max_minutes": "5", "score": "laps", "other": "crashes",
                        "rank": "score,-other", "input": "2"}
            st, hd, _ = http(port, "POST", "/admin/game", {**settings, "action": "approve"}, ck)
            if on_loop(relay.registry.get, "PEND")[0] != "pending":
                out.append("approved without the check value")
            st, hd, _ = http(port, "POST", "/admin/game", {**settings, "action": "approve", "check": check}, ck)
            s = on_loop(relay.registry.get, "PEND")
            if "game=PEND" not in hd.get("location", ""):
                out.append(f"after approve, PEND is no longer chosen: {hd.get('location')}")
            if s[0] != "approved" or s[1]["players"] != [2, 3] or s[1]["score"] != "LAPS" or s[1]["input"] != 2 \
                    or "PEND" not in relay.catalog:
                out.append(f"approve: {hd.get('location')} {s}")
            http_multipart(port, "/admin/logo", {"code": "PEND", "check": check}, {"logo": ("l.png", png)}, ck)
            if on_loop(relay.registry.logo, "PEND") != png or http(port, "GET", "/logo?game=PEND")[2] != png:
                out.append("set logo")
            http(port, "POST", "/admin/game", {"code": "PEND", "action": "nologo", "check": check}, ck)
            if on_loop(relay.registry.logo, "PEND"):
                out.append("clear logo")
            http(port, "POST", "/admin/game", {"code": "PEND", "action": "deny", "check": check}, ck)
            if on_loop(relay.registry.get, "PEND")[0] != "denied" or "PEND" in relay.catalog:
                out.append("deny")
            http(port, "POST", "/admin/game", {"code": "PEND", "action": "remove", "check": check}, ck)
            if on_loop(relay.registry.get, "PEND") is not None:
                out.append("remove")
            http(port, "POST", "/admin/player", {"name": "ANN", "new": "AMY", "action": "rename", "check": check},
                 ck)
            if on_loop(relay.stats.check, "AMY", tok_a) != "ok":
                out.append("rename")
            st, _, body = http(port, "POST", "/admin/player", {"name": "AMY", "action": "token", "check": check},
                               ck)
            new = re.search(rb"Token: <code>([0-9A-F]{16})</code>", body)
            if not new or on_loop(relay.stats.check, "AMY", bytes.fromhex(new.group(1).decode())) != "ok" \
                    or on_loop(relay.stats.check, "AMY", tok_a) == "ok":
                out.append(f"new token: {st}")
            http(port, "POST", "/admin/player", {"name": "BEN", "action": "reset", "check": check}, ck)
            if [r[1] for r in on_loop(relay.stats.board, "ARNA")] != ["AMY"]:
                out.append("reset")
            _, hb, _ = http(port, "POST", "/login", {"name": "BEN", "token": tok_b.hex()})
            ben = hb.get("set-cookie", "").split(";")[0]           # (BEN logged in on the site)
            http(port, "POST", "/admin/player", {"name": "BEN", "action": "delete", "check": check}, ck)
            if on_loop(relay.stats.check, "BEN", bytes(8)) != "guest":
                out.append("delete")
            if not ben or http(port, "GET", "/vicx.id", cookie=ben)[0] != 303:
                out.append("a deleted player's web session lived on")
            new_pw = "changed-" + "y" * 8
            _, hd2, _ = http(port, "POST", "/admin/login", {"user": "boss", "password": pw})
            ck2 = hd2.get("set-cookie", "").split(";")[0]          # (a second session, to be ended)
            for bad, why in (({"current": "nope", "new": new_pw, "again": new_pw}, b"current password is wrong"),
                             ({"current": pw, "new": "short", "again": "short"}, b"At least 12"),
                             ({"current": pw, "new": new_pw, "again": new_pw + "z"}, b"differ")):
                body = http(port, "POST", "/admin/password", {**bad, "check": check}, ck)[2]
                if why not in body:
                    out.append(f"change password {why!r}: {body[-200:]!r}")
            if not W.verify_password(pwfile, pw, "boss"):
                out.append("a refused change changed the password")
            st, hd, _ = http(port, "POST", "/admin/password", {"current": pw, "new": new_pw, "again": new_pw,
                                                               "check": check}, ck)
            if "Password%20changed" not in hd.get("location", "") or not W.verify_password(pwfile, new_pw, "boss") \
                    or W.verify_password(pwfile, pw) or W.read_credentials(pwfile)[0] != "boss":
                out.append(f"change password: {st} {hd.get('location')}")
            if b"Password" not in http(port, "GET", "/admin", cookie=ck2)[2]:
                out.append("another admin session lived on after the password change")
            http(port, "POST", "/admin/logout", {"check": check}, ck)
            if b"Password" not in http(port, "GET", "/admin", cookie=ck)[2]:
                out.append("the admin session lived on after logout")
            if http(port, "POST", "/admin/login", {"user": "boss", "password": new_pw})[0] != 303:
                out.append("login with the new password")
            for _ in range(5):
                http(port, "POST", "/admin/login", {"user": "boss", "password": "nope"})
            if b"Too many" not in http(port, "POST", "/admin/login", {"user": "boss", "password": new_pw})[2]:
                out.append("no limit on admin logins")

        try:
            await asyncio.to_thread(run)
        finally:
            relay.stop.set()
            await asyncio.wait_for(server, 15)
            relay.close()
        return out


def sdk_tool(name):
    """cc65's tool (ca65, ld65, cl65) as client/build.py finds it, or None."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "client"))
    import build as cbuild
    return cbuild.tool(name)


def dots(history, steps, mask, size=1):
    """sdk/example.s's game in Python: the dots' places after these steps
    (each a row of 4 inputs of size bytes; DOTS reads the first), and the
    RESULT at step steps - 1."""
    x, y, m, res = [4, 20, 36, 12], [10] * 4, mask, None
    for s, row in enumerate(history):
        for i, b in enumerate(row[::size]):
            if not m & (1 << i):
                continue
            if b == P.ABSENT:
                m &= ~(1 << i)
                continue
            if b & 1:
                y[i] = (y[i] - 1) % 21
            if b & 2:
                y[i] = (y[i] + 1) % 21
            if b & 4:
                x[i] = (x[i] - 1) % 40
            if b & 8:
                x[i] = (x[i] + 1) % 40
        if s == steps - 1:
            live = [i for i in range(4) if m & (1 << i)]
            win = max(live, key=lambda i: (x[i], -i)) if live else 0xFF
            res = (s, win, tuple(x), tuple(y))
    return x, y, res


async def t_web_proxy():
    """Behind the HTTPS proxy (web_proxy): the visitor's address is the last
    of X-Forwarded-For, so the admin pages are refused to an outside address
    sent through the proxy and served to a LAN one, and the login limit
    counts per visitor; cookies are Secure over HTTPS. Without web_proxy the
    header is ignored."""
    import http.client
    import web as W

    def get(port, path, fwd=None, proto=None, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        hd = {}
        if fwd:
            hd["X-Forwarded-For"] = fwd
        if proto:
            hd["X-Forwarded-Proto"] = proto
        if body is not None:
            hd["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body, hd)
        r = c.getresponse()
        res = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        c.close()
        return res

    out = []
    with tempfile.TemporaryDirectory() as tmp:
        pwfile = Path(tmp) / "admin.pw"
        W.write_credentials(pwfile, "boss", "proxy-test-" + "x" * 8)
        for proxy in (True, False):
            relay = Relay(quiet=True, request_every=0)
            server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay, web=("127.0.0.1", 0),
                                               admin=str(pwfile), web_proxy=proxy))
            await relay.ready.wait()
            port = relay.web_port
            outside = (await asyncio.to_thread(get, port, "/admin", "10.0.0.1, 203.0.113.9", "https"))[0]
            lan = (await asyncio.to_thread(get, port, "/admin", "203.0.113.9, 192.168.1.254", "https"))[0]
            st, hd, _ = await asyncio.to_thread(get, port, "/register", "203.0.113.9", "https")
            secure = "Secure" in hd.get("set-cookie", "")
            relay.stop.set()
            await asyncio.wait_for(server, 15)
            relay.close()
            if proxy and (outside != 404 or lan != 200 or not secure):
                out.append(f"behind the proxy: outside {outside}, LAN {lan}, Secure {secure}")
            if not proxy and (outside != 200 or secure):
                out.append(f"without web_proxy the header counted: outside {outside}, Secure {secure}")
    return out


async def t_sdk_asm():
    return await sdk_dots(1)


async def t_sdk_asm_wide():
    """DOTS built with RELAY_INPUT=2 for a game registered with 2-byte
    input: the same match, rows of 8 bytes, its HELLO and START checked."""
    return await sdk_dots(2)


async def t_sdk_asm_big():
    """DOTS built with RELAY_INPUT=4: the relay's STEPS to the C64 are lost
    for a while, so it catches up with STEPS of up to 15 rows of 16 bytes
    (245 bytes: relay.inc's recv copies all of a datagram over 129 bytes)."""
    return await sdk_dots(4, burst=True)


async def sdk_dots(size, burst=False):
    """sdk/relay.inc in a C64: DOTS (sdk/example.s, 100 steps) in the
    simulator joins a group against the relay with a fake player: past the
    CHALLENGE, START, every step run exactly as the relay made it (its dots
    where a Python replay of the relay's steps puts them), its RESULT agreed
    and recorded, END shown. Skipped without ca65."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "client"))
    from sim6502 import C64, UCI
    ca65, ld65 = sdk_tool("ca65"), sdk_tool("ld65")
    if not ca65 or not ld65:
        print("    (skipped: no ca65/ld65; set VICX_CC65)")
        return []
    sdk = Path(__file__).resolve().parent / "sdk"
    with tempfile.TemporaryDirectory() as tmp:
        obj, prg, lbl = (str(Path(tmp) / n) for n in ("dots.o", "dots.prg", "dots.lbl"))
        subprocess.run([ca65, "-g", "-t", "none", "-D", "DEMO_STEPS=100", "-D", f"RELAY_INPUT={size}",
                        "-I", str(sdk), "-o", obj, str(sdk / "example.s")], check=True)
        subprocess.run([ld65, "-C", str(sdk / "example.cfg"), "-o", prg, "-Ln", lbl, obj], check=True)
        prg = Path(prg).read_bytes()
        labels = {ln.split()[2].lstrip("."): int(ln.split()[1], 16) for ln in Path(lbl).read_text().splitlines()}
    games = {**load_games(), "DEMO": {"title": "Dots", "players": [2, 4], "rate": 25, "delay": 1,
                                      "countdown": 1, "max_minutes": 5, "score": "X", "other": "Y",
                                      "rank": ["wins"], "input": size}}
    relay = Relay(games=games, countdown=0.5, rate=25, quiet=not VERBOSE, request_every=0, drop=3.0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay))
    await relay.ready.wait()
    out = []
    big = []
    if burst:
        send = relay.send

        def lossy(p, msg):                          # the C64's STEPS lost while the relay makes
            if msg[:1] == P.STEPS and p.name != "BOT":          # steps 30 to 49
                made = max((len(g.history) for g in relay.games), default=0)
                if 30 <= made < 50:
                    return None
                big.append(len(msg))
            return send(p, msg)
        relay.send = lossy
    uci = UCI({"/SD": {"VICX.RLY": f"127.0.0.1:{relay.port}\r\n".encode()}})
    c64 = C64(prg, uci)
    bot = FakePlayer("BOT", script_seed=7, quiet=not VERBOSE, sums=False, group="TEST", game="DEMO", size=size)

    def run():
        c64.call(labels["start"])
        return c64.run(timeout=90)

    try:
        bot_task = asyncio.create_task(bot.run("127.0.0.1", relay.port, 1, 20.0))
        done = await asyncio.to_thread(run)
        await asyncio.wait_for(bot_task, 30)
    finally:
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        uci.close()
        relay.close()
    text = c64.text()
    if not done or "GAME OVER" not in text:
        return out + [f"DOTS did not finish (done={done}); the screen:\n{text}"]
    if not relay.challenges:
        out.append("no CHALLENGE: the cookie path was not used")
    if len(relay.games) != 1:
        return out + [f"{len(relay.games)} games"]
    if burst and max(big, default=0) < 130:
        out.append(f"no STEPS of 130 bytes or more reached the C64 (largest {max(big, default=0)})")
    g = relay.games[0]
    if g.end_reason != P.END_ROUND or text.splitlines()[2].rstrip()[-1:] != "2":
        out.append(f"the end: reason {g.end_reason}, shown {text.splitlines()[2]!r}")
    x, y, res = dots(g.history, 100, g.mask_at_start, size)
    if any(len(row) != 4 * size for row in g.history):
        out.append(f"rows of {set(len(row) for row in g.history)} bytes, expected {4 * size}")
    held = c64.word(labels["next"])          # (relay::next)
    mem_x = list(c64.mem[labels["dx"]:labels["dx"] + 4])
    mem_y = list(c64.mem[labels["dy"]:labels["dy"] + 4])
    hx, hy, _ = dots(g.history[:held] if held else g.history, 100, g.mask_at_start, size)
    live = [i for i in range(4) if g.mask_at_start & (1 << i)]
    if [mem_x[i] for i in live] != [hx[i] for i in live] or [mem_y[i] for i in live] != [hy[i] for i in live]:
        out.append(f"the C64's dots {mem_x} {mem_y} (held {held}), the relay's steps give {hx} {hy}")
    if g.result is None or (g.result[0], g.result[1]) != (res[0], res[1]) \
            or [g.result[2][i] for i in live] != [res[2][i] for i in live]:
        out.append(f"RESULT {g.result}, the replay's {res}")
    return out


async def t_sdk_c():
    """sdk/relay.c in a C64: example.c, built with cl65 -t c64 and run in the
    simulator, asks the relay for X-Racer's leaderboard (past the CHALLENGE)
    and draws it: the players in rank order with their counts. Skipped
    without cl65."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "client"))
    from sim6502 import C64, UCI
    cl65 = sdk_tool("cl65")
    if not cl65:
        print("    (skipped: no cl65; set VICX_CC65)")
        return []
    sdk = Path(__file__).resolve().parent / "sdk"
    with tempfile.TemporaryDirectory() as tmp:
        prg = Path(tmp) / "c.prg"
        for n in (4, 2):                            # (relay.c builds for each input size)
            subprocess.run([cl65, "-t", "c64", "-O", f"-DRELAY_INPUT={n}", "-o", str(prg), "--obj-path", tmp,
                            str(sdk / "relay.c"), str(sdk / "example.c")], check=True, cwd=tmp,
                           capture_output=True)
        subprocess.run([cl65, "-t", "c64", "-O", "-o", str(prg), "--obj-path", tmp, str(sdk / "example.c"),
                        str(sdk / "relay.c")], check=True, cwd=tmp)
        prg = prg.read_bytes()
    relay = Relay(quiet=not VERBOSE, request_every=0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay))
    await relay.ready.wait()
    relay.stats.register("ACE")
    relay.stats.register("BOB")
    rec(relay, "RACR", "BOB", "ACE", score=7)
    rec(relay, "RACR", "BOB", score=3)
    uci = UCI({"/SD": {"VICX.RLY": f"127.0.0.1:{relay.port}\r\n".encode()}})
    c64 = C64(prg, uci)
    c64.mem[0xFF81:0xFFF0] = bytes([0x60]) * (0xFFF0 - 0xFF81)   # (the KERNAL's entries: RTS; cc65's start
    try:                                                         # prints a character to set the charset)
        c64.call(2061)                                  # (the BASIC stub's SYS)
        done = await asyncio.to_thread(c64.run, None, None, 60)
    finally:
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        uci.close()
        relay.close()
    lines = c64.screen()
    out = []
    if not done:
        out.append("example.c did not return")
    if not relay.challenges:
        out.append("no CHALLENGE: the cookie path was not used")
    want = [("1", "BOB", "2", "10"), ("2", "ACE", "0", "7")]
    got = [tuple(ln.split()[:4]) for ln in lines[3:5]]
    if not lines[0].startswith("LEADERBOARD RACR") or not lines[1].startswith("2 PLAYERS") or got != want:
        out.append("the screen:\n" + "\n".join(lines[:6]))
    return out


async def t_c64_manager():
    """The C64 relay manager (client/relaymgr.inc), built with ca65 and run
    in client/sim6502.py's C64 against the relay: VICX.RLY picks the relay;
    CHANGE NAME registers a name (past the CHALLENGE) and writes VICX.ID,
    then a taken name is refused and a free one renames it; the games list
    and a leaderboard with the player's own row; RESET in one game and in
    every game; RUN/STOP returns with the registers and zero page as they
    were ($D011 with bit 7 clear: a read gives the raster line's, here
    line 300). The name being typed shows nothing after its cursor.
    Skipped without ca65."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "client"))
    import build as cbuild
    from sim6502 import C64, UCI
    try:
        prg = cbuild.build().read_bytes()
    except FileNotFoundError:
        print("    (skipped: no ca65/ld65; set VICX_CC65)")
        return []
    labels = {}
    for line in (cbuild.BUILD / "relaymgr.lbl").read_text().splitlines():
        _, addr, name = line.split()
        labels[name.lstrip(".")] = int(addr, 16)
    relay = Relay(countdown=0.3, rate=RATE, quiet=not VERBOSE, request_every=0)
    server = asyncio.create_task(serve("127.0.0.1", 0, relay=relay))
    await relay.ready.wait()
    loop, out = asyncio.get_running_loop(), []
    uci = UCI({"/SD": {"VICX.RLY": f"127.0.0.1:{relay.port}\r\n".encode()}})
    c64 = C64(prg, uci)

    def on_loop(f, *args):
        async def call():
            return f(*args)
        return asyncio.run_coroutine_threadsafe(call(), loop).result(5)

    def wait(text, seconds=20):
        if not c64.run(until=lambda: text in c64.text(), timeout=seconds):
            raise AssertionError(f"waited for {text!r}; the screen:\n" + c64.text())

    def run():
        c64.mem[0xFB:0xFF] = b"\x11\x22\x33\x44"
        c64.mem[0xD020], c64.mem[0xD018], c64.mem[0xD011] = 5, 0x17, 0x1B
        c64.cycles += (300 - c64.line()) % 312 * 63      # called on raster line 300
        c64.call(labels["run"])
        wait("RELAY MANAGER")
        wait(f"127.0.0.1:{relay.port}")
        c64.press("2")
        wait("CHANGE NAME")
        c64.type("ACE")
        if "?" in c64.screen()[6]:
            out.append(f"the name being typed: {c64.screen()[6]!r}")
        c64.press("RETURN")
        wait("SAVED IN VICX.ID")
        idf = uci.files["/SD"].get("VICX.ID", b"")
        tok = idf[8:]
        if idf[:8] != P.pad("ACE", 8) or on_loop(relay.stats.check, "ACE", tok) != "ok":
            out.append(f"VICX.ID after registering: {idf!r}")
        if "TOKEN  " + tok.hex().upper() not in c64.text():
            out.append("the main screen does not show the token")
        on_loop(relay.stats.register, "BOB")
        c64.press("2")
        wait("CHANGE NAME")
        for _ in range(3):
            c64.press("DEL")
        c64.type("BOB")
        c64.press("RETURN")
        wait("TAKEN")
        for _ in range(3):
            c64.press("DEL")
        c64.type("CAT")
        c64.press("RETURN")
        wait("SAVED IN VICX.ID")
        if uci.files["/SD"]["VICX.ID"] != P.pad("CAT", 8) + tok or on_loop(relay.stats.check, "CAT", tok) != "ok":
            out.append(f"VICX.ID after the rename: {uci.files['/SD']['VICX.ID']!r}")
        on_loop(rec, relay, "ARNA", "CAT", "BOB")
        on_loop(rec, relay, "RACR", "CAT")
        c64.press("1")
        wait("A  ARNA  ARENA")
        line = next(l for l in c64.screen() if "ARNA" in l)
        if not line.endswith(" 2"):
            out.append(f"ARNA's line: {line!r}")
        c64.press("A")
        wait("KILLS DEATH")
        wait("YOU")
        if VERBOSE:
            print(c64.text())
        rows = [l for l in c64.screen()[4:17] if "CAT" in l]
        if len(rows) != 2 or not rows[0].split()[:2] == ["1", "CAT"]:
            out.append(f"the board's CAT rows: {rows}")
        c64.press("R")
        wait("Y/N")
        c64.press("Y")
        wait("RESULTS REMOVED: 1")
        if any("CAT" in l for l in c64.screen()[4:17]):
            out.append("CAT still on the ARNA board after the reset")
        if [x[1] for x in on_loop(relay.stats.board, "ARNA")] != ["BOB"]:
            out.append("the ARNA reset did not reach the relay")
        c64.press("STOP")
        wait("GAMES ON THE RELAY")
        c64.press("STOP")
        wait("RUN/STOP  BACK")
        c64.press("3")
        wait("Y/N")
        c64.press("Y")
        wait("RESULTS REMOVED: 1")
        if on_loop(relay.stats.board, "RACR"):
            out.append("the reset of every game left the RACR result")
        c64.keys.add((7, 7))
        if not c64.run(timeout=10):
            out.append("RUN/STOP did not return")
        if (bytes(c64.mem[0xFB:0xFF]) != b"\x11\x22\x33\x44" or c64.mem[0xD020] != 5 or c64.mem[0xD018] != 0x17
                or c64.mem[0xD011] != 0x1B):
            out.append("the zero page or the VIC-II registers were not put back")
        idaddr = labels["id"]
        if bytes(c64.mem[idaddr:idaddr + 16]) != P.pad("CAT", 8) + tok or c64.mem[labels["idok"]] != 1:
            out.append("rm::id is not VICX.ID's")

    try:
        await asyncio.to_thread(run)
    except AssertionError as e:
        out.append(str(e))
    finally:
        uci.close()
        relay.stop.set()
        await asyncio.wait_for(server, 15)
        relay.close()
    return out


TESTS = [t_two_clean, t_two_lossy, t_four_lossy, t_desync_found, t_leave,
         t_countdown, t_groups, t_lobby_leave, t_result_ends, t_rejoin, t_late_joiner,
         t_stats, t_draw, t_taken, t_two_games, t_unknown_game,
         t_rename, t_lobby_rejoin, t_request, t_pending_play, t_approve, t_request_limits,
         t_lobby_change, t_registry_broken, t_challenge, t_address_check, t_v3, t_request_tool,
         t_manager, t_web, t_site, t_admin, t_web_proxy, t_c64_manager, t_sdk_asm, t_sdk_c,
         t_input_size, t_input_request, t_sdk_asm_wide, t_review_relay, t_review_web,
         t_sdk_asm_big, t_web_port_taken, t_stats_writer]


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
