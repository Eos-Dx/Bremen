# PR0175 — OBS-01 implementation report

**Implementation candidate authored; local checkout validation and independent precommit review pending.** This report does not certify production deployment or full scientific parity. `IMPLEMENTATION COMPLETE: no` until the remaining local/CI gates and review are satisfied.

## Plan, review and delivery identity

- Base commit: `14eeaea7297e19337e29c40fe866f0d2ed0ebeca`; target branch: `0175-obs-01-persistent-execution-ledger`.
- Canonical plan SHA-256: `35111987d596cdee79b58105801e6f1713437ff2317a7a133f6c3e7a020da14e` (revision 2). The independently reported delta review was warning, with no architectural blockers. Its actual local artifact must be checked before applying the bundle. Neither review nor the plan is edited by the delivery tool.
- The human requested offline implementation by the assistant instead of the configured Coder runner. The runner is not invoked and no agent permission verification is claimed. W1 remains open for that runner. The human-invoked installer checks the exact reviewed base, branch, staged planning artifacts, source blob hashes and frozen scope before any repository writes. This is a bounded delivery mechanism, **not** an agent permission sandbox. Independent review of the resulting diff remains mandatory. The existing plan HEAD is retained rather than making a separate planning commit; this delivery-mode decision requires human/reviewer acceptance. Git mutations remain human-only.

## Scope and changes

The package contains seven new Python files and this report, plus deterministic source transformations for the six existing audited Python files. Those transformations are applied locally only to the exact original Git blobs. No files outside the frozen fourteen implementation/report paths are written by the installer.

| Path | Candidate change |
|---|---|
| `src/bremen/platform/observability/__init__.py` | Inert platform package |
| `src/bremen/platform/observability/contracts.py` | Immutable typed observation contract; UUID, enum, UTC, duration and trusted identity validation |
| `src/bremen/platform/observability/storage.py` | Four v1 tables, transactional migrations, replay/conflict rules, missing-parent semantics, WAL and page budget, local owner-lock recovery |
| `src/bremen/platform/observability/lifecycle.py` | Configuration, daemon writer, queue, bounded ACK circuit, safe counters, request/run/attempt scopes, timing and typed outcome classification |
| `src/bremen/api/http/app.py` | Collector startup/shutdown inside the existing lifespan |
| `src/bremen/api/http/routers/jobs.py` | Semantic submission eligibility and rejection accounting around the unchanged request/response branches |
| `src/bremen/platform/jobs/service.py` | Reservation/reuse before scheduling, explicit private run handle, start/terminal and report boundary; no changed public serialization |
| `src/bremen/platform/runtime/executor.py` | Coarse normalization/model resolution and typed failures before projection |
| `src/bremen/platform/runtime/subprocess_runtime.py` | Full public operation scopes, cache/admission, real Popen and supervision markers, result/decode errors |
| `src/bremen/platform/models/release_cache.py` | Existing READY/miss/raced/cold branches observed without extra reads or altered installer behavior |
| `tests/test_obs01_storage.py` | Local schema/collector, concurrency, replay, missing parents, failure, ownership and facade tests |
| `tests/test_obs01_jobs.py` | In-process HTTP and job service tests, including both workflow names and unchanged request handling |
| `tests/test_obs01_runtime.py` | IR04/IR05 fixtures, real supervised synthetic subprocesses, cache dispositions, typed failures and non-job operations |
| This report | Actual available evidence and limitations |

## Implementation decisions and review resolutions

