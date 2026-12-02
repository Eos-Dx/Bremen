# Roadmap amendment — BREMEN-OBS-007

Date: 2026-12-02 | Status: proposed; not merged or deployed.

## Sequencing

Insert a five-PR observability block at the next safe merge boundary, before further independent-release/self-service feature development. Preserve completed gates, IR-01–IR-08, the historical G-DEP-1 CLOSED gate, scientific acceptance and outstanding tasks. Resume the interrupted release roadmap after OBS-05 acceptance. OBS-01–OBS-05 are logical IDs, not allocated GitHub PR numbers. Verify HEAD and reconcile the October App Runner roadmap with the reported Lightsail deployment; do not mark historical IR gates complete without evidence.

Source: BREMEN-OBS-007 request dated 2026-12-02; read-only review of Eos-Dx/Bremen main ROADMAP.md, pyproject.toml, jobs/service.py, events/store.py, jobs/repository.py, runtime/subprocess_runtime.py and models/release_cache.py. Full architecture audit and deployment/central receiver verification remain part of OBS-01. No production changes authorized.

## Architecture and invariants

Reuse FastAPI, job service, registry, ReleaseCache, existing subprocess supervisor and file-based bremen.worker.v1 protocol. One request record per semantic model submission (including known rejections), one run per logical job, attempts per runtime invocation, nested stage records and scoped resource summaries. Separate running-job reuse, completed-result reuse, release cache hit/miss and actual predict invocation. No extra orchestrator or job queue. SQLite is authoritative for durable observed analytics; central Prometheus consumes derived aggregates, Tempo receives OpenTelemetry traces via existing Alloy, Loki correlates safe structured logs. No new infrastructure services or CPU/RAM limits. No raw patient data, credentials, input paths, S3 keys, predictions or unfiltered exceptions in telemetry. Unique patient count remains unavailable until authoritative privacy-reviewed identity method is approved. No changes to scientific weights, thresholds, feature order, preprocessing maths, reuse, semaphore, deadlines, process-group termination, READY or existing API contracts. Frozen release payloads never mutated in place.

## Five dependent PRs

| ID | Scope | Completion gate |
|---|---|---|
| OBS-01 | Architecture audit, persistent SQLite, lifecycle accounting | Durable request/run/attempt identity and failure outcomes; restart/replacement, idempotency, concurrent submission/reuse and privacy tests |
| OBS-02 | End-to-end traceability and scientific stage timing | Correlated HTTP/job/worker traces, safe failure stages, verified stage timing; frozen release limitations explicit; no scientific changes |
| OBS-03 | Scoped CPU/RAM/I/O/temporary storage accounting | Concurrent process attribution, documented accuracy and overhead; no new resource limits; missing data explicit |
| OBS-04 | Durable aggregates, Prometheus/Grafana contract and model inventory | Valid metrics and PromQL; bounded cardinality, restart-safe totals, dynamic model versions, trace/log correlation, no fabricated data |
| OBS-05 | Historical recovery, CSV, backup/restore, deployment and verification | Integrated acceptance evidence, retention, restore, rollback, scientific parity and production deployment runbook |

### OBS-01 — Durable execution ledger

- Audit named lifecycle functions, ADR-0019, HTTP policy, background executor, report generation, worker operations, auxiliary preprocessing, release cache, model inventory, durable reports and actual deployment. Document `BREMEN_OBS007_ARCHITECTURE_AUDIT.md` before code.
- Add small platform-owned observability package following existing conventions; sqlite3, schema migrations, WAL, FK, busy timeout, explicit durability (propose synchronous FULL until benchmark justifies alternatives), bounded storage/writes; bind mount host `/var/lib/bremen/observability` -> `/var/lib/bremen-observability` with permissions verified. Feature flags and safe no-op fallback.
- Persist model_requests, analysis_runs, execution_attempts and schema for stage_executions/resource_measurements/model_inventory. Use UTC + monotonic time for durations; stable event identifiers, transactional UPSERT and explicit lifecycle transitions. Run record before executor submission; distinguish actual process start from attempted invocation and capacity rejection; record validated model identity and installed digest when known. Unknown/rejected IDs normalized for metrics. Preserve original locks/reuse criteria, avoid storage I/O under job/submission locks where feasible. Cover synchronous, background and early HTTP rejection paths without double counting.
- Reconcile unfinished runs only for confirmed dead runtime instances; mark unknown/interrupted, not fabricated failure/success. Fail open for operational telemetry unless existing mandatory audit differs; bounded queue/timeout, visible loss and degraded health. Do not claim lossless tracking during disk failure. No new patient identity scheme without approval.
- Tests: duplicate event, simultaneous duplicate requests, process restart, schema migrations, database failure/lock/disk full, safe metadata, both Bremen and Aramina paths. Deliver database schema doc.

