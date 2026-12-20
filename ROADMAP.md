# Active roadmap: scientific execution observability and traceability

Rebaseline: 2026-12-03; PR0175 implementation merged. Operator-approved sequencing amendment: 2026-12-04 (OPS-CD-01). Deployment acceptance remains pending. Base repository commit `14eeaea7297e19337e29c40fe866f0d2ed0ebeca` after PR #238. This roadmap defines development order after human approval; it does not authorize production changes or certify scientific equivalence.

## Current baseline and scope

Independent Model Releases, file-based `bremen.worker.v1`, ReleaseCache and supervised subprocess routing are implemented in repository source. Project Memory reports five qualified Linux releases and Lightsail operation; the current production image/DNS, complete per-model acceptance and host-wide concurrency are not independently verified here. App Runner assumptions below are historical. Preserve IR-01–IR-08 contracts and unresolved gates, especially IR-08 legacy cleanup and model-six independent onboarding. Preserve historical G-DEP-1 CLOSED exactly. Do not mark earlier gates complete without evidence. No new clinical claims.

## Active execution sequence: BREMEN-OBS-007

| Internal PR | Logical ID | Deliverable | Gate |
|---|---|---|---|
| 0175 | OBS-01 | Architecture audit and persistent SQLite request/run/attempt ledger | Durable observed history, reuse, actual spawn distinction, safe ownership/recovery, failure isolation, regression |
| — | OPS-CD-01 | Separate Lightsail runtime Blue/Green CI/CD | Independent plan/precommit review, CI-approved digest, supervised legacy transition, measured resource/cache and managed rollback acceptance before timer activation |
| 0180 | MLOPS-BOOTSTRAP-01 | Model Exporter source-intake bootstrap (synthetic staging pilot only) | Frozen plan and independent reviews; credential-free candidate checks; separately authorized merge, pilot-only IAM scope, OIDC probes and synthetic roundtrip |
| 0176 | OBS-02 | OpenTelemetry HTTP/job/subprocess traceability and scientific latency | Verified context, failure boundaries and stage timings; immutable release compatibility; no fabricated inference duration |
| 0177 | OBS-03 | Scoped CPU, RAM, I/O and temporary storage accounting | Proven attribution, measurement limits, overhead evidence |
| 0178 | OBS-04 | Durable aggregates, Prometheus/Grafana contract and dynamic model inventory | Consistent metrics, bounded cardinality, restart/retention semantics, no patient IDs |
| 0179 | OBS-05 | CSV, historical recovery, retention, backup/restore and production acceptance | All OBS-007 gates with explicit blockers and separate deployment approval |

These are internal PR identifiers, not GitHub PR numbers. Each gate is required before advancing to risky next work. For OBS work, no new orchestration, monitoring service, model registry, resource limits, clinical audit or patient identity scheme. OPS-CD-01 is a narrowly scoped exception for existing single-host runtime delivery: existing Nginx and Docker, a local systemd timer, bounded candidate CPU/RAM, and existing monitoring/Teams integration only. No new cloud infrastructure or IAM changes. Keep current central Alloy/Tempo/Prometheus/Grafana/Loki and Lightsail. Frozen releases, scientific algorithms, QC, thresholds, features, protocol, timeout and semaphore semantics remain unchanged. Matador remains system of record. No unattended deployment until documented OPS-CD-01 operational acceptance and separate operator authorization. OBS-05 retains full persistent ledger, historical recovery, retention, CSV, backup/restore and observability production acceptance; CD acceptance does not satisfy or waive OBS-05. Full trace export, per-stage attribution and unique-patient metrics require verified boundaries/privacy approval; unavailable facts stay unknown.

## OPS-CD-01 — separate runtime delivery milestone

Operator authorized insertion after merged OBS-01 (PR0175) and before OBS-02 (PR0176). Complete repository review/CI and separately authorized controlled host acceptance before enabling automatic CD and resuming OBS-02. This amendment does not claim completion or authorize deployment itself. The R2 implementation predates independent plan approval; preserve that deviation and original reviews rather than backdating approval. The exact plan and acceptance gates are in [.project-memory/pr/ops-lightsail-blue-green-cd/PLAN.md](.project-memory/pr/ops-lightsail-blue-green-cd/PLAN.md); operations are in [ops/deployment/README.md](ops/deployment/README.md). Runtime image delivery is distinct from model release promotion/activation. No automatic postcommit rollback, zero-downtime promise, durable job queue, clinical change, or ledger acceptance shortcut.

