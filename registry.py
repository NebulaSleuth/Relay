#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The relay's game registry: third-party games ask to use the relay, the
operator approves them (docs/relay.md 6.12).

    python registry.py [--db registry.db] list [pending|approved|denied]
    python registry.py [--db registry.db] show CODE
    python registry.py [--db registry.db] approve CODE [settings]
    python registry.py [--db registry.db] deny CODE
    python registry.py [--db registry.db] add CODE --title T --players MIN MAX
                                              --rate HZ --delay STEPS [settings]
    python registry.py [--db registry.db] remove CODE

settings: --title T --players MIN MAX --rate HZ --delay STEPS
          --countdown S --max-minutes M --score WORD --other WORD
          --rank=KEY,KEY,...   (KEY: wins score other matches, "-" first for
                                fewest; write it with "=", as in
                                --rank=score,wins,-matches)

A game asks with a REQUEST datagram (its 4-character code, a title, its
players, step rate and input delay) and is pending. A pending game may play
in private lobbies (a GROUP code), and none of its matches are recorded.
`approve` makes it a registered game like those in games.json: quick match,
statistics and a leaderboard. `deny` refuses its code for good (`remove`
frees the code again). `add` registers a game directly, approved, for a
request that came another way (the forum). The relay picks up every change
within a few seconds; there is no network admin endpoint.

The games in games.json are the operator's own and are not in the registry;
their codes can be neither requested nor added.
"""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / "registry.db"
GAMES = Path(__file__).resolve().parent / "games.json"
MAX_PENDING = 100                       # pending requests, from everyone
MAX_PENDING_PER_SOURCE = 3              # pending requests from one address
TITLE_LEN = 16
CODE_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
RANK_KEYS = ("wins", "score", "other", "matches")

# what a REQUEST does not carry; the operator may change any of them at approve
DEFAULTS = {"countdown": 20, "max_minutes": 10, "score": "SCORE", "other": "OTHER",
            "rank": ["wins", "score", "-other"]}

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    code TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied')),
    settings TEXT NOT NULL,
    requested REAL NOT NULL,
    decided REAL,
    source TEXT NOT NULL
);
"""


def check_code(code):
    """A game code: 4 of A-Z 0-9."""
    return isinstance(code, str) and len(code) == 4 and set(code) <= CODE_CHARS


def check_settings(s):
    """None when s is a usable game (games.json's form), else what is wrong."""
    t = s.get("title")
    if not isinstance(t, str) or not 1 <= len(t) <= TITLE_LEN or not all(0x20 <= ord(c) < 0x7F for c in t) \
            or not t.strip():
        return f"title: 1-{TITLE_LEN} printable ASCII characters"
    p = s.get("players")
    if not (isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(v, int) for v in p)
            and 2 <= p[0] <= p[1] <= 4):
        return "players: MIN MAX, 2 <= MIN <= MAX <= 4"
    for key, lo, hi in (("rate", 1, 50), ("delay", 0, 8), ("countdown", 1, 120), ("max_minutes", 1, 60)):
        v = s.get(key)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi:
            return f"{key}: {lo}-{hi}"
    if not isinstance(s["rate"], int) or not isinstance(s["delay"], int):
        return "rate and delay: whole numbers"
    for key in ("score", "other"):
        v = s.get(key)
        if not isinstance(v, str) or not 1 <= len(v) <= 8 or not set(v) <= CODE_CHARS | {"-"}:
            return f"{key}: 1-8 of A-Z 0-9 -"
    r = s.get("rank")
    if not (isinstance(r, list) and r and all(isinstance(k, str) and k.removeprefix("-") in RANK_KEYS for k in r)):
        return f"rank: keys from {', '.join(RANK_KEYS)}, '-' first for fewest"
    return None


