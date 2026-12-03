# BREMEN-OBS-007 — proposed SQLite schema v1 (OBS-01)

Design contract, not an installed database. Implementation and measured results pending independent review. `PLAN.md` is normative; the reference SQL in the planning ZIP illustrates these entities and is locally smoke-tested but not production code.

## Identity and granularity

- `runtime_instances`: one initialized collector process UUID; lifecycle ownership via local POSIX advisory lock. Not PID-based recovery. Host/container metadata only if explicitly safe and verified; no raw host environment.
- `model_requests`: one analytics UUID per semantic submission. Separate from job's existing request UUID; a repeated user submission is a new request, technical redelivery of an event is not. `run_id` nullable for rejected/unobserved reuse, bind once. Distinguish admission from actual scientific result.
- `analysis_runs`: one service-generated job UUID (same value as `job_id`, one-to-one in current service). Logical run may exist before/without any Worker. Never derive unique patient count.
- `execution_attempts`: one UUID per public SubprocessRuntime operation, nullable run_id for standalone preflight/requirements. `spawned` independently records actual Popen. Separate admitted operation, actual process spawn and successful decode; predict spawn does not prove mathematical inference. Cache smoke/install not counted as user Worker attempts.
- `stage_executions`, `resource_measurements`, `model_inventory`: additive later schema versions, do not create empty unused v1 tables. Future stage IDs link run/attempt/parent; future resource scope/method/status explicit; inventory projection from Registry. Future trace_id nullable now. Deliberate W11 deviation: unused future tables deferred to additive migrations; all six analytical entities remain mandatory by OBS-05.

## Fields (logical schema; v1 SQL may use equivalent constrained representations)

| Entity | Required fields | Nullable / later enrichment |
|---|---|---|
| runtime_instances | owner_id UUID PK, created_at_utc | closed_at_utc, recovery status |
| model_requests | request_id UUID PK, owner_id FK, created_at_utc, environment, activity_kind, request_outcome (initial pending) | model_id, model_version, workflow_id, run_id FK, reused boolean, reuse_type, terminal_at_utc, recovered_at_utc, admission_duration_ms, failure_stage, safe_error_code |
| analysis_runs | run_id UUID PK, job_id UNIQUE, owner_id FK, created_at_utc, environment, activity_kind, phase | model_id/version/workflow, requested_release_digest, verified_release_digest, runtime_contract_version, trace_id, submitted/executor_entered/started/completed/recovered_at_utc, queue_duration_ms, telemetry_gate_delay_ms, execution_duration_ms, end_to_end_duration_ms, harness_status, outcome_category, failure_stage, safe_error_code |
| execution_attempts | attempt_id UUID PK, owner_id FK, operation, environment, activity_kind, started_at_utc, phase | run_id FK, model_id/version, requested/verified_release_digest, cache_initial, cache_outcome, admitted, spawned, worker_started/completed_at_utc, completed/recovered_at_utc, duration_ms, worker_wall_duration_ms, exit_status, timed_out, outcome_category, failure_stage, safe_error_code |

Use safe enum validation at boundary; SQL checks for boolean tri-state and nonnegative duration, phase and operation enums, FK and unique identity. UTC timestamps RFC3339 (consistent precision); elapsed durations integer milliseconds using monotonic clock only in originating process; missing facts NULL. `phase` lifecycle reserved/queued/running/terminal for run, started/terminal for attempt; terminal analytical outcome unknown on recovery, not false completion. `spawned=0` only proven pre-spawn failure/explicit no spawn, NULL if outcome unknown, 1 on observed successful Popen. No `0` substitution for missing duration. `harness_status` is original safe enum, `outcome_category` operational classifier. `request_outcome` pending/new_job/reused_job/reused_unobserved_job/rejected/error/unknown_outcome; linked accepted job can be retained even if response construction fails. Missing run parent: new_job stays new_job, reuse becomes reused_unobserved_job, run_id NULL and missing-parent coverage counter incremented; do not fabricate the parent or a rejected request. `reuse_type` queued/running/completed/other/unknown; no claim completed report exists merely from job status. `cache_initial` hit/miss/unknown; `cache_outcome` immediate_hit/raced_hit/cold_ready/cold_failed/unknown. cold_failed includes failures after the observed first miss even before install begins; unknown if first-check result not established. On release install success record verified manifest digest and version from InstalledRelease, not today’s registry for old reused jobs. If attempts unexpectedly observe distinct installed digests, do not rewrite known run digest; report conflict/unknown aggregate identity, retain per-attempt facts.

## Persistence and indexes

`PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `synchronous=FULL`, `busy_timeout=100`, `user_version=1`, bounded page count/queue/WAL monitoring. Set max_page_count on every writer open using actual page_size; no direct DB inode open/close, use sqlite3 and stat only. Repeat bounded owner-lock reconciliation every 60 seconds (32 owners per pass, rotating cursor); descriptor non-inheritable; daemon writer and bounded shutdown; unhealthy writer skips ack waits. Migrate under transaction and writer ownership; check actual version and schema, fail safely on incompatible/unrecognized DB. Index request created time/model version/workflow; run created time/model/version/outcome, owner/phase; attempt run_id/time, operation and outcome, owner/phase. Index cost measured later. No destructive migration. SQLite file, WAL/SHM, owner locks on same local persistent directory. No network filesystem/S3 DB. Queue, ACK, recovery and loss behavior exactly as PLAN. Idempotency via stable entity IDs and monotonic phase updates; compare immutable fields and terminal payload on replay, reject conflicts. Separate `unknown_outcome` for unresolved historical records; no fabricated elapsed time. No generic event-payload JSON column. Avoid storing raw clinical/diagnostic fields.

## Durable versus operational metrics

SQLite is authoritative for successfully committed observed records; dropped events and coverage gaps explicitly exposed. Do not claim exhaustive counts when unhealthy. Prometheus later derives counters/histograms from one accounting path, preserve monotonic totals across retention. Ledger records use high-cardinality run/attempt IDs internally; never use them as Prometheus labels. Future trace correlation remains independent of sampling. No public SQLite endpoint. Matador remains authoritative clinical system.

## Useful read-only query examples (after implementation)

```sql
SELECT model_id, model_version, request_outcome, COUNT(*) AS observations
FROM model_requests GROUP BY model_id, model_version, request_outcome;
SELECT model_id, model_version, outcome_category, COUNT(*) AS observations
FROM analysis_runs WHERE phase='terminal' GROUP BY model_id, model_version, outcome_category;
SELECT operation, COUNT(*) AS observed_operations,
       SUM(CASE WHEN spawned=1 THEN 1 ELSE 0 END) AS observed_spawns,
       SUM(CASE WHEN spawned IS NULL THEN 1 ELSE 0 END) AS unknown_spawns
FROM execution_attempts GROUP BY operation;
```

Filter environment/activity/time for production analytics, retain unknown as separate class. No patient count or pure inference duration claim. Median/percentiles and retention implemented in OBS-04/05 with observation counts.
