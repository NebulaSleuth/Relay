# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The arena's network protocol: messages between the C64s and the relay.

UDP, one message per datagram, numbers little-endian. The first byte is the
message type, an ASCII letter. notes/arena.md section 1.6 describes it.

Version 2 (M4: lobbies). A NAME is 8 bytes, A-Z 0-9 "-", padded with $00;
a GROUP 4 bytes, A-Z 0-9, all $00 for quick match (a public lobby); NAMES
is four NAMEs in slot order ($00s for an empty slot).

Client to relay:
  H  HELLO    version, NAME, GROUP, token (8; $00s until names have tokens)
              (sent every half second until START, also as the lobby's
              keep-alive; after a match it asks for a new lobby)
  I  INPUT    next (2): the first step not yet held in order; input (1);
              sum step (2) and sum (2): a state checksum, step $FFFF = none
  F  RESULT   step (2) the round ended at, winner (slot), kills (4, slot
              order), deaths (4; $00s until the game counts them). Sent with
              every INPUT from the round's end until END
  B  BYE      leaves the lobby or the game

Relay to client:
  W  WELCOME  version, slot (0-3), max players
  R  REFUSED  reason (1): 1 full, 2 version, 3 game running, 4 bad name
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

VERSION = 2
NAME_LEN, GROUP_LEN, TOKEN_LEN = 8, 4, 8
NAME_CHARS = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
MAX_PLAYERS = 4
ABSENT = 0xFF
NO_SUM = 0xFFFF
MAX_STEPS_PER_PACKET = 16

HELLO, INPUT, RESULT, BYE = b"H", b"I", b"F", b"B"
WELCOME, REFUSED, LOBBY, START, STEPS, DESYNC, END = b"W", b"R", b"L", b"S", b"T", b"D", b"E"
REFUSE_FULL, REFUSE_VERSION, REFUSE_RUNNING, REFUSE_NAME = 1, 2, 3, 4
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


def hello(name, group="", token=b""):
    return HELLO + bytes([VERSION]) + pad(name, NAME_LEN) + pad(group, GROUP_LEN) + pad(token, TOKEN_LEN)


def result(step, winner, kills, deaths=(0, 0, 0, 0)):
    return RESULT + struct.pack("<HB4B4B", step & 0xFFFF, winner, *kills, *deaths)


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
        if t == HELLO and len(b) == 1 + NAME_LEN + GROUP_LEN + TOKEN_LEN:
            return t, {"version": b[0], "name": b[1:1 + NAME_LEN].rstrip(b"\0").decode("ascii", "replace"),
                       "group": b[1 + NAME_LEN:1 + NAME_LEN + GROUP_LEN], "token": b[1 + NAME_LEN + GROUP_LEN:]}
        if t == RESULT and len(b) == 11:
            v = struct.unpack("<HB4B4B", b)
            return t, {"step": v[0], "winner": v[1], "kills": v[2:6], "deaths": v[6:10]}
        if t == INPUT and len(b) == 7:
            nxt, value, ss, total = struct.unpack("<HBHH", b)
            return t, {"next": nxt, "input": value, "sum_step": ss, "sum": total}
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
