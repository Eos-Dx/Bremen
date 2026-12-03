# BREMEN-OBS-007 — architecture audit (OBS-01, PR0175)

Date: 2026-12-03. Scope: static audit of repository source at main commit `14eeaea7297e19337e29c40fe866f0d2ed0ebeca`, after PR #238. Authoring evidence: read-only GitHub connector, actual file contents and blob identities; no live production access, no checkout/runtime test, no clinical certification. The original requirements and migration history are preserved in the already merged Project Memory snapshot; this report does not duplicate restricted originals. Source links below use the pinned revision, not mutable main.

## Findings and integration map

| Pinned source | Lines / symbol | Observation and consequence |
|---|---|---|
| [CLI](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/__main__.py#L151-L225) | `_handle_serve`, `_handle_serve_fastapi` | Both call the FastAPI serve helper. Do not instrument retired `api/server.py` (not found at pinned revision). |
| [ASGI server](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/fastapi_server.py#L26-L111) | `_FACTORY_TARGET`, `uvicorn.run` | `bremen.api.http.app:create_app`; health/access redaction exists, one app factory. Source default is not proof of production command or number of processes. |
| [App composition](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/http/app.py#L10-L100) | `lifespan`, `create_app` | Startup initializes S3 discovery or legacy registry, then yields. Add lifecycle initialization here, not on import. Preserve current app and error handling. |
| [Job HTTP route](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/http/routers/jobs.py#L15-L286) | `demo_jobs_create_route` | Auth, JSON, Pydantic, action, Aramina validation, ambiguous/missing source, source resolution, patient binding, then submit. HTTP 200 reuse / 201 new job. Many early errors occur before job service, so job-service-only monitoring is insufficient. Input/source staging happens before scheduling; queue duration excludes it. Never persist raw response or rejection text. |
| [API request contract](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/fastapi_contracts.py) | `JobCreateRequest` | Default workflow Bremen; model_id optional; action default empty. Existing delete_report branch is not a scientific request. Contract contains source, H5 and patient metadata, explicitly excluded from analytics. |
| [Job service](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/jobs/service.py#L88-L229) | `create_analysis_job` | Generates job/request UUIDs. Missing model resolution failure can create a failed job before scheduling. Normal path inserts queued job then submits to existing executor or executes synchronously. Record reservation before scheduling, not only on success. |
| [Job service](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/jobs/service.py#L232-L421) | `_fail_job`, `_execute_analysis_job`, `_run_analysis_job` | Two job threads (`max_workers=2`, L47). Executor entry sets running; exceptions go through `_fail_job`; normalization has early failure return; report generation occurs after first completed_at assignment, then status/time updated again. Capture final end after report handling, not first completed_at. |
| [Reuse](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/jobs/service.py#L424-L449) | `submit_analysis_job` | Under submission and jobs locks compares source_key/workflow/model/patient/side; **no status filter**. Nonempty source_key required. May return failed, queued, running or completed job. Reuse is not necessarily result hit. Do not alter key, locks, or reuse semantics. Never persist key or patient/side. |
| [Job repository](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/jobs/repository.py) / [models](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/jobs/models.py#L81-L130) | package-local state; `AnalysisJob.to_dict` | Jobs/locks/providers/uploads process-local. Public serialization includes sensitive input_summary and workflow results. Ledger is a separate projection, not a new job repository; do not serialize whole job. |
| [Event store](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/events/store.py#L80-L253) | `BoundedEventStore` | In-memory retention/eviction; not durable. Existing event sink failures handled separately. No bulk copy of event details into SQLite. |
| [Executor](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/runtime/executor.py#L27-L215) | `execute_model`, `execute` | Runtime validate -> optional patient binding -> predict -> project. Independent executor request UUID; job_id bridges. Normalization/source checksum before model stage; descriptor may be absent/not ready. Existing failure projection catches exceptions. Some `descriptor.telemetry` receives scientific features, model input or exception: do not redirect to operational ledger. Use only coarse allowlisted outcome facts. |
| [Registry](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/models/registry.py#L27-L108) / [catalog](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/models/catalog.py#L100-L175) | `RegistryModelEntry`, `resolve_model` | Version/workflow from validated registry, runtime_release private. Explicit/default resolution has typed rejection paths. Do not change existing validation or publish digest in public response. Unknown request IDs are not metric dimensions. |
| [Runtime registry](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/runtime/registry.py#L140-L203) | `_candidate_runtime_for`, `get_descriptor_for_model` | Validated runtime_release selects SubprocessRuntime, otherwise legacy in-process runtime. No fallback for configured release on install failure. Preserve boundary. |
| [Runtime](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/runtime/subprocess_runtime.py#L246-L319) | `model_ready`, public operations, `_invoke` | `model_ready` means configured, not READY on disk. Three separate operations requirements/validate/predict; decode happens after `_invoke`. `_cache.install` precedes semaphore acquire. `_CANDIDATE_SEMAPHORE=threading.Semaphore(1)` at L122; nonblocking capacity rejection, no queue at this boundary. Install may occur concurrently outside this semaphore. |
| [Supervisor](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/runtime/subprocess_runtime.py#L393-L532) | `_terminate_process_group`, `_spawn_and_supervise`, `_read_and_validate_result`, `_run_worker` | Stage request/input, Popen direct argv, restricted env, new session, communicate deadline, killpg on timeout, validate result and clean exit, always clean job dir. Only successful Popen proves spawn; cache/capacity/staging failure is not spawn. No changes to execution policy, no disk I/O in spawn hook. |
| [ReleaseCache](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/models/release_cache.py#L272-L325) | `install` | First READY check, fetch/parse/compat/admit, digest lock second READY check, download, env install, smoke, atomic READY. Distinguish immediate vs raced hit and actual cold installation. Golden/install child processes separate from user invocations. Verified `InstalledRelease` fields (L136–148) give release digest/manifest. |
| [Worker protocol](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/contracts/worker_protocol.py) / [entrypoint](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/ml_plugin/entrypoint.py) | `bremen.worker.v1`, typed error codes, main | File-based terminal contract; `predict_model` explicitly notes no structured feature event and on_features no-op for current release runtime. Existing entrypoint source does not prove installed release bytes or auxiliary boundaries. No internal scientific spans inferred from wall time; OBS-02 must verify release-level telemetry or publish compatible new release. |
| [Model preflight](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/model_requirements.py) / [router](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/api/http/routers/models.py) | `_runtime_input_requirements`, `run_model_pipeline_dry_run` | Operations may occur outside a job. Do not invent patient jobs or submissions for preflight. Standalone runtime attempts in serving process retain nullable run_id, explicit non_job activity. Verify exact preflight call path in implementation tests. |
| [Reports](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/src/bremen/platform/reports/service.py#L304-L379) | `_generate_job_reports`, `_find_existing_completed_report` | Job report metadata derived from providers; helper searches process-local jobs for available completed report. This source does not establish durable historical report availability. Import audit remains OBS-05; no S3 object-count proxy. |
| [Dockerfile](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/Dockerfile#L60-L106) | production stage | Python 3.13-slim, non-root user bremen, default `serve` 8080, historical preprocessing venvs remain. Host mount must be writable by actual numeric UID/GID. No image rebuild necessary for planning. Do not infer actual container command from image default. |
| [Quality CI](https://github.com/Eos-Dx/Bremen/blob/14eeaea7297e19337e29c40fe866f0d2ed0ebeca/.github/workflows/quality.yml#L56-L96) | dev deps, compile, pytest-cov | Existing 80% coverage gate. pytest-cov declared dev dependency but local availability must be checked. No `--no-cov` assumption. ECR workflow separate from model publication; no CI changes. |

## Observed lifecycle and concurrency

```mermaid
flowchart TD
  A[POST jobs: auth and semantic intent] --> B[Schema and source validation]
  B -->|reject| X[Request only: safe rejection]
  B --> C[submit_analysis_job]
  C -->|existing match any status| R[Request linked to observed job]
  C -->|new| D[create_analysis_job: reserve]
  D --> E[Existing thread executor or sync path]
  E --> F[Workflow resolution and normalization]
  F --> G[SubprocessRuntime operation]
  G --> H[ReleaseCache install or reuse]
  H --> I[Nonblocking semaphore]
  I -->|rejected| J[Attempt: no spawn]
  I --> K[Stage and Popen]
  K --> L[One-shot Worker and possible auxiliary children]
  L --> M[Result validation and projection]
  M --> N[Report generation and final status]
  A -. safe observation .-> Q[Bounded writer queue]
  D -. safe observation .-> Q
  G -. safe observation .-> Q
  N -. safe observation .-> Q
  Q --> S[(Persistent SQLite)]
```

Repository proves two executor threads and one candidate invocation admission per application process, not two inference workers, not three persistent model workers, and not a host-wide limit. The semaphore covers one admitted operation at a time (not release installation and not entire logical job). A process can spawn auxiliary children/native threads. Need inspect actual process tree and deployed image before production performance claims. No changes to limits or supervision. Existing scientific execution contracts and IR04 READY integrity remain binding.

## Ownership and migration evidence

ADR 0019 and architecture-and-contract retain the Harness/Runner/Worker/ML-plugin separation; no plugin imports into new platform instrumentation. October docs refer to App Runner and pre-implementation target design; preserve historic text and use rebaselined roadmap plus observed evidence for current sequence. PR0174 plan establishes narrow probability tolerance `1e-12`, discrete fields exact. Project Memory records five Linux release installations and historical tests; user subsequently reported Lightsail production. Production topology, image digest, active DNS, process count and actual mount permissions have not been independently inspected in this audit. IR08 legacy cleanup and complete model-six self-service acceptance are not proven; retain them as deferred gates. Do not mark clinical acceptance based on runtime parity.

## Observability decisions

OBS-01: stdlib SQLite, bounded queue, transactional writer, local persistent directory, runtime UUID and advisory-lock ownership, no OTel dependency. OBS-02: proposed OTel API/SDK + FastAPI + private OTLP via existing Alloy/Tempo; explicit context across executor, optional compatible Worker telemetry only if verified and separately versioned. OBS-03: supervisor-based CPU/RAM/I/O attribution; process identity and short-lived children caveats; no container totals claimed per model. OBS-04: durable aggregate metrics and registry projection; OBS-05: retention, export, backup/restore, historical evidence, deployment. No new services.

## Unresolved evidence / owner gates

| Item | Owner | Required evidence | Gate |
|---|---|---|---|
| Current production commit, image, process count, filesystem permissions and persistent mount | Human operator | Read-only sanitized runtime inspection; no credentials/raw env | Production activation, OBS-05 |
| Frozen release internal XRD/inference boundaries, auxiliary lifecycle | ML owner + platform reviewer | Actual verified release manifest/wheel source, golden parity for optional new release | OBS-02 / final latency acceptance |
| Durable historical reports and audit data | Data owner | Authorized safe metadata inventory; no patient data copies | OBS-05 |
| Patient identity/classification | Privacy/clinical owner | Approved trustworthy identity and scope; otherwise unknown | Unique patient KPI |
| OTLP receiver/auth, textfile collector/relabel, backup IAM | Monitoring/AWS owner | Approved private config and test evidence | OBS-02/04/05 deployment |
| Agent formats and file write policies | Human | Resolve .txt vs .md, report path and permissions; no self-approval | Before coder |
| Test/runtime evidence | Coder and reviewer | Actual pytest/CI/volume/overhead results | Implementation acceptance |

Static audit is complete for the named, retrieved source boundaries; no claim of dynamic execution or full audit of deployed wheel contents. Files not present at guessed obsolete paths were not treated as existing. Before implementation confirm remaining exact paths and test helpers locally; stop if source drift is found.