def load_reserved(path=GAMES):
    """The codes games.json holds."""
    try:
        return set(json.loads(Path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()


class Registry:
    def __init__(self, path=DEFAULT_DB, timeout=5.0):
        """timeout: how long to wait for a lock another program holds (the
        relay passes a short one: it must not stall its games)."""
        self.db = sqlite3.connect(str(path), timeout=timeout)
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")  # readers never wait for registry.py's writes
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    def get(self, code):
        """(status, settings, requested, decided, source) or None."""
        row = self.db.execute("SELECT status, settings, requested, decided, source FROM games WHERE code = ?",
                              (code,)).fetchone()
        return None if row is None else (row[0], json.loads(row[1]), *row[2:])

    def games(self, status):
        """{code: settings} of the games with this status."""
        return {code: json.loads(s) for code, s in
                self.db.execute("SELECT code, settings FROM games WHERE status = ? ORDER BY code", (status,))}

    def request(self, code, settings, source, max_pending=MAX_PENDING, max_per_source=MAX_PENDING_PER_SOURCE):
        """A REQUEST -> (state, settings): 'approved', 'pending' or 'denied'
        and the stored settings for a code the registry has (whatever this
        one asks for); for a new code 'bad' (settings unusable), 'full' (too
        many pending, in all or from this source) or 'new' (now pending), and
        the settings asked for. Raises sqlite3.Error when the file is busy."""
        row = self.get(code)
        if row is not None:
            return row[0], row[1]
        s = {**DEFAULTS, **settings}
        if not check_code(code) or check_settings(s):
            return "bad", s
        try:
            with self.db:
                n = self.db.execute("SELECT COUNT(*) FROM games WHERE status = 'pending'").fetchone()[0]
                mine = self.db.execute("SELECT COUNT(*) FROM games WHERE status = 'pending' AND source = ?",
                                       (source,)).fetchone()[0]
                if n >= max_pending or mine >= max_per_source:
                    return "full", s
                self.db.execute("INSERT INTO games (code, status, settings, requested, source) "
                                "VALUES (?, ?, ?, ?, ?)", (code, "pending", json.dumps(s), time.time(), source))
        except sqlite3.IntegrityError:              # (registry.py add of the same code just now)
            row = self.get(code)
            return (row[0], row[1]) if row else ("bad", s)
        return "new", s

    def decide(self, code, status, changes=None):
        """approve or deny a game the registry has (pending, or decided
        before), with changes to its settings; returns None or what is
        wrong."""
        row = self.get(code)
        if row is None:
            return f"{code}: no such request"
        s = {**row[1], **(changes or {})}
        why = check_settings(s)
        if why and status == "approved":
            return why
        with self.db:
            self.db.execute("UPDATE games SET status = ?, settings = ?, decided = ? WHERE code = ?",
                            (status, json.dumps(s), time.time(), code))
        return None

    def add(self, code, settings):
        """Register a game directly, approved; None or what is wrong."""
        if not check_code(code):
            return f"{code}: a code is 4 of A-Z 0-9"
        if self.get(code) is not None:
            return f"{code}: already in the registry ({self.get(code)[0]})"
        s = {**DEFAULTS, **settings}
        why = check_settings(s)
        if why:
            return why
        now = time.time()
        try:
            with self.db:
                self.db.execute("INSERT INTO games (code, status, settings, requested, decided, source) "
                                "VALUES (?, 'approved', ?, ?, ?, 'operator')", (code, json.dumps(s), now, now))
        except sqlite3.IntegrityError:              # (a REQUEST for it came in just now)
            return f"{code}: requested just now; approve it instead"
        return None

    def remove(self, code):
        with self.db:
            return self.db.execute("DELETE FROM games WHERE code = ?", (code,)).rowcount > 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--games", default=str(GAMES), help="the operator's own games (their codes are reserved)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("status", nargs="?", choices=("pending", "approved", "denied"))
    sub.add_parser("show").add_argument("code")
    for name in ("approve", "add"):
        c = sub.add_parser(name)
        need = name == "add"                        # (approve keeps what the request asked for)
        c.add_argument("code")
        c.add_argument("--title", required=need)
        c.add_argument("--players", type=int, nargs=2, metavar=("MIN", "MAX"), required=need)
        c.add_argument("--rate", type=int, required=need)
        c.add_argument("--delay", type=int, required=need)
        c.add_argument("--countdown", type=int)
        c.add_argument("--max-minutes", type=int)
        c.add_argument("--score")
        c.add_argument("--other")
        c.add_argument("--rank", type=lambda v: [k.strip() for k in v.split(",")],
                       help="KEY,KEY,... with '=': --rank=wins,score,-other")
    sub.add_parser("deny").add_argument("code")
    sub.add_parser("remove").add_argument("code")
    a = ap.parse_args()
    reg = Registry(a.db)
    try:
        return run(a, reg)
    finally:
        reg.close()


def run(a, reg):
    code = getattr(a, "code", "").upper()

    if a.cmd == "list":
        rows = reg.db.execute("SELECT code, status, settings, requested, source FROM games "
                              + ("WHERE status = ? " if a.status else "") + "ORDER BY status, code",
                              (a.status,) if a.status else ()).fetchall()
        for c, st, s, req, src in rows:
            s = json.loads(s)
            print(f"{c}  {st:8}  {s['title']:16}  players {s['players'][0]}-{s['players'][1]}  "
                  f"rate {s['rate']}  delay {s['delay']}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(req))}"
                  f"  {src}")
        if not rows:
            print("no games")
        return 0
    if a.cmd == "show":
        row = reg.get(code)
        if row is None:
            sys.exit(f"{code}: not in the registry")
        st, s, req, dec, src = row
        print(json.dumps({"code": code, "status": st, "source": src,
                          "requested": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(req)),
                          "decided": dec and time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(dec)),
                          "settings": s}, indent=2))
        return 0
    if a.cmd == "remove":
        if not reg.remove(code):
            sys.exit(f"{code}: not in the registry")
        print(f"{code} removed: the code is free again")
        return 0
    if a.cmd in ("approve", "add") and code in load_reserved(a.games):
        sys.exit(f"{code} is one of games.json's games")
    if a.cmd == "deny":
        why = reg.decide(code, "denied")
    else:
        changes = {k: v for k, v in (("title", a.title), ("players", a.players), ("rate", a.rate),
                                     ("delay", a.delay), ("countdown", a.countdown),
                                     ("max_minutes", a.max_minutes), ("score", a.score and a.score.upper()),
                                     ("other", a.other and a.other.upper()), ("rank", a.rank))
                   if v is not None}
        why = reg.decide(code, "approved", changes) if a.cmd == "approve" else reg.add(code, changes)
    if why:
        sys.exit(why)
    print(f"{code} {'denied' if a.cmd == 'deny' else 'approved'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
