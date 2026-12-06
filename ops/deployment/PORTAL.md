# Bremen CI/CD Control Room

Implementation candidate, OPS-CD-01 extension. It is a private operational console, not a clinical feature, a second scheduler, or a substitute for the deployment controller. It does not approve any automatic deployment or establish scientific/clinical validity.

## Architecture and observations

- The existing host-side controller remains authoritative. The browser talks to a small unprivileged Python HTTP service on `127.0.0.1:8765`. It is outside both runtime Docker slots, so it remains available during application maintenance and Blue/Green switching. It does not depend on the clinical authentication/session service.
- The portal reads sanitized state/journal, memory/disk and timer status through an exact-command sudo bridge. It cannot access arbitrary Docker commands, credentials, Nginx contents, raw logs, patient records or arbitrary paths. It uses a bounded 5,000-event SQLite operational ledger under `/var/lib/bremen-cd`; the latest 200 events are shown. It is not the scientific execution ledger. Controller event logging is best-effort and never gates deployment. A single nonblocking Unix datagram sends sanitized events to a root-only systemd socket; a separate socket-activated collector writes SQLite. There is no database access, wait, retry, thread join or flush on the deployment path. Queue saturation, collector downtime or disk errors may drop events; the existing state/journal and controller stdout remain authoritative. The UI labels collector unavailability and does not claim a gap-free audit log. The UI labels stale/missing sources and does not synthesize past events. Last deployed/rollback times from existing controller state remain visible. Previous manually executed stages are not backfilled.
- The optional GitHub fine-grained read-only token polls the eight latest `quality.yml` main push runs and jobs. It is server-side only. GitHub job status is NOT permission to deploy: ECR `cd-approved` immutable digest is independently queried using the existing root AWS identity. SHA tags are observed correlation evidence, not cryptographic proof of commit contents. The ECR build adds an OCI revision label to give each main commit distinct image metadata even if application source is unchanged. ECR approval and exact-image smoke remain mandatory. Training publication remains parallel and unchanged.
- Browser polling is every 5 s; host cache normally refreshes every 4 s, GitHub/ECR every 60 s after the previous observation. Long requests, API limits and network failures can make it slower. No live percentages are guessed. No raw build logs are shown; use the linked GitHub run. `active` means controller-recorded active slot, not independently measured health. Health remains the controller's responsibility; the resource view is a snapshot, not admission proof.
- Browser access requires a separately generated 256-bit operator token (stored only in memory in the browser). The server verifies its SHA-256 hash, Host, explicit Origin on POST, request type/size and exact JSON schema. No cookies, CORS, public binding or shared clinical token. A root-owned helper accepts only `snapshot`, `registry`, `submit`; `execute` is not in sudoers. The root helper launches a fixed systemd transient unit with a fixed executable, action allowlist and validated digest/revision. The same controller flock is acquired before state validation/execution. No arbitrary shell or user-selected command arguments. A browser close or portal restart does not terminate the transient deployment. Worker success must be read from state/events, not the HTTP 202 response. Unit/host lock uncertainty disables controls. Root code and sudo rules require independent security review; this is not a multi-user RBAC/SSO implementation. Anyone possessing the operator token or compromising the portal account can request the allowlisted production actions. Use only trusted operators and private transport.

## Install on existing managed Lightsail (after merge and successful ECR CI)

This is a separate host upgrade because the controller and portal are intentionally outside the runtime image. GitHub publication alone does NOT install host code. The installer requires an independently obtained SHA-256 manifest pin, verifies the exact twelve installed source files (including itself, root worker, sudoers and both event units), copies their verified bytes into a private root-owned staging directory, and uses only that copy for installation. The executing installer itself must first be copied into a root-owned private directory and independently hash-verified before any root execution. The installer is also pinned to the currently installed `31e50fc` controller SHA-256 and refuses active transactions, enabled automation, unknown files or occupied port. Do not edit the pin to force an upgrade. It checks TLS/proxy identity, validates sudoers, preserves a controller backup, creates a dedicated unprivileged account, starts only the private portal and event socket/collector, verifies the persisted installation event and authenticated status from the portal, and leaves the runtime containers, config, Nginx, journal and timer unchanged. On failure it disables/removes the new service/rule, stops and removes the event units and restores the old controller if backed up; retained newly created files/account require supervised cleanup. Never rerun `install-host.sh` over existing state. `install-portal.sh` is an initial portal install, not a general upgrade or uninstall command.

