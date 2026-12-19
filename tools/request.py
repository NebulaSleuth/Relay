#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Michael Hartman

"""Ask the relay to register a game, from a PC, and print the answer.

    python request.py CODE --title TITLE --players MIN MAX --rate HZ --delay STEPS
                      [--input 1|2|4] [--relay HOST:PORT]

Sends a REQUEST (protocol version 5; --input is the game's input, bytes a
player a step, 1 unless the game needs more). When the relay answers CHALLENGE (the
address check, for a code it has not seen), sends the same REQUEST again
with the cookie. Prints the STATUS: registered, pending (awaits the
operator's approval), denied, bad request or too many pending. Asking again
later is safe: the first request for a code is the one that counts, and a
repeat only reports where it stands.

Standard library only, and no other file of the relay is needed: copy it
anywhere. docs/guide.md describes the messages.
"""
import argparse
import socket
import sys
import time

DEFAULT_RELAY = "arena.nebulasleuth.com:6465"
VERSION = 5
STATUS_TEXT = {0: "registered", 1: "pending: it awaits the operator's approval", 2: "denied",
               3: "bad request: check the code and the settings", 4: "too many pending requests"}
REFUSED_TEXT = {2: "this protocol version is not served"}
CODE_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


def request_msg(code, title, players, rate, delay, size=1, cookie=bytes(8)):
    """REQUEST "G": version, GAME (4), title (16, $00-padded), fewest and
    most players, step rate, input delay, input size, COOKIE (8): 35 bytes."""
    return (b"G" + bytes([VERSION]) + code.encode("ascii") + title.encode("ascii")[:16].ljust(16, b"\0")
            + bytes([players[0], players[1], rate, delay, size]) + bytes(cookie))


def ask(sock, msg, tries, wait):
    """Send msg until one of the relay's answers to it comes: (type, body)."""
    for _ in range(tries):
        sock.send(msg)
        end = time.monotonic() + wait
        while (left := end - time.monotonic()) > 0:
            sock.settimeout(left)
            try:
                data = sock.recv(512)
            except socket.timeout:
                break
            except OSError:            # (Windows: an earlier datagram was refused)
                continue
            t, body = data[:1], data[1:]
            if (t == b"A" and len(body) == 5) or (t == b"C" and len(body) == 8) or (t == b"R" and len(body) == 1):
                return t, body
    return None, None


def check(a):
    """What is wrong with the arguments, as the relay checks them; None if nothing."""
    if len(a.code) != 4 or not set(a.code) <= CODE_CHARS:
        return "CODE: 4 characters, A-Z and 0-9 (upper case)"
    if not 1 <= len(a.title) <= 16 or not all(" " <= c <= "~" for c in a.title) or not a.title.strip():
        return "--title: 1-16 printable ASCII characters"
    if not 2 <= a.players[0] <= a.players[1] <= 4:
        return "--players MIN MAX: 2 <= MIN <= MAX <= 4"
    if not 1 <= a.rate <= 50:
        return "--rate: 1-50 steps a second"
    if not 0 <= a.delay <= 8:
        return "--delay: 0-8 steps"
    if a.input not in (1, 2, 4):
        return "--input: 1, 2 or 4 bytes"
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ask the relay to register a game.")
    ap.add_argument("code", metavar="CODE", help="the game's 4-character code, A-Z 0-9")
    ap.add_argument("--title", required=True, help="1-16 printable ASCII characters")
    ap.add_argument("--players", type=int, nargs=2, metavar=("MIN", "MAX"), required=True)
    ap.add_argument("--rate", type=int, required=True, help="steps a second, 1-50")
    ap.add_argument("--delay", type=int, required=True, help="input delay in steps, 0-8")
    ap.add_argument("--input", type=int, default=1, help="input bytes a player a step: 1, 2 or 4 (default 1)")
    ap.add_argument("--relay", default=DEFAULT_RELAY, help=f"HOST:PORT (default {DEFAULT_RELAY})")
    ap.add_argument("--tries", type=int, default=5, help="sends before giving up (default 5)")
    ap.add_argument("--wait", type=float, default=1.5, help="seconds to wait for each answer (default 1.5)")
    a = ap.parse_args(argv)
    problem = check(a)
    if problem:
        ap.error(problem)
    host, _, port = a.relay.rpartition(":")
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect((host, int(port)))
    except (OSError, ValueError) as e:
        print(f"cannot reach {a.relay}: {e}", file=sys.stderr)
        return 2
    msg = request_msg(a.code, a.title, a.players, a.rate, a.delay, a.input)
    t, body = ask(sock, msg, a.tries, a.wait)
    if t == b"C":                      # the address check: the same REQUEST, with the cookie
        t, body = ask(sock, request_msg(a.code, a.title, a.players, a.rate, a.delay, a.input, body),
                      a.tries, a.wait)
    if t == b"A":
        print(f"{body[:4].decode('ascii', 'replace')}: {STATUS_TEXT.get(body[4], f'status {body[4]}')}")
        return 0 if body[4] in (0, 1) else 1
    if t == b"R":
        print(f"refused: {REFUSED_TEXT.get(body[0], f'reason {body[0]}')}", file=sys.stderr)
        return 1
    print(f"no answer from {a.relay}" + (" after the CHALLENGE" if t == b"C" else ""), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