- Analytics disabled by default. No database on import or when disabled. Enabled startup waits only for the configured bounded readiness budget; unavailable writer cannot block application startup indefinitely. Shutdown retains owner lock until process exit and joins the daemon writer for at most the configured budget. No collector reuse across fork.
- Producers enqueue immutable observations without disk writes under existing job locks; queue-full/failed writes count loss. Writer transactions restore the ACK circuit only after a successful committed event. Writer emits rate-limited fixed-reason warnings; producer-side loss counters do not synchronously log under job locks. A stalled writer may delay its own warning; internal health counters are process-local and not durable. No new public endpoint.
- `model_requests`, `analysis_runs`, `execution_attempts` and supporting `runtime_instances` implemented; three future analytical tables remain deliberately deferred. Missing-parent request admission retained with NULL link; orphaned attempts rejected. Unknown completion and durations are NULL after recovery. No unique-patient counting.
- Run reservation/start are distinct from actual scientific start. Only a successful Popen observation or its in-memory terminal confirmation counts a spawn. Pre-spawn failures have zero spawns only when established; unknown is NULL. Requirements and dry-run calls without a run are non_job even on patient-analysis deployments. Golden installer calls are not user attempts.
- Cache enums align with revision 2. Attempt version comes from the verified installed manifest, so failed installations may lack attempt version; accepted registry version remains on the run/request. Conflicting installed digests are counted as identity conflicts and do not overwrite the first verified run digest.
- NW2: idle, bounded, rotating recovery scans yield to queued observations. NW3: report marker reset after report generation. NW4: an explicit conservative operator flag, `BREMEN_ANALYTICS_LOCAL_OWNERSHIP_CONFIRMED=true`, is required to enable automatic recovery. The flag is a **new operational configuration clarification**, default false. Operator must verify the local POSIX volume, single physical host and safe lock semantics, and disable recovery before storage relocation. Hostname is not used. This flag is not automatic proof of filesystem topology. Without confirmation recovery is intentionally disabled and uncertainty visible. The existing deployment draft does not yet show this flag; update it only through human/reviewer-approved documentation, not an additional coder edit.
- SQLite main DB cap is checked on open and every connection sets max_page_count; physical WAL high-water is a conservative soft refusal after PASSIVE checkpoint. If allocated WAL remains too large, telemetry stays degraded until the operator can safely resolve storage; no destructive retention/truncation or retry storm is introduced. Recovery scans are deferred while busy or degraded. Actual Linux container storage and performance remain unverified.
- NW1: full `ruff check .` still required; baseline 2670 violations, SHA-256 `3b96b165898a306ac6b6752030b0a110f60c0381e485299f5186df3ec232358d`. No `ruff --fix`, repository-wide cleanup, or suppressions. Local validation compares diagnostic identity and mapped unchanged source lines; human confirms original Ruff version. This report must retain the actual lint exit code.

## Validation actually performed in the authoring environment

- Reopened the exact revision 2 plan and schema. Read pinned repository source through the GitHub connector; the source blobs used by the installer are recorded in `integrate.py`. Checked all exact replacement anchors against those blobs; repeated method/route anchors are handled intentionally. Full generated integration source is compiled during installer preflight, before any writes. The full private repository and its dependency/release fixtures were not mounted in the authoring container.
- Python 3.13.5: `PYTHONPATH=<bundle>/overlay/src python -m pytest -q <bundle>/overlay/tests/test_obs01_storage.py --tb=short` — **18 passed** (last run 1.69 s). Real stdlib SQLite/WAL, owner lock subprocess, concurrent writers, schema reopen, replay/conflict, missing parents, unhealthy ACK, locked DB, queue overflow, bounded shutdown, simulated full DB, WAL high-water and facade lifecycle exercised. No private dependencies were installed.
- `python -m compileall -q <bundle>` — exit 0 for all authored new Python modules, tests and delivery scripts. Ruff was not installed in the authoring environment. No full Bremen test pass, CI coverage pass or private golden result claimed.
- The installer and local validation helper are external to repository scope. The new jobs/runtime tests are supplied but not executed against the full Bremen checkout here. Run them and existing IR04/IR05/hygiene/architecture/full regression with the local validator. Actual local results are appended below by the human-run validator, not invented by this report.

## Safety-invariant test mapping (required evidence)

| Project-contract invariant | Proposed or existing evidence | Status at authoring |
|---|---|---|
| Required H5 metadata validation, target/control binding, same patient/opposite side | Existing scientific/input-validation and Aramina workflow tests in full suite; new route/service tests preserve Aramina request validation and side-aware reuse | Full checkout tests pending; no real H5 or patient inputs used |
| Feature schema/order and model threshold unchanged | Existing IR03/04/05 release/worker and model-runtime tests; five frozen release golden acceptance per PR0174 | Existing science files untouched by candidate; runtime regression and real frozen-release evidence pending |
| Trusted checksum-verified model artifacts | IR04 trusted manifest, checksum mismatch, READY and golden tests; new cache disposition integration test | Actual IR04 suite pending |
| Prediction/model identity/checksum/feature schema/threshold/QC outputs preserved | Existing Standard Model Result and API/report contract tests; new disabled/degraded job tests and existing fake-worker output checks | Full checkout tests pending |
| Matador system of record and supplementary decision-support wording | No result schema, report content, model artifacts, clinical wording or Matador changes in frozen scope | Static boundary only; independent diff review pending |
| Platform paths abstracted; no patient/source/output data in analytics | New schema field allowlist, `test_safe_observation_schema_rejects_unrestricted_payloads`, `test_facade_request_run_attempt_and_reuse_order`, HTTP/job privacy and runtime fixture tests | Local contract/facade tests passed; full integration privacy tests pending |
| Persistence/failure isolation | 18 executed storage/collector tests; planned real job/runtime failures, full regression | Storage tests pass; full integration and operational volume acceptance pending |