## Required reading for this block

- [Project Memory snapshot](.project-memory/Bremen_Project_Memory_2026-12-02/README.md) and [agent handoff](.project-memory/Bremen_Project_Memory_2026-12-02/01-context/AGENT_HANDOFF.md)
- [OBS-007 requirements](.project-memory/Bremen_Project_Memory_2026-12-02/04-observability/OBS007_REQUIREMENTS_EN.md) and [five-PR amendment](.project-memory/Bremen_Project_Memory_2026-12-02/04-observability/BREMEN_OBS007_ROADMAP_AMENDMENT.md)
- [PR0175 plan](.project-memory/pr/0175-obs-01-persistent-execution-ledger/PLAN.md) and [source audit](docs/observability/BREMEN_OBS007_ARCHITECTURE_AUDIT.md)
- [Project contract](.project-memory/project_contract.yml), existing ADR 0019 and scientific/runtime contracts; actual implementation and independent evidence take precedence over historical assumptions.

## MLOPS-BOOTSTRAP-01 — narrowly scoped sequencing exception

Operator approval on 2026-12-20 inserts PR0180 after the current OPS-CD-01 and before OBS-02 for development and synthetic staging pilot only. See [.project-memory/pr/0180-model-exporter-bootstrap/PLAN.md](.project-memory/pr/0180-model-exporter-bootstrap/PLAN.md). This does not waive outstanding OPS-CD-01 acceptance, OBS-02 through OBS-05, G-DEP-1, or unresolved IR gates, and does not authorize merge, deployment or activation. The source export/intake pilot is distinct from canonical release assembly. Researcher credentials, real source intake, source-to-runtime adapter, ReleaseCache qualification, canary registration and automatic activation retain separate approvals. Main-merge/CD risk and pilot IAM/OIDC acceptance are explicit operator gates.

## Deferred work (resume after OBS-05)

Preserve remaining independent-release gates, Reference Builder / generic source contract, Self-Service Publish CI, model release controlled activation/rollback, model continuous validation scheduler and Model Management Portal. Reuse observability for validation with separate activity classification. No prior PR IDs reused; assign internal IDs 0180+ only after checking existing work and dependencies. This is a sequencing decision, not completion or deletion of outstanding obligations.

---

## Historical October 2026 roadmap (content preserved; heading clarified)

The following original roadmap is retained for audit and binding historical gates. Its hosting assumptions, proposed status and active sequence are superseded only by the approved December rebaseline above; unresolved scientific and dependency acceptance gates remain binding.

### Historical roadmap: independent inference releases on App Runner

Rebaseline: 2026-10-20. Status: proposed documentation baseline; implementation gates are NOT completed.

This document becomes the authoritative execution sequence when the documentation PR is merged. Merging it does not authorize production deployment or certify model equivalence. Logical IDs IR-01–IR-08 are not GitHub PR numbers; allocate repository PR numbers when work starts.

## Objective and scope

Keep the current AWS App Runner service. Extract the full inference chain for two Aramina and three Bremen deployed variants into independently versioned releases, stored in S3, installed from pinned wheels and invoked in separate Python processes. Preserve each variant's verified behavior and the public service contract. S3 stores code and artifacts; computation remains on App Runner.

The user reported five deployed variants. Repository evidence confirms historical IDs for two Aramina variants, but does not establish the exact current three Bremen identities. IR-01 MUST resolve all five from the active catalog and deployment. Two runtime families are not five verified releases.

The latest mention of “OpenResty” is interpreted as referring to the existing App Runner deployment, based on preceding instructions and repository deployment code. This is an explicit assumption, not evidence that OpenResty is absent. IR-01 must confirm the hosting topology; any actual OpenResty layer is retained and documented.

## Required reading

1. [ADR 0019](docs/adr/0019-independent-inference-releases-app-runner.md)
2. [Architecture and execution contract](docs/inference-releases/architecture-and-contract.md)
3. [Five-model inventory](docs/inference-releases/five-model-inventory.md)
4. [Seven-PR implementation plan](docs/inference-releases/implementation-plan.md)
5. [Parity and rollout gates](docs/inference-releases/parity-and-rollout.md)
6. [Operations and configuration](docs/inference-releases/operations.md)
7. [Source audit](docs/inference-releases/source-audit.md)

## Execution sequence

