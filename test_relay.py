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
    if set(relay.catalog) != {"ARNA", "RACR", "TST7"}:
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
    if relay.catalog_during != ["ARNA", "RACR"]:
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
            if cat != ["ARNA", "GOOD", "NEWG", "RACR"]:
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
    for args in (("TOOL", "Tool Test", (2, 4), 25, 2, cookie), ("AB12", "x" * 20, (2, 2), 50, 0, bytes(8))):
        mine, theirs = tool.request_msg(*args), P.request(*args[:5], cookie=args[5])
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


TESTS = [t_two_clean, t_two_lossy, t_four_lossy, t_desync_found, t_leave,
         t_countdown, t_groups, t_lobby_leave, t_result_ends, t_rejoin, t_late_joiner,
         t_stats, t_draw, t_taken, t_two_games, t_unknown_game,
         t_rename, t_lobby_rejoin, t_request, t_pending_play, t_approve, t_request_limits,
         t_lobby_change, t_registry_broken, t_challenge, t_address_check, t_v3, t_request_tool]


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