## Unresolved acceptance and rollback

Full repository Ruff baseline comparison, all new integration tests, regression suite and 80% CI coverage remain mandatory. Real container replacement, host reboot, production mounts/UID, frozen-release parity, overhead measurements, protected evidence and central monitoring acceptance remain pending according to OBS-007. No production activity, credentials, model artifact changes, new dependencies, AWS calls, release publishing or Git mutations were performed. Feature flag remains off until separately authorized validation/deployment. Rollback uses the existing OBS007 rollback draft; do not delete the database or modify clinical data.

## Boundary confirmations

Plan and review artifacts are unchanged by the candidate. No dependency, Docker, CI/CD, scientific algorithm, Worker Protocol, model weight, threshold, timeout, semaphore, source binding or report schema changes are intended. No independent review verdict is asserted. Human captures sanitized evidence and performs Git actions. Next action: checked local installation, local validator, independent precommit review, then human commit/push and mandatory CI before merge.

## Targeted lint follow-up (NW1)

The first local validation on Python 3.13.12 / Ruff 0.17.2 reported 37 OBS-01 tests passed, 158 IR/architecture tests passed, and 4587 passed / 19 skipped in the full suite. Ruff reported 29 unmatched diagnostics above the 2670-violation baseline. These results apply to the pre-repair candidate, not the revised files. Original evidence is retained in `implementation-validation/` outside Git. The follow-up touches exactly seven already-approved Python paths: contracts, lifecycle, storage, subprocess_runtime, and the three OBS01 test files. UTC aliases, dictionary literals, two nested statements and eight import blocks are corrected. The nine existing broad exception handlers (including two logging-handler catches) are intentional analytics isolation boundaries. Each receives a narrow, reasoned BLE001 annotation; the two logging-handler catches additionally receive S110 annotations because recursive/raw exception logging would defeat the fail-open/privacy contract. No exception handler is removed or narrowed; no global lint settings are changed. These are explicit safety-boundary exceptions for independent review, not a waiver of unrelated lint errors. No `ruff --fix` is run. The repair tool derives import-only edits from the captured Ruff diagnostic suggestions, checks actual AST import-block boundaries, import and comment inventories and non-import AST, then checks candidate files using the local Ruff version before any writes. The plan, reviews and clinical contracts are unchanged. Final validation is rerun against the repaired files and stored separately in `implementation-validation-r2/`; coverage and independent review remain mandatory.

## Local checkout validation

Human-executed validation on the checked-out repository. Full command logs are kept outside Git. Independent precommit review and CI remain required.

| Command | Exit code | Evidence log |
|---|---:|---|
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python --version` | 0 | `python-version.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m pytest --version` | 0 | `pytest-version.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m ruff --version` | 0 | `ruff-version.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m ruff check .` | 1 | `ruff.log` |
| `python -m ruff check . --output-format json` | 1 | `ruff-after.json` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m compileall -q src tests` | 0 | `compileall.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m pytest -q tests/test_obs01_storage.py tests/test_obs01_jobs.py tests/test_obs01_runtime.py` | 0 | `obs01.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m pytest -q tests/test_ir04_release_cache.py tests/test_ir05_subprocess_runtime.py tests/test_bremen_dependency_hygiene.py tests/test_platform_architecture_pr0162.py` | 0 | `ir-regression.log` |
| `/Users/alexred/Projects/Python/Bremen/.venv/bin/python -m pytest -q` | 0 | `full-suite.log` |
| `git diff --check` | 0 | `diff-check.log` |
| `git diff --cached --check` | 0 | `staged-diff-check.log` |
| `git status --short` | 0 | `status.log` |

- Ruff baseline: 2670 existing violations; original SHA verified. Diagnostic comparison uses unchanged source-line mapping, not just count. The original baseline did not include a machine-readable Ruff version; human must confirm the same local version was used.
- Ruff unmatched diagnostics: 0.
- Focused tests exit: 0; IR/architecture regression exit: 0; full suite exit: 0.
- Local coverage exit: not run; CI 80% remains mandatory.
- Production/frozen-release scientific parity, real container replacement, overhead and central monitoring acceptance were not established by this run.
- Local candidate gate: PASS (subject to human Ruff-version and independent review/CI gates).
- No automatic Git mutations, package installations, or production changes.
