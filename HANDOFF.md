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

- **Decided (2026-12-12, the user took the recommendations):** a REQUEST
  datagram and local approval; pending games may test in private groups,
  unrecorded; no protocol version bump (stays 3); registration first, the
  hardening (6.11) next, before the hosted relay is announced.
- **Part 1, registration: built, tested, reviewed (`/dev:mirrored-review`;
  its findings fixed) and committed.**
  `registry.py` (the store, `registry.db`, and the operator's command
  line), REQUEST/STATUS and REFUSED 7 in `protocol.py` and `relay.py`,
  tests request, pending_play, approve, request_limits, lobby_change,
  registry_broken and challenge. A new code is stored only after an
  address check (CHALLENGE "C" and a cookie), so forged senders cannot
  fill the pending list; HELLO and QUERY get that check with the
  hardening (6.11, version 4, client changes). The design is
  [docs/relay.md](docs/relay.md) section 6.12.
- **Protocol version 4 (the address check, docs/relay.md 6.13): built
  and tested, not yet committed.** HELLO, REGISTER, QUERY and REQUEST
  carry a cookie, and a new sender gets a CHALLENGE first. The relay
  still serves version 3 until `--v4-only`. `relaynotes.md` in the Arena,
  X-Racer and VEXAR repos tells each game what to change; turn on
  `--v4-only` once Arena and X-Racer ship version 4.
- **Part 3, deployment: done on the LAN.** The VM `relay` is running the
  relay at 192.168.1.200:6465 (a LAN test match passed). Still the user's:
  the router's UDP 6465 forward and the DNS CNAME, then a test from
  outside. The VM's `arena.db` started empty.
  `deploy/README.md`: `deploy/hyperv/new-relay-vm.ps1` (elevated, Ubuntu
  24.04 cloud image, static 192.168.1.200, ufw) then `deploy/push.ps1`
  (tests, scp, `install.sh`: systemd unit, daily backups, `relay-registry`
  and `relay-stats` wrappers). The router forward and DNS are the user's.
- **Part 2, the public guide: written (2026-12-13), not yet published.**
  [docs/guide.md](docs/guide.md), version 4 only, every layout checked
  against `protocol.py`; `tools/request.py` sends a REQUEST from a PC
  (test request_tool). Publish both together; nothing is posted yet.
- **Already true before this work:** the relay refuses any GAME code it
  does not know with `REFUSED 6`. Default port: UDP 6465.
- **Runtime files:** `arena.db` (players, tokens, statistics),
  `registry.db` (game requests) and `logs/` in this folder. git ignores
  them. `arena.db` holds real tokens: never commit or publish it.

## The relay manager, the web site and protocol 5 (2026-12-16 to 19, commit 362dd29)

The user asked for a relay manager that games can include, letting players
manage their ID: rename, reset history, view the registered games and
their high-score tables. While it was being built they added a web
interface doing the same, with login by the player's token.

- **Protocol:** version 4 additions first (no shipped message changed):
  `U` GAMES → `V` LIST (games with a leaderboard, 6 a page),
  `X` RESET → `Z` CLEARED (a name's results removed in one game or all,
  only with its token; shares REGISTER's one-a-second limit). Both
  cookie-checked. `docs/guide.md` sections 7 and 14. Then version 5: a
  game's input is 1, 2 or 4 bytes a player a step (registered with the
  game); HELLO and REQUEST carry the size, START and STEPS tell it.
  Versions 3 and 4 still play 1-byte games as before.
- **C64:** `client/relaymgr.inc` (ca65, `jsr rm::run`, no KERNAL, puts
  back the VIC/CIA/zero page it uses, reads `VICX.RLY`, reads and writes
  `VICX.ID`) and `client/relaymgr.s` → `RELAYMGR.PRG`
  (`python client/build.py`). Tested only in `client/sim6502.py` (test
  `c64_manager`), **not yet on a real Ultimate.**
- **Web:** `web.py`, served by the relay with `--web HOST:PORT` (off by
  default). Login takes the name and token, typed or read from `VICX.ID`
  in the browser (never uploaded). Sessions are in memory, with a CSRF
  check value and 5 failed logins a minute per address. After a web
  rename the player must replace `VICX.ID` (download offered), or the C64
  plays as a guest. Deployed on the VM behind Caddy (HTTPS,
  https://arena.nebulasleuth.com; deploy/README.md), with admin pages and
  the developers' SDK (`sdk/`: ca65, cc65, BASIC).
- **Open:** Arena keeps its name in `ARENA.CFG`, not `VICX.ID`, so a name
  changed in the manager doesn't reach Arena until Arena reads `VICX.ID`
  as X-Racer does. Including the manager in Arena and X-Racer (a menu
  entry) is for those repos; ask first.

## Related work to keep in view

- **Hardening (docs/relay.md 6.11, planned M7):** the address check with a
  cookie against reflection, flood limits, name rules and bans, and
  statistics sanity. An open, publicly documented relay makes these more
  urgent. Decided: after registration, before the relay is announced.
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
