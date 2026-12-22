# The relay: design, protocol and deployment

> Design history. The message tables below are the first protocol; the
> current one (version 5: per-game input of 1, 2 or 4 bytes, the STEPS row
> length in its header, REQUEST versions 4 and 5) is `docs/guide.md`.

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
- The relay never waits for the disk (2026-12-21). A commit took up to
  125 ms in a load test, and every game stood still for it. Now the relay's
  thread only reads; every change (a new name, a rename, a reset, a match,
  that a name was seen) goes to a writer thread with a connection of its
  own, and the file is in WAL mode, so a read never waits for a commit.
  The changes that wait together are one transaction, so a burst of joins
  is one wait for the disk, not one each. REGISTER, RENAME and RESET are
  answered once their change is on the disk, as before; a change that
  fails is logged (`stats_error`) and not answered, and the C64 asks
  again. The web pages' changes (a rename, a reset, the admin's) wait for
  the writer: they are rare. While the relay runs, `arena.db-wal` and
  `arena.db-shm` lie beside `arena.db` and belong to it; closed, it is the
  one file again. A database in memory (the tests') has no thread.
- Tests: stats, taken, two_games, unknown_game, draw, stats_writer.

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

## Registration of third-party games (2026-12-12) [6.12]

The relay is open to other people's games, but a game has to be
registered first. Decided with the user on 2026-12-12: a request message
and local approval, pending games may test in private groups, and no
protocol version bump.

- **Asking.** A game (or its developer's PC) sends REQUEST "G": version
  (1), GAME (4), title (16, printable ASCII, padded with `$00`), fewest
  and most players (1 each, 2-4), step rate (1, 1-50 Hz), input delay (1,
  0-8 steps), from version 5 the input size (1: 1, 2 or 4 bytes), COOKIE
  (8, see 6.13): 33 bytes after the type (34 in version 5).
  The relay answers STATUS "A": GAME
  (4), status (1): 0 registered, 1 pending, 2 denied, 3 bad request (a
  code not 4 of upper-case A-Z 0-9, or settings out of range), 4 too many
  pending requests (100 in all, 3 from one address). A REQUEST of another
  version gets REFUSED 2, whatever its length. One REQUEST a second from
  an IP address, whatever its port (and one with a cookie); repeats are
  dropped, so the asker resends until an answer comes.
- **The address check (6.13).** A new code is stored only with a valid
  cookie: a REQUEST for a code the registry does not have, with usable
  settings and no valid cookie, gets CHALLENGE, and the asker sends it
  again with the cookie and gets its STATUS. A forged sender never sees
  the cookie, so it cannot store codes in another's name or fill the
  pending list from addresses it does not own. REQUESTs for codes the
  registry has, and bad ones, are answered at once (STATUS 6 bytes,
  smaller than the 34-byte REQUEST).
- **The first request for a code wins.** A REQUEST for a code the registry
  has already answers that code's state and changes nothing; only the
  operator changes a pending game's settings (at approve). The credential
  is the code itself: a C64 program cannot keep a secret key, so none is
  issued.
- **Pending.** A pending game may play in private lobbies (HELLO with a
  GROUP code), with the settings it asked for and the defaults for the
  rest (countdown 20 s, at most 10 minutes, counts SCORE and OTHER, ranked
  by wins, score, fewest other). A quick-match HELLO for it, and a QUERY,
  get the new REFUSED 7 (awaits approval). Its matches are not recorded
  (logged as event=unrecorded), even for registered names, so nothing is
  on a leaderboard before approval. Whether a match is recorded is decided
  when its lobby opens, with the settings it plays by: a lobby opened
  while pending stays unrecorded after an approval. A waiting lobby of a
  game that is denied or removed closes, and its players get REFUSED 6; a
  match of a game denied while it plays is not recorded.
- **Approving.** On the relay's machine, `python registry.py` (no network
  admin endpoint): `list [pending|approved|denied]`, `show CODE`,
  `approve CODE [settings]` (the settings flags change any value first:
  `--title --players MIN MAX --rate --delay --countdown --max-minutes
  --score --other --rank=KEY,KEY`; the rank with "=", as in
  `--rank=score,wins,-matches`), `deny CODE`, `remove CODE` (the code is
  free to request again) and `add CODE --title T --players MIN MAX --rate
  HZ --delay STEPS [settings]` (approved at once, for a request that came
  by forum or mail). An approved game is a game
  like those in `games.json`: quick match, statistics, a leaderboard. A
  denied code is refused like an unknown one (REFUSED 6) and its REQUESTs
  answer 2. The codes in `games.json` (ARNA, RACR) are the operator's own:
  their REQUESTs answer 0, and `approve` and `add` refuse them.
- **The store.** `registry.db` (SQLite, `--registry`, beside the relay by
  default, not in git): one row a code with its status, its settings in
  `games.json`'s form, when it was requested and decided, and where from
  (`udp <address>` or `operator`). The relay reads the approved and pending
  games from it every `--refresh` seconds (2), at start, and whenever a
  REQUEST shows that its copy is out of date, so `registry.py` works
  while the relay runs; a new request is in effect at once. The relay's
  games are `games.json`'s plus the approved ones; `games.json` wins a
  clash (logged once as event=registry_clash: `registry.py --games` may
  name another file). The file is in WAL mode, so reading never waits for
  a writer; the relay waits at most 0.2 s for a write lock. A registry it
  cannot read (locked, damaged) is logged as event=registry_error and the
  relay keeps the games it had; a REQUEST it cannot store gets no answer
  (the asker repeats it). `stats.py` reads the approved games too
  (`--registry`), so its boards match the relay's.
- **Protocol version.** Stays 3. REQUEST is a new message that shipped
  games never send, and REFUSED 7 goes only to a HELLO or QUERY for a
  pending code, which ARNA and RACR never are, so Arena and X-Racer see no
  change. A new game is written against version 3 with REQUEST, STATUS
  and REFUSED 7.
- Tests request, pending_play (fails if a pending game gets quick match
  or is recorded), approve (every `registry.py` command on the registry
  file of a running relay, QUERY and `stats.py` on the approved game),
  request_limits (one a second per IP, 3 pending per address, the askers
  forgotten), lobby_change (a lobby of a denied game closes; one opened
  while pending stays unrecorded) and registry_broken (a game plays on
  while the registry cannot be read), challenge (no code stored without a
  valid cookie: none, another address's, or an old one). A mirrored review
  (2026-12-12) found the `--rank` and `add` command-line bugs, the
  unhandled registry errors and the per-port limit, fixed here; 25 of 25
  pass (27 of 27 with protocol 4, 6.13).

## Protocol version 4: the address check (2026-12-12) [6.13]

Item 1 of 6.11, built. UDP's sender address can be forged, so until now
a request sent "from" a victim made the relay answer the victim with
more than was sent (a 14-byte QUERY drew a 203-byte PAGE; a HELLO drew a
WELCOME, then a LOBBY every half second; two forged HELLOs started a
game that streamed STEPS), and it could register names, join lobbies or
store games in another's name.

- **Wire.** HELLO, REGISTER (and RENAME), QUERY and REQUEST end with
  COOKIE (8 bytes; `$00`s for none). New: CHALLENGE "C" COOKIE (9 bytes,
  smaller than every request: HELLO 34, REGISTER 17, RENAME 33, QUERY 22,
  REQUEST 34). HELLO and REQUEST carry version 4; REGISTER and QUERY
  have no version byte, so their length says it (REGISTER 9/25 bytes
  version 3, 17/33 version 4; QUERY 14 and 22). Nothing else changed:
  INPUT, RESULT and BYE are only taken from players in a lobby or game,
  and WELCOME answers with the HELLO's version.
- **The check.** A HELLO that would join a lobby, a REGISTER, a RENAME, a
  QUERY, and a REQUEST that would store a new code, are served only with
  a valid cookie. Anything else gets CHALLENGE, and nothing is done. A
  player already in a lobby or game is not checked again (its HELLOs are
  its keep-alive). The client keeps the latest cookie, sends it in each
  request, and takes a new one whenever a CHALLENGE comes; the first
  request of a session costs one round trip.
- **The cookie.** HMAC-SHA256 of the IP address and the minute, keyed
  with 16 random bytes made at each start, its first 8 bytes. The relay
  stores nothing; a cookie is good in its minute and the next (one to
  two minutes), from the IP address it was made for (any port, so a
  household behind one router shares it). A restart makes every cookie
  invalid: the next request gets a CHALLENGE and goes on.
- **Version 3, for now.** Arena and X-Racer send version 3 until their
  next release. The relay serves version 3 unchecked as before (with
  3's reflection exposure) unless it runs with `--v4-only`, which answers
  every version 3 HELLO, REGISTER, RENAME and QUERY with REFUSED 2. Turn
  `--v4-only` on once both games ship version 4, and before the hosted
  relay is announced. REQUEST is version 4 only.
- **For the games.** `relaynotes.md` in the Arena and X-Racer repos (and
  VEXAR's, for when it joins) says what each must change.
  `python fakeplayer.py --version 3` speaks the old protocol, for tests.
- Tests address_check (no cookie, another address's, or an old one:
  CHALLENGE only and nothing done; with the cookie each is served; a
  lobby player is challenged once) and v3 (version 3 plays, registers
  and queries; `--v4-only` refuses it). All the other tests speak
  version 4.

## Hardening for an open relay (planned, M7) [6.11]

Anyone may use the relay with a registered game (6.12): no sign-up
beyond a name for players. What it must stop, most important first.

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
   Built: 6.13.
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