From Mac, after the exact candidate has been independently reviewed, merged and its main CI/ECR approval confirmed. Replace `REVIEWED_MERGE` with the verified full merged commit SHA, not a moving branch or an arbitrary later HEAD. Check the merged diff against the reviewed candidate before creating the release. This creates pins from trusted Git bytes, not from the received archive:

```bash
(
set -euo pipefail
REVIEWED_MERGE='<verified 40-character merged commit SHA>'
RELEASE_DIR=$(mktemp -d)
trap 'rm -rf -- "$RELEASE_DIR"' EXIT
git archive "$REVIEWED_MERGE" ops/deployment | tar -xf - -C "$RELEASE_DIR"
cd "$RELEASE_DIR/ops/deployment"
shasum -a 256 \
  install-portal.sh controller.py portal_history.py portal_worker.py \
  portal/web.py portal/index.html portal/app.js portal/style.css \
  portal/bremen-cd-portal.service portal/bremen-cd-portal.sudoers \
  portal/bremen-cd-events.socket portal/bremen-cd-events.service \
  > PORTAL_PAYLOAD.sha256
printf 'REVIEWED_MERGE=%s\n' "$REVIEWED_MERGE"
printf 'INSTALLER_SHA256=%s\n' "$(shasum -a 256 install-portal.sh | cut -d' ' -f1)"
printf 'MANIFEST_SHA256=%s\n' "$(shasum -a 256 PORTAL_PAYLOAD.sha256 | cut -d' ' -f1)"
tar -czf /tmp/bremen-cd-portal.tar.gz -C "$RELEASE_DIR" ops/deployment
scp -i ~/.ssh/bremen-lightsail /tmp/bremen-cd-portal.tar.gz ec2-user@$LIGHTSAIL_IP:/tmp/
)
```

Record the two printed SHA-256 values from the trusted Mac session independently of the transferred archive. **Do not obtain expected pins by hashing the received archive on Lightsail.** On Lightsail, extract as the unprivileged SSH operator into a fresh directory. Copy only the installer into a private root-owned directory; compare its SHA-256 in that directory before executing it. The verified installer then checks the pinned manifest and each payload byte, refuses missing/duplicate/extra manifest entries and symlinks, and installs only its checked private copy. A self-check alone cannot establish trust in an untrusted root script.

```bash
(
set -euo pipefail
SOURCE_DIR=$(mktemp -d "$HOME/bremen-cd-portal-install.XXXXXXXX")
tar -xzf /tmp/bremen-cd-portal.tar.gz -C "$SOURCE_DIR"
SOURCE="$SOURCE_DIR/ops/deployment"
read -rp 'Trusted Mac INSTALLER_SHA256: ' INSTALLER_SHA256
read -rp 'Trusted Mac MANIFEST_SHA256: ' MANIFEST_SHA256
[[ $INSTALLER_SHA256 =~ ^[0-9a-f]{64}$ && $MANIFEST_SHA256 =~ ^[0-9a-f]{64}$ ]]
TRUSTED=$(sudo mktemp -d /run/bremen-cd-trusted.XXXXXXXX)
trap 'sudo rm -rf -- "$TRUSTED"' EXIT
sudo install -o root -g root -m 0700 "$SOURCE/install-portal.sh" "$TRUSTED/install-portal.sh"
sudo /bin/bash -c '
  set -euo pipefail
  [[ $(sha256sum "$1" | cut -d" " -f1) == "$2" ]] || { echo "Installer pin mismatch"; exit 1; }
  exec /bin/bash "$1" --install --source "$3" --manifest-sha256 "$4"
' verified-portal "$TRUSTED/install-portal.sh" "$INSTALLER_SHA256" "$SOURCE" "$MANIFEST_SHA256"
)
```

