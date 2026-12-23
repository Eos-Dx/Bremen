# Research API v1

> **Research only.** Not clinical decision support. Research scores are never
> clinical probabilities. Research models never appear in the MRI triage
> catalog (`/demo/api/models`) or its job workflow.

Base path: `/demo/api/research/v1`. Machine-readable description (OpenAPI 3.1):
`GET /demo/api/research/v1/openapi.json`, committed as
[`research-api-v1.openapi.json`](research-api-v1.openapi.json) (a test keeps the
two identical).

## Access

Same rules as the research namespace (`/demo/api/research`):

| Condition | Response |
|---|---|
| Authentication not configured | `503 research_requires_authentication` |
| No / invalid / expired Bearer token | `401` |
| Token subject is not a research user (`BREMEN_RESEARCH_USERS`, default: the configured Bremen account) | `403 research_access_denied` |

Jobs are scoped to the user who submitted them (another user gets `404`).

## Real-data policy

- The primary research input is an authorized **real H5 source**. Synthetic
  release fixtures are **engineering checks** only: `input_label:
  ENGINEERING_CHECK_ONLY`, `ranking_eligible: false`.
- If no real source is available or authorized, the API returns the actual
  blocker (for example `research_sources_refused_on_hosted_deployment` or
  `study_authorization_required`). Synthetic data is never substituted.
