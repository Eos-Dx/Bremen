#!/usr/bin/env bash
# Versioned upgrade of an EXISTING host CD controller (install-host.sh is initial install only).
#   sudo upgrade-controller.sh --source DIR --manifest-sha256 SHA256     install the files listed in DIR/controller-files.sha256
#   sudo upgrade-controller.sh --rollback BACKUP_DIR                       restore a backup made by a previous upgrade
# The manifest pin is obtained independently (e.g. `shasum -a 256 controller-files.sha256` from the merged Git revision).
# Holds the controller's own deployment lock for the whole upgrade, so no deployment can start or be running;
# refuses while a deployment transaction exists.  Never touches /etc/bremen/cd (config), state.json, the event
# ledger, systemd units, Nginx, containers or the timer.  Repeatable: an already-installed version is a no-op.
set -euo pipefail
umask 077
P=${BREMEN_CD_UPGRADE_PREFIX:-}          # tests only: run against a scratch tree
[[ -n $P || $EUID == 0 ]] || { echo 'Run with sudo'; exit 1; }
ROOT=$P/opt/bremen-cd
STATE=$P/var/lib/bremen-cd
CONF=$P/etc/bremen/cd/config.json
MANAGED="controller.py portal_history.py portal_worker.py notify.py golden.py prepare.py deployment_metrics.py retention.py rollback_acceptance.py bremen-deploy.sh"

[[ -f $ROOT/controller.py && -f $CONF && -f $STATE/state.json ]] || { echo 'No existing CD installation; use install-host.sh'; exit 1; }

exec 9>>"$STATE/lock"
flock -n 9 || { echo 'Controller lock busy: a deployment is running; retry later'; exit 1; }
[[ ! -e $STATE/transaction.json ]] || { echo 'Deployment transaction exists; resolve it with bremen-deploy first'; exit 1; }

restore() {  # $1 = backup dir; restores every managed file it holds, removes files the backup records as absent
  local bk=$1 f
  for f in $MANAGED; do
    if [[ -f $bk/$f ]]; then install -m 700 "$bk/$f" "$ROOT/.$f.restore" && mv -f "$ROOT/.$f.restore" "$ROOT/$f"
    elif grep -qx "absent $f" "$bk/PREVIOUS" 2>/dev/null; then rm -f "$ROOT/$f"; fi
  done
}

if [[ ${1:-} == --rollback && $# == 2 ]]; then
  [[ -f $2/PREVIOUS && $(realpath -- "$2") == "$(realpath -- "$ROOT")"/backups/* ]] || { echo 'Not an upgrade backup'; exit 1; }
  restore "$2"; echo "ROLLED_BACK $(basename -- "$2")"; exit 0
fi
[[ $# == 4 && $1 == --source && $3 == --manifest-sha256 && $4 =~ ^[0-9a-f]{64}$ ]] || {
  echo 'Usage: upgrade-controller.sh --source DIR --manifest-sha256 SHA256 | --rollback BACKUP_DIR'; exit 2; }
SOURCE=$2 PIN=$4
MAN=$SOURCE/controller-files.sha256
[[ -f $MAN && $(sha256sum "$MAN" | cut -d' ' -f1) == "$PIN" ]] || { echo 'Manifest checksum mismatch'; exit 1; }

STAGE=$(mktemp -d "${TMPDIR:-/tmp}/bremen-cd-upgrade.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT
python3 -I - "$MAN" "$SOURCE" "$STAGE" "$MANAGED" <<'PY'
import hashlib, py_compile, shutil, sys, tempfile
from pathlib import Path
man, source, stage, managed = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), set(sys.argv[4].split())
entries = {}
for line in man.read_text().splitlines():
    digest, name = line.split('  ', 1)
    if name in entries or name not in managed or '/' in name or len(digest) != 64:
        sys.exit(f'invalid manifest entry: {name}')
    entries[name] = digest
if set(entries) != managed:
    sys.exit('manifest does not list exactly the managed controller files')
for name, digest in entries.items():
    data = (source / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        sys.exit(f'checksum mismatch: {name}')
    (stage / name).write_bytes(data)
    if name.endswith('.py'):
        with tempfile.TemporaryDirectory() as tmp:
            py_compile.compile(str(stage / name), cfile=str(Path(tmp) / 'c.pyc'), doraise=True)
PY
bash -n "$STAGE/bremen-deploy.sh"

same=1
for f in $MANAGED; do cmp -s "$STAGE/$f" "$ROOT/$f" || same=0; done
if [[ $same == 1 ]]; then echo "ALREADY_INSTALLED ${PIN:0:12}"; exit 0; fi

BK=$ROOT/backups/$(date -u +%Y%m%dT%H%M%SZ)-${PIN:0:12}
install -d -m 700 "$BK"
: > "$BK/PREVIOUS"
for f in $MANAGED; do
  if [[ -f $ROOT/$f ]]; then cp -p "$ROOT/$f" "$BK/$f"; echo "$(sha256sum "$ROOT/$f" | cut -d' ' -f1) $f" >> "$BK/PREVIOUS"
  else echo "absent $f" >> "$BK/PREVIOUS"; fi
done

rollback() { echo 'Upgrade failed; restoring previous controller files' >&2; restore "$BK"; }
trap 'rollback; rm -rf "$STAGE"' ERR
for f in $MANAGED; do install -m 700 "$STAGE/$f" "$ROOT/.$f.new"; mv -f "$ROOT/.$f.new" "$ROOT/$f"; done
for f in $MANAGED; do cmp -s "$STAGE/$f" "$ROOT/$f"; done   # post-install verification (ERR -> rollback)
trap - ERR
printf '%s %s\n' "$PIN" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$STATE/controller-versions"
echo "UPGRADED ${PIN:0:12} backup=$BK"
