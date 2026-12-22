# Relay

The lobby and lockstep server for networked C64 games on
[VIC-X](https://github.com/NebulaSleuth/VIC-X) and stock C64s with an
Ultimate (C64 Ultimate, Ultimate 64, Ultimate-II+), which talk to it over
UDP through the Ultimate's command interface.

## What it does

- **Lockstep, with the relay as the clock.** Each step every C64 sends one
  input byte (its joystick) and the first step it still needs. The relay
  makes each step from every player's latest input, so a slow player never
  stalls the others, and sends each player every step it is missing. All
  machines run the same steps, so the game itself must be deterministic.
  Players report state checksums; the relay sends DESYNC when they differ.
- **Lobbies.** QUICK MATCH (the first public lobby with room) or a
  4-character group code for a private one. With two players a countdown
  starts; up to four can join.
- **Names and statistics.** A name is registered once (for all games) and
  gets a random 8-byte token; the relay keeps only its SHA-256. Matches
  whose RESULTs all players agree on are recorded in SQLite, and each game
  has a leaderboard the C64 can page through. Unregistered names play as
  guests.
- **Several games.** `games.json` registers the games the relay hosts by a
  4-character code: players, step rate, input delay, countdown, longest
  match, the names of its two result counts, how its leaderboard ranks,
  and its input size (1, 2 or 4 bytes a player a step; 1 if not given).
  Lobbies are per game, so games never meet. Any game that plays in
  lockstep with such an input can be added there.
- **Registration of other games.** A third-party game asks with a REQUEST
  datagram and is pending: it may play in private groups, unrecorded,
  until the operator approves it with `registry.py`. Then it has quick
  match, statistics and a leaderboard like the games in `games.json`.
- **The relay manager.** Players manage their name: rename it, reset their
  history (one game or all), and look through the games and their
  leaderboards, on the C64 (`client/relaymgr.inc`, a screen any game can
  include, or `RELAYMGR.PRG` on its own) or in a browser (`--web`), where
  they log in with their name and token or their `VICX.ID`.

Games that use it:

| Code | Game |
|------|------|
| `ARNA` | Arena, the networked arena shooter |
| `RACR` | X-Racer |

VEXAR (a VIC-X shoot-'em-up) is planned to use it later.

For developers of other games: [docs/guide.md](docs/guide.md) is the
public guide (connecting, every message, registering a game, the limits),
and `tools/request.py` asks the relay to register a game. The design and
its history are in [docs/relay.md](docs/relay.md), and running the live
relay in [deploy/README.md](deploy/README.md).

## Files

| File | |
|------|-|
| `relay.py` | the server |
| `protocol.py` | the message encoding (shared by the server, the fake players and the tests) |
| `stats.py` | the statistics database; also a command line for it |
| `games.json` | the operator's own games |
| `registry.py` | third-party games: the registry the relay reads, and the operator's command line |
| `fakeplayer.py` | a fake C64 player speaking the same protocol, for tests |
| `test_relay.py` | the tests |
| `tools/request.py` | asks the relay to register a game, from a PC (for other games' developers; standalone) |
| `web.py` | the web pages (`--web`): leaderboards, and for a logged-in player rename, reset and `VICX.ID` |
| `client/` | the relay manager for the C64: `relaymgr.inc`, `RELAYMGR.PRG`, and a 6502 simulator for its test |
| `docs/guide.md` | the public guide for other games' developers (also the web pages' Developers page) |
| `logos/` | the web pages' logos: the site's, and the own games' (`tools/make_logos.py` makes them) |
| `sdk/` | for other games: `relay.inc` (ca65) with DOTS, a whole lockstep game (`example.s`); `relay.h`/`relay.c` (cc65) with `example.c`; `relay.bas`/`relay.prg` (BASIC). Also on the web pages' Developers page |
| `deploy/` | the live relay's VM, service, HTTPS (Caddy) and push script |

## Running it

Python 3, standard library only (tested with Python 3.13).

    python relay.py                  # UDP port 6465, games.json, arena.db, logs/

Protocol version 4 checks each sender's address with a cookie before it
answers (docs/relay.md 6.13). Version 5 adds a game's input size (1, 2 or 4
bytes; docs/guide.md); version 4 clients are still served for 1-byte games.
Version 3, which Arena and X-Racer still send, is served unchecked until
`--v4-only` is given.

Options: `--host`, `--port`, `--games FILE`, `--db FILE` (default
`arena.db` beside the relay), `--registry FILE` (default `registry.db`
beside the relay), `--refresh S` (how often the relay reads the
registry), `--log DIR` (default `logs/` beside the
relay), `--drop S` (seconds of silence before a player has left), and for
testing `--countdown S`, `--rate HZ`, `--delay STEPS`, `--steps N`,
`--seed N`, and `--web HOST:PORT` for the web pages (put them behind
HTTPS before they face the internet: the token is the login). See
`python relay.py --help`.

The statistics from the command line:

    python stats.py board [GAME] [PAGE]
    python stats.py show NAME            (--registry: the approved games' settings too)
    python stats.py register NAME

Requests from other games, while the relay runs:

    python registry.py list pending
    python registry.py approve CODE [--countdown S --score WORD --rank=score,-other ...]
    python registry.py deny CODE

A fake player against a running relay:

    python fakeplayer.py --help

## Tests

    python test_relay.py             # all of them
    python test_relay.py -v rename   # one, with its output

They run the relay and fake players over UDP on this machine, with packet
loss and jitter, and check that every player applied exactly the relay's
steps, desyncs and leaves are found, lobbies, groups, results, statistics,
names, renames, game registration, the address check and
`tools/request.py` work, and the relay manager on the C64 (built with
ca65 and run in `client/sim6502.py`; skipped without ca65) and on the web.
About 3 minutes; 44 tests.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