The installer asks for an optional fine-grained GitHub PAT restricted to `Eos-Dx/Bremen` with **Actions: Read-only** and metadata read. Never reuse the CI private-dependency secret or a write-capable token. Leaving the prompt empty keeps ECR/CD functional but CI run details unavailable. To configure/rotate the PAT later, edit the root-only `/etc/bremen/cd/portal-github-token` with `sudoedit`, preserve root:0600 and restart only `bremen-cd-portal.service`. The token is loaded by systemd credential and is not returned to the browser. Do not paste it into chat or shell argv.

### Open the page privately

From Mac (keep this SSH session open):

```bash
ssh -N -L 8765:127.0.0.1:8765 -i ~/.ssh/bremen-lightsail ec2-user@$LIGHTSAIL_IP
```

Open **http://127.0.0.1:8765/ops/cd/** in the browser. In a separate trusted terminal retrieve the access token with `sudo cat /etc/bremen/cd/portal-access-token` and paste it ONLY into the page's password field. Lock or close the page when finished. Do not screenshot or share the token. SSH encrypts the transport to the host; this is not an internet-facing HTTP service. No new firewall opening is necessary.

### Optional actual Bremen HTTPS route (NOT installed by default)

The supplied `portal/nginx-location.conf.example` is a reviewable template for `https://bremen.matur.co.uk/ops/cd/`. It has a documentation-only deny-by-default allowlist. Only after a verified private VPN/access gateway and direct-origin bypass controls are reviewed, adapt the allowlist/access policy, insert the location in the existing TLS server block and add `Environment=PORTAL_PUBLIC_ORIGIN=https://bremen.matur.co.uk` to a systemd drop-in for the portal. Validate `nginx -t`, reload and test both authorized access and unauthorized denial. Do this only with no deployment transaction and the timer disabled, because Nginx config is journaled by the controller. Do not allow Cloudflare proxy IPs as a substitute for operator authorization, trust arbitrary forwarded IPs, remove the separate portal token, or use `curl -k`. A public management route is not authorized by this package. No changes to Cloudflare, DNS, origin TLS or clinical routing are performed.

## Actions and recovery

| Controller state | Available operation | Meaning |
|---|---|---|
| Idle, approved differs, not quarantined | Continue · deploy | Full managed prepare → promote; normal resource/TLS/drain/golden/cutover gates |
| Prepared, same currently approved digest | Continue · promote | Resume prepared transaction; same checks |
| Prepared/qualifying/switching, interrupted and lock free | Recover previous slot | Existing verified precommit abort; quarantine failed digest only after restoration |
| Committed, interrupted and lock free | Continue · finalize | Existing committed finalization; no precommit abort |
| Idle, currently approved digest quarantined | Retry quarantined digest | Explicit authorization to retry that digest; budget check before clearing quarantine, then full run |
| Legacy, unresolved unknown phase, busy lock, stale required source | No action | Existing CLI runbook / refresh / investigation |

There is intentionally no arbitrary step-by-step bypass of `golden`, `resource_gate`, Nginx identity verification or approval checks. There is no "force deploy", no legacy quiescence attestation button, no stop/kill/prune or config editing, no post-commit rollback button and no timer enable button. The UI can request a manual managed deployment before unattended acceptance, just as the existing CLI can. Authorize the maintenance window, report export, ephemeral history loss and exclusive cache/local inference policy for each operation. An interrupted worker leaves the existing durable journal; do not edit it. In committed failure, finalize only after resolving the cause, otherwise supervised post-commit recovery. In pre-commit failure the controller already attempts rollback; do not repeatedly press Continue without reading events and state. Stale selection/approval, concurrent controller, malformed/unknown commands fail closed.

