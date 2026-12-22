# Running the relay on a Hyper-V VM

The live relay is an Ubuntu 24.04 VM on the Hyper-V host, on the LAN at
`192.168.1.200`, reached from outside as `arena.nebulasleuth.com` UDP 6465.

## 1. Create the VM (once)

You need qemu-img, either in WSL Ubuntu (`sudo apt install qemu-utils`) or in
Windows. Then, in an **elevated** PowerShell at the repo root:

    .\deploy\hyperv\new-relay-vm.ps1

The script:

- downloads `noble-server-cloudimg-amd64.img` from cloud-images.ubuntu.com
  and checks it against Ubuntu's `SHA256SUMS`;
- converts it to `relay.vhdx` (20 GB) in the Hyper-V disk folder, `relay\`;
- adds a small `relay-seed.vhdx` (cloud-init, label CIDATA);
- creates a Gen 2 VM `relay` with 2 CPUs, 2 GB of RAM and Secure Boot (UEFI
  CA) on the `Internet` switch. The VM starts with the host and shuts down
  with it;
- has cloud-init set up the guest:
  - a static address of 192.168.1.200/24, gateway .254, DNS 8.8.8.8 and
    1.1.1.1;
  - the admin user `relayadmin` with your `~\.ssh\id_rsa.pub`, with no
    password login and root disabled;
  - package upgrades and unattended-upgrades;
  - the ufw firewall: deny incoming, SSH from 192.168.1.0/24 only, and
    6465/udp from anywhere.

Every value can be changed with a parameter, for example `-Address`, `-Switch`,
`-Memory` or `-SshKey`; see `Get-Help .\deploy\hyperv\new-relay-vm.ps1`. The
script refuses to run if the VM or its disk already exists, or if the address
already answers.

## 2. Install or update the relay

In a normal PowerShell:

    .\deploy\push.ps1

It runs the tests (about 2 minutes; `-SkipTests` skips them) and copies the
relay files and `deploy/vm/*` to the VM. There, `install.sh` installs them
and restarts the relay.

It uses Windows' own `ssh` and `scp`, so a key with a passphrase works through
the Windows ssh-agent service. Git Bash's ssh doesn't use that agent.

**A restart ends the games in progress**, so push when nobody is playing.
`/opt/relay/VERSION` records the commit that was pushed.

## On the VM

| Path | What |
|---|---|
| `/opt/relay/` | the code, `games.json` and `VERSION` (owned by root, read-only to the service) |
| `/var/lib/relay/arena.db` | players, tokens and statistics. **Holds real tokens**. While the relay runs, `arena.db-wal` and `arena.db-shm` beside it are part of it |
| `/var/lib/relay/registry.db` | registered third-party games |
| `/var/log/relay/` | server and per-game logs and replays; kept 30 days |
| `/var/backups/relay/` | daily copies of both databases; kept 14 days |
| `/etc/default/relay` | `RELAY_ARGS`, extra flags (kept across updates) |

The service runs as the `relay` user under systemd. It is sandboxed: the only
places it can write are its data and log folders.

    sudo systemctl status relay
    journalctl -u relay -f
    relay-registry list pending          # registry.py on the live store
    relay-registry approve VXAR
    relay-stats board ARNA               # stats.py on the live databases

Backups run from `relay-backup.timer` (daily at 04:30). They use SQLite's
online backup, so the relay keeps running during them. The copies stay on the
VM, so they don't survive losing the VM's disk. Copying them off the VM (to the
NAS, for example) is not set up yet.

**Protocol 4 only:** once Arena and X-Racer ship protocol 4, set
`RELAY_ARGS="--v4-only"` in `/etc/default/relay` and run
`sudo systemctl restart relay`.

**The web pages, over HTTPS:** https://arena.nebulasleuth.com. Caddy
(installed with `apt install caddy`; `install.sh` keeps `/etc/caddy/Caddyfile`
as `deploy/vm/Caddyfile`) takes TCP 80 and 443, gets and renews the Let's
Encrypt certificate itself, redirects HTTP to HTTPS, refuses `/admin` from
outside private networks, and passes the rest to the relay on
`127.0.0.1:8080`. The relay runs with
`RELAY_ARGS="--web 127.0.0.1:8080 --web-proxy --admin /var/lib/relay/admin.pw"`:
`--web-proxy` takes the visitor's address from Caddy's `X-Forwarded-For`
(rate limits, the admin network check) and marks cookies `Secure`. ufw
allows TCP 80 and 443 from anywhere; the router forwards both to the VM.
A VM made by `deploy/hyperv/new-relay-vm.ps1` has neither yet: once, by hand,
`sudo apt install caddy` and `sudo ufw allow 80/tcp && sudo ufw allow 443/tcp`,
then `push.ps1` (install.sh puts the Caddyfile in place when Caddy is there).
The site also has a games page with each game's logo (the own games' from
`logos/`, made by `tools/make_logos.py`; approved games' from the registry),
a *Register a game* form (with a logo), and *Developers*: `docs/guide.md`
and `request.py`.

**Admin pages:** `/admin` (not linked anywhere): approve, deny or remove
game registrations and their logos; rename, reset, delete a player or give
it a new token, and change the admin password. Set the login on the VM with
`relay-admin-password` (a user name, and the password asked twice; only its
scrypt hash is kept, in `/var/lib/relay/admin.pw`),
then add `--admin /var/lib/relay/admin.pw` to `RELAY_ARGS` and restart. The
pages answer only this machine and private networks (`--admin-from` to
change it), lock out after 5 wrong passwords a minute (20 an hour in all),
and log every login and action. Caddy refuses `/admin` from outside too.

## Outside the VM (done by hand)

- **Router:** forward UDP 6465, and TCP 80 and 443 (the web pages), to
  192.168.1.200. Don't forward any other port, SSH included.
- **DNS:** `arena.nebulasleuth.com` is a CNAME for the Dyn host name, which
  follows the home address.
- **Check from outside the LAN:** run `python fakeplayer.py --relay
  arena.nebulasleuth.com:6465 ...` from another network, for example a phone
  hotspot.
- **Players on this LAN:** the public name only works from inside if the
  router does NAT loopback (hairpin NAT). Test that by running the same
  fakeplayer command from this PC. If it fails, either make the name resolve
  to 192.168.1.200 in local DNS, or put a `VICX.RLY` file holding
  `192.168.1.200` on each C64's SD card or USB stick. Arena and X-Racer
  read that file at start-up, and it overrides their built-in
  `arena.nebulasleuth.com:6465`.

## Starting over

To remove the VM and its disks, run this in an elevated PowerShell:

    Stop-VM relay -TurnOff; Remove-VM relay -Force
    Remove-Item -Recurse "<VirtualHardDiskPath>\relay"

This deletes `arena.db`. Copy it off the VM first if it matters: stop the
relay first (`sudo systemctl stop relay`) or take a copy from
`/var/backups/relay/`, because the file alone can lack the latest changes
while the relay runs.
