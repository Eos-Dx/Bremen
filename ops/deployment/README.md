# Bremen — Lightsail continuous deployment (Blue/Green)

**Revision 2 — implementation candidate, not production-authorized.** Baseline main: `44303955666da815eb1ce4ed2bdc6840bb317267` (includes PR0175). Infrastructure observed by operator on 2026-12-03: Nginx TLS `bremen.matur.co.uk`, current container `bremen-candidate` on `127.0.0.1:8081`, alternate port 8080 free, 3.7 GiB RAM, 61 GB free root disk, no swap. ECR `851725451903.dkr.ecr.eu-west-2.amazonaws.com/in_vivo/bremen`. Existing Teams webhook is `/etc/bremen/teams-webhook` (root:0600). Do not print, overwrite, commit or pass it in command arguments.

## Contract

- GitHub `quality.yml` retains all quality checks. AWS ECR is the sole image publication target; redundant GHCR publication has been retired. Its push-to-main ECR job invokes `ecr-publish.yml` as a reusable workflow **after** `build` and its `test` dependency. Ubuntu 24.04 remains pinned in both. Runtime and training publishing retained; training is not a runtime release gate. Runtime image gets `cd-approved` only after the exact production image import/composition smoke, commit tag and legacy tags are pushed, and the checked-out commit is still main. Existing main CI concurrency serializes push publication. No independent ECR push or workflow-dispatch bypass. A run checks current main immediately before approval; check and ECR push are not atomic, so a newer main can appear between them. Approval means CI-qualified, not a linearizable latest-main pointer. Controller rechecks the approved digest before pull, after qualification and after proxy validation, but cannot atomically lock ECR and local commit; `latest` remains for compatibility, never consumed by CD. If training subsequently fails the overall workflow may be red, but the runtime already passed the quality/build/runtime gates. No new IAM privileges are requested here; verify that the host can describe/pull the tag and the publisher can update it.
- Poll `cd-approved`, resolve its digest, pull `repository@sha256:...`, verify image ID. Quarantine rejected digest until explicit `unblock`. No polling of `latest` or `training`.
- Single-host Blue/Green; no live canary traffic weighting. Old active remains running but drains all admitted HTTP/WS requests and tracked executor tasks before candidate pull/start/golden. Candidate starts only after this exclusive window. New user requests receive 503 during the window; maintenance duration is not guaranteed short. Candidate admission is closed until durable commit. Ports alternate 8081/8080. Retain existing stopped containers and images; no automated `rm`, `prune`, cache eviction or DB deletion. Candidate names are `bremen-cd-PORT-DIGEST-RANDOM`. An operator must reconcile monitoring selectors and disk retention.
- Candidate gate checks `/health` (`status=ok`, `model_ready=true`), complete catalog containing the required five model IDs and all previously available IDs, authenticated internal status, and exact release fingerprints. Run all golden fixtures from **already qualified READY** releases using the existing release-cache verifier. No cold install and no real patient jobs. Fresh golden is a technical regression check, not clinical acceptance or end-to-end authenticated H5 API smoke. New catalog/release formats may require updating `golden.py`; its private-method dependency deliberately fails closed. CI does not replace a live synthetic end-to-end smoke; operator must run the existing qualification procedures before enabling unattended CD. Qualification and cutover now execute in the same promote invocation: no indefinite prepared candidate. A prepared transaction contains only a plan.
- The optional application middleware rejects all new HTTP/WebSocket admissions except GET `/health` and token-authenticated status when draining. It counts the full ASGI request lifetime, including streams. A tracked `ThreadPoolExecutor` counts queued and running analysis futures through report generation and executor completion. Only a single ASGI worker is supported. The mount is read-only in the container; token is random, group-readable by the runtime, and never passed in argv or emitted in logs. No public network binding. This is not a durable job queue. It does not cover external processes or jobs submitted outside the HTTP service unless using the tracked executor. Existing job/report/source/session data in memory are **not migrated**; clients may need to reauthenticate, refresh source IDs and export reports before cutover. Explicit `accept_ephemeral_history_loss` is required. The operational maintenance interval may return 503. Do not advertise zero downtime. Managed slots enforce WEB_CONCURRENCY=1, UVICORN_WORKERS=1, PID 1 and readable token. Actual deployment gate protocol 2 is required; old revision-1 managed slots are not supported.
- Preserve existing credentials, staging, shared release cache, environment overrides, group, resource/log settings (supported subset). Inspect and clone the live active container at each prepare, without dumping raw environment. Reject unexpected mounts, custom command/user/healthcheck, unsupported network/security features, busy target port, insufficient memory/disk. Use image defaults for unchanged environment/command. Explicit overrides equal to the old image defaults cannot be distinguished by inspect; operator must review this limitation. This is not a generic Docker clone tool. Host and container UID/GID must be consistent. Explicit `resource_budget_confirmed`, `exclusive_cache_access_confirmed`, candidate_memory_mib and candidate_cpus are mandatory; defaults refuse deployment. Candidate memory and memory+swap limits are equal; actual cgroup v2 memory.max, memory.swap.max and cpu.max are checked before goldens. Reserve at least 768 MiB (default 1024) in addition to the full candidate cap, and recheck after image pull. Limits remain on the promoted production container. Existing lower limits must not be raised. No concurrent model publishing/cache maintenance/other writers or direct local inference while the controller holds its exclusive window; confirm operationally, not by assuming the install lock protects eviction. The shared cache is not redesigned and external writers are not programmatically locked out. Docker daemon pull, page cache and unrelated host processes are not fully bounded by candidate cgroups. Measure resource envelope and validate production workloads before enabling unattended mode.
- Bind `/var/lib/bremen/observability` to `/var/lib/bremen-observability` in every managed candidate. Never truncate database/WAL/SHM. Enable PR0175 ledger only by explicit `enable_analytics` after synthetic validation; check in-process collector readiness before promotion. `local_ownership_confirmed` remains false until local-lock recovery is verified; if enabled, only reviewed local ext4/xfs is accepted. Activity kind stays `unknown`; not inferred from host or real patients. Use SQLite backup API, not raw copy of a live DB; backup/restore acceptance belongs to OBS-05.
- Journal before closing old admission or creating candidate; host flock; verify unique active Nginx config even when explicitly configured. Managed rollback verifies old identity through local TLS Nginx before stopping candidate, reopens old gate only after candidate stops, and retains journal if any step fails. Legacy rollback first confirms maintenance before stopping any attempted candidate, restores original route, then retains `legacy-restored` journal until supervised route attestation. No automated legacy identity claim. Commit is durable before retirement/opening; stop drained old first, enable candidate restart policy, then open candidate gate. No restart loops on uncommitted candidate. After commit use finalize or supervised recovery only. A controller crash pauses automation; it does not guarantee automatic recovery.
- Teams Adaptive Cards: `DEPLOYED`, `ROLLBACK_OK`, `ROLLBACK_FAILED`, `FINALIZE_FAILED`. Detection/unchanged/preflight blockers are structured journal logs, not repeated Teams alerts. HTTP 2xx means accepted by Workflows, not independently confirmed channel delivery; notification failure never changes deployment outcome. No secrets, patient identifiers or raw exception messages in deployment logs.
- Scheduler is **systemd timer** every five minutes after completion, rather than cron, matching existing systemd metrics timer. Single scheduler only. Disabled until operator opts in; timer service runs as root, AWS CLI runs as root with explicit runtime credentials and no instance-role fallback. Docker login/pull runs as root. No new AWS infrastructure.

