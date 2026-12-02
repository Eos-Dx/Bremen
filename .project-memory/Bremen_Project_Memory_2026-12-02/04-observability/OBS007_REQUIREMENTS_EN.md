# BREMEN-OBS-007 — English requirements and acceptance crosswalk

Source: `../audit/raw/BREMEN-OBS-007-original.txt`, 1,275 lines; original preserved byte-for-byte. This is an English operational restatement and index, not a literal translation. The original remains binding where greater detail is needed. Implementation is proposed, not completed. Read the five-PR amendment alongside this document.

| Source section / lines | English requirements | PR |
|---|---|---|
| 1–2 / 1–97 | Persistent scientific execution analytics beyond HTTP: distinguish model popularity, requests, patients, real runs, reuse, latency, peak CPU/RAM/I/O and failure stage. Reuse Lightsail and central monitoring stack; no new limits/services. | All |
| 3 / 101–147 | Audit job service/repository/models, events, subprocess runtime, registry/catalog/cache, Worker, orchestrator, XRD and aux lifecycle, reports, S3, Docker and ADR 0019/IR-04–07. Confirm actual call paths and reuse semantics. Produce architecture audit before implementation. | 01 |
| 4 / 151–226 | SQLite stdlib, host persistent directory mounted into container; database/WAL/SHM together; WAL, foreign keys, busy timeout, schema versions, transactions, idempotency, indexes, bounded retention and explicit durability. Preserve across restart, replacement, upgrade and reboot. Config flags/paths and interval/retention/tracing. | 01,05 |
| 5 / 230–446 | Normalized requests, logical runs, attempts, nested stage records, scoped resource measurements and inventory. Record start before completion, terminal errors and interrupted/unknown; preserve domain statuses. Model inventory is a projection of registry. | 01–04 |
| 6 / 450–477 | Investigate durable reports, S3 execution manifests, job metadata/audits. Import only trustworthy records idempotently with source and incompleteness markers. No fabricated latency/resource metrics, S3-object run counts or misclassified tests. | 05 |
| 7 / 481–572 | Distinguish actual XRD preprocessing, model execution, pure inference where observed; include queue, input, registry, cache download/install, worker, validation/report and job completion. Monotonic durations, UTC timestamps, nested/concurrent stages not summed blindly. | 02 |
| 8 / 576–701 | Per-run/stage CPU user/system/total seconds, mean/peak cores and defined utilization; baseline/mean/peak/final memory with RSS/PSS/cgroup semantics; logical vs storage I/O vs working dir footprint; peak process count, method, scope, interval and coverage. /proc or justified psutil/cgroup, no privileged infrastructure or changes to termination/limits; 250ms initial interval, aggregate in memory and benchmark overhead. NULL for unavailable. | 03 |
| 9 / 705–765 | Model and version counts, request share, executions, success/failure, reuse, active, capacity/timeout, mean/median/P90/P95/P99/max latency/resources with sample count. Patient identity must be authoritative; unique-patient counting only after privacy approval. Separate analyses from patients. | 01,04 |
| 10 / 769–799 | Separate semantic request, running/completed job reuse, release-cache hit/miss and actual inference; independent counters. | 01,04 |
| 11 / 803–847 | OpenTelemetry, one logical scientific run trace, HTTP/threadpool/subprocess/aux propagation; safe approved receiver through Alloy/Tempo. Preserve Worker compatibility; versioned optional extension if frozen releases limit visibility. SQLite/metrics independent of sampling or export. | 02 |
| 12 / 851–928 | Central Prometheus with controlled labels and types, durable aggregates from authoritative accounting, restart/retention semantics, scientific buckets, textfile or protected endpoint. Verify relabel rules. No patient/job/request/trace IDs, S3 keys, paths, arbitrary exceptions or scientific outputs in labels. | 04 |
| 13 / 932–978 | Filtered CSV exports of all six tables and performance summary. Consistent SQLite backup API/snapshot, integrity verification, restore test, approved encrypted separate S3 prefix, frequency/retention/IAM. No new AWS resources without approval. | 05 |
| 14 / 982–1004 | Dynamic model families/versions/releases/install state, artifact sizes from manifests, installed footprint without scanning whole bucket/cache continuously. | 04 |
| 15 / 1008–1077 | Existing dashboards: 04 Production Overview (top-level), BRM-04 Scientific Runtime & Release Cache, BRM-05 Model Fleet & Execution Performance. Gauges first, KPI next, numbered groups and dividers, charts/tables below, Last 3 days, No Data not zero. Metrics contract and PromQL only; live Grafana separately approved. | 04 |
| 16–17 / 1081–1137 | Scientific invariants; unchanged weights, math, feature ordering, thresholds, contracts, timeouts, reuse, semaphore, integrity and READY. Isolate analytics/SQLite/disk/sample/trace/backup failures, expose loss and coverage; allowlist safe attributes; operational analytics separate from clinical audit. | All |
| 18 / 1141–1187 | Original A–H workstreams consolidated into exactly five dependent PRs; stop at failed or blocked gates. | All |
| 19–20 / 1191–1275 | All acceptance criteria below; required seven docs; minimal mount diff; no autonomous production, central EC2, Grafana or IAM changes. | All |

## Required acceptance checklist (original criteria 1–20)

- [ ] 01 SQLite history survives container replacement.
- [ ] 02 Migrations repeat safely.
- [ ] 03 Every observed logical run recorded (coverage and loss explicit).
- [ ] 04 Failed/interrupted runs retained.
- [ ] 05 Redelivery idempotent.
- [ ] 06 Requests, reuse and real executions distinct.
- [ ] 07 XRD preprocessing timing independent where it exists.
- [ ] 08 Model execution timing independent.
- [ ] 09 Peak memory measurement semantics proven.
- [ ] 10 CPU time/utilization distinct.
- [ ] 11 I/O and temporary footprint distinct.
- [ ] 12 Resource attribution excludes unrelated processes.
- [ ] 13 Missing measurements are not zero.
- [ ] 14 Existing scientific regression/golden outputs unchanged.
- [ ] 15 Analytics failure does not change scientific outcomes under agreed policy.
- [ ] 16 No patient data leaked through metrics, traces or logs.
- [ ] 17 Backup/restore verified.
- [ ] 18 CSV matches SQLite.
- [ ] 19 New catalog models appear without hardcoded IDs.
- [ ] 20 Instrumentation overhead measured/documented on representative fixtures.

## Documentation deliverables (future, not generated implementation evidence)

`BREMEN_OBS007_ARCHITECTURE_AUDIT.md`, `BREMEN_OBS007_IMPLEMENTATION_REPORT.md`, `BREMEN_OBS007_DATABASE_SCHEMA.md`, `BREMEN_OBS007_METRICS_CONTRACT.md`, `BREMEN_OBS007_RESOURCE_ACCOUNTING.md`, `BREMEN_OBS007_DEPLOYMENT.md`, `BREMEN_OBS007_ROLLBACK.md`. Place in current repository doc conventions. Do not present design notes as completed audit, schema, benchmark or deployment reports. All status boxes above remain unchecked until evidence exists.