Manual fallback: `sudo env CURL_CA_BUNDLE=/etc/bremen/cd/origin-ca.pem bremen-deploy status`. Operator transient unit logs: `sudo journalctl -u bremen-cd-operator.service -n 100 --no-pager`. Portal service logs: `sudo journalctl -u bremen-cd-portal.service -n 100 --no-pager`. Collector logs: `sudo journalctl -u bremen-cd-events.service -n 100 --no-pager`. Do not share raw clinical/container logs or secrets. Closing the browser or stopping the portal does not stop a deployment; use the controller runbook and do not kill a running unit.

### Host acceptance, before automatic CD

1. Ensure synthetic authenticated H5 API smoke, Teams delivery, measured workload envelope and no external cache writers; these are outstanding OPS-CD-01 gates, not satisfied by this package.
2. Confirm GHCR has no external active consumers (repository grep alone cannot prove that). Confirm combined PR main CI succeeded, runtime ECR approval corresponds to merge and ECR digest differs from active. Keep automatic timer disabled.
3. Verify portal authentication, stale source indicators, no public access, no unauthorized action or arbitrary sudo command, real systemd root snapshot and current ECR/GitHub source; measure host resource overhead. Portal service uses MemoryMax=192M including its short-lived sudo read subprocesses; the isolated event collector has MemoryMax=64M. These are caps, not measured memory. Verify collector/socket status, root-only socket mode 0600, persistence and controller independence under controlled collector outage; do not disrupt live deployments. If host resource gate blocks, investigate, do not reduce safety limits. Verify monitoring selectors follow managed slot names.
4. In an authorized maintenance window, use Continue on the new digest; check 8080→8081, actual health, all model fingerprints, cgroups, synthetic API, Teams, previous retained and journal clear. Observe stage events even during 503. Check portal disconnect/reconnect and persisted events. No real patient data.
5. Verify controlled managed precommit failure and interrupted recovery in a controlled environment with independent review. Do not intentionally break live production. Only after documented measured managed-to-managed/failure-path acceptance and separate authorization use the existing configuration/runbook to enable `bremen-deploy.timer`. Portal never sets acceptance or auto flags. No new OBS gate is closed here.

## Maintenance / removal

To disable only the portal: stop/disable `bremen-cd-portal.service`; to stop collection too, disable/stop `bremen-cd-events.socket` before stopping `bremen-cd-events.service`. A disabled collector does not gate CD and events may be lost while it is disabled; confirm no operator unit/transaction is running before removing its sudo rule or host files. No Docker or Nginx change needed in private mode. For an optional HTTPS route remove the reviewed location/drop-in with timer stopped and no transaction, validate/reload Nginx. Keep the root ledger and original controller backup. Do not overwrite the installed controller or delete the operational ledger without a reviewed recovery/retention decision. After a failed initial install, inspect the specific failure; the installer preserves generated credential files, root-owned modules and account rather than silently deleting them. Clean up only those new portal artifacts under a supervised maintenance plan, verify the controller SHA and status, and retry from a clean baseline. Future portal/controller upgrades need a reviewed host update procedure, not re-running the pinned installer.

### Follow-up: browser feedback and GitHub observation

The worker uses a fixed system-administration PATH including `/usr/sbin` and `/sbin`. Browser HTTP 202 is a queue acknowledgement, not deployment completion. The notice reconciles fresh controller state and new, digest-matched events; missing history cannot imply success. An idle controller without conclusive evidence is reported as unconfirmed.

GitHub observation is already implemented. To enable it, provision a fine-grained token restricted to `Eos-Dx/Bremen`, Actions read-only (Metadata read-only as required). Store it on the host only in `/etc/bremen/cd/portal-github-token`, root:root mode 0600, and restart only `bremen-cd-portal.service` to reload its systemd credential. Never use the publisher credential or commit the token. GitHub observation does not grant deployment authorization.

For this follow-up, apply reviewed merged worker and JS bytes only after green main CI, with verified hashes, an idle controller lock and no transaction. Preserve the installed portal, tokens, state, history and services. Do not rerun the initial installer.