## Install on Lightsail (after reviewed merge and successful CI-approved publication)

Copy this entire directory `ops/deployment` to your existing SSH destination. From that copied directory:

```bash
sudo bash install-host.sh
sudo bremen-deploy status
```

Installation creates `/opt/bremen-cd`, `/etc/bremen/cd/config.json`, `/var/lib/bremen-cd`, two systemd units and `/usr/local/sbin/bremen-deploy`. It does **not** alter the current proxy, stop a container, or enable the timer. If `init` fails after installation, fix the identified precondition and run `sudo bremen-deploy init`; do not rerun the installer over existing state. Config file is root-only; edit with `sudoedit /etc/bremen/cd/config.json`. Verify actual runtime user/group, credentials read-only, active model IDs, Docker network/command/env overrides, Nginx source file, registry permissions, and free resources. `nginx_config: AUTO` discovers the unique active proxy config; override only with its reviewed absolute `/etc/nginx/...` file. Verify root AWS CLI access using `/etc/bremen/aws/credentials`. Do not print Docker full inspect or env files to shared terminal evidence. A transient root-only env file under `/run/bremen-cd-env-*` is deleted in normal exit; if killed, check and securely remove leftover files manually, never print them.

## Bootstrap from the legacy container — supervised only

The currently deployed image does not implement the gate, and its recent-jobs endpoint is truncated to 20 items. No reliable automatic drain proof exists for this first transition. Do not run it during active use. Export any needed ephemeral reports first. Agree to the history-loss policy and set `accept_ephemeral_history_loss` to `true` only after that acceptance. Keep `auto_enabled: false`. Choose whether to enable the ledger now after separate non-production evidence; defaults leave it mounted but disabled. Set explicit candidate_memory_mib and candidate_cpus ONLY from measured synthetic workload evidence; confirm resource_budget_confirmed and exclusive_cache_access_confirmed only after validating the resource envelope and excluding other cache writers. There is no safe measured budget supplied by this package. The original host snapshot alone does not justify choosing one.

