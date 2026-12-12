# Relay handoff: registration, public docs, hosted relay

Written 2026-12-12 for whoever picks this up. A session started this work
inside the VIC-X repo, where the relay used to live (`arena/` on branch
`claude/arena`). The relay then moved to this repo, and that session was
left waiting on the questions below with no code written. Start here.

Read first: [README.md](README.md) (what the relay is, how to run and
test it) and [docs/relay.md](docs/relay.md) (the design, the protocol,
the host plan, and the planned hardening in section 6.11).

## The task, as the user gave it

The user wants to open the relay to third-party games.

1. **Registration.** A game has to request registration before it can use
   the relay. Design and build the flow: how a game asks, how the
   operator approves it, what the game presents afterwards, and how the
   relay refuses unregistered games. Fit it to how the relay already
   works. Ask the user before changing the wire protocol that shipped
   games (Arena `ARNA`, X-Racer `RACR`) depend on.
2. **Public documentation** for an open forum. A self-contained guide for
   outside developers: what the relay is, the protocol and message
   formats, how to request registration, how to connect to the hosted
   relay at `arena.nebulasleuth.com` on UDP port 6465, limits and
   etiquette, and examples. Keep it in this repo (for example
   `docs/guide.md`). It must contain no secrets, admin commands or
   endpoints, internal addresses or personal details. `docs/relay.md` is
   internal: it has the home-network and port-forward details, so the
   guide must be written fresh, not copied from it.
3. **Deployment.** The relay will run in a VM reached as
   `arena.nebulasleuth.com` (a CNAME for the user's Dyn host) on its
   default port. Add deploy notes or scripts: a service unit, the
   firewall/port, the paths for `games.json`, the registration store and
   `arena.db`, and backups. Don't touch the VM, DNS, router or NAS
   without asking the user first.

Done when registration is implemented and tested, the public guide is
written, and the deploy notes are in the repo.

## Where it stands

- **Code:** nothing has been written for this task yet. The last code
  change is `30bf39d` (X-Racer's `RACR` entry in `games.json`, `RENAME`,
  the lobby rejoin fix), which was the VIC-X worktree's uncommitted work.
  `python test_relay.py` passes 18 of 18.
- **Already true today:** the relay refuses any GAME code not in
  `games.json` with `REFUSED 6` (no such game). Every game's settings
  (players, rate, delay, countdown, scoring) come from `games.json`.
  Default port: UDP 6465 (`relay.py --port`).
- **Runtime files:** `arena.db` (players, tokens, statistics) and `logs/`
  in this folder came from the old VIC-X worktree. git ignores both.
  `arena.db` holds real tokens: never commit or publish it.

## Open decisions (ask the user; nothing is decided yet)

The previous session asked these, with its recommendation first. The
user had not answered when the relay moved. (Its first question, where to
build, is settled: here.)

1. **How a third-party game gets registered.** Arena and X-Racer keep
   working unchanged in every option.
   - *Request message and approval (recommended):* a new optional
     `G` REQUEST datagram (code, title, players, rate) puts the game in
     a pending list. The operator approves or denies it with a local
     command on the VM (no network admin endpoint). A pending game is
     refused with a new `REFUSED 7` (awaiting approval). The credential
     is the approved 4-character GAME code.
   - *Forum or email request only:* no new wire message. Developers ask
     on the forum and the operator adds the code with a command. Unknown
     codes keep getting `REFUSED 6`.
   - *Code plus a secret game key:* approval also issues an 8-byte key
     that new games send in HELLO. It's weak (a key in a C64 program
     isn't secret) and adds a new HELLO form. ARNA and RACR would be
     exempt.
2. **Whether a pending game can test on the hosted relay.**
   - *Private groups, nothing recorded (recommended):* a pending game may
     play in private lobbies (a GROUP code) with no statistics, so
     developers can test before approval.
   - *Refused until approved:* developers test against their own relay.
3. **Protocol version.** A new message or refusal code changes the wire
   protocol. Check with the user whether it bumps the version (Arena and
   X-Racer send version 3), and how old clients treat an unknown REFUSED
   reason.

## Related work to keep in view

- **Hardening (docs/relay.md 6.11, planned M7):** the address check with a
  cookie against reflection, flood limits, name rules and bans, and
  statistics sanity. An open, publicly documented relay makes these more
  urgent. Ask the user whether they come before or with registration.
- **Clients:** the C64 side is in the game repos, not here:
  Arena's `src/arena_core.inc` (github.com/NebulaSleuth/Arena) and
  X-Racer's copy in `src/racer.s` (github.com/NebulaSleuth/X-Racer).
  VEXAR plans to join later. A protocol change needs matching client
  changes there.
- **Defaults in the games:** `ARENA_RELAY` and `RACER_RELAY` in those
  games' build.py still default to a LAN address. For the hosted relay
  they should become `arena.nebulasleuth.com:6465`. Ask before changing
  them.

## How to work here

- Branch `main`, private repo github.com/NebulaSleuth/Relay. Ask the user
  before pushing or opening a PR, and before publishing anything (forum
  posts, making a repo public).
- The user's standard review is `/dev:mirrored-review` on the change
  before it's pushed.
- Tests: `python test_relay.py`; `fakeplayer.py` stands in for C64
  players. Add tests for every new message and refusal.
- Line endings: `.gitattributes` is `* -text`; keep each file's endings
  as they are.
