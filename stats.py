#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The relay's names and statistics (M5, notes/arena.md 6.2 and 6.5).

    python stats.py [--db arena.db] board [GAME] [PAGE]  a game's leaderboard
    python stats.py [--db arena.db] show NAME [GAME]     one player
    python stats.py [--db arena.db] register NAME        a name and its token
                                                         (tests, and builds
                                                         before the menus)

The games are games.json's and the approved ones in the registry
(--registry, default registry.db), as the relay has them.

A name is one identity in every game: registered once, it gets a random
8-byte token, and the database keeps only the token's SHA-256. A match is
recorded, under its game, for the registered players in it: their score
and other count (what the game counts: the arena's kills and deaths), a
win for the round's winner if still there, and the steps played. A game's
leaderboard ranks by its "rank" in games.json (the arena: wins, then
kills, then fewer deaths), then name.

Reading is done on the caller's thread. A change (a new name, a match, a
rename...) is done by a writer thread with a connection of its own, and
the file is in WAL mode, so a read never waits for a commit: the relay's
games do not stop while the disk takes a change. Called as a method
(register(name)) a change waits for its answer; Stats.later("register",
name) does not, and gives a Future of it. The changes waiting together are
one transaction (one wait for the disk). A database in memory has no
thread: its changes are done at once.
"""
import argparse
import atexit
import concurrent.futures
import functools
import hashlib
import json
import queue
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / "arena.db"
PAGE_ROWS = 10
BATCH = 64                              # the most changes in one transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    name TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL,
    created REAL NOT NULL,
    last_seen REAL
);
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY,
    game TEXT NOT NULL,
    played REAL NOT NULL,
    grp TEXT NOT NULL,
    steps INTEGER NOT NULL,
    rate INTEGER NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    match_id INTEGER NOT NULL REFERENCES matches(id),
    name TEXT NOT NULL REFERENCES players(name),
    slot INTEGER NOT NULL,
    score INTEGER NOT NULL,
    other INTEGER NOT NULL,
    win INTEGER NOT NULL,
    steps INTEGER NOT NULL,
    PRIMARY KEY (match_id, name)
);
"""

GAMES = Path(__file__).resolve().parent / "games.json"
BOARD = """
SELECT r.name, COUNT(*), SUM(r.win), SUM(r.score), SUM(r.other), SUM(r.steps)
FROM results r JOIN matches m ON m.id = r.match_id
WHERE m.game = ?
GROUP BY r.name
"""
KEYS = {"wins": 2, "score": 3, "other": 4, "matches": 1}


def load_games(path=GAMES):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def token_hash(token):
    return hashlib.sha256(bytes(token)).hexdigest()


def change(work):
    """A method that changes the database: the writer does it, with its
    connection (self.wdb) and inside its transaction, so it neither
    commits nor calls another change. Called, it waits for the answer."""
    @functools.wraps(work)
    def wait(self, *args):
        return self.later(work.__name__, *args).result()
    wait.work = work
    return wait


