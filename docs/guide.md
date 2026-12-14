# Putting your C64 game on the relay

A guide for developers who want their networked C64 game to play through
the relay at `arena.nebulasleuth.com`. It covers what the relay does, what
your game must do, every message byte by byte, how to register your game,
and the limits. It describes protocol version 4.

## Contents

1. [What the relay is](#1-what-the-relay-is)
2. [Is your game a fit?](#2-is-your-game-a-fit)
3. [Connecting](#3-connecting)
4. [How the messages are built](#4-how-the-messages-are-built)
5. [The address check](#5-the-address-check)
6. [A session from start to end](#6-a-session-from-start-to-end)
7. [Message reference](#7-message-reference)
8. [Lockstep in detail](#8-lockstep-in-detail)
9. [Names and tokens](#9-names-and-tokens)
10. [Leaderboards](#10-leaderboards)
11. [Registering your game](#11-registering-your-game)
12. [Limits and etiquette](#12-limits-and-etiquette)
13. [Examples](#13-examples)

## 1. What the relay is

The relay is a lobby and lockstep server for networked C64 games. Each C64
talks to it over UDP. On a stock C64 that means an Ultimate cartridge or
board (C64 Ultimate, Ultimate 64, Ultimate-II+) and its command interface.
The C64s never talk to each other directly, and no player has to forward a
port: each C64 sends first, and the replies come back the same way through
the player's router.

The relay provides:

- **Lobbies.** QUICK MATCH puts a player in the first public lobby of the
  game that has room. A 4-character group code opens a private lobby that
  friends join with the same code. When enough players are in, a countdown
  starts, and at its end the match begins.
- **Lockstep, with the relay as the clock.** During a match each C64 sends
  one input byte per step, usually its joystick. At each tick the relay
  makes the next step from every player's latest input, and sends every
  player each step it does not have yet. Every machine runs the same steps
  in the same order, so every machine computes the same game. A slow or
  lossy player never holds up the others: its input simply lands in a later
  step.
- **Desync detection.** Players report a checksum of their game state now
  and then. When the checksums for a step differ, the relay tells everyone
  which players disagree with the majority.
- **Names, statistics and leaderboards.** A player registers a name once,
  and the name is good in every game on the relay. When all players agree
  on a match's result, the relay records it, and each game has a
  leaderboard the C64 can page through. A player without a registered name
  plays as a guest and isn't recorded.

The relay runs nothing of your game. It never sees your game state, only
the input bytes, the checksums and the results.

## 2. Is your game a fit?

Your game can use the relay if all of these hold:

- **2 to 4 players** in a match.
- **One input byte per player per step.** Seven bits are yours: the relay
  clears bit 7 of every input, and the value `$FF` in a step means "this
  player has left". The usual choice is the joystick (bits 0-4 up, down,
  left, right, fire), but the bits can mean anything your game decides.
- **A fixed step rate** of 1 to 50 steps a second. 25 is a good choice for
  an action game on a PAL machine (one step every second frame).
- **A deterministic game.** Given the same start (the seed and the players)
  and the same input bytes, every machine must compute exactly the same
  game. In practice:
  - Integer or fixed-point maths only.
  - One random generator, seeded from the seed in START, and used only by
    the game logic. Don't use the SID's noise register, the CIA timers, the
    raster position or anything else that differs between machines.
  - Nothing in the game logic may depend on frame timing, PAL or NTSC, the
    Ultimate's model, or how late a step arrived. The relay sets the pace,
    so PAL and NTSC machines can play together, but only if the logic
    advances by steps and never by frames.
  - Local-only things (sound, the screen, menus) can do what they like, as
    long as they never feed back into the game state.

A round of a match must end. The relay ends any match that runs past its
longest time (10 minutes unless the operator sets otherwise; see
[section 11](#11-registering-your-game)).

## 3. Connecting

| | |
|-|-|
| Host | `arena.nebulasleuth.com` |
| Port | UDP 6465 |

Use the name, not an address: the name follows the relay if it moves.

On an Ultimate, open a UDP socket with the command interface's network
target ($03), command OPEN_UDP ($08): the port (2 bytes, low byte first),
then the host name, zero-terminated. The Ultimate looks the name up itself.
Then send and receive one datagram per message with the socket's WRITE and
READ commands.

Let players change the relay's address without a new build, for example to
reach a relay on their own network. Arena and X-Racer read an optional text
file `VICX.RLY` from the same place they keep their name. Its first line is
`host:port`, or just `host` for port 6465, and it replaces the built-in
`arena.nebulasleuth.com:6465`. Reading the same file in your game means a
player sets it once for all of these games.

## 4. How the messages are built

- One message per UDP datagram. The first byte is the message type, an
  ASCII letter. Every message has a fixed length (two have a length that
  follows from a count inside them).
- Numbers are unsigned, and those of 2 or 4 bytes are little-endian (low
  byte first), as on the 6502.
- **The relay silently drops any datagram it doesn't understand**: a wrong
  length, an unknown type, a message that makes no sense now (an INPUT
  outside a match). It never answers junk. If you get no answer, check the
  length first.
- Datagrams can be lost, duplicated or arrive out of order. Every exchange
  below is built for that: the client repeats a request until its answer
  comes, and the relay repeats what matters.

These fields appear in several messages:

| Field | Bytes | Contents |
|-------|-------|----------|
| GAME | 4 | your game's code: 4 characters, A-Z and 0-9, upper case |
| NAME | 8 | a player's name: 1-8 characters, A-Z, 0-9 and `-`, upper case, padded with `$00` |
| GROUP | 4 | a private lobby's code: 1-4 characters, A-Z and 0-9, padded with `$00`. All `$00`: quick match |
| TOKEN | 8 | the token of a registered name, from KEY. All `$00`: none (a guest) |
| COOKIE | 8 | the address check's cookie, from CHALLENGE. All `$00`: none yet |
| NAMES | 32 | four NAMEs in slot order, slots 0-3; all `$00` for an empty slot |
| mask | 1 | one bit per slot: bit 0 for slot 0, up to bit 3 for slot 3 |

Text is plain ASCII, not PETSCII: convert on the C64.

## 5. The address check

A UDP sender address can be forged. Without a check, someone could send
requests "from" a victim and have the relay send its answers to the victim.
So before the relay does anything for a new sender, it checks that the
sender can receive at its address.

Four requests carry a COOKIE as their last 8 bytes: HELLO, REGISTER (and
RENAME), QUERY and REQUEST. The relay serves one only when its cookie is
valid. Otherwise it does nothing and answers CHALLENGE, which carries a
fresh cookie. CHALLENGE is 9 bytes, smaller than any request, so a forged
request can never draw a larger answer.

What your client does:

1. Keep one cookie, all `$00` at first.
2. Put it in every HELLO, REGISTER, QUERY and REQUEST.
3. When a CHALLENGE comes, store its cookie and send the same request again
   with it. Do this whenever a CHALLENGE comes, at any point: the cookie
   expires.

The first request of a session costs one extra round trip. A cookie is good
for one to two minutes (the minute it was made and the next one), from the
IP address it was sent to, from any port. So players behind the same router
can share it, and a cookie from a REGISTER also works for the HELLO that
follows. When the relay restarts, every cookie becomes invalid; the next
request just gets a CHALLENGE.

A player already in a lobby or match isn't checked again: the HELLOs it
sends there are its keep-alive. A REQUEST for a code the relay already
knows, or a bad one, is answered at once: only a REQUEST that would store a
new code needs the cookie.

## 6. A session from start to end

The client (C) and the relay (R), in order:

1. *(Once, optional)* **Register a name.** C sends REGISTER with the name.
   R answers KEY with an 8-byte token. Save the name and the token. See
   [section 9](#9-names-and-tokens).
2. **Join.** C sends HELLO with the game, the name, a group (or none for
   quick match) and the token (or none), every half second.
   - R answers CHALLENGE the first time: send HELLO again with the cookie.
   - R answers WELCOME with your slot (0-3), or REFUSED with a reason.
3. **Wait in the lobby.** Keep sending HELLO every half second; it is your
   keep-alive. R sends LOBBY every half second: the players present, their
   names, and the countdown. When the countdown ends, or the lobby is full,
   the match starts.
4. **Start.** R sends START: the seed, the players, the step rate, the
   input delay, your slot and everyone's names. R repeats START until your
   first INPUT arrives, so ignore repeats. Steps count from 0.
5. **Play.** Each step, C sends INPUT: the first step it does not have yet,
   its input byte, and its latest checksum. At each tick R sends STEPS with
   every step from the one you asked for onwards (at most 16 at a time).
   Run the steps in order. If two checksums differ, R sends DESYNC.
6. **The round ends.** When your game sees the round end, C sends RESULT
   together with every INPUT until END comes. R waits up to 3 seconds for
   the RESULTs of the players still in the match, compares them, records the
   match when they agree, and sends END.
7. **Next match.** After END, send HELLO again (with the same group to stay
   with friends) and go back to step 2. To leave, send BYE.

If the relay hears nothing from a player for about 3 seconds, the player
has left: in a lobby its place is freed, and in a match its input becomes
`$FF` from the next step on. BYE leaves at once.

## 7. Message reference

Sizes include the type byte. Offsets count from the type byte at 0.

### From the client

#### `H` HELLO, 34 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `H` |
| 1 | 1 | version: 4 |
| 2 | 4 | GAME |
| 6 | 8 | NAME |
| 14 | 4 | GROUP (all `$00`: quick match) |
| 18 | 8 | TOKEN (all `$00`: a guest) |
| 26 | 8 | COOKIE |

Joins a lobby. Send it every half second until START, as the lobby's
keep-alive too. After a match it asks for a new lobby. Answered with
WELCOME, REFUSED or CHALLENGE. A HELLO from a player already in the lobby
is answered with WELCOME again. During a match a HELLO from a player whose
START was lost brings START again.

#### `I` INPUT, 8 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `I` |
| 1 | 2 | next: the first step you do not hold yet (counting only steps held in order), low 16 bits |
| 3 | 1 | your input byte (bit 7 is ignored) |
| 4 | 2 | checksum step: the step the checksum is for, low 16 bits; `$FFFF` for none |
| 6 | 2 | checksum: of your game state after that step |

Send one each step from START until END. The relay uses your latest input
for the next step it makes. See [section 8](#8-lockstep-in-detail).

#### `F` RESULT, 12 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `F` |
| 1 | 2 | the step the round ended at, low 16 bits |
| 3 | 1 | the winner's slot; `$FF` for a draw (no winner) |
| 4 | 4 | score: one byte per slot, slots 0-3 |
| 8 | 4 | other: one byte per slot, slots 0-3 |

Your game's two counts per player, for example kills and deaths, or points
and podiums. What they mean and which is better is set per game (see
[section 11](#11-registering-your-game)). Send RESULT with every INPUT from
the end of the round until END. Every machine computes the same result, so
every machine sends the same RESULT.

#### `B` BYE, 1 byte

Leaves the lobby or the match at once. Not answered.

#### `N` REGISTER, 17 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `N` |
| 1 | 8 | NAME |
| 9 | 8 | COOKIE |

Asks for a name. Answered with KEY (or CHALLENGE).

#### `N` RENAME, 33 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `N` |
| 1 | 8 | the new NAME |
| 9 | 8 | the old NAME |
| 17 | 8 | the old name's TOKEN |
| 25 | 8 | COOKIE |

Renames a registered name. It has the same type as REGISTER: the length
tells them apart. Answered with KEY (or CHALLENGE). See
[section 9](#9-names-and-tokens).

#### `Q` QUERY, 22 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `Q` |
| 1 | 4 | GAME |
| 5 | 1 | page, from 0 |
| 6 | 8 | NAME: whose own line to include; all `$00` for none |
| 14 | 8 | COOKIE |

Asks for a page of the game's leaderboard. Answered with PAGE, REFUSED or
CHALLENGE.

#### `G` REQUEST, 34 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `G` |
| 1 | 1 | version: 4 |
| 2 | 4 | GAME: the code you ask for |
| 6 | 16 | title: 1-16 printable ASCII characters, padded with `$00` |
| 22 | 1 | fewest players, 2-4 |
| 23 | 1 | most players, from the fewest to 4 |
| 24 | 1 | step rate in Hz, 1-50 |
| 25 | 1 | input delay in steps, 0-8 |
| 26 | 8 | COOKIE |

Asks for your game to be registered. Answered with STATUS, REFUSED or
CHALLENGE. See [section 11](#11-registering-your-game).

### From the relay

#### `C` CHALLENGE, 9 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `C` |
| 1 | 8 | COOKIE |

Send the same request again with this cookie, and keep it for later
requests. See [section 5](#5-the-address-check).

#### `W` WELCOME, 4 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `W` |
| 1 | 1 | version: the one your HELLO sent |
| 2 | 1 | your slot, 0-3 |
| 3 | 1 | the most players the relay supports: 4 |

You are in a lobby. Your slot also comes in START, so a lost WELCOME does
no harm.

#### `R` REFUSED, 2 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `R` |
| 1 | 1 | reason |

| Reason | Meaning |
|--------|---------|
| 1 | *(reserved: lobby full; not sent today)* |
| 2 | this protocol version is not served |
| 3 | *(reserved: match running; not sent today)* |
| 4 | a bad NAME or GROUP |
| 5 | the name is registered and the TOKEN does not fit (or none was sent) |
| 6 | no such game: unknown, denied or removed. Also sent to the players of a waiting lobby when its game is denied or removed |
| 7 | the game awaits approval: it may play only in a private group, and has no leaderboard yet |

#### `L` LOBBY, 40 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `L` |
| 1 | 4 | GROUP (all `$00` for quick match) |
| 5 | 1 | state: 0 waiting for players, 1 counting down |
| 6 | 1 | seconds left in the countdown (0 while waiting) |
| 7 | 1 | the players present (mask) |
| 8 | 32 | NAMES |

Sent every half second while you are in a lobby, and at once when a player
comes or goes. The countdown starts when the game's fewest players are in.
A third or fourth player doesn't restart it. If players leave and fewer
than the fewest remain, it stops. When the lobby is full, the match starts
at once.

#### `S` START, 41 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `S` |
| 1 | 4 | seed: seed your random generator with it |
| 5 | 1 | the players in the match (mask) |
| 6 | 1 | step rate in Hz |
| 7 | 1 | input delay in steps |
| 8 | 1 | your slot |
| 9 | 32 | NAMES |

The match starts at step 0. Repeated until your first INPUT arrives.

#### `T` STEPS, 5 + 4 × count bytes (at most 69)

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `T` |
| 1 | 2 | the first step in this message, low 16 bits |
| 3 | 1 | count: how many steps, 1-16 |
| 4 | 1 | bytes per step: 4 |
| 5 | 4 × count | the steps: for each, one input byte per slot, slots 0-3 |

A slot not in the match, or whose player has left, holds `$FF`.

#### `D` DESYNC, 4 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `D` |
| 1 | 2 | the step, low 16 bits |
| 3 | 1 | the slots whose checksum differed from the majority (mask) |

Your game has a determinism bug. The match goes on; what to do (show it,
stop the round) is up to your game.

#### `E` END, 2 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `E` |
| 1 | 1 | reason |

| Reason | Meaning |
|--------|---------|
| 1 | the relay stopped the match |
| 2 | the round is over and the results agreed |
| 3 | the results differed: nothing recorded |
| 4 | the match ran past the game's longest time |

Sent 10 times over 2 seconds, so ignore repeats. Before END, the relay
spends up to a second sending the last steps to players that are behind.

#### `K` KEY, 10 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `K` |
| 1 | 1 | status: 0 the name is yours, 1 taken, 2 bad name |
| 2 | 8 | TOKEN (status 0) |

#### `P` PAGE, 5 + 18 × (rows + 1) bytes (at most 203)

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `P` |
| 1 | 1 | page |
| 2 | 2 | the number of ranked players |
| 4 | 1 | rows on this page, 0-10 |
| 5 | 18 × rows | the rows |
| | 18 | the asker's own row; its rank is 0 if the name is not on the board, or none was asked for |

A row:

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 2 | rank, from 1 |
| 2 | 8 | NAME |
| 10 | 2 | wins |
| 12 | 2 | score (total) |
| 14 | 2 | other (total) |
| 16 | 2 | matches |

Values over 65535 show as 65535.

#### `A` STATUS, 6 bytes

| Offset | Bytes | Field |
|--------|-------|-------|
| 0 | 1 | `A` |
| 1 | 4 | GAME |
| 5 | 1 | status |

| Status | Meaning |
|--------|---------|
| 0 | registered: the game has everything |
| 1 | pending: it awaits the operator's approval |
| 2 | denied |
| 3 | bad request: a code that isn't 4 upper-case A-Z and 0-9, or settings out of range |
| 4 | too many pending requests: try again later |

## 8. Lockstep in detail

**Step numbers.** Steps count from 0 at START, but messages carry only
their low 16 bits. Turn them back into full numbers by taking the full
number nearest to the one you expect. In Python:

    def unwrap(near, low16):
        d = (low16 - near) & 0xFFFF
        return near + d - 0x10000 if d >= 0x8000 else near + d

On the C64, a 16-bit step counter is enough for most games: at 25 steps a
second it wraps after 43 minutes.

**What "next" means.** In INPUT, `next` is the first step you do not hold,
counting only steps held without a gap. If you hold steps 0-41 and 44,
`next` is 42. The relay's next STEPS starts there, so a lost STEPS costs a
late step and never a hole. A STEPS can overlap steps you already hold:
keep what you have.

**Your input.** The relay takes your latest INPUT's byte for the next step
it makes. A late INPUT just lands in a later step, so you never wait for
your own input to come back before you send the next one. You see your own
input when it arrives in STEPS, like everyone else's. Run your game on the
steps from the relay only, never on your local stick directly: that is what
keeps every machine the same.

**The input delay.** START's input delay is how many steps to collect
before you begin to run them. It is a buffer against jitter. Then run one
step each time one is due, and catch up (run two) when you fall more than
the delay behind. A delay of 1 or 2 suits 25 steps a second.

**Players leaving.** A slot is `$FF` in every step from the one where its
player left. Every machine sees the leave at the same step, so your game
can drop the player's ship, car or whatever, deterministically. The match
goes on as long as one player is left: when the others have gone, your game
decides what happens (for example, the last player wins the round and
sends RESULT).

**Checksums.** Pick steps to check, for example one a second (step 0, 25,
50, ... at 25 steps a second). After running such a step, compute a 16-bit
checksum of your game state and put it, with that step's number, in every
INPUT until the next checked step. When every player still in the match has
reported the same step, the relay compares the checksums. Send `$FFFF` as
the step if your game doesn't check.

**Results.** When the relay has a RESULT from every player still in the
match, it compares them. When it has some but not all, it waits up to 3
seconds from the first and then compares those it has. If they agree, the
match is over (END 2) and recorded. If not, END 3, and nothing is recorded.
A player who left during the match is recorded as having played it, never
as its winner.

**Bandwidth.** At 25 steps a second a player sends 8-byte INPUTs (12-byte
RESULTs at the end) and receives a 9-byte STEPS per tick when nothing is
lost: about 200 and 225 bytes a second, plus UDP and IP headers.

## 9. Names and tokens

A name is 1-8 characters, from A-Z, 0-9 and `-`. A name registered once
works in every game on the relay, with the same token.

- **REGISTER** a name to get its token (KEY 0). Save the name and the token
  on the player's disk, and send both in every HELLO. KEY 1: the name is
  taken. KEY 2: the name is not allowed. Letters are made upper case;
  any character other than A-Z, 0-9 and `-` makes it a bad name. (HELLO is
  more lenient and turns such characters into `-`, but then the name is no
  longer the one that was registered.)
- **The token is the proof.** The relay keeps only a hash of it. A HELLO
  with a registered name and no token, or the wrong one, gets REFUSED 5. A
  name nobody registered plays as a guest: it can play, but its matches are
  not recorded.
- **A lost KEY.** If the KEY to a REGISTER is lost, asking again answers
  KEY 1, because the name is now registered. Repeat a REGISTER only until
  the first KEY arrives, and wait long enough before each repeat (at least
  a second; see below).
- **RENAME** moves a registered name, with its statistics, to a new name.
  Send the new name, the old name and the old name's token.
  - The new name is free: KEY 0 with the same token. The token now belongs
    to the new name.
  - The new name is taken: KEY 1.
  - The token already belongs to the new name (your earlier RENAME worked
    but its KEY was lost): KEY 0 again.
  - The old name is not registered, or the token is not its token: the
    relay treats it as a plain REGISTER of the new name.
- **Tokens travel unencrypted.** They protect a name in a hobby game, not
  an account. Never use a password, or anything else that matters, as a
  token or to make one.

## 10. Leaderboards

QUERY asks for one page (10 rows) of a game's leaderboard, with the
asker's own row if you send its name. Page 0 is the top ten. PAGE's second
field, the number of ranked players, tells you how many pages there are.

A game's ranking is set when it is approved, for example "wins, then
score, then fewest other". Every registered player with a recorded match
in the game is on its board.

A game that awaits approval has no leaderboard: QUERY gets REFUSED 7. An
unknown game gets REFUSED 6.

## 11. Registering your game

A game must be registered before the relay serves it, and its code is how
the relay knows it. Pick a 4-character code (A-Z, 0-9), then ask for it
with REQUEST, from the C64 or from a PC.

**From a PC:** `tools/request.py`, published with this guide, sends the
REQUEST, gets past the CHALLENGE, and prints the answer. It needs Python 3
and nothing else:

    python request.py ABCD --title "My Game" --players 2 4 --rate 25 --delay 2

**What the answer means:**

- **Pending (1).** Your request is stored, and the operator will look at
  it. The first request for a code is the one that counts: asking again
  only reports where it stands, and never changes the settings. Only the
  operator can change them.
- **Registered (0).** Your game is approved. Also the answer for the codes
  already taken by the operator's own games.
- **Denied (2).** HELLOs for the code get REFUSED 6.
- **Bad request (3)** or **too many pending (4)**: see the STATUS table in
  [section 7](#a-status-6-bytes).

**While it is pending,** your game can already be tested:

- Lobbies with a GROUP code work. Quick match gets REFUSED 7.
- It plays with the players, step rate and input delay you asked for, a
  countdown of 20 seconds, and at most 10 minutes a match.
- Nothing is recorded, even for registered names, and QUERY gets REFUSED 7.

**Once approved,** your game gets quick match, recorded results and a
leaderboard. The operator sets these at approval:

- the countdown (1-120 seconds) and the longest match (1-60 minutes);
- the names of your two counts, for the record (1-8 characters each, for
  example KILLS and DEATHS);
- the ranking: an order of wins, score, other and matches, each "most" or
  "fewest".

If you want particular values, ask for them where you found this guide.
Lobbies opened while your game was pending stay unrecorded after the
approval; new ones are recorded.

**Codes already taken:** `ARNA` (Arena) and `RACR` (X-Racer). Don't use
another game's code, not even for testing.

## 12. Limits and etiquette

The relay enforces these:

- **One REQUEST a second** from an IP address, whatever the port (one
  without a cookie and one with it). Faster repeats are dropped.
- **One REGISTER (or RENAME) a second** from an address. Faster repeats
  are dropped.
- **At most 3 pending requests** from one address, and 100 in all.
- **About 3 seconds of silence** and a player has left, in a lobby or a
  match.
- Every datagram is checked for its size and fields. Anything else is
  dropped without an answer.

More limits may come as the relay opens to more games, for example
datagrams a second per address and caps on lobbies. A client that behaves
as this guide describes will stay well inside them.

Please:

- Repeat requests every half second to a second, not faster, and stop when
  the answer comes.
- Send one INPUT per step, and nothing during a match except INPUT,
  RESULT, HELLO (only while START has not come) and BYE.
- Send BYE when the player leaves a lobby or a match on purpose.
- Test with a private GROUP code, not in quick match, where real players
  would meet your test builds.
- Don't fill public lobbies with bots, and don't page through
  leaderboards in a loop.
- Keep your game's code and settings stable once approved. Ask the
  operator for changes.
- The relay is a hobby service with no uptime promise. Show a clear message
  when it does not answer, rather than hanging.

## 13. Examples

### A HELLO, byte by byte

A guest named ALICE asks for quick match in game `TEST`, with no cookie
yet:

    48                         H
    04                         version 4
    54 45 53 54                GAME  "TEST"
    41 4C 49 43 45 00 00 00    NAME  "ALICE"
    00 00 00 00                GROUP quick match
    00 00 00 00 00 00 00 00    TOKEN none: a guest
    00 00 00 00 00 00 00 00    COOKIE none yet

The relay answers `43` and 8 bytes of cookie. Send the same 34 bytes again
with those 8 in the last 8 places, and WELCOME comes back, for example
`57 04 00 04` (version 4, slot 0, at most 4).

### An INPUT and its STEPS

The player holds every step up to `$0131`, presses fire (bit 4), and last
checked step 300 (`$012C`), where its checksum was `$5A3C`:

    49 32 01 10 2C 01 3C 5A

Two players are in slots 0 and 1, and the relay has made steps `$0132`
and `$0133`:

    54 32 01 02 04   00 10 FF FF   08 10 FF FF

Step `$0132`: slot 0 still, slot 1 fire, slots 2 and 3 empty. Step `$0133`:
slot 0 right (bit 3), slot 1 fire.

### A client in Python

The round trip of [section 5](#5-the-address-check), and a guest joining
quick match. It is a sketch of the flow, not a game: a real client goes
on to START and the steps. Put your own game's code in place of `TEST`,
which isn't registered and gets REFUSED 6.

    import socket, time

    COOKIE_AT = -8                                  # the COOKIE is last

    def pad(text, n):
        return text.encode("ascii")[:n].ljust(n, b"\0")

    def hello(game, name, group="", token=bytes(8), cookie=bytes(8)):
        return (b"H" + bytes([4]) + pad(game, 4) + pad(name, 8) + pad(group, 4)
                + token + cookie)

    def ask(sock, msg, want):
        """Send msg every half second until an answer of a type in want
        comes; take a CHALLENGE's cookie and send msg again with it."""
        while True:
            sock.send(msg)
            end = time.monotonic() + 0.5
            while (left := end - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    data = sock.recv(512)
                except (socket.timeout, ConnectionResetError):
                    break
                if data[:1] == b"C" and len(data) == 9:
                    msg = msg[:COOKIE_AT] + data[1:]    # the same request, with the cookie
                    break
                if data[:1] in want:
                    return data

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.connect(("arena.nebulasleuth.com", 6465))
    answer = ask(sock, hello("TEST", "ALICE"), (b"W", b"R"))
    if answer[:1] == b"W":
        print("in the lobby, slot", answer[2])
    else:
        print("refused, reason", answer[1])

After WELCOME, keep sending the same HELLO every half second and read the
LOBBY messages until START comes.
