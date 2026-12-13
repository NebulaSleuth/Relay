#!/bin/sh
# Installs or updates the relay on the VM. Run as root from the folder
# push.ps1 copied: sudo sh ~/relay-push/install.sh
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)

id relay >/dev/null 2>&1 || useradd --system --home-dir /var/lib/relay \
    --no-create-home --shell /usr/sbin/nologin relay

install -d -m 0755 /opt/relay
for f in protocol.py relay.py registry.py stats.py games.json VERSION; do
    install -m 0644 "$SRC/$f" /opt/relay/
done
python3 -B -c 'import json,sys; json.load(open(sys.argv[1]))' /opt/relay/games.json

install -m 0644 "$SRC/relay.service" "$SRC/relay-backup.service" \
    "$SRC/relay-backup.timer" /etc/systemd/system/
install -m 0644 "$SRC/relay.tmpfiles" /etc/tmpfiles.d/relay.conf
install -m 0755 "$SRC/relay-registry" "$SRC/relay-stats" /usr/local/bin/
install -m 0755 "$SRC/relay-backup" /usr/local/sbin/
[ -e /etc/default/relay ] || install -m 0644 "$SRC/relay.default" /etc/default/relay

systemd-tmpfiles --create /etc/tmpfiles.d/relay.conf
systemctl daemon-reload
systemctl enable --quiet relay.service relay-backup.timer
systemctl restart relay.service
systemctl start relay-backup.timer
sleep 2
systemctl is-active --quiet relay.service || {
    journalctl -u relay.service -n 30 --no-pager
    exit 1
}
echo "relay $(cat /opt/relay/VERSION) is running"
