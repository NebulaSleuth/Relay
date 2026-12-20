# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The relay's network protocol: messages between the C64s and the relay.

The relay serves any lockstep game, the arena first: a HELLO names the game
(a GAME code) and games.json gives each game its players, step rate and
the like. Names are one identity across games; statistics are per game.

UDP, one message per datagram, numbers little-endian. The first byte is the
message type, an ASCII letter. notes/arena.md section 1.6 describes it.

Version 5, 2026-12-19: a game's input is 1, 2 or 4 bytes a player a step
(its "input" setting, 1 unless registered otherwise). HELLO and REQUEST
carry the size before the COOKIE; START ends with it; INPUT carries that
many bytes; a STEPS row is 4 x size bytes (its "players" byte, always 4
before, is now the row's length). The relay refuses a HELLO whose size is
not the game's (REFUSED 8), and a version 3 or 4 HELLO for a game whose
input is not 1 byte (REFUSED 2). Versions 3 and 4 are served as they were.

Version 4, 2026-12-16: the relay manager (client/relaymgr.inc) adds
GAMES and RESET, with their answers LIST and CLEARED. Both are
cookie-checked like the other requests, and no earlier message changed.

Version 4 (2026-12-12): the address check (docs/relay.md 6.13). HELLO,
REGISTER (and RENAME), QUERY and REQUEST end with a COOKIE (8; $00s for
none). The relay serves one of these from an address only with a valid
cookie (or, for HELLO, from a player already in a lobby or game); to
anyone else it answers CHALLENGE "C" COOKIE (9 bytes, no larger than any
request), and the client sends the same message again with that cookie
in place. A cookie is good for one to two minutes from one IP address;
a client keeps the latest it got and sends it in each request, and takes
a new one whenever a CHALLENGE comes. A forged sender never sees the
cookie, so the relay cannot be used to send larger answers to a victim,
or to register names, join lobbies or store games in another's name.
Version 3 messages (no cookie) are still served while the shipped games
move to 4, unless the relay runs with --v4-only; REQUEST is version 4
only. Nothing else changed: WELCOME answers with the HELLO's version.

Version 3 (M5: any game, names with tokens, statistics). A GAME is 4 bytes
A-Z 0-9 ("ARNA" the arena); a NAME 8 bytes, A-Z 0-9 "-", padded with $00;
a GROUP 4 bytes, A-Z 0-9, all $00 for quick match (a public lobby); NAMES
is four NAMEs in slot order ($00s for an empty slot).

Client to relay:
  H  HELLO    version, GAME, NAME, GROUP, token (8; $00s: a guest, whose
              matches are not recorded; a registered name needs its token),
              input size (1, version 5: 1, 2 or 4, as the game was built),
              COOKIE (8, version 4 and 5)
              (sent every half second until START, also as the lobby's
              keep-alive; after a match it asks for a new lobby)
  I  INPUT    next (2): the first step not yet held in order; input (the
              game's input size: 1 byte before version 5; its first byte's
              top bit is cleared, as $FF means ABSENT, and
              a first byte of $FF is passed on as 0);
              sum step (2) and sum (2): a state checksum, step $FFFF = none
  F  RESULT   step (2) the round ended at, winner (slot, $FF none), score
              (4, slot order), other (4): what the game counts (the arena:
              kills and deaths; games.json names them). Sent with every
              INPUT from the round's end until END
  B  BYE      leaves the lobby or the game
  N  REGISTER NAME, COOKIE (version 4; no version byte, the length says it:
              8 or 24 bytes version 3, 16 or 32 version 4): asks for the
              name (M5); answered with KEY.
              Or RENAME: new NAME, old NAME, the old name's token, COOKIE:
              the old name's profile and results take the new name if it is
              free (KEY 0, the same token; KEY 1 taken, 2 bad name). A repeat
              (the new name's token already) is KEY 0 again; an old name that
              is not the asker's is a plain REGISTER of the new one
  Q  QUERY    GAME, page (0-based), NAME (the asker's own line; $00s for none),
              COOKIE (version 4; 13 bytes version 3, 21 version 4): a page
              of the leaderboard, answered with PAGE
  G  REQUEST  version, GAME, title (16, ASCII, padded with $00), fewest and
              most players (1 each), step rate (Hz), input delay (steps),
              input size (1, version 5 only: 1, 2 or 4; 1 in version 4),
              COOKIE: asks for GAME to be registered (a third-party game;
              the operator approves it). Version 4 and 5. Answered with
              STATUS (REFUSED 2 for another version), or, for a new code
              without a valid cookie, CHALLENGE
  U  GAMES    page (0-based), COOKIE: a page of the games with a
              leaderboard (games.json's and the approved), answered with LIST
  X  RESET    GAME ($00s: every game), NAME, the name's token, COOKIE: the
              name's recorded results in that game (or all) removed, so it
              leaves the leaderboard. Answered with CLEARED

Relay to client:
  W  WELCOME  version, slot (0-3), max players
  R  REFUSED  reason (1): 1 full, 2 version, 3 game running, 4 bad name,
              5 the name is registered and the token does not fit,
              6 no such game, 7 the game awaits approval (HELLO: it may
              play only with a GROUP code; QUERY: it has no leaderboard),
              8 the HELLO's input size is not the game's
  A  STATUS   GAME, status (1): 0 registered, 1 pending (awaits approval),
              2 denied, 3 bad request, 4 too many pending requests
  C  CHALLENGE COOKIE (8): the address check. Send the same message again
              with this cookie in its COOKIE field (and keep it for later
              requests)
  V  LIST     page, games (1: how many in all), rows (1, at most 6), then
              rows x GAMEROW: GAME, title (16), the names of score and
              other (8 each), ranked players (2): 38 bytes
  Z  CLEARED  GAME (as asked), status (0 done, 1 the name is not
              registered or the token is not its, 2 no such game),
              results removed (2; 0 for a repeat)
  K  KEY      status (0 yours: keep the token, 1 taken, 2 bad name), token (8)
  P  PAGE     page, ranked players (2), rows (1), then rows x ROW, then the
              asker's own ROW (rank 0: not ranked). ROW: rank (2), NAME,
              wins (2), score (2), other (2), matches (2): 18 bytes
  L  LOBBY    GROUP, state (0 waiting for players, 1 counting down), seconds
              left, players present (mask), NAMES
  S  START    seed (4), players (mask), step rate (Hz), input delay (steps),
              your slot (so a lost WELCOME does not matter), NAMES, then
              in version 5 the input size (1)
  T  STEPS    first step (2), count (1), row length (1: 4 x the input size;
              4 before version 5), then count rows: each player's input in
              slot order. At most rows_per_packet(size) rows: 16, or 15
              for 4 bytes (a packet stays within 250 bytes)
  D  DESYNC   step (2), slots whose sum differs from slot-order majority (mask)
  E  END      reason (1): 1 relay stopped, 2 round over (results agreed),
              3 results differed, 4 too long

A step's input for a player who has left is ABSENT: its first byte $FF, the
rest $00. The game sees the leave at that step, so every machine sees it
at the same step.
"""
import struct

VERSION = 5
OLD_VERSION = 3                 # served while the shipped games move on (relay --v4-only: not)
VERSIONS = (OLD_VERSION, 4, VERSION)
INPUT_SIZES = (1, 2, 4)         # a game's input, bytes a player a step (version 5; 1 before)
GAME_LEN, NAME_LEN, GROUP_LEN, TOKEN_LEN, COOKIE_LEN = 4, 8, 4, 8, 8
ARENA = "ARNA"
NAME_CHARS = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
MAX_PLAYERS = 4
ABSENT = 0xFF
NO_SUM = 0xFFFF
MAX_STEPS_PER_PACKET = 16
PACKET_MAX = 250                # the most a STEPS may be (relay.inc and relay.c read 250)

HELLO, INPUT, RESULT, BYE, REGISTER, QUERY, REQUEST = b"H", b"I", b"F", b"B", b"N", b"Q", b"G"
KEY, PAGE, STATUS, CHALLENGE = b"K", b"P", b"A", b"C"
GAMES, LIST, RESET, CLEARED = b"U", b"V", b"X", b"Z"
LIST_ROWS = 6                   # games on a LIST page
SCORE_LEN = 8                   # the name of a game's score or other count
GAMEROW_LEN = GAME_LEN + 16 + 2 * SCORE_LEN + 2
RESET_LEN = GAME_LEN + NAME_LEN + TOKEN_LEN + COOKIE_LEN      # (after the type)
CLEARED_OK, CLEARED_NOT_YOURS, CLEARED_NO_GAME = 0, 1, 2
TITLE_LEN = 16
HELLO3_LEN = 1 + GAME_LEN + NAME_LEN + GROUP_LEN + TOKEN_LEN    # (lengths after the type)
REQUEST_LEN = 1 + GAME_LEN + TITLE_LEN + 4 + COOKIE_LEN
STATUS_REGISTERED, STATUS_PENDING, STATUS_DENIED, STATUS_BAD, STATUS_FULL = 0, 1, 2, 3, 4
KEY_OK, KEY_TAKEN, KEY_BAD = 0, 1, 2
ROW_LEN = 2 + NAME_LEN + 8
WELCOME, REFUSED, LOBBY, START, STEPS, DESYNC, END = b"W", b"R", b"L", b"S", b"T", b"D", b"E"
REFUSE_FULL, REFUSE_VERSION, REFUSE_RUNNING, REFUSE_NAME, REFUSE_TAKEN, REFUSE_GAME = 1, 2, 3, 4, 5, 6
REFUSE_PENDING, REFUSE_INPUT = 7, 8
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


def cookie_field(version, cookie):
    """The COOKIE at the end of a version 4 request (none in version 3)."""
    return pad(bytes(cookie or b""), COOKIE_LEN) if version >= 4 else b""


def rows_per_packet(size=1):
    """The most rows a STEPS carries for this input size."""
    return min(MAX_STEPS_PER_PACKET, (PACKET_MAX - 5) // (MAX_PLAYERS * size))


def absent(size=1):
    """A player's input in a row once it has left."""
    return bytes([ABSENT]) + bytes(size - 1)


def hello(name, group="", token=b"", game=ARENA, version=VERSION, cookie=b"", size=1):
    return (HELLO + bytes([version]) + pad(game, GAME_LEN) + pad(name, NAME_LEN) + pad(group, GROUP_LEN)
            + pad(token, TOKEN_LEN) + (bytes([size]) if version >= 5 else b"") + cookie_field(version, cookie))


def register(name, version=VERSION, cookie=b""):
    return REGISTER + pad(name, NAME_LEN) + cookie_field(version, cookie)


def rename(new, old, token, version=VERSION, cookie=b""):
    return (REGISTER + pad(new, NAME_LEN) + pad(old, NAME_LEN) + pad(token, TOKEN_LEN)
            + cookie_field(version, cookie))


def key(status, token=b""):
    return KEY + bytes([status]) + pad(token, TOKEN_LEN)


def query(page, name="", game=ARENA, version=VERSION, cookie=b""):
    return QUERY + pad(game, GAME_LEN) + bytes([page]) + pad(name or b"", NAME_LEN) + cookie_field(version, cookie)


def request(game, title, players, rate, delay, version=VERSION, cookie=b"", size=1):
    return (REQUEST + bytes([version]) + pad(game, GAME_LEN) + pad(title, TITLE_LEN)
            + bytes([players[0], players[1], rate, delay]) + (bytes([size]) if version >= 5 else b"")
            + pad(bytes(cookie or b""), COOKIE_LEN))


def games(page, cookie=b""):
    return GAMES + bytes([page]) + pad(bytes(cookie or b""), COOKIE_LEN)


def game_list(page, total, rows):
    """rows: (game, title, score, other, ranked) for this page."""
    return LIST + bytes([page, min(total, 255), len(rows)]) + b"".join(
        pad(g, GAME_LEN) + pad(t, TITLE_LEN) + pad(s, SCORE_LEN) + pad(o, SCORE_LEN)
        + struct.pack("<H", min(n, 0xFFFF)) for g, t, s, o, n in rows)


def reset(game, name, token, cookie=b""):
    """game "" or None: every game."""
    return RESET + pad(game or b"", GAME_LEN) + pad(name, NAME_LEN) + pad(token, TOKEN_LEN) + pad(
        bytes(cookie or b""), COOKIE_LEN)


def cleared(game, st, count=0):
    return CLEARED + pad(game or b"", GAME_LEN) + bytes([st]) + struct.pack("<H", min(count, 0xFFFF))


def challenge(cookie):
    return CHALLENGE + bytes(cookie)


def with_cookie(msg, cookie):
    """A version 4 request (its COOKIE last) with another cookie."""
    return msg[:-COOKIE_LEN] + bytes(cookie)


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
    """value: a number (one byte) or the input's bytes (version 5: 1, 2 or 4)."""
    value = bytes([value]) if isinstance(value, int) else bytes(value)
    return (INPUT + struct.pack("<H", nxt & 0xFFFF) + value
            + struct.pack("<HH", sum_step & 0xFFFF, total & 0xFFFF))


def welcome(slot, max_players, version=VERSION):
    return WELCOME + bytes([version, slot, max_players])


def refused(reason):
    return REFUSED + bytes([reason])


def lobby(group, state, seconds, mask, names):
    return LOBBY + pad(group, GROUP_LEN) + bytes([state, min(seconds, 255), mask]) + names_bytes(names)


def start(seed, mask, rate, delay, slot, names, size=None):
    """size: the input size, for a version 5 player (None: as version 4)."""
    return (START + struct.pack("<IBBBB", seed, mask, rate, delay, slot) + names_bytes(names)
            + (bytes([size]) if size is not None else b""))


def steps(first, rows):
    """rows: one per step, each MAX_PLAYERS x the input size bytes (or numbers)."""
    out = STEPS + struct.pack("<HBB", first & 0xFFFF, len(rows), len(rows[0]) if rows else MAX_PLAYERS)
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
        if t == HELLO and len(b) >= 1 and b[0] not in VERSIONS:
            return t, {"version": b[0]}                 # (answered with REFUSED)
        if t == HELLO and b and len(b) == HELLO3_LEN + (b[0] >= 5) + (COOKIE_LEN if b[0] >= 4 else 0):
            n0, n1 = 1 + GAME_LEN, HELLO3_LEN + (b[0] >= 5)
            return t, {"version": b[0], "v": b[0], "game": b[1:n0],
                       "name": b[n0:n0 + NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "group": b[n0 + NAME_LEN:n0 + NAME_LEN + GROUP_LEN],
                       "token": b[n0 + NAME_LEN + GROUP_LEN:HELLO3_LEN],
                       "size": b[HELLO3_LEN] if b[0] >= 5 else 1, "cookie": cookie_of(b[n1:])}
        if t == RESULT and len(b) == 11:
            v = struct.unpack("<HB4B4B", b)
            return t, {"step": v[0], "winner": v[1], "score": v[2:6], "other": v[6:10]}
        if t == INPUT and len(b) - 6 in INPUT_SIZES:
            nxt, = struct.unpack("<H", b[:2])
            ss, total = struct.unpack("<HH", b[-4:])
            return t, {"next": nxt, "input": bytes(b[2:-4]), "sum_step": ss, "sum": total}
        if t == REGISTER and len(b) in (NAME_LEN, NAME_LEN + COOKIE_LEN):
            v = 4 if len(b) > NAME_LEN else 3
            return t, {"v": v, "name": b[:NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "cookie": cookie_of(b[NAME_LEN:])}
        if t == REGISTER and len(b) in (2 * NAME_LEN + TOKEN_LEN, 2 * NAME_LEN + TOKEN_LEN + COOKIE_LEN):  # (RENAME)
            n = 2 * NAME_LEN + TOKEN_LEN
            return t, {"v": 4 if len(b) > n else 3, "name": b[:NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "old": b[NAME_LEN:2 * NAME_LEN].rstrip(b"\x00").decode("ascii", "replace"),
                       "token": b[2 * NAME_LEN:n], "cookie": cookie_of(b[n:])}
        if t == QUERY and len(b) in (GAME_LEN + 1 + NAME_LEN, GAME_LEN + 1 + NAME_LEN + COOKIE_LEN):
            n = GAME_LEN + 1 + NAME_LEN
            return t, {"v": 4 if len(b) > n else 3, "game": b[:GAME_LEN], "page": b[GAME_LEN],
                       "name": b[GAME_LEN + 1:n].rstrip(b"\x00").decode("ascii", "replace"),
                       "cookie": cookie_of(b[n:])}
        if t == REQUEST and len(b) >= 1 and b[0] not in (4, VERSION):
            return t, {"version": b[0]}                 # (answered with REFUSED, any length)
        if t == REQUEST and b and len(b) == REQUEST_LEN + (b[0] >= 5):
            n0, n1 = 1 + GAME_LEN + TITLE_LEN, REQUEST_LEN - COOKIE_LEN + (b[0] >= 5)
            return t, {"version": b[0], "v": b[0], "game": b[1:1 + GAME_LEN],
                       "title": b[1 + GAME_LEN:n0].rstrip(b"\x00").decode("ascii", "replace"),
                       "players": [b[n0], b[n0 + 1]], "rate": b[n0 + 2], "delay": b[n0 + 3],
                       "size": b[n0 + 4] if b[0] >= 5 else 1, "cookie": cookie_of(b[n1:])}
        if t == GAMES and len(b) == 1 + COOKIE_LEN:
            return t, {"v": VERSION, "page": b[0], "cookie": cookie_of(b[1:])}
        if t == RESET and len(b) == RESET_LEN:
            n = GAME_LEN + NAME_LEN
            return t, {"v": VERSION, "game": b[:GAME_LEN],
                       "name": b[GAME_LEN:n].rstrip(b"\x00").decode("ascii", "replace"),
                       "token": b[n:n + TOKEN_LEN], "cookie": cookie_of(b[n + TOKEN_LEN:])}
        if t == LIST and len(b) >= 3 and len(b) == 3 + b[2] * GAMEROW_LEN:
            rows = []
            for i in range(b[2]):
                r = b[3 + i * GAMEROW_LEN:3 + (i + 1) * GAMEROW_LEN]
                txt = [r[a:z].rstrip(b"\x00").decode("ascii", "replace")
                       for a, z in ((0, 4), (4, 20), (20, 28), (28, 36))]
                rows.append((*txt, struct.unpack("<H", r[36:38])[0]))
            return t, {"page": b[0], "total": b[1], "rows": rows}
        if t == CLEARED and len(b) == GAME_LEN + 3:
            return t, {"game": b[:GAME_LEN].rstrip(b"\x00").decode("ascii", "replace"), "status": b[GAME_LEN],
                       "count": struct.unpack("<H", b[GAME_LEN + 1:])[0]}
        if t == CHALLENGE and len(b) == COOKIE_LEN:
            return t, {"cookie": b}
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
        if t == START and len(b) in (8 + NAME_LEN * MAX_PLAYERS, 9 + NAME_LEN * MAX_PLAYERS):
            seed, mask, rate, delay, slot = struct.unpack("<IBBBB", b[:8])
            n = 8 + NAME_LEN * MAX_PLAYERS
            return t, {"seed": seed, "mask": mask, "rate": rate, "delay": delay, "slot": slot,
                       "names": names_list(b[8:n]), "size": b[n] if len(b) > n else 1}
        if t == STEPS and len(b) >= 4:
            first, count, width = struct.unpack("<HBB", b[:4])    # (width: 4 x the input size)
            if width and len(b) == 4 + count * width:
                rows = [tuple(b[4 + i * width:4 + (i + 1) * width]) for i in range(count)]
                return t, {"first": first, "rows": rows, "size": width // MAX_PLAYERS}
        if t == DESYNC and len(b) == 3:
            step, mask = struct.unpack("<HB", b)
            return t, {"step": step, "mask": mask}
        if t == END and len(b) == 1:
            return t, {"reason": b[0]}
    except (struct.error, UnicodeDecodeError):
        pass
    return None, None


def cookie_of(b):
    """A COOKIE field: None when absent or all $00."""
    return bytes(b) if b and any(b) else None


def unwrap(near, low16):
    """The full step number whose low 16 bits are low16, nearest to near."""
    d = (low16 - near) & 0xFFFF
    return near + d - 0x10000 if d >= 0x8000 else near + d