```bash
sudo bremen-deploy prepare
sudo bremen-deploy status
```

This records the deployment plan only; no candidate is started, no image pulled and no route changed. The approved image must include revision 2 gate protocol. Before promote, schedule a maintenance window and verify no real work is running. Run:

```bash
sudo bremen-deploy legacy-maintenance
```

This reloads Nginx to return 503 on the existing proxy location, verifies that route, and leaves the legacy container running. Old Nginx workers/connections may still exist; use existing trusted operational controls to confirm all old jobs have fully finished, existing sessions/streams ended, report exports completed and no new submissions can arrive (including local bypasses). The command **cannot prove this for the legacy process**. If uncertain, abort; do not falsely set the confirmation flag.

```bash
sudo bremen-deploy promote --legacy-quiesced
sudo bremen-deploy status
```

Check `https://bremen.matur.co.uk/health`, authorized API, five model inventory, synthetic API contract/golden evidence, Teams card and the previous container stopped/retained. Verify resource headroom and candidate cgroup enforcement with `docker stats --no-stream`, host RAM and disk; verify same persistent directories across replacement. Verify analytics collector and SQLite counts if enabled; separate backup/restore testing remains required. Test a managed-to-managed deployment and induced pre-commit failure in a controlled environment before enabling unattended mode. Confirm Nginx old keepalive/stream drain and token header forwarding. Do not use real patients for tests.

## Enable continuous deployment only after acceptance

Only after measured resource/cache acceptance and successful managed-to-managed and failure-path acceptance, set `managed_acceptance_confirmed: true` and `auto_enabled: true` in root-only config, then:

```bash
sudo systemctl enable --now bremen-deploy.timer
sudo systemctl list-timers bremen-deploy.timer
sudo journalctl -u bremen-deploy.service -n 100 --no-pager
```

Manual managed deployment: `sudo bremen-deploy prepare` then `sudo bremen-deploy promote` (all qualification occurs after drain; expect maintenance). Disable polling: `sudo systemctl disable --now bremen-deploy.timer` (does not cancel an already-running transaction). Avoid concurrent direct Docker/Nginx/registry mutation. To retry a rejected digest after investigating: `sudo bremen-deploy unblock --digest sha256:<64-hex>`; do not bypass approval by editing the journal.

## Runtime configuration overrides

Each candidate inherits the running container's environment. In addition, the
controller reads an **allowlist** of keys from `/etc/bremen/bremen.env` at every
deployment:

| Key | Meaning |
| --- | --- |
| `BREMEN_RESEARCH_CATALOG_URI` | Research catalog (`s3://bucket/prefix/`); must not overlap `BREMEN_MODEL_CATALOG_URI`. |
| `BREMEN_RESEARCH_USERS` | Comma-separated Bremen usernames admitted to `/demo/api/research`. |
| `BREMEN_XRD_ENGINEERING_CATALOG_URI` | Engineering-fixture XRD serving catalog (`s3://bucket/prefix/`). It must be its own prefix and must not overlap the model, research or production XRD catalogs. |
| `BREMEN_XRD_ENGINEERING_USERS` | Comma-separated Bremen usernames admitted to `/demo/api/production-engineering/xrd/v1`. |
| `BREMEN_XRD_ENGINEERING_PROMOTION_TRUST` | Inline trust anchor: `allowed_signers` lines (ed25519), separated by `;` or newlines, at most 8. Each line is limited to the `xrd-production-promotion-engineering` namespace. |

The production XRD tier's keys are deliberately **not** allowlisted. Enabling production promotion needs a reviewed controller change.

