# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""The arena's network protocol: messages between the C64s and the relay.

UDP, one message per datagram, numbers little-endian. The first byte is the
message type, an ASCII letter. notes/arena.md section 1.6 describes it.

Client to relay:
  H  HELLO    version, name (8 bytes, padded with $00)
  I  INPUT    next (2): the first step not yet held in order; input (1);
              sum step (2) and sum (2): a state checksum, step $FFFF = none
  B  BYE

Relay to client:
  W  WELCOME  version, slot (0-3), max players
  R  REFUSED  reason (1): 1 full, 2 version, 3 game running
  L  LOBBY    players present (mask), players needed to start
  S  START    seed (4), players (mask), step rate (Hz), input delay (steps),
              your slot (so a lost WELCOME does not matter)
  T  STEPS    first step (2), count (1), players (1),
              then count x players input bytes, slot order
  D  DESYNC   step (2), slots whose sum differs from slot-order majority (mask)
  E  END      reason (1): 1 relay stopped, 2 round over

A step's input byte for a player who has left is ABSENT ($FF); the game sees
the leave at that step, so every machine sees it at the same step.
"""
import struct

VERSION = 1
MAX_PLAYERS = 4
ABSENT = 0xFF
NO_SUM = 0xFFFF
MAX_STEPS_PER_PACKET = 16

HELLO, INPUT, BYE = b"H", b"I", b"B"
WELCOME, REFUSED, LOBBY, START, STEPS, DESYNC, END = b"W", b"R", b"L", b"S", b"T", b"D", b"E"
REFUSE_FULL, REFUSE_VERSION, REFUSE_RUNNING = 1, 2, 3
END_STOPPED, END_ROUND = 1, 2


def hello(name):
    n = name.encode("ascii", "replace")[:8].ljust(8, b"\0")
    return HELLO + bytes([VERSION]) + n


def input_msg(nxt, value, sum_step=NO_SUM, total=0):
    return INPUT + struct.pack("<HBHH", nxt & 0xFFFF, value, sum_step & 0xFFFF, total & 0xFFFF)


def welcome(slot, max_players):
    return WELCOME + bytes([VERSION, slot, max_players])


def refused(reason):
    return REFUSED + bytes([reason])


def lobby(mask, needed):
    return LOBBY + bytes([mask, needed])


def start(seed, mask, rate, delay, slot):
    return START + struct.pack("<IBBBB", seed, mask, rate, delay, slot)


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
        if t == HELLO and len(b) == 9:
            return t, {"version": b[0], "name": b[1:].rstrip(b"\0").decode("ascii", "replace")}
        if t == INPUT and len(b) == 7:
            nxt, value, ss, total = struct.unpack("<HBHH", b)
            return t, {"next": nxt, "input": value, "sum_step": ss, "sum": total}
        if t == BYE and not b:
            return t, {}
        if t == WELCOME and len(b) == 3:
            return t, {"version": b[0], "slot": b[1], "max": b[2]}
        if t == REFUSED and len(b) == 1:
            return t, {"reason": b[0]}
        if t == LOBBY and len(b) == 2:
            return t, {"mask": b[0], "needed": b[1]}
        if t == START and len(b) == 8:
            seed, mask, rate, delay, slot = struct.unpack("<IBBBB", b)
            return t, {"seed": seed, "mask": mask, "rate": rate, "delay": delay, "slot": slot}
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
