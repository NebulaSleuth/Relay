# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The relay's network protocol: messages between the C64s and the relay.

The relay serves any lockstep game, the arena first: a HELLO names the game
(a GAME code) and games.json gives each game its players, step rate and
the like. Names are one identity across games; statistics are per game.

UDP, one message per datagram, numbers little-endian. The first byte is the
message type, an ASCII letter. notes/arena.md section 1.6 describes it.

Version 3 (M5: any game, names with tokens, statistics). A GAME is 4 bytes
A-Z 0-9 ("ARNA" the arena); a NAME 8 bytes, A-Z 0-9 "-", padded with $00;
a GROUP 4 bytes, A-Z 0-9, all $00 for quick match (a public lobby); NAMES
is four NAMEs in slot order ($00s for an empty slot).

Client to relay:
  H  HELLO    version, GAME, NAME, GROUP, token (8; $00s: a guest, whose
              matches are not recorded; a registered name needs its token)
              (sent every half second until START, also as the lobby's
              keep-alive; after a match it asks for a new lobby)
  I  INPUT    next (2): the first step not yet held in order; input (1);
              sum step (2) and sum (2): a state checksum, step $FFFF = none
  F  RESULT   step (2) the round ended at, winner (slot, $FF none), score
              (4, slot order), other (4): what the game counts (the arena:
              kills and deaths; games.json names them). Sent with every
              INPUT from the round's end until END
  B  BYE      leaves the lobby or the game
  N  REGISTER NAME: asks for the name (M5); answered with KEY.
              Or RENAME: new NAME, old NAME, the old name's token (24 bytes):
              the old name's profile and results take the new name if it is
              free (KEY 0, the same token; KEY 1 taken, 2 bad name). A repeat
              (the new name's token already) is KEY 0 again; an old name that
              is not the asker's is a plain REGISTER of the new one
  Q  QUERY    GAME, page (0-based), NAME (the asker's own line; $00s for none):
              a page of the leaderboard, answered with PAGE
  G  REQUEST  version, GAME, title (16, ASCII, padded with $00), fewest and
              most players (1 each), step rate (Hz), input delay (steps):
              asks for GAME to be registered (a third-party game; the
              operator approves it). Answered with STATUS (REFUSED 2 for
              another version)

Relay to client:
  W  WELCOME  version, slot (0-3), max players
  R  REFUSED  reason (1): 1 full, 2 version, 3 game running, 4 bad name,
              5 the name is registered and the token does not fit,
              6 no such game, 7 the game awaits approval (HELLO: it may
              play only with a GROUP code; QUERY: it has no leaderboard)
  A  STATUS   GAME, status (1): 0 registered, 1 pending (awaits approval),
              2 denied, 3 bad request, 4 too many pending requests
  K  KEY      status (0 yours: keep the token, 1 taken, 2 bad name), token (8)
  P  PAGE     page, ranked players (2), rows (1), then rows x ROW, then the
              asker's own ROW (rank 0: not ranked). ROW: rank (2), NAME,
              wins (2), score (2), other (2), matches (2): 18 bytes
  L  LOBBY    GROUP, state (0 waiting for players, 1 counting down), seconds
              left, players present (mask), NAMES
  S  START    seed (4), players (mask), step rate (Hz), input delay (steps),
              your slot (so a lost WELCOME does not matter), NAMES
  T  STEPS    first step (2), count (1), players (1),
              then count x players input bytes, slot order
  D  DESYNC   step (2), slots whose sum differs from slot-order majority (mask)
  E  END      reason (1): 1 relay stopped, 2 round over (results agreed),
              3 results differed, 4 too long

A step's input byte for a player who has left is ABSENT ($FF); the game sees
the leave at that step, so every machine sees it at the same step.
"""
import struct

VERSION = 3
GAME_LEN, NAME_LEN, GROUP_LEN, TOKEN_LEN = 4, 8, 4, 8
ARENA = "ARNA"
NAME_CHARS = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
MAX_PLAYERS = 4
ABSENT = 0xFF
NO_SUM = 0xFFFF
MAX_STEPS_PER_PACKET = 16

HELLO, INPUT, RESULT, BYE, REGISTER, QUERY, REQUEST = b"H", b"I", b"F", b"B", b"N", b"Q", b"G"
KEY, PAGE, STATUS = b"K", b"P", b"A"
TITLE_LEN = 16
STATUS_REGISTERED, STATUS_PENDING, STATUS_DENIED, STATUS_BAD, STATUS_FULL = 0, 1, 2, 3, 4
KEY_OK, KEY_TAKEN, KEY_BAD = 0, 1, 2
ROW_LEN = 2 + NAME_LEN + 8
WELCOME, REFUSED, LOBBY, START, STEPS, DESYNC, END = b"W", b"R", b"L", b"S", b"T", b"D", b"E"
REFUSE_FULL, REFUSE_VERSION, REFUSE_RUNNING, REFUSE_NAME, REFUSE_TAKEN, REFUSE_GAME = 1, 2, 3, 4, 5, 6
REFUSE_PENDING = 7
END_STOPPED, END_ROUND, END_MISMATCH, END_TOO_LONG = 1, 2, 3, 4
LOBBY_WAITING, LOBBY_COUNTDOWN = 0, 1


def pad(text, n):
    if isinstance(text, str):
        text = text.encode("ascii", "replace")
    return text[:n].ljust(n, b"\0")


def names_bytes(names):
    """names: up to MAX_PLAYERS names (str or None) in slot order."""
    names = list(names) + [None] * (MAX_PLAYERS - len(names))
    return b"".join(pad(n or b"", NAME_LEN) for n in names[:MAX_PLAYERS])


def names_list(b):
    return [b[i * NAME_LEN:(i + 1) * NAME_LEN].rstrip(b"\0").decode("ascii", "replace") or None
            for i in range(MAX_PLAYERS)]


def clean_name(text):
    """A name as the relay keeps it: upper case, A-Z 0-9 "-", 1-8 characters;
    None when nothing usable is left."""
    out = bytes(c if c in NAME_CHARS else 0x2D for c in text.upper().encode("ascii", "replace")[:NAME_LEN])
    out = out.strip(b"-")
    return out.decode() if out else None


def clean_group(raw):
    """A group code (bytes) -> str, "" for quick match, None when malformed."""
    if raw == bytes(GROUP_LEN):
        return ""
    s = raw.rstrip(b"\0").upper()
    if not s or any(c not in NAME_CHARS or c == 0x2D for c in s):
        return None
    return s.decode()


def clean_game(raw):
    """A GAME (bytes) -> str, None when malformed."""
    s = raw.upper()
    if len(s) != GAME_LEN or any(c not in NAME_CHARS or c == 0x2D for c in s):
        return None
    return s.decode()


def hello(name, group="", token=b"", game=ARENA):
    return (HELLO + bytes([VERSION]) + pad(game, GAME_LEN) + pad(name, NAME_LEN) + pad(group, GROUP_LEN)
            + pad(token, TOKEN_LEN))


def register(name):
    return REGISTER + pad(name, NAME_LEN)


def rename(new, old, token):
    return REGISTER + pad(new, NAME_LEN) + pad(old, NAME_LEN) + pad(token, TOKEN_LEN)


def key(status, token=b""):
    return KEY + bytes([status]) + pad(token, TOKEN_LEN)


def query(page, name="", game=ARENA):
    return QUERY + pad(game, GAME_LEN) + bytes([page]) + pad(name or b"", NAME_LEN)


def request(game, title, players, rate, delay, version=VERSION):
    return (REQUEST + bytes([version]) + pad(game, GAME_LEN) + pad(title, TITLE_LEN)
            + bytes([players[0], players[1], rate, delay]))


def status(game, st):
    return STATUS + pad(game, GAME_LEN) + bytes([st])


def row_bytes(row):
    """row: (rank, name, wins, score, other, matches) or None (rank 0)."""
    if row is None:
        return bytes(ROW_LEN)
    rank, name, wins, score, other, matches = row
    return struct.pack("<H", rank) + pad(name, NAME_LEN) + struct.pack(
        "<4H", *(min(v, 0xFFFF) for v in (wins, score, other, matches)))


def page(n, total, rows, own):
    return PAGE + struct.pack("<BHB", n, min(total, 0xFFFF), len(rows)) + b"".join(
        row_bytes(r) for r in rows) + row_bytes(own)


def parse_row(b):
    rank = struct.unpack("<H", b[:2])[0]
    wins, score, other, matches = struct.unpack("<4H", b[2 + NAME_LEN:ROW_LEN])
    return (rank, b[2:2 + NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"), wins, score, other, matches)


def result(step, winner, score, other=(0, 0, 0, 0)):
    return RESULT + struct.pack("<HB4B4B", step & 0xFFFF, winner, *score, *other)


def input_msg(nxt, value, sum_step=NO_SUM, total=0):
    return INPUT + struct.pack("<HBHH", nxt & 0xFFFF, value, sum_step & 0xFFFF, total & 0xFFFF)


def welcome(slot, max_players):
    return WELCOME + bytes([VERSION, slot, max_players])


def refused(reason):
    return REFUSED + bytes([reason])


def lobby(group, state, seconds, mask, names):
    return LOBBY + pad(group, GROUP_LEN) + bytes([state, min(seconds, 255), mask]) + names_bytes(names)


def start(seed, mask, rate, delay, slot, names):
    return START + struct.pack("<IBBBB", seed, mask, rate, delay, slot) + names_bytes(names)


def steps(first, rows):
    """rows: list of input tuples, one per step, MAX_PLAYERS entries each."""
    out = STEPS + struct.pack("<HBB", first & 0xFFFF, len(rows), MAX_PLAYERS)
    for r in rows:
        out += bytes(r)
    return out


def desync(step, mask):
    return DESYNC + struct.pack("<HB", step & 0xFFFF, mask)


def end(reason):
    return END + bytes([reason])


def parse(data):
    """(type, fields dict) or (None, None) for anything malformed."""
    if not data:
        return None, None
    t, b = data[:1], data[1:]
    try:
        if t == HELLO and len(b) >= 1 and b[0] != VERSION:
            return t, {"version": b[0]}                 # (answered with REFUSED)
        if t == HELLO and len(b) == 1 + GAME_LEN + NAME_LEN + GROUP_LEN + TOKEN_LEN:
            n0 = 1 + GAME_LEN
            return t, {"version": b[0], "game": b[1:n0],
                       "name": b[n0:n0 + NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "group": b[n0 + NAME_LEN:n0 + NAME_LEN + GROUP_LEN], "token": b[n0 + NAME_LEN + GROUP_LEN:]}
        if t == RESULT and len(b) == 11:
            v = struct.unpack("<HB4B4B", b)
            return t, {"step": v[0], "winner": v[1], "score": v[2:6], "other": v[6:10]}
        if t == INPUT and len(b) == 7:
            nxt, value, ss, total = struct.unpack("<HBHH", b)
            return t, {"next": nxt, "input": value, "sum_step": ss, "sum": total}
        if t == REGISTER and len(b) == NAME_LEN:
            return t, {"name": b.rstrip(b"\x00").decode("ascii", "replace")}
        if t == REGISTER and len(b) == 2 * NAME_LEN + TOKEN_LEN:     # (RENAME)
            return t, {"name": b[:NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "old": b[NAME_LEN:2 * NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "token": b[2 * NAME_LEN:]}
        if t == QUERY and len(b) == GAME_LEN + 1 + NAME_LEN:
            return t, {"game": b[:GAME_LEN], "page": b[GAME_LEN],
                       "name": b[GAME_LEN + 1:].rstrip(b"\x00").decode("ascii", "replace")}
        if t == REQUEST and len(b) >= 1 and b[0] != VERSION:
            return t, {"version": b[0]}                 # (answered with REFUSED, any length)
        if t == REQUEST and len(b) == 1 + GAME_LEN + TITLE_LEN + 4:
            n0 = 1 + GAME_LEN + TITLE_LEN
            return t, {"version": b[0], "game": b[1:1 + GAME_LEN],
                       "title": b[1 + GAME_LEN:n0].rstrip(b"\x00").decode("ascii", "replace"),
                       "players": [b[n0], b[n0 + 1]], "rate": b[n0 + 2], "delay": b[n0 + 3]}
        if t == STATUS and len(b) == GAME_LEN + 1:
            return t, {"game": b[:GAME_LEN].decode("ascii", "replace"), "status": b[GAME_LEN]}
        if t == KEY and len(b) == 1 + TOKEN_LEN:
            return t, {"status": b[0], "token": b[1:]}
        if t == PAGE and len(b) >= 4:
            n, total, count = struct.unpack("<BHB", b[:4])
            if len(b) == 4 + (count + 1) * ROW_LEN:
                rows = [parse_row(b[4 + i * ROW_LEN:4 + (i + 1) * ROW_LEN]) for i in range(count + 1)]
                return t, {"page": n, "total": total, "rows": rows[:-1],
                           "own": rows[-1] if rows[-1][0] else None}
        if t == BYE and not b:
            return t, {}
        if t == WELCOME and len(b) == 3:
            return t, {"version": b[0], "slot": b[1], "max": b[2]}
        if t == REFUSED and len(b) == 1:
            return t, {"reason": b[0]}
        if t == LOBBY and len(b) == GROUP_LEN + 3 + NAME_LEN * MAX_PLAYERS:
            return t, {"group": clean_group(b[:GROUP_LEN]), "state": b[4], "seconds": b[5], "mask": b[6],
                       "names": names_list(b[7:])}
        if t == START and len(b) == 8 + NAME_LEN * MAX_PLAYERS:
            seed, mask, rate, delay, slot = struct.unpack("<IBBBB", b[:8])
            return t, {"seed": seed, "mask": mask, "rate": rate, "delay": delay, "slot": slot,
                       "names": names_list(b[8:])}
        if t == STEPS and len(b) >= 4:
            first, count, players = struct.unpack("<HBB", b[:4])
            if players and len(b) == 4 + count * players:
                rows = [tuple(b[4 + i * players:4 + (i + 1) * players]) for i in range(count)]
                return t, {"first": first, "rows": rows}
        if t == DESYNC and len(b) == 3:
            step, mask = struct.unpack("<HB", b)
            return t, {"step": step, "mask": mask}
        if t == END and len(b) == 1:
            return t, {"reason": b[0]}
    except (struct.error, UnicodeDecodeError):
        pass
    return None, None


def unwrap(near, low16):
    """The full step number whose low 16 bits are low16, nearest to near."""
    d = (low16 - near) & 0xFFFF
    return near + d - 0x10000 if d >= 0x8000 else near + d
