#!/usr/bin/env bash
# Initial host installation only. Does not change production Nginx or containers.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
HERE=$(cd -- "$(dirname -- "$0")" && pwd)
for cmd in python3 docker nginx systemctl aws curl ss runuser; do
  command -v "$cmd" >/dev/null || { echo "Missing command: $cmd"; exit 1; }
done
[[ -s /etc/bremen/teams-webhook ]] || { echo 'Missing existing Teams webhook file'; exit 1; }
[[ $(stat -c '%u:%a' /etc/bremen/teams-webhook) == 0:600 ]] || { echo 'Webhook must be root:0600'; exit 1; }
[[ ! -e /opt/bremen-cd/controller.py && ! -e /etc/bremen/cd/config.json && ! -e /var/lib/bremen-cd/state.json ]] || { echo 'Existing CD installation; do not overwrite'; exit 1; }
install -d -m 700 /opt/bremen-cd /etc/bremen/cd /var/lib/bremen-cd
for f in controller.py portal_history.py notify.py golden.py prepare.py deployment_metrics.py bremen-deploy.sh; do
  install -m 700 "$HERE/$f" "/opt/bremen-cd/$f"
done
install -m 600 "$HERE/config.example.json" /etc/bremen/cd/config.json
install -m 644 "$HERE/bremen-deploy.service" /etc/systemd/system/bremen-deploy.service
install -m 644 "$HERE/bremen-deploy.timer" /etc/systemd/system/bremen-deploy.timer
ln -s /opt/bremen-cd/bremen-deploy.sh /usr/local/sbin/bremen-deploy
systemctl daemon-reload
/usr/local/sbin/bremen-deploy init
printf '\nInstalled in MANUAL mode. Timer NOT enabled. See README.md for bootstrap.\n'