| ID | Deliverable | Completion gate |
|---|---|---|
| IR-01 | Exact five-model inventory, baseline outputs, resource feasibility | Five resolved identities and immutable baselines; App Runner resource budget feasible |
| IR-02 | Release schema, neutral contracts, subprocess protocol | Schema and wire-contract tests; legacy contract unchanged |
| IR-03 | Standalone inference wheels and reproducible release builds | All five run outside the Bremen application with offline dependencies and parity evidence |
| IR-04 | S3 release installation and bounded local cache | Verified, race-safe installation; legacy discovery still works; no activation |
| IR-05 | Supervised subprocess runtime integration | Candidate route disabled by default; lifecycle/error/concurrency tests pass |
| IR-06 | Release-runtime cutover and per-model operational rollout | Each of five routes through its immutable release locally; App Runner parity/activation remains separately authorized operational work |
| IR-07 | External XRD feature-library integration | All 15 Bremen XRD feature functions live in a standalone versioned Python wheel, release-bound (not globally installed); Harness does not import feature/scientific implementation; B1/B2/B3 feature names/order frozen; Bremen v0.1/v0.2 and Aramina scientific contracts remain distinct; all five outputs retain existing parity |
| IR-08 | Legacy inference cleanup | All five models use release-owned ML plugin + release-owned feature library; obsolete embedded scientific/feature code and model-specific runtime dependencies/config removed where safe; consumer audit clean; rollback demonstrably available |

Each PR depends on the preceding gate. Stop at failed gates and record evidence; do not silently weaken acceptance criteria. A gate requiring deployment/artifact access stays pending until that evidence exists. Existing project-contract plan-review and precommit-review requirements still apply; this bundle provides no reviewer approvals.

## Contract terminology and final acceptance (2026-10-20 rebaseline)

IR-01 through IR-06 and their order are unchanged by this rebaseline. The architecture is now described using the Harness/Model Runner/common Worker (platform-owned) versus ML plugin (ML-team-owned) terminology in [ADR 0019](docs/adr/0019-independent-inference-releases-app-runner.md) and [architecture-and-contract.md](docs/inference-releases/architecture-and-contract.md); the Worker protocol is file-based (`request.json` + `input.h5` -> `result.json`), not stdin/stdout JSON Lines; and each release carries an explicit PUBLISHED → VERIFIED → READY → ACTIVE lifecycle. Final architectural acceptance for this block: a new conforming Model Release can be published and activated without rebuilding Bremen or changing Harness code. V2 persistent workers and V3 OCI-packaged releases are documented in ADR 0019 as optional future directions, not current implementation tasks.

## Sequence amendment (2026-10-23)

The future sequence after IR-06 is amended: the former IR-07 ("Remove obsolete dependencies/configuration") is renumbered to IR-08 and now follows a new IR-07 ("External XRD feature-library integration"), inserted because feature computation must be separated from Bremen into its own versioned wheel before legacy cleanup proceeds. IR-01 through IR-06 are unchanged by this amendment. See [implementation-plan.md](docs/inference-releases/implementation-plan.md) and [architecture-and-contract.md](docs/inference-releases/architecture-and-contract.md) for the full IR-07/IR-08 definitions and the feature-library architecture.

## Non-goals for all eight PRs

No ECS migration, ECS Terraform/CloudFormation, GPU fleet, queue redesign, new model mathematics, feature standardization, retraining, threshold changes, or mandatory MLflow serving adoption. Existing experiment tracking is preserved. Framework-neutral model contracts and scientific invariants remain binding.

## Supersession

The previous root roadmap is preserved verbatim in [history](docs/roadmap-history/ROADMAP-before-2026-10-20.md). Old ECS scheduling, MLflow-serving sequencing, and in-process/startup-only loading prescriptions do not govern this block. Completed implementation history and numerical contracts are not invalidated. Earlier ADRs remain binding except the execution/deployment boundaries explicitly superseded by ADR 0019. Historical PR numbers must not be reused as new task IDs.

Do not implement an unresolved design by guessing. Record an assumption, its owner, the verification needed, and the gate it blocks. Technical owners are assigned at PR opening; scientific baseline acceptance belongs to the model owner/reviewer, platform acceptance to the service owner, and production activation to the authorized operator.

## Preserved dependency gate

This completed historical gate remains binding. The inference-release
roadmap does not reopen it or change the container dependency pin.

| Gate | Status | Resolution |
|---|---|---|
| G-DEP-1 | CLOSED | feat/v0_3 merged into main; immutable v0.3.0 tag at commit 6af9ab4; Bremen pins v0.3.0; VERSION_REGISTRY maps 0_3 to container.v0_3. |
