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
- Real-data execution requires a **study authorization** covering the exact
  container digest, local execution and read-only scope. Bremen issues none,
  so every real-source job currently ends `REFUSED` with
  `refusal.code = study_authorization_required`, before the container is read.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `BREMEN_RESEARCH_EXECUTION_LOCATION` | unset (= `hosted`) | Only `local` enables research sources. |
| `BREMEN_RESEARCH_SOURCE_DIR` | unset | Operator-approved directory of H5 containers (local only). |
| `BREMEN_RESEARCH_H5_UPLOAD_ENABLED` | `false` | Prepared capability. Upload is refused unless `true` **and** local; always refused on hosted deployments. |

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/models` | Research models: id, version, release id, catalog release digest, input requirements, frozen threshold, qualification, engineering checks |
| `GET` | `/models/{model_id}` | One model (same shape) |
| `GET` | `/sources` | Authorized source references (opaque `source_id`, size, mtime) or the blocker |
| `POST` | `/sources` | Upload (`application/x-hdf5`); refused by policy by default (`403`) |
| `GET` | `/sources/{source_id}/schema[?model_id=]` | Schema detection via the measurement-inventory adapter: aggregate compatibility report only (no patient-level fields); with `model_id`, the model's extractor compatibility |
| `POST` | `/jobs` | Submit an asynchronous job (`202` created, `200` idempotent replay, `409` conflict) |
| `GET` | `/jobs/{job_id}` | Job status and structured result |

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

`source` may instead be `{"kind": "engineering_check", "fixture_id": "<release fixture>"}`.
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

`status`: `QUEUED` → `RUNNING` → `COMPLETED` | `REFUSED` | `FAILED`.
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

## UI

- `/demo/models` — unified selector: *MRI clinical models* (existing catalog →
  Control Room / Model Runner / report, unchanged) and *Research models*
  (this API; research users only).
- `/demo/research` — the research group alone.