### OBS-02 — Traces and scientific stage timing (primary traceability milestone)

- Programmatic FastAPI instrumentation with OpenTelemetry API/SDK and OTLP HTTP exporter, pin compatible versions after Python 3.13/lock audit. No blanket auto-instrumentation. W3C trace context, explicit capture/attach/detach at `_executor.submit` boundary; run span remains active through completion; reuse request links to old run rather than creating a fake run. Use one correlation ID independent of sampling. Structured log correlation, route templates, safe error codes, no raw headers/body/query/exception payload. Suppress noisy polling/health traces or sample separately; no polling counted as model request.
- Explicit spans/timing at actual job service, executor, ReleaseCache, runtime supervisor and report boundaries. Use perf_counter_ns + UTC, nested/parallel spans not summed for end-to-end. Separate queue, input, model resolution, cold/warm release prep, requirements/validate/predict, worker wall time, report. Map failure stage/status and safe error code using existing semantics. Do not label entire predict subprocess as mathematical inference.
- `_invoke` currently installs before nonblocking candidate semaphore. `_spawn_and_supervise` starts a new process session and communicates with timeout. Do not change that order, deadline or termination. Propagate only approved context across subprocess boundary; no credentials in worker environment. For frozen v1 releases, use observed boundaries; separate XRD and actual model inference only where verified instrumentation exists. If not possible, document blocked acceptance and introduce optional versioned telemetry extension through separately published release(s) and golden parity; no incompatible v1 change or silent mutation. A missing boundary is NULL/unsupported, not guessed.
- Existing Alloy private receiver over VPC peering and TLS/mTLS subject to verification/approval; bounded batch exporter, timeouts, feature flag, sampling independent of ledger. Start full scientific run sampling only if representative volume/overhead is acceptable; otherwise explicit sampling policy. No claims all traces delivered. Tests: context across concurrent jobs, reuse, error stage, timeout, disabled/exporter down, privacy, golden parity.

### OBS-03 — Resource accounting

- Use existing process-group supervisor. Linux /proc process identity (PID + start time), process-tree/group membership, sampled observed RSS (not unique physical memory), CPU user/system seconds, core utilization and I/O counters; optional psutil only after dependency review. Start at launch, sample initially 250 ms configurable, aggregate in memory, capture exit/failure where feasible. Avoid PID reuse and foreign process inclusion; short-lived descendants and missing final counters explicitly partial/unsupported. Do not change process group termination or grant privileges/Docker socket. Evaluate cgroup v2 only if existing safe per-run scope available; container-wide counters not per-model.
- Separate actual storage I/O and logical read/write counters from temporary working directory footprint. Scope to known work dirs with bounded sampling; no repeated whole cache scans. Nested per-stage metrics only with credible process/stage attribution; otherwise report attempt scope. Document sample_count, interval, method, coverage, status. CPU seconds plus mean/peak cores and capacity denominator; 1 core=100% of a core, on 2 vCPU=50% host capacity. Sampled peak is not kernel peak. No sum of overlapping peaks.
- Benchmark representative fixtures with instrumentation off/on, cold/warm, concurrent runs; document CPU, memory, latency overhead and accuracy. Set acceptance budget after baseline, proposed warm median latency overhead <=5% on controlled repeated tests (not measured). Do not claim impossible stage precision. Deliver resource accounting doc.

### OBS-04 — Metrics and dashboards

