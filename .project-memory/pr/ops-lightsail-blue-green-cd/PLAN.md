# Lightsail Blue/Green CD — Revision 3 scope and acceptance plan

Baseline: `44303955666da815eb1ce4ed2bdc6840bb317267`. Branch: `ops/lightsail-blue-green-cd`. Logical milestone: `OPS-CD-01` (separate infrastructure work; no OBS or IR identifier reused).

Status: operator-authorized scope and sequencing, 2026-12-04; submitted for independent plan review. This is a retrospective baseline for an already implemented R2 candidate, NOT evidence that plan review preceded implementation. The operator explicitly agreed to insert CD between OBS-01 and OBS-02. Independent plan-review approval, hash binding, independent precommit acceptance and live deployment authorization are still required. Do not modify this plan after its hash is reviewed; any further scope changes require another review. Record the historical process deviation honestly; do not backdate or fabricate an approval.

## Goal and boundaries
CI-qualified ECR runtime by immutable digest, single-host admission/drain, exclusive bounded qualification, verified rollback before commit, persistent staging/cache/ledger mount, Teams and deployment metrics. Preserve GHCR and training publishing, scientific behavior, auth, existing infrastructure and IAM. No scientific claims, real patient smoke, durable job queue, model promotion automation, new services or automatic post-commit rollback. Existing OBS-01 implementation remains merged; OBS-05 retains full ledger acceptance, retention, CSV, recovery and backup/restore. CD acceptance is separate; timer disabled until measured host and managed-to-managed acceptance. Maintenance window and ephemeral report/job/source history loss require explicit operator consent. No zero-downtime claim.

## Frozen implementation and evidence paths
- `.github/workflows/ecr-publish.yml`
- `.github/workflows/quality.yml`
- `src/bremen/api/http/app.py`
- `src/bremen/platform/jobs/service.py`
- `tests/test_bremen_ecr_publish_workflow.py`
- `ops/deployment/README.md`
- `ops/deployment/bremen-deploy.service`
- `ops/deployment/bremen-deploy.sh`
- `ops/deployment/bremen-deploy.timer`
- `ops/deployment/config.example.json`
- `ops/deployment/controller.py`
- `ops/deployment/deployment_metrics.py`
- `ops/deployment/golden.py`
- `ops/deployment/install-host.sh`
- `ops/deployment/notify.py`
- `ops/deployment/tests/test_deployment.py`
- `src/bremen/api/http/deployment.py`
- `src/bremen/platform/jobs/deployment.py`
- `.project-memory/pr/ops-lightsail-blue-green-cd/PLAN.md`
- `ROADMAP.md`
- `.project-memory/pr/ops-lightsail-blue-green-cd/IMPLEMENTATION_REPORT.md`
- `.project-memory/pr/ops-lightsail-blue-green-cd/evidence/r1-technical-self-review.yml`
- `.project-memory/pr/ops-lightsail-blue-green-cd/evidence/r2-final-regression.txt`
- `.project-memory/pr/ops-lightsail-blue-green-cd/evidence/r2-initial-coverage.txt`
- `.project-memory/pr/ops-lightsail-blue-green-cd/evidence/r2-blocked-precommit-review.yml`
- `.project-memory/pr/ops-lightsail-blue-green-cd/evidence/operator-authorization.md`

Independent reviewer-owned artifacts (not created by this package):
- `.project-memory/pr/ops-lightsail-blue-green-cd/reviews/plan-review.yml`
- `.project-memory/pr/ops-lightsail-blue-green-cd/reviews/precommit-review.yml`

Unrelated `.claude/` and `.project-memory/BREMEN_HARNESS_CHECKPOINT_2026-12-02.md` must remain unstaged. Do not expand scope to SQLite test cleanup, model code or global Ruff cleanup.

## Explicit review criteria — prior R1 blockers
Source: `evidence/r1-technical-self-review.yml` (technical self-review, not independent approval). Reviewer must assess actual staged implementation and distinguish code closure from pending operational validation.

| ID | Required evidence / closure criteria |
|---|---|
| B1 | Managed rollback verifies restored Nginx upstream identity before candidate stop or journal clear and reopens old gate only after candidate retirement; failure preserves journal. Legacy rollback requires supervised route verification, not just loopback health. Test both failure and success. |
| B2 | Candidate qualification and golden execution only after old ASGI and queued/running work drain; no candidate admission. Shared cache eviction is NOT protected by install lock alone. External cache writers must be excluded operationally; verify no local bypass and test failure path. No assertion of cross-process cache redesign. |
| B3 | Explicit measured memory/CPU envelope and host reserve; enforce and verify candidate kernel cgroup limits before golden. Verify no active work is killed, no dangerous overlap, and conservative failure on insufficient resources. Docker/host overhead remains unbounded by candidate cgroups. Actual workload acceptance pending. |
| B4 | Review current frozen scope including fifth modified tracked test, ROADMAP amendment and evidence; independent plan-review must bind exact PLAN.md SHA256; distinguish retrospective authorization from prior plan approval; independent precommit verdict must be based on actual staged tree. |

W1–W6 from R1 also require disposition: single worker and PID1; non-atomic ECR pointer/main race; journal and daemon failure recovery; fresh qualification and Nginx config discovery; auth/SSE integration; monitoring selectors and textfile collection. Two BLE001 suppressions are narrow intentional recovery/notification boundaries. Six SQLite ResourceWarnings and one subprocess stdout warning were attributed by the operator-reported reviewer to existing tests, not fixed in this scope; independently verify and track separately if warranted.

## Local and CI gates
Deployment unit suite, full project pytest coverage >=80%, architecture/dependency tests, targeted Ruff and baseline delta of existing changed files, compilation, individual bash syntax checks, staged/unstaged whitespace checks. Review exact GitHub reusable workflow ordering, immutable digest publication and actual image import smoke, GHCR/training preserved. No real patient tests. Verify exact staged scope and actual evidence. Reviewer must report incomplete evidence rather than assume pass. CI/exact-image smoke pending until actual run. Human owns Git and merge.

## Operational acceptance (separate from merge)
1. Confirm successful CI-approved runtime digest, host topology, supported container settings, UID/GID, local mounts, AWS read access and existing Nginx route. Verify no secret leakage. Install controller with timer disabled.
2. Establish synthetic measured resource envelope and exclusive cache access; confirm maintenance window, report export and ephemeral history policy. Supervised legacy drain; do not attest without evidence. Verify catalog/READY goldens, actual synthetic authenticated API, correct public upstream, old container retention and candidate cgroups. Validate Teams delivery and metrics; verify monitoring selector integration.
3. Exercise managed-to-managed drain, induced precommit rollback and interrupted transaction recovery in controlled environment, including no forced stop of active work. Verify restart/route state, durable journal and operator recovery. Postcommit rollback remains supervised/manual.
4. Only after documented measured CD acceptance and explicit operator authorization, set acceptance/automation flags and enable systemd timer. Check a scheduled run and alerting. Keep ledger opt-in and local ownership validation separate; OBS-05 remains required. No blanket authorization to deploy from this plan.
