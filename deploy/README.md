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
| `/var/lib/relay/arena.db` | players, tokens and statistics. **Holds real tokens** |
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

## Outside the VM (done by hand)

- **Router:** forward UDP 6465 to 192.168.1.200. Don't forward any other
  port, SSH included.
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

This deletes `arena.db`. Copy it off the VM first if it matters.