How the file is applied:
- For allowlisted keys, the file overrides the running container's value.
- An empty value (`KEY=`) removes the key.
- A key the file doesn't mention, or a missing file, keeps the running value.
- All other lines are never read, so secrets stay where they are.
- The file must be a regular file owned by root and not writable by group or others.
- An invalid or duplicated key blocks the candidate before any side effect. The error names only the key.
- The log records only which keys were applied (`RUNTIME_CONFIG research=... engineering=...`).
- The file is read **only while deploying a new image digest**. When the approved digest is already active, nothing is read, so a change to the file takes effect at the next new image rollout.
- Rollback (`abort`) restores the untouched previous container and does not read the file.

## Memory recovery before a deployment (opt-in)

The preflight memory check refuses a candidate when `MemAvailable` is below `max(min_available_mib, candidate_memory_mib + host_reserve_mib)`. On a small host, much of the missing memory is often clean, reclaimable kernel cache (page cache, dentries and inodes). With `memory_recovery` enabled, the controller may ask the kernel to drop that cache once before giving up:

```json
"memory_recovery": {"enabled": true, "drop_caches": 2}
```

- It runs **only** when the preflight memory check in `prepare` refuses. The post-pull rechecks never recover.
- It runs only when the active managed slot reports no pending (queued) and no in-flight inference jobs. Otherwise it logs `MEMORY_RECOVERY_SKIPPED` and blocks as before, and the attempt is not consumed.
- There is **at most one attempt per candidate image digest**. The attempt is written to `state.json` (`memory_recovery`, the last 32 digests) before the kernel write, so a timer re-run, a crash or an operator Continue never repeats it for that digest. A new digest gets its own single attempt.
- The action is `sync`, then writing `drop_caches` (1 = page cache, 2 = dentries and inodes, 3 = both) to `/proc/sys/vm/drop_caches`. Nothing else is done: no container is restarted or stopped, no image is removed, and nothing on disk, including the release cache, is deleted. Dropped cache is simply re-read from disk later.
- The **same** resource gate then runs again with unchanged thresholds. If it still refuses, the deployment stays `DEPLOYMENT_BLOCKED`.
- Every attempt records `MemAvailable`, `SReclaimable` and `Cached` (MiB) before and after, plus the duration, both in `state.json` and in the events `MEMORY_RECOVERY_START`, `MEMORY_RECOVERY_OK` and `MEMORY_RECOVERY_INSUFFICIENT`, which the portal history exports.
- It is absent or `enabled: false` by default, which keeps the previous behaviour exactly. A malformed value blocks before any side effect.
- Dropping caches causes a short burst of disk reads while the cache refills. It is no substitute for a correct memory budget; see the resource-gate text above.

## Recovery

- Inspect `sudo bremen-deploy status` and service journal. For `prepared`, `qualifying`, `legacy-maintenance` or `switching`, `sudo bremen-deploy abort` restores the route. Managed rollback authenticates old upstream before stopping candidate and reopening old gate. For legacy, first abort restores ingress but retains `legacy-restored` journal; verify actual upstream using reviewed Nginx/live routing evidence, then explicitly `sudo bremen-deploy abort --legacy-route-verified`. Never attest just because direct health works. Failures retain journal and timer pauses. A rejected digest is quarantined only after recovery is verified. Preflight failures before journal creation are retried later.
- For `committed`, `sudo bremen-deploy finalize` verifies route/identity, completes old retirement and notifications. Never abort after commit. If the committed candidate is unhealthy or `finalize` fails, disable timer and use supervised recovery. Keep both containers and state; do not run `docker rm -f`, `docker system prune`, `kill`, or overwrite the DB.
- **After-commit rollback is manual, not automatic.** Stop the scheduler, gate the current managed slot via its root-owned `drain` marker, confirm authenticated status shows zero pending/inflight, and confirm no external work. Start the retained previous container, validate loopback health, catalog and synthetic fixtures. If the previous is legacy, keep public ingress in maintenance and confirm quiescence separately. Use reviewed Nginx config change, `nginx -t`, reload and verify correct instance; only open the previous gate after route validation. Keep the current container stopped only after full drain. Reconcile state/journal and quarantine the bad approved digest with an independently reviewed recovery plan; the initial package intentionally has no command to force a post-admission rollback or rewrite active state. Existing stopped container memory/report history cannot be recovered by `docker start`.
- Do not use DB snapshots as an automatic rollback mechanism; the ledger is a separate durable store. Recovery from host disk loss, durable report store, process queue migration and disaster recovery are outside this package.

