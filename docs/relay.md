# The relay: design, protocol and deployment

The relay-side text of the Arena design notes (`notes/arena.md` in the VIC-X
repo, section numbers kept in brackets). The game-side text (graphics,
gameplay, the C64's menus and network code) stays with the Arena game.

## Topology: a relay server [1.2]

A small Python relay (`relay.py`) runs on a PC. Every C64 sends to it
over UDP, so there is no port forwarding and no NAT trouble. UDP rather
than TCP: a READ takes one datagram, which is one message, and a lost
packet only delays a step, where TCP would hold back every later one until
it is resent. The relay also logs the session and writes a replay. Direct
UDP between two Ultimates (OPEN_UDP_LOCAL) is not possible on the TRX64
core.

## Lockstep, with the relay as the clock [1.3]

- The game runs 25 steps a second (one every 40 ms, every second PAL frame).
- Each step, each C64 sends its joystick byte and the first step it does
  not hold yet (INPUT, below).
- At each tick the relay makes the next step from every player's most
  recent input. A late input just lands in a later step, so one slow
  player never stalls the others, and the relay's step is final, so
  everyone stays in step.
- Each tick a player gets every step from the one it asks for to the
  newest (at most 16 a packet), so a lost packet costs a late step, not a
  hole.
- Each C64 runs a step when its packet arrives, with 1-2 steps buffered
  against jitter. The relay sets the pace, so PAL and NTSC machines can
  play together.
- About once a second each machine sends a checksum of its game state; a
  mismatch means two machines drifted apart (a determinism bug).
- At the start the relay hands out player slots and the random seed.

Bandwidth is tiny: 8 bytes a step up and 9 down when nothing was lost,
about 200 and 225 bytes a second at 25 steps, plus UDP/IP headers.

A game that uses the relay must be deterministic: fixed-point integer
maths, one shared random generator seeded by the relay, and nothing in the
game logic depending on frame timing, raster position or the machine.

## The protocol (version 1, M1) [1.6]

`protocol.py` has the encoding. UDP, one message per datagram,
little-endian, the first byte an ASCII letter. Steps are counted from 0 at
START and sent as their low 16 bits; each side takes the nearest step with
those bits.

| | Message | Bytes after the type |
|-|---------|----------------------|
| C64 to relay | `H` HELLO | version (1), name (8, padded with `$00`) |
| | `I` INPUT | next step wanted (2), joystick (1), checksum's step (2, `$FFFF` none), checksum (2) |
| | `B` BYE | |
| relay to C64 | `W` WELCOME | version, slot (0-3), max players |
| | `R` REFUSED | reason: 1 full, 2 version, 3 game running |
| | `L` LOBBY | players present (mask), players needed |
| | `S` START | seed (4), players (mask), step rate (Hz), input delay (steps), your slot |
| | `T` STEPS | first step (2), count (1), players (1), then count x players joystick bytes |
| | `D` DESYNC | step (2), slots whose checksum differs from the majority (mask) |
| | `E` END | reason: 1 relay stopped, 2 round over |

- **Joining:** a C64 sends HELLO until WELCOME (or START) comes. When the
  lobby is ready, the relay sends START, and resends it each tick to a
  player until that player's first INPUT arrives.
- **Joystick byte:** bits 0-4 up, down, left, right, fire; bit 7 is never
  set by a player, so `$FF` (ABSENT) can mean "this player has left".
- **Leaving:** a player silent for `--drop` seconds (3), or one that sends
  BYE, is ABSENT from the next step on. Every machine sees the leave at the
  same step, as part of the step data.
- **Checksums:** a C64 reports the checksum after every 25th step (steps
  0, 25, 50, ...) in each INPUT until the next one. When every player
  present at that step has reported, the relay compares them, and on a
  difference logs it and sends DESYNC.
- **Windows:** a datagram to a player whose socket has gone (a C64 that
  reset) comes back as "port unreachable", Windows reports that on the
  relay's socket, and Python's Windows event loop then stops reading it.
  The relay turns that report off (`SIO_UDP_CONNRESET`); without it, one
  player leaving left the relay deaf to the others (found by the leave
  test).

Versions 2 and 3 (below) changed HELLO, LOBBY, START and added RESULT,
REGISTER and QUERY; the step and checksum messages stay as they are.

## Tested (M1) [1.7]

`test_relay.py` runs the relay and `fakeplayer.py` players (the same
protocol, with a 16-bit stand-in for the game's step) over UDP on one PC at
200 steps a second, with packets dropped both ways and delayed:

| Test | Players, steps | Loss, jitter | Checks |
|------|----------------|--------------|--------|
| two_clean | 2, 1000 | none | every player applied exactly the relay's steps; checksums agree; no desync |
| two_lossy | 2, 1000 | 10 %, 20 ms | the same |
| four_lossy | 4, 1000 | 20 %, 30 ms | the same |
| desync_found | 3, 600 | 5 % | one player changes its state at step 300: DESYNC at step 300 naming slot 1, players told |
| leave | 3, 800 | 5 % | one player stops at step 300: ABSENT from one step on for good, the others stay in step |

Also run as separate processes at the real 25 steps a second (relay and two
`fakeplayer.py`, 10 % loss, 250 steps): both applied all 250 steps with
the same checksum, and the relay's log showed neither more than 4 steps
behind.

## Online play (design, 2026-12-08) [6]

The relay is on the internet; a match is one round; a name is protected by
a token saved on disk; players meet by QUICK MATCH or a group code.

### The host [6.1]

The relay runs in a VM on the user's PC, reached from the internet through
a port forward on the router (UDP 6465 to the VM). It has a name of its
own, `arena.nebulasleuth.com`, a CNAME for the network's Dyn dynamic host
so it follows the address, and the games carry that name, not an address:
OPEN_UDP takes a name and the Ultimate looks it up each time a game
connects. To move the relay later (a cloud VM, another machine), copy the
relay and its statistics database there and point that one DNS record at
the new address: no disk changes. In the VM the relay runs as a service,
Python 3, one process for every lobby and game; statistics in SQLite
beside it. UDP from a player behind a home router works without forwarding
on the player's side: the C64 sends first and the replies come back the
same way.

### Names and tokens [6.2]

A name is 1-8 characters, A-Z, 0-9 and "-". The first time a name is used
the C64 asks the server to register it; the server answers with an 8-byte
random token (or "taken"). The game saves name and token on its own disk
and sends both in every HELLO after; the server keeps a hash of the token,
never the token. A player without a saved token plays as a guest, and no
statistics are kept. No other personal data.

### Finding a match [6.3]

- QUICK MATCH: the first public lobby that has room and has not started,
  else a new one.
- JOIN GROUP: a 4-character code; the first player to use it opens a
  private lobby under it, friends join with the same code.
- In a lobby: WAITING FOR PLAYERS with one; when a second arrives a
  countdown starts for all, more can join up to four; at 0 (or as soon as
  four are in) the game starts. The countdown does not restart for a third
  or fourth player. A player who leaves the lobby frees the place; with
  one player left the countdown stops.
- A player who arrives while a lobby plays gets another lobby.

### The match and its result [6.4]

At the end of a match each C64 sends RESULT. The players are in lockstep
and their checksums have been compared every 25 steps, so the results
agree; the server records a match when the players still in it agree, and
records nothing when they do not (and logs it). A player who leaves during
the match gets the match, not a win.

### Over the internet [6.7]

- Planned: the input delay follows the players: the server measures each
  one's round trip from its INPUTs and sets the delay for the match from
  the slowest, up to 8 steps (320 ms).
- Loss is handled as on a LAN (steps resent until acknowledged).
- The server checks every datagram's size and fields, limits datagrams per
  address, accepts names only from the allowed characters, and drops
  lobbies and games that go silent.

## M4: the lobby server (protocol version 2) [6.8, 6.9]

`relay.py` is the lobby server: lobbies keyed by group ("" public), the
countdown from the second player (not restarted by a third or fourth; four
start at once; under two it stops), and each match a `Game` (the lockstep
above) on the same socket. A match ends when the players' RESULTs agree
(END 2), when they differ (END 3, logged), after the game's longest match
(END 4), or when everyone has left. Then the players' next HELLO takes
them to a lobby. A server log (`logs/arena-<time>-server.log`) and per
game a log and replay (`logs/arena-<time>-g<n>.log/.replay`: JSON lines of
joins, start, leaves, desyncs and per-player packet counts; the replay
holds the START values, then each step's row in hex).

`fakeplayer.py`: group, RESULT at a step, several matches.
`test_relay.py`: the five lockstep tests through a lobby, and countdown,
groups, lobby_leave, result_ends, rejoin, late_joiner.

## M5: names, statistics, more than one game (protocol version 3) [6.10]

- HELLO is "H", version, a 4-character game code ("ARNA" for the arena),
  NAME (8), GROUP (4) and TOKEN (8). RESULT carries the step, the winner
  (255 for a draw, recorded with no win) and two counts per player (for
  the arena kills and deaths). New: REGISTER "N" NAME, answered with KEY
  "K" status (0 ok, 1 taken, 2 bad name) and token; QUERY "Q" game, page,
  NAME, answered with PAGE "P" page, total, count, rows of 18 bytes and
  the asker's own row. REFUSED 5 is a taken name, 6 an unknown game.
- The relay hosts any game listed in `games.json`: player count, step
  rate, input delay, countdown, longest match, the names of its two counts
  and how its leaderboard ranks (the arena: wins, then kills, then fewest
  deaths). Lobbies are keyed by game and group, so games never meet. A
  game qualifies if it plays in lockstep with one input byte per player
  per step. The command-line `--countdown`, `--rate` and `--delay`
  override every game's setting (tests).
- `stats.py`: SQLite (`--db`, default `arena.db` beside the relay, not in
  git). A name is registered once, for all games, and gets a random 8-byte
  token; the server keeps its SHA-256. A HELLO with a registered name and
  without its token is refused; a name nobody registered plays as a guest
  and is not recorded. Each agreed match is recorded for its registered
  players: the two counts, the win, the steps played.
  `python stats.py board [GAME] [PAGE]`, `show NAME`, `register NAME`.
- Tests: stats, taken, two_games, unknown_game, draw.

## RENAME, X-Racer, a lobby rejoin (2026-12-12) [6.10.1]

- RENAME: a new name renames the profile when the new name is free,
  instead of registering a second one. On the wire it is REGISTER "N"
  with 24 bytes: new NAME (8), old NAME (8), the old name's token (8);
  the 8-byte form is still a plain REGISTER. The relay answers:
  - the token already the new name's: KEY 0 with it (a repeat whose KEY
    was lost; answered before the one-a-second limit);
  - the token the old name's, the new name taken: KEY 1;
  - the token the old name's, the new name free: the player and its
    results take the new name in one transaction, KEY 0 with the same
    token (its hash is unchanged), logged as event=rename;
  - the old name not registered, or not this token's: a plain REGISTER of
    the new name; a bad new name: KEY 2.
  `matches.detail` (the JSON of who played) keeps the old name. A match
  that ends after its player renamed is recorded under the old name.
- `games.json`: "RACR", X-Racer, 2-4 players, 25 steps a second, input
  delay 1, a 10 s countdown, up to 6 minutes. Its counts are POINTS
  (10/6/4/3 by place) and PODIUMS; the board ranks by points, then wins,
  then fewest matches.
- Fixed: a lobby player dropped as silent stayed in the relay's address
  table, so its next HELLO crashed the handler and it could never join
  again from that address. A player who leaves a lobby for any reason now
  leaves the table too.
- Tests rename and lobby_rejoin (lobby_rejoin fails without the fix);
  18 of 18 pass.

## Hardening for an open relay (planned, M7) [6.11]

Anyone may use the relay: no sign-up beyond a name, no allow-list. What
it must stop, most important first.

1. Being used against others (reflection). UDP's sender address can be
   forged, so a request sent "from" a victim makes the relay answer the
   victim. Today the answers are larger than the requests and repeat:
   QUERY is 14 bytes and its PAGE 203 (14 times); a HELLO (26) gets a
   WELCOME and a 40-byte LOBBY every second until the address goes
   silent; two forged HELLOs from one victim's ports even start a game
   that streams STEPS at 25 a second until the drop (3 s). The fix is an
   address check before anything larger than the request: to a new
   address the relay answers only a short CHALLENGE "C" with a cookie
   (8 bytes, a keyed hash of the address and the minute, so the relay
   stores nothing); the C64 repeats its request with the cookie, and
   from then on the address counts as checked until it goes silent.
   Every answer to an unchecked address is no larger than its request.
   Costs the C64 one round trip when it joins; protocol version 4.
2. Floods. Per address: datagrams a second (a player sends about 27:
   INPUT at 25/s plus RESULT and HELLO), one player slot (another HELLO
   from the same address and port replaces it; from other ports of the
   same IP at most 4, for a household behind one router), one REGISTER a
   minute and 5 a day, one QUERY a second. Totals: players, lobbies and
   games capped (say 256, 64, 64) so memory stays bounded; past them
   REFUSED 1 (full). Every field checked; datagrams of the wrong size or
   with bad fields dropped silently (no answer to junk), and a fuzz test
   that sends random and truncated datagrams of each type.
3. Names. The allowed characters only (already); a list of refused words;
   a name nobody has played with for a year is released; an admin
   command (`stats.py`) to rename, delete or ban a name, and a ban list of
   addresses the relay reads at start and on a signal.
4. Statistics. A result is recorded only when every player sends the same
   one, so one player alone cannot lie. What remains is one person with
   two names playing each other to farm wins. Against it: a match counts
   for the leaderboard only if it ran at least a minute and someone
   scored; at most 5 ranked matches a day between the same two names; the
   leaderboard lists names with at least 10 matches. The relay keeps every
   match's inputs (the replay), so a suspect result can be replayed in
   VICE and checked.
5. The host. The DNS name leads to this house's connection, so the real
   exposure is someone flooding it, which nothing on the relay can stop.
   Forward only UDP 6465 and only to the VM; the relay runs as an
   ordinary user with nothing else of the VM reachable from outside; the
   database is backed up nightly. If floods come, move the VM to a cloud
   server (only the CNAME changes, the games keep their name).
6. Tokens travel unencrypted, so someone on the same network path could
   copy one. Accepted for a hobby game; the admin command can issue a new
   token for a name.

Done when: a test for each limit and for the address check (a forged
request never gets more bytes back than it sent), the fuzz test, and an
hour of fake players with abusive patterns against the relay with its
memory flat.