- Use SQLite-derived consistent aggregates, one durable counter/histogram mechanism. Preserve cumulative totals/buckets across retention via transactional rollups or documented epoch/reset design; no double count from OTEL and SQL. Monotonic cumulative totals, histogram suitable for seconds-to-minutes scientific runs, observation counts, gauges for active runs and storage, exporter staleness and telemetry loss metrics. Historical percentiles exact from retained records or documented approximate histograms; no P99 claim from tiny samples.
- Prefer existing Node Exporter textfile collector with atomic snapshot (.prom temporary rename), verified permissions and scrape/relabel config; alternatively protected application endpoint if approved. Separate operational counters for persistence/export failures from durable execution totals. Avoid public metrics endpoint. No per-run/job/trace/patient identifiers as metric labels. Bound registry-derived model/version/workflow/stage/operation/outcome/environment dimensions, unknown labels and version churn.
- Model inventory as read-only registry/release-manifest projection, no bucket scans or hardcoded five-model list. Distinguish logical analyses, execution attempts, actual predicts, requests, reuse, capacity rejections, cache hits/misses, outcomes, and patient analyses vs unique patients. Time/resource distributions include counts and missing measurement coverage.
- Metrics contract + PromQL examples for existing 04 Bremen Production Overview, BRM-04 Scientific Runtime & Release Cache, BRM-05 Model Fleet & Execution Performance; link Tempo/Loki with safe trace IDs outside metrics labels. Gauges top, large KPIs, numbered groups, separators, default Last 3 days, No Data not zero. Live Grafana changes separately authorized. Deliver metrics contract.

### OBS-05 — Production readiness

- Historical importer only for trustworthy durable records with deterministic identities, source provenance and incomplete-data status. Do not infer timing/CPU/RAM or count S3 objects as runs; separate test/validation traffic. If unavailable, record coverage start date and no backfill.
- Filtered CSV exports for all six tables and model_performance_summary, consistent snapshots, safe output paths and retention. SQLite backup API, integrity_check, tested restore including WAL awareness. Propose daily backup and bounded retention after volume review; encrypted separate analytics S3 prefix with approved IAM, not model/catalog prefix. No new resources without approval.
- Validate all five existing model variants using existing test fixtures and golden suites, expected failures, HTTP contract/report, concurrent requests, reused jobs, actual cold/warm release and storage/trace outages. Verify container replacement, host reboot (authorized), telemetry privacy, backup and restore, retention, resource overhead, dynamic registry identities and metric consistency. No real-patient testing. Record unresolved measurement gaps and block full acceptance where mandatory. Deliver implementation report, deployment and rollback runbooks; minimal persistent mount diff, flags, stop/drain/backup before replacement, previous image rollback without deleting analytics, schema compatibility, preserve volume. Production and central changes require explicit approval.

## Scope coverage and deliverables

RUN-007A/B/C -> OBS-01; D and tracing part of F -> OBS-02; E -> OBS-03; metrics part of F and inventory -> OBS-04; G/H and historical recovery -> OBS-05. Verification in each PR, not only final PR. All 20 original acceptance criteria remain binding; internal scientific stage measurements and unique-patient methodology may be explicitly blocked until verified rather than invented.

Required docs (within existing repo structure): BREMEN_OBS007_ARCHITECTURE_AUDIT.md, DATABASE_SCHEMA.md, METRICS_CONTRACT.md, RESOURCE_ACCOUNTING.md, IMPLEMENTATION_REPORT.md, DEPLOYMENT.md, ROLLBACK.md (all with BREMEN_OBS007_ prefix). No parallel documentation system.

## Stop conditions / owner decisions

1. Confirm actual deployed image SHA and branch; reconcile current Lightsail deployment with repository roadmap. Assign actual PR numbers only at opening. Preserve G-DEP-1.
2. Confirm worker/plugin stage visibility and approve versioned telemetry extension if required. No silent changes to frozen artifacts. Full separate scientific stage acceptance remains pending until measured.
3. Verify private Alloy receiver/TLS, existing textfile/relabel mechanism, permissions, retention/backup IAM and operational failure policy. No production modifications by planning agent.
4. Approve privacy method before counting unique patients; until then report patient analysis events only.
5. Resume self-service Reference Builder, immutable S3 publication, controlled promotion/rollback and scheduled golden validation only after OBS-05 gates are satisfied or explicitly accepted exceptions recorded by owners. Reuse this ledger and trace interface for future release validation runs with distinct environment/run kind.