class Stats:
    def __init__(self, path=DEFAULT_DB, games=None):
        self.games = games if games is not None else load_games()
        memory = str(path) == ":memory:"
        self.db = sqlite3.connect(str(path), isolation_level=None)     # reads, on the caller's thread
        if not memory:
            self.db.execute("PRAGMA journal_mode=WAL")  # a read never waits for the writer's commit
        self.db.executescript(SCHEMA)
        self.jobs = self.thread = None
        self.wdb = self.db                              # (in memory the one connection is the database)
        if not memory:
            self.wdb = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
            self.jobs = queue.SimpleQueue()             # (future, work, args); None: stop
            self.thread = threading.Thread(target=self._writer, name="stats-writer", daemon=True)
            self.thread.start()

    def close(self):
        """Every change waiting done, the thread stopped, the file closed."""
        if self.thread:
            self.jobs.put(None)
            self.thread.join()
            self.thread = None
        self.db.close()

    # --- the writer --------------------------------------------------------------
    def later(self, what, *args):
        """The change what ("register", "record"...) with args, not waited
        for: a concurrent.futures.Future of its answer, or of the error
        that undid it."""
        job = (concurrent.futures.Future(), getattr(type(self), what).work, args)
        if self.thread:
            self.jobs.put(job)
        else:
            self._batch([job])
        return job[0]

    def _writer(self):
        stop = False
        while not stop:
            jobs = [self.jobs.get()]
            while jobs[-1] is not None and len(jobs) < BATCH:
                try:
                    jobs.append(self.jobs.get_nowait())
                except queue.Empty:
                    break
            stop = jobs[-1] is None
            self._batch([j for j in jobs if j is not None])
        self.wdb.close()

    def _batch(self, jobs):
        """jobs as one transaction, so one wait for the disk; each in a
        savepoint, so one that fails undoes only itself. If the transaction
        fails (the file locked, the disk) none was done, and each gets the
        error."""
        if not jobs:
            return
        done = []
        try:
            self.wdb.execute("BEGIN IMMEDIATE")
            for fut, work, args in jobs:
                self.wdb.execute("SAVEPOINT job")
                try:
                    done.append((fut, work(self, *args), None))
                except Exception as e:
                    self.wdb.execute("ROLLBACK TO job")
                    done.append((fut, None, e))
                self.wdb.execute("RELEASE job")
            self.wdb.execute("COMMIT")
        except sqlite3.Error as e:
            try:
                if self.wdb.in_transaction:
                    self.wdb.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            done = [(fut, None, e) for fut, _, _ in jobs]
        for fut, answer, e in done:
            if e is None:
                fut.set_result(answer)
            else:
                fut.set_exception(e)

    def _who(self, db, name, token):
        """'ok' (registered, the token fits), 'guest' (not registered) or 'taken'."""
        row = db.execute("SELECT token_hash FROM players WHERE name = ?", (name,)).fetchone()
        if row is None:
            return "guest"
        if bytes(token) != bytes(8) and secrets.compare_digest(row[0], token_hash(token)):
            return "ok"
        return "taken"

    def _owns(self, name, token):
        """The writer's check: name's token fits (and it was seen now)."""
        if self._who(self.wdb, name, token) != "ok":
            return False
        Stats.seen.work(self, name)
        return True

    @change
    def seen(self, name):
        """name was here now."""
        self.wdb.execute("UPDATE players SET last_seen = ? WHERE name = ?", (time.time(), name))

    # --- names -------------------------------------------------------------------
    @change
    def register(self, name):
        """A new name -> its token (bytes); None when the name is taken."""
        token = secrets.token_bytes(8)
        try:
            self.wdb.execute("INSERT INTO players (name, token_hash, created) VALUES (?, ?, ?)",
                             (name, token_hash(token), time.time()))
        except sqlite3.IntegrityError:
            return None
        return token

    @change
    def rename(self, old, token, new):
        """True renamed (the profile and its results), False the new name
        taken, None the old name not registered or the token not its."""
        if not self._owns(old, token):
            return None
        if self.wdb.execute("SELECT 1 FROM players WHERE name = ?", (new,)).fetchone():
            return False
        self.wdb.execute("UPDATE players SET name = ? WHERE name = ?", (new, old))
        self.wdb.execute("UPDATE results SET name = ? WHERE name = ?", (new, old))
        return True

    @change
    def reset(self, name, token, game=None):
        """name's recorded results removed, in game or (None) every game, so
        it leaves those leaderboards; the matches stay for the other
        players. The number removed, or None when the name is not
        registered or the token is not its."""
        if not self._owns(name, token):
            return None
        if game:
            cur = self.wdb.execute("DELETE FROM results WHERE name = ? AND match_id IN "
                                   "(SELECT id FROM matches WHERE game = ?)", (name, game))
        else:
            cur = self.wdb.execute("DELETE FROM results WHERE name = ?", (name,))
        return cur.rowcount

    # --- the operator's (the admin pages; no token needed) ----------------------
    def players(self, like=""):
        """Every registered name (or those containing like): (name, created,
        last_seen, results)."""
        return self.db.execute(
            "SELECT p.name, p.created, p.last_seen, (SELECT COUNT(*) FROM results r WHERE r.name = p.name) "
            "FROM players p WHERE p.name LIKE ? ESCAPE '\\' ORDER BY p.name",
            ("%" + like.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",)).fetchall()

    @change
    def delete_player(self, name):
        """The name and its recorded results gone (the matches stay for the
        other players); the name is free again. False when not registered."""
        self.wdb.execute("DELETE FROM results WHERE name = ?", (name,))
        return self.wdb.execute("DELETE FROM players WHERE name = ?", (name,)).rowcount > 0

    @change
    def admin_reset(self, name, game=None):
        """name's results removed (in game, or every game), as reset() but
        without the token; the number removed."""
        if game:
            return self.wdb.execute("DELETE FROM results WHERE name = ? AND match_id IN "
                                    "(SELECT id FROM matches WHERE game = ?)", (name, game)).rowcount
        return self.wdb.execute("DELETE FROM results WHERE name = ?", (name,)).rowcount

    @change
    def admin_rename(self, old, new):
        """True renamed, False the new name taken, None the old one not registered."""
        if not self.wdb.execute("SELECT 1 FROM players WHERE name = ?", (old,)).fetchone():
            return None
        if self.wdb.execute("SELECT 1 FROM players WHERE name = ?", (new,)).fetchone():
            return False
        self.wdb.execute("UPDATE players SET name = ? WHERE name = ?", (new, old))
        self.wdb.execute("UPDATE results SET name = ? WHERE name = ?", (new, old))
        return True

    @change
    def new_token(self, name):
        """A new token for a registered name (its owner lost it); the old one
        stops working. The token, or None when not registered."""
        token = secrets.token_bytes(8)
        n = self.wdb.execute("UPDATE players SET token_hash = ? WHERE name = ?",
                             (token_hash(token), name)).rowcount
        return token if n else None

    def ranked(self, game):
        """How many players game's leaderboard has."""
        return self.db.execute("SELECT COUNT(DISTINCT r.name) FROM results r JOIN matches m "
                               "ON m.id = r.match_id WHERE m.game = ?", (game,)).fetchone()[0]

    def history(self, name):
        """name's games: {game: (rank, matches, wins, score, other)}."""
        out = {}
        for game in sorted(self.games):
            row = next((r for r in self.board(game) if r[1] == name), None)
            if row:
                out[game] = (row[0], row[2], row[3], row[4], row[5])
        return out

    def check(self, name, token):
        """'ok' (registered, the token fits), 'guest' (not registered) or
        'taken'. Read here; that the name was seen is written later."""
        who = self._who(self.db, name, token)
        if who == "ok":
            self.later("seen", name)
        return who

    @change
    def record(self, game, group, steps, rate, players):
        """players: dicts name, slot, score, other, win, steps, registered.
        Records the match for the registered ones (still registered: one
        deleted or renamed during the match is left out); returns its id (or
        None when none was registered)."""
        ours = [p for p in players if p["registered"]
                and self.wdb.execute("SELECT 1 FROM players WHERE name = ?", (p["name"],)).fetchone()]
        if not ours:
            return None
        detail = json.dumps([{k: p[k] for k in ("name", "slot", "score", "other", "win", "registered")}
                             for p in players])
        cur = self.wdb.execute("INSERT INTO matches (game, played, grp, steps, rate, detail) "
                               "VALUES (?, ?, ?, ?, ?, ?)", (game, time.time(), group, steps, rate, detail))
        mid = cur.lastrowid
        self.wdb.executemany("INSERT INTO results (match_id, name, slot, score, other, win, steps) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             [(mid, p["name"], p["slot"], p["score"], p["other"], int(p["win"]), p["steps"])
                              for p in ours])
        return mid

    def board(self, game):
        """game's ranked players: (rank, name, matches, wins, score, other, steps)."""
        rows = self.db.execute(BOARD, (game,)).fetchall()
        order = self.games.get(game, {}).get("rank", ["wins", "score", "-other"])

        def key(r):
            k = []
            for o in order:
                v = r[KEYS[o.lstrip("-")]]
                k.append(v if o.startswith("-") else -v)
            return (*k, r[0])
        return [(i + 1, *row) for i, row in enumerate(sorted(rows, key=key))]

    def page(self, game, n, name=None):
        """game's page n (0-based) of PAGE_ROWS, the number of ranked
        players, and name's own line (or None)."""
        rows = self.board(game)
        own = next((r for r in rows if r[1] == name), None) if name else None
        return rows[n * PAGE_ROWS:(n + 1) * PAGE_ROWS], len(rows), own


def catalog(games=GAMES, registry=None):
    """games.json's games and the registry's approved ones (games.json wins
    a clash), as the relay has them."""
    own = load_games(games)
    if not registry or not Path(registry).exists():
        return own
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from registry import Registry
    reg = Registry(registry)
    try:
        return {**reg.games("approved"), **own}
    finally:
        reg.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--games", default=str(GAMES))
    ap.add_argument("--registry", default=str(Path(__file__).resolve().parent / "registry.db"),
                    help="the approved third-party games (registry.py)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("board")
    b.add_argument("game", nargs="?", default="ARNA")
    b.add_argument("page", nargs="?", type=int, default=1)
    s = sub.add_parser("show")
    s.add_argument("name")
    s.add_argument("game", nargs="?", default="ARNA")
    r = sub.add_parser("register")
    r.add_argument("name")
    a = ap.parse_args()
    st = Stats(a.db, catalog(a.games, a.registry))
    atexit.register(st.close)
    if a.cmd == "register":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import protocol as P
        name = P.clean_name(a.name)
        if name is None or name != a.name.upper():
            sys.exit(f"not a name: {a.name!r} (1-8 of A-Z 0-9 -)")
        tok = st.register(name)
        if tok is None:
            sys.exit(f"{name} is taken")
        print(f"{name} {tok.hex().upper()}")
        return
    if a.cmd == "show":
        g = st.games.get(a.game.upper(), {})
        row = next((r for r in st.board(a.game.upper()) if r[1] == a.name.upper()), None)
        print(row and "{}: rank {} {} matches {} wins {} {} {} {} {} steps {}".format(
            a.game.upper(), row[0], row[1], row[2], row[3], g.get("score", "score").lower(), row[4],
            g.get("other", "other").lower(), row[5], row[6]) or f"{a.name.upper()}: no {a.game.upper()} matches")
        return
    game = a.game.upper()
    g = st.games.get(game, {})
    sc, ot = g.get("score", "SCORE"), g.get("other", "OTHER")
    rows, total, _ = st.page(game, a.page - 1)
    print(f"{g.get('title', game)}: {total} players")
    print(f"{'#':>3} {'NAME':8} {'WINS':>5} {sc:>7} {ot:>7} {'MATCHES':>8}")
    for rank, name, matches, wins, score, other, _ in rows:
        print(f"{rank:>3} {name:8} {wins:>5} {score:>7} {other:>7} {matches:>8}")


if __name__ == "__main__":
    main()
