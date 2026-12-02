# Agent handoff — binding context and decision record

## Authority order

Read repository `AGENTS.md`, current `ROADMAP.md`, ADR 0019, actual manifests, current tests and implementation first. This memory records prior decisions, evidence and proposed sequencing; it cannot override the current contract. Check git HEAD, branch, dirty state, latest PR numbers and current production deployment before touching code. Keep the existing plan-review / precommit-review workflow. Preserve closed G-DEP-1 and all scientific parity gates.

## Current priority

Implement BREMEN-OBS-007 as five coherent dependent PRs, not eight isolated workstreams or an additional orchestration framework. Begin with architecture audit and durable lifecycle accounting (OBS-01); tracing and latency (OBS-02); per-process resource attribution (OBS-03); Prometheus and Grafana contract (OBS-04); backup/export and integrated acceptance (OBS-05). Resume Reference Builder, publication, promotion and validation after these gates. Allocate actual PR numbers only from current repository state.

## Core decisions

- Platform releases are independent of ML releases. ECR application image and S3 release bundle are different artifacts. Docker restart policy restarts an existing container; it does not fetch new images. Audit existing pipeline before adding anything.
- Model Registry/catalog is authoritative. `runtime_release` points to an exact trusted release manifest, and the manifest declares all payload keys. `bremen.inference-release.v1` and file-based `bremen.worker.v1` are existing contracts. Never substitute the retired uploader's custom schema.
- Preserve offline dependency closure, per-release main and auxiliary environments, immutable payloads, exact manifest SHA-256 and READY semantics. No scientific library imports in Harness.
- Scientific evaluation and operational monitoring are separate. Existing golden fixtures and contract checks are the foundation of qualification and later scheduled validation. A warm cache hit is not proof of a fresh golden run.
- Separate HTTP requests, semantic model requests, logical runs, attempts, actual predict invocations, reuse, cache hit/miss, and expected input failures. A model request is not a unique patient. No patient identifiers, source paths, results or tokens in telemetry.
- SQLite is the durable operational ledger, not a job scheduler or clinical audit system. OTel spans correlate with it; central Prometheus/Alloy/Tempo/Loki already exist. Avoid new local infrastructure, changes to process-group termination, resource limits or scientific math.

## Read-only repository observations from the prior planning turn

`ROADMAP.md` had the October 20 rebaseline, IR-01–IR-08, independent releases on App Runner, and G-DEP-1 CLOSED. `pyproject.toml` specified Python >=3.13,<3.14 and FastAPI. `jobs/service.py` had a process-local repository, `_executor = ThreadPoolExecutor(max_workers=2)`, and `_submission_lock`; `submit_analysis_job()` checked source/workflow/model/patient/side identity and returned `(job, reused)` under the lock. `create_analysis_job()` submitted `_execute_analysis_job()` to the pool for background work. `subprocess_runtime.py::_invoke()` installed/resolved release before nonblocking semaphore acquisition; `_run_worker()` used a fresh subprocess, `start_new_session=True`, `communicate(timeout=...)` and process-group termination. `ReleaseCache.install()` checked READY before cold installation. `BoundedEventStore` retained bounded in-memory history. These are integration hints, not a claim about current production concurrency. Re-read source including all entry paths, failure branches, release builder, Worker and auxiliary execution.

## Open decisions and blockers

Verify current ECR image/commit, DNS, reverse proxy/TLS, current semaphore, GitHub Actions, precise feature and preprocessing dependency bindings (A2 historical aux ambiguity), current golden rerun interface, secure OTLP ingress and metric relabeling, ownership/IAM, durable report availability, permitted historical import, resource attribution and retention/overhead budgets. If exact internal stage boundaries require new release artifacts, use a versioned backward-compatible telemetry contract; do not mutate frozen releases or claim subprocess wall time is inference time. Record blockers and acceptance evidence in each PR.
