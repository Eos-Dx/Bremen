#!/usr/bin/env bash
# Explicit host upgrade, AFTER reviewed merge and passing CI. No deployment,
# Nginx mutation, timer enablement, application restart, or Git mutation.
set -euo pipefail
umask 077
[[ $EUID == 0 ]] || { echo 'Run with sudo on Lightsail'; exit 1; }
[[ $# == 5 && $1 == --install && $2 == --source && $4 == --manifest-sha256 && $5 =~ ^[0-9a-f]{64}$ ]] || {
  echo 'Usage: verified root-owned installer --install --source DIR --manifest-sha256 SHA256'; exit 2;
}
SOURCE=$3
MANIFEST_PIN=$5
SELF=$(realpath -- "${BASH_SOURCE[0]}")
[[ $(stat -c '%u:%a' "$SELF") == 0:700 && $(stat -c '%u:%a' "$(dirname -- "$SELF")") == 0:700 ]] || {
  echo 'Run an independently verified root-owned 0700 installer from a private root-owned 0700 directory'; exit 1;
}
STAGE=$(mktemp -d /run/bremen-cd-portal-install.XXXXXXXX)
trap 'rm -rf -- "$STAGE"' EXIT
python3 -I - "$SOURCE" "$STAGE" "$MANIFEST_PIN" "$SELF" <<'VERIFY_PAYLOAD'
import hashlib
import os
import re
import stat
import sys
from pathlib import Path

source, stage, pin, installer = sys.argv[1:]
source, stage, installer = Path(source), Path(stage), Path(installer)
expected = {
    'install-portal.sh', 'controller.py', 'portal_history.py', 'portal_worker.py',
    'portal/web.py', 'portal/index.html', 'portal/app.js', 'portal/style.css',
    'portal/bremen-cd-portal.service', 'portal/bremen-cd-portal.sudoers',
    'portal/bremen-cd-events.socket', 'portal/bremen-cd-events.service',
}

def require(ok, message):
    if not ok:
        raise SystemExit('PAYLOAD BLOCKED: ' + message)

# Open each relative path under the source directory without following any
# symlink, including intermediate directories. Hash the exact copied bytes.
def read_relative(directory, relative):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory, flags)
    try:
        parts = relative.split('/')
        for part in parts[:-1]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        item = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(item, 'rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_size <= 262144, 'not a bounded regular file: ' + relative)
            data = stream.read(262145)
            require(len(data) <= 262144, 'file too large: ' + relative)
            return data
    finally:
        os.close(fd)

manifest = read_relative(source, 'PORTAL_PAYLOAD.sha256')
require(hashlib.sha256(manifest).hexdigest() == pin, 'manifest digest differs from independently supplied pin')
entries = {}
for line in manifest.decode('ascii').splitlines():
    match = re.fullmatch(r'([0-9a-f]{64})  ([a-zA-Z0-9_./-]+)', line)
    require(match is not None, 'invalid manifest entry')
    digest, relative = match.groups()
    require(relative in expected and relative not in entries, 'unexpected or duplicate path')
    entries[relative] = digest
require(set(entries) == expected, 'incomplete manifest')
require(hashlib.sha256(installer.read_bytes()).hexdigest() == entries['install-portal.sh'], 'executing installer differs from pinned payload')
for relative, digest in sorted(entries.items()):
    data = read_relative(source, relative)
    require(hashlib.sha256(data).hexdigest() == digest, 'digest mismatch: ' + relative)
    dest = stage / relative
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with dest.open('xb') as stream:
        stream.write(data)
    dest.chmod(0o600)
print('PINNED PAYLOAD: PASS (12 exact files; private verified copy)')
VERIFY_PAYLOAD
HERE=$STAGE
for cmd in python3 docker systemctl systemd-run sudo visudo ss curl flock useradd id install sha256sum; do
  command -v "$cmd" >/dev/null || { echo "Missing command: $cmd"; exit 1; }
done
ROOT=/opt/bremen-cd
WEB=/opt/bremen-cd-portal
CONF=/etc/bremen/cd
STATE=/var/lib/bremen-cd
UNIT=/etc/systemd/system/bremen-cd-portal.service
RULE=/etc/sudoers.d/bremen-cd-portal
EVENT_SOCKET=/etc/systemd/system/bremen-cd-events.socket
EVENT_SERVICE=/etc/systemd/system/bremen-cd-events.service
BACKUP=$ROOT/controller.py.bak-31e50fc-portal
[[ -d $ROOT && -d $STATE && -s $CONF/origin-ca.pem ]] || { echo 'Existing managed CD and verified origin CA required'; exit 1; }
[[ -f $ROOT/controller.py && ! -L $ROOT/controller.py ]] || { echo 'Missing controller'; exit 1; }
[[ $(sha256sum "$ROOT/controller.py" | cut -d' ' -f1) == 2910e1124db1e32ede1da31aa0796a1b220996a71f0113ef6d812c37fcc3cb42 ]] || { echo 'Installed controller differs from reviewed 31e50fc baseline; stop'; exit 1; }
[[ ! -e $WEB && ! -e $UNIT && ! -e $RULE && ! -e $BACKUP && ! -e $CONF/portal-access-token && ! -e $CONF/portal-auth.sha256 && ! -e $CONF/portal-github-token && ! -e $STATE/portal-events.enabled && ! -e $EVENT_SOCKET && ! -e $EVENT_SERVICE && ! -e /run/bremen-cd-events.sock && ! -e $ROOT/portal_history.py && ! -e $ROOT/portal_worker.py ]] || { echo 'Existing or partial portal install; review recovery in PORTAL.md'; exit 1; }
! id bremen-cd-ui >/dev/null 2>&1 || { echo 'Existing portal user; review first'; exit 1; }
[[ -z $(ss -H -lnt 'sport = :8765') ]] || { echo 'Port 8765 is already occupied'; exit 1; }
if systemctl is-active --quiet bremen-deploy.timer || systemctl is-active --quiet bremen-deploy.service; then
  echo 'Disable timer and wait for current deployment to finish first'; exit 1
fi
exec 9>"$STATE/lock"
flock -n 9 || { echo 'Controller busy'; exit 1; }
export CURL_CA_BUNDLE="$CONF/origin-ca.pem"
python3 -I - "$ROOT" "$HERE" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import controller as c
cfg = c.load(c.CONFIG)
st = c.load(c.STATE)
c.require(not c.TXN.exists(), 'unresolved transaction')
c.require(not cfg['auto_enabled'], 'automatic mode must be disabled for host upgrade')
c.require(c.is_managed(st['active']), 'managed bootstrap must already be complete')
c.proxy_health(cfg, st['active'])
for rel in ('controller.py','portal_history.py','portal_worker.py','portal/web.py'):
    source = Path(sys.argv[2]) / rel
    compile(source.read_bytes(), str(source), 'exec')
print('MANAGED HOST PREFLIGHT: PASS')
PY
visudo -cf "$HERE/portal/bremen-cd-portal.sudoers"
# New root-owned files only. This trap never touches the runtime containers,
# Nginx, config.json, state.json or transaction.json.
installed=0
cleanup() {
  rc=$?
  if (( rc != 0 && installed == 1 )); then
    systemctl disable --now bremen-cd-portal.service >/dev/null 2>&1 || true
    systemctl disable --now bremen-cd-events.socket >/dev/null 2>&1 || true
    systemctl stop bremen-cd-events.service >/dev/null 2>&1 || true
    rm -f "$RULE" "$UNIT" "$EVENT_SOCKET" "$EVENT_SERVICE"
    if [[ -f $BACKUP ]]; then
      install -o root -g root -m 0700 "$BACKUP" "$ROOT/controller.py.recovery"
      mv -f "$ROOT/controller.py.recovery" "$ROOT/controller.py"
    fi
    systemctl daemon-reload || true
    echo 'Portal install failed. Original controller restored if backup was made; retained files require review.' >&2
  fi
  rm -rf -- "$STAGE"
}
trap cleanup EXIT
installed=1
useradd --system --user-group --no-create-home --shell /sbin/nologin bremen-cd-ui
install -d -o root -g root -m 0755 "$WEB"
for f in web.py index.html app.js style.css; do
  install -o root -g root -m 0644 "$HERE/portal/$f" "$WEB/$f"
done
install -o root -g root -m 0700 "$HERE/portal_history.py" "$ROOT/portal_history.py"
install -o root -g root -m 0700 "$HERE/portal_worker.py" "$ROOT/portal_worker.py"
install -o root -g root -m 0700 "$ROOT/controller.py" "$BACKUP"
install -o root -g root -m 0700 "$HERE/controller.py" "$ROOT/controller.py.new"
mv -f "$ROOT/controller.py.new" "$ROOT/controller.py"
python3 -I - "$CONF" <<'PY'
import hashlib, os, secrets, sys
from pathlib import Path
os.umask(0o077)
p = Path(sys.argv[1])
token = secrets.token_urlsafe(32)
with (p/'portal-access-token').open('x') as f:
    f.write(token+'\n')
with (p/'portal-auth.sha256').open('x') as f:
    f.write(hashlib.sha256(token.encode()).hexdigest()+'\n')
PY
# Optional read-only GitHub PAT; never passed on argv, displayed, or embedded.
read -rsp 'GitHub Actions read-only token (Enter to skip): ' gh_token </dev/tty
echo
printf '%s\n' "$gh_token" > "$CONF/portal-github-token"
unset gh_token
chmod 0600 "$CONF/portal-access-token" "$CONF/portal-auth.sha256" "$CONF/portal-github-token"
install -o root -g root -m 0440 "$HERE/portal/bremen-cd-portal.sudoers" "$RULE"
visudo -c
install -o root -g root -m 0644 "$HERE/portal/bremen-cd-portal.service" "$UNIT"
install -o root -g root -m 0644 "$HERE/portal/bremen-cd-events.socket" "$EVENT_SOCKET"
install -o root -g root -m 0644 "$HERE/portal/bremen-cd-events.service" "$EVENT_SERVICE"
# SELinux context restoration if policy is installed.
if command -v restorecon >/dev/null; then
  restorecon -F "$WEB" "$WEB/"* "$ROOT/controller.py" "$ROOT/portal_history.py" "$ROOT/portal_worker.py" "$RULE" "$UNIT" "$EVENT_SOCKET" "$EVENT_SERVICE" "$CONF/portal-access-token" "$CONF/portal-auth.sha256" "$CONF/portal-github-token" || exit 1
fi
systemctl daemon-reload
systemctl enable --now bremen-cd-events.socket
[[ $(stat -c '%u:%a' /run/bremen-cd-events.sock) == 0:600 ]]
python3 -I - "$ROOT" <<'PY'
import sys
sys.path.insert(0,sys.argv[1])
import controller as c
c.log('PORTAL_INSTALLED', c.load(c.STATE)['active']['digest'])
PY
# Installer acceptance only: the producer itself never waits for persistence.
python3 -I - "$ROOT" <<'PYHISTORY'
import sys, time
sys.path.insert(0, sys.argv[1])
import portal_history as h
for _ in range(20):
    try:
        if any(row['event'] == 'PORTAL_INSTALLED' for row in h.recent(h.LEDGER_BASE)):
            break
    except (OSError, h.sqlite3.Error):
        pass
    time.sleep(1)
else:
    raise SystemExit('Event collector did not persist installation event')
print('ISOLATED EVENT COLLECTOR: PASS')
PYHISTORY
systemctl is-active --quiet bremen-cd-events.service
systemctl enable --now bremen-cd-portal.service
for attempt in {1..20}; do
  if curl -q -fsS --noproxy '*' --max-time 2 http://127.0.0.1:8765/ops/cd/ >/dev/null; then break; fi
  sleep 1
done
curl -q -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8765/ops/cd/ >/dev/null
[[ $(curl -q -sS --noproxy '*' --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/ops/cd/api/status) == 401 ]]
# Validate exact sudo policy, no token printed. Snapshot also validates sudo
# and controller imports independent of browser credentials.
sudo -u bremen-cd-ui -n /usr/bin/sudo -n /usr/bin/python3 -I "$ROOT/portal_worker.py" snapshot >/dev/null
if sudo -u bremen-cd-ui -n /usr/bin/sudo -n -l /usr/bin/python3 -I "$ROOT/portal_worker.py" execute continue dummy dummy >/dev/null 2>&1; then
  echo 'Unexpected root execute privilege'; exit 1
fi
# Test the real service's privileged snapshot path, not just the user outside
# systemd. Token never enters argv or stdout.
python3 -I - "$CONF" <<'PYTEST'
import json, sys, time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
secret = (Path(sys.argv[1]) / 'portal-access-token').read_text().strip()
request = Request('http://127.0.0.1:8765/ops/cd/api/status', headers={'Authorization':'Bearer '+secret})
for _ in range(20):
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=3) as r:
            status = json.load(r)['host']
        if status['data'] and status['data']['active']['managed'] and not status['error']:
            break
    except (OSError, ValueError, KeyError):
        pass
    time.sleep(1)
else:
    raise SystemExit('Service cannot read controller snapshot; investigate sudo/systemd policy')
print('PRIVATE AUTHENTICATED STATUS: PASS')
PYTEST
systemctl is-active --quiet bremen-cd-portal.service
installed=0
flock -u 9
exec 9>&-
printf '\nCONTROL ROOM INSTALLED (private; CD timer unchanged).\n'
printf 'From Mac: ssh -N -L 8765:127.0.0.1:8765 -i ~/.ssh/bremen-lightsail ec2-user@$LIGHTSAIL_IP\n'
printf 'Open http://127.0.0.1:8765/ops/cd/\n'
printf 'Retrieve the operator token privately: sudo cat /etc/bremen/cd/portal-access-token\n'