- Real-data access requires a **study authorization** covering the exact
  container digest, local execution, read-only scope and the operation
  (`schema_inspection`, `inference`, `labeled_evaluation`). **Bremen issues
  none.** A local deployment may load one owner-issued authorization file
  (see [Study authorization file](#study-authorization-file)); without it every
  real-source request ends `study_authorization_required` before the container
  is read (jobs: `REFUSED`, schema inspection: `403`).
- `data_use_class` (`REPLAY_PREVIOUSLY_USED_DATA`, `INDEPENDENT`) is declared by
  the authorization per container and copied into every job and result; Bremen
  never infers it (undeclared: `UNDECLARED`). Only `EVALUATED` results of
  `INDEPENDENT` data are `ranking_eligible`. A replay on previously used data
  supports no performance claim.
- Per-unit results are returned only to the requesting research user and only
  while an authorization still admits that user, container and operation
  (otherwise `results: []`, `results_withheld:
  study_authorization_no_longer_valid`). They are never logged.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `BREMEN_RESEARCH_EXECUTION_LOCATION` | unset (= `hosted`) | Only `local` enables research sources. |
| `BREMEN_RESEARCH_SOURCE_DIR` | unset | Operator-approved directory of H5 containers (local only). |
| `BREMEN_RESEARCH_H5_UPLOAD_ENABLED` | `false` | Prepared capability. Upload is refused unless `true` **and** local; always refused on hosted deployments. |
| `BREMEN_RESEARCH_STUDY_AUTHORIZATION_FILE` | unset | Owner-issued study authorization file (local only; refused on hosted deployments). |
| `BREMEN_RESEARCH_STUDY_AUTHORIZATION_SHA256` | unset | SHA-256 of the exact file bytes. Required: a file without a matching pin is refused. |
| `BREMEN_RESEARCH_SCORING_HOLD` | unset | Comma-separated research model ids whose real-data scoring jobs (`operation: inference`, labeled evaluations) stop after preflight with status `HELD` (`hold.code = scientific_contract_pending`). An explicit `operation: preflight` is never held. |
| `BREMEN_RESEARCH_PREFLIGHT_STAGING_DIR` | unset | Local only, owner-only (`0700`) directory that retains preflight artifacts per job (`<unit>.worker-input.h5`, `<unit>.measurements.h5`, `0600`). Never exposed by the API. |

## Study authorization file

Issued by the data owner, never by Bremen. Loaded only when
`BREMEN_RESEARCH_EXECUTION_LOCATION=local`, the file is not writable by group
or others and its bytes hash to `BREMEN_RESEARCH_STUDY_AUTHORIZATION_SHA256`.
Validation is strict (unknown keys, operations or data-use classes refuse the
whole file). Refusals are reported by category only (`GET /authorization`).

```json
{
  "schema": "bremen.research-study-authorization.v1",
  "authorization_id": "AUTH-…",
  "study_id": "STUDY-…",
  "issued_at": "2026-01-01T00:00:00Z",
  "expires_at": "2026-02-01T00:00:00Z",
  "execution_location": "local",
  "data_scope": "read_only",
  "operations": ["schema_inspection", "inference"],
  "models": ["<research model id>"],
  "subjects": ["<research user>"],
  "sources": [
    {"sha256": "<64 hex>", "data_use_class": "REPLAY_PREVIOUSLY_USED_DATA", "label_source_ref": null}
  ],
  "issuer_reference": {"id": "<owner scope id>", "sha256": "<64 hex>"},
  "marking": "RESEARCH_ONLY"
}
```

| Field | Rule |
|---|---|
| `operations` | Any of `schema_inspection`, `inference`, `labeled_evaluation`. `labeled_evaluation` is never implied. `operation: preflight` jobs need `inference`. |
| `sources[].sha256` | Exact container content digest; nothing else is admitted. |
| `sources[].data_use_class` | Optional: `REPLAY_PREVIOUSLY_USED_DATA` or `INDEPENDENT`. |
| `sources[].label_source_ref` | Only with `labeled_evaluation`; the label source a labeled evaluation must name. |
| `models`, `subjects` | Optional restrictions (absent: any research model / research user). |
| `expires_at` | Optional; once passed, the authorization admits nothing. |
| `issuer_reference` | Optional citation of the owner's own scope record. |

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/models` | Research models: id, version, release id, catalog release digest, input requirements, frozen threshold, qualification, engineering checks |
| `GET` | `/models/{model_id}` | One model (same shape) |
| `GET` | `/sources` | Authorized source references (opaque `source_id`, size, mtime) or the blocker |
| `POST` | `/sources` | Upload (`application/x-hdf5`); refused by policy by default (`403`) |
| `GET` | `/sources/{source_id}/schema[?model_id=]` | Schema detection via the measurement-inventory adapter registry (requires `schema_inspection`): aggregate compatibility report only (no patient-level fields); with `model_id`, the model's extractor compatibility, whether inference is authorized and the scoring state |
| `GET` | `/authorization` | Aggregate state of the study authorization (`NOT_CONFIGURED`, `ACTIVE`, `EXPIRED`, `REFUSED` + reason); never lists digests or paths |
| `POST` | `/jobs` | Submit an asynchronous job (`202` created, `200` idempotent replay, `409` conflict) |
| `GET` | `/jobs/{job_id}` | Job status, progress and structured result |
| `POST` | `/batches` | One job per registered source (≤ 100, run sequentially), idempotent |
| `GET` | `/batches/{batch_id}` | Batch status, `progress` (`total`, `finished`, `by_status`) and per-source job ids |
| `POST` | `/evaluations` | Labeled evaluation (separate `labeled_evaluation` grant; aggregate counts only) |

### Model input requirements

Read from the verified release (`configs/runtime.json` `feature_vector`, digest-checked against the manifest; the release is not installed for discovery):
`feature_contract_id`, `n_features`, `feature_ordering_sha256`, `worker_aggregation`,
`required_extractor` (`contract_id`, optional pin, `status`: `INSTALLED` /
`FEATURE_EXTRACTOR_UNAVAILABLE` / `FEATURE_EXTRACTOR_AMBIGUOUS` / `FEATURE_EXTRACTOR_INVALID`),
supported container formats/schema versions. `frozen_threshold.value` comes from the
release (`READ_ONLY_IDENTITY`) and is never hard-coded.

### Job request

```json
{
  "request_id": "client-generated-key-0001",
  "model_id": "<research model id>",
  "source": {"kind": "research_source", "source_id": "rs-…"}
}
```

Optional `"operation": "preflight"` runs inventory, feature extraction and
Worker-input staging/validation only: the release is not installed and the
Worker is not called; the job ends `COMPLETED` with outcome
`PREFLIGHT_COMPLETE` and unit results `PREFLIGHT_READY`.

`source` may instead be `{"kind": "engineering_check", "fixture_id": "<release fixture>"}`
(synthetic release fixture; engineering qualification only, never batched,
never preflighted, never evaluated).
Any other field (paths, URIs, patient identifiers, inline data, multipart) is
refused with `403 study_authorization_required`.

**Idempotency:** the key is (`user`, `request_id`). The same `request_id` with the
same `model_id` + `source` returns the existing job (`200`); a different payload
returns `409 idempotency_conflict`.

### Response envelope

Every successful v1 response carries `http_request_id` (echo of the
`X-Request-ID` header for that HTTP exchange). It is distinct from a job's
`request_id`, which is always the client idempotency key.

### Job result

`status`: `QUEUED` → `RUNNING` → `COMPLETED` | `REFUSED` | `FAILED` | `HELD`.
`HELD` (terminal): the model is listed in `BREMEN_RESEARCH_SCORING_HOLD`;
preflight ran (as above) and `hold` carries `code:
scientific_contract_pending`; no score exists. `progress` reports `phase` and
counts (`measurements_processed/total`, `units_processed/total`).
`context.preflight` (preflight and held jobs) holds aggregate counts only:
units ready / not evaluable by reason, measurements by status and reason,
partially valid measurements, Worker-input rows, the Worker-input contract and
the aggregation contract read from the release.
`outcome` is set only for `COMPLETED` (`EVALUATED`, `PARTIAL`, `NOT_EVALUABLE`,
`UNAVAILABLE`) and is `null` otherwise; `refusal` (`{code, reason}`) only for
`REFUSED`; `error` only for `FAILED`.

Every job carries `model_id` and `model` (`model_id`, `model_version`,
`release_id`, `catalog_release_digest`), resolved from the catalog at
submission without reading the source, so a `REFUSED` job still names the
model version and release. `context.model` repeats it; once the job runs,
`context` also carries the feature schema, preprocessing, frozen threshold,
qualification and (real sources) preparation status. All Job and Result keys
are always present (`required` in the OpenAPI document).

Each entry of `results[]` (one per analysis unit) carries:

| Field | Meaning |
|---|---|
| `status`, `reasons` | `EVALUATED`, `NOT_EVALUABLE` or `UNAVAILABLE` (+ reasons) |
| `model` | `model_id`, `model_version`, `release_id` |
| `executed_release` | release manifest digest the Worker executed (`attribution: WORKER_VERIFIED`, from the validated `bremen.worker.v1` result), else `NO_WORKER_EXECUTION` |
| `input_source` | `kind`, `source_id`, `source_sha256` |
| `feature_schema` | feature contract id, dimensions, ordering digest, aggregation |
| `extractor`, `lineage_sha256` | extractor object (`status`, `contract_id`, `extractor_id`, `version`, `lineage_digest`, `entry_point`) and the lineage digest (= `extractor.lineage_digest`) |
| `preprocessing` | preprocessing release / hashes declared by the release |
| `research_score` | research-only score (`research_score_kind: research_score_not_clinical_probability`) |
| `predicted_class`, `registered_class_label` | class registered by the model output contract |
| `frozen_threshold`, `threshold_applied` | threshold from the release; must equal the Worker's applied threshold |
| `qc`, `provenance`, `qualification` | unit QC, measurement ids / Worker input digest, status labels |

A result that cannot be produced (Worker rejection, missing score, threshold
mismatch, missing Worker release identity, not-evaluable unit) has
`research_score`, `predicted_class` and `threshold_applied` set to `null` with
reasons. **It is never a negative result.**

### `extractor.status`

| Value | Meaning |
|---|---|
| `SELECTED` | The installed extractor selected by the release feature contract id produced the Worker input. |
| `NOT_APPLICABLE_RELEASE_FIXTURE` | Engineering check: the release fixture already is Worker input; identity fields and `lineage_sha256` are `null`. |
| `UNAVAILABLE` | No extractor identity is available for the unit. |

### Feature extractor and aggregation contract

The extractor is selected by the release's input feature contract id
(`feature_vector.feature_set`) from the `xrd.feature_extractors` entry points;
its declared scope is read from structured keys only (`requirements.roles`,
else `lineage.rules.roles`; `requirements.n_features`, else
`requirements.output.dims`; `requirements.geometry_families`). An extractor
whose `lineage_sha256()` differs from Bremen's canonical lineage digest is
refused. The analysis unit and the aggregation come from the release only
(`feature_vector.analysis_unit`, default `organ`; `aggregation: median` is the
Worker's median of per-measurement scores, so Bremen emits one row per valid
measurement; a per-dimension feature median is used only when the release
declares `feature_aggregation: median`; `invalid_measurement_policy` from the
release, else the extractor, else `unit_not_evaluable`).

### Labeled evaluation

`POST /evaluations` with `{request_id, model_id, source: {kind:
research_source, source_id}, label_source: {reference}}`. Refused
(`labeled_evaluation_authorization_required`) unless the authorization grants
`labeled_evaluation` and declares that exact `label_source_ref` for the
container; refused (`label_source_unavailable`) unless a label provider
resolves it (none is configured by default). The job's `evaluation` carries
aggregate counts at the frozen threshold only; labels are never returned.

## UI

- `/demo/models` — unified selector: *MRI clinical models* (existing catalog →
  Control Room / Model Runner / report, unchanged) and *Research models*
  (this API; research users only).
- `/demo/research` — the research group alone.