## Monitoring

Structured service events go to journald. `deployment_metrics.py` prints Prometheus textfile metrics on stdout (active port, open transaction, quarantined digests, last successful deploy/rollback epoch). Integrate with the **existing** node-exporter textfile collector only after verifying its actual path/ownership; write temporary file outside the `.prom` suffix and atomically rename within that directory. Existing container metrics timer may filter `bremen-candidate` or other static names; revise its selector to `bremen.cd.managed=true` and active slot state with the Grafana orchestrator. Do not add public port 9100 or modify central mTLS/Alloy/Loki from this package. Grafana ingestion and dashboard changes are not automatically installed or verified.

## Validation

Local unit suite (controller tests with mocks, ASGI tests with synthetic requests):

```bash
python -m unittest discover -s ops/deployment/tests -v
python -m compileall -q ops/deployment src/bremen/platform/jobs/deployment.py src/bremen/api/http/deployment.py
bash -n ops/deployment/install-host.sh ops/deployment/bremen-deploy.sh
```

Full repo pytest/coverage, architecture review, Sonar, actual CI/ECR and live Lightsail acceptance still required. Formal PLAN.md approval and independent precommit review remain required; this revision is not a review verdict. No Git write, AWS mutation or production invocation is performed by the bundle generator. The Git installer checks exact audited HEAD and blob hashes before changing any tracked path. Do not bypass these guards on a different baseline.


## Private CI/CD Control Room

The optional host-side operator console is documented in [PORTAL.md](PORTAL.md). It observes GitHub main CI (read-only optional credential), ECR approval, controller phases and bounded redacted deployment events. It invokes the same controller transaction functions under the same host lock. The portal is private by default, does not enable the CD timer, and does not change any clinical API, model, resource, cache, TLS or recovery policy. Runtime images carry an OCI revision label for commit provenance.


## Upgrading an existing host controller

`install-host.sh` is initial installation only. To update `/opt/bremen-cd` after a reviewed merge with passing CI, use `upgrade-controller.sh`:

```
# from the merged revision; obtain the pin independently, from Git
PIN=$(shasum -a 256 ops/deployment/controller-files.sha256 | cut -d' ' -f1)
sudo ops/deployment/upgrade-controller.sh --source ops/deployment --manifest-sha256 "$PIN"
sudo ops/deployment/upgrade-controller.sh --rollback /opt/bremen-cd/backups/<timestamp>-<pin12>   # if needed
```

- It holds the controller deployment lock for the whole upgrade, so no deployment can start or be running. It refuses while a transaction exists.
- It verifies every file against the pinned manifest and compiles each one.
- It backs up the current files to `/opt/bremen-cd/backups/`, installs atomically, verifies, and rolls back automatically on any failure.
- It never touches config, state, the event ledger, systemd units, Nginx, containers or the timer, and it is a no-op when the version is already installed. Versions are appended to `/var/lib/bremen-cd/controller-versions`.
- `controller-files.sha256` must be regenerated whenever a managed file changes (enforced by `tests/test_upgrade_controller.py`).

### Hosts without Git

When the host has no Git checkout, copy the merged files over and run the installer only from a root-owned copy:

```
# on a workstation, in a clean checkout of the merged revision
git status --porcelain                      # must be empty
PIN=$(shasum -a 256 ops/deployment/controller-files.sha256 | cut -d' ' -f1)
UPG=$(shasum -a 256 ops/deployment/upgrade-controller.sh | cut -d' ' -f1)
scp -r ops/deployment <host>:cd-upgrade-<rev>/

# on the host
sudo install -d -m 700 -o root -g root /root/cd-upgrade-<rev>
sudo cp -r ~/cd-upgrade-<rev>/deployment/. /root/cd-upgrade-<rev>/
sudo sha256sum /root/cd-upgrade-<rev>/upgrade-controller.sh      # must equal $UPG
sudo bash /root/cd-upgrade-<rev>/upgrade-controller.sh --source /root/cd-upgrade-<rev> --manifest-sha256 "$PIN"
```

- Both pins come from the workstation's Git checkout, never from the copied files.
- The installer verifies every managed file against the pinned manifest, so a modified copy is refused.
- It prints `UPGRADED <pin12> backup=<dir>`. Keep that directory for `--rollback`.
- The upgrade does not apply runtime settings. Those take effect at the next new image rollout (see *Runtime configuration overrides*).
