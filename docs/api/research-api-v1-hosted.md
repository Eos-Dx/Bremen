# Research API v1 — hosted H5 sources (additive)

Research only; not clinically validated; not for clinical use.

Owner policy: research models reuse the existing Bremen hosted H5 sources
under the existing user access and data-processing policies; no separate
per-model authorization is required.

These paths are **additive**. Research API v1 (`/demo/api/research/v1`,
`research-api-v1.md`, `research-api-v1.openapi.json`) is unchanged: its
research-source endpoints still refuse on hosted deployments and still
require an owner-issued study authorization.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/demo/api/research/hosted/v1/openapi.json` | OpenAPI 3.1 for these paths (`research-api-v1-hosted.openapi.json`) |
| GET | `/demo/api/research/hosted/v1/sources/{source_id}/compatibility?model_id=` | Aggregate compatibility of one hosted container with the model feature contract |
| POST | `/demo/api/research/hosted/v1/jobs` | Run a research model on one hosted container (`inference` or `preflight`) |
| GET | `/demo/api/research/hosted/v1/jobs/{job_id}` | Job document (same `bremen.research-result.v1` shape as v1 jobs) |

- **Access**: the research namespace admission (same authentication gate as
  the MRI catalog/run endpoints, plus the research-user gate
  `BREMEN_RESEARCH_USERS`).
- **Sources**: only the opaque `source_id` returned by the existing hosted
  catalog `GET /demo/api/h5/containers`. Bucket, prefix and object key stay
  server-side; the id is resolved against the current configuration and is
  not consumed (MRI semantics unchanged).
- **Storage**: read-only, through the same storage client and credentials as
  the MRI path (`stage_h5_input`), into a private temporary directory that is
  removed after the request/job. No writes to storage, no new buckets,
  prefixes or permissions, no persistent copies.
- **Restrictions kept**: release contract and frozen threshold read from the
  verified release; compatibility through the research inventory adapter
  registry and feature preparation (unknown schema → not compatible /
  `UNAVAILABLE`, never guessed); scoring hold honoured (`HELD`); Worker
  release attribution (`executed_release.attribution = WORKER_VERIFIED`);
  research-only labelling. No labeled evaluation.
- **Data use**: `data_use_class` is `UNDECLARED`; `ranking_eligible` is
  always `false`.
- **Error codes**: `hosted_source_unavailable` (404, refresh the catalog),
  `hosted_h5_storage_not_configured` (404), `hosted_source_too_large` (413),
  `hosted_source_read_failed` (502), plus the v1 codes `invalid_request`,
  `invalid_source`, `invalid_operation`, `invalid_request_id`,
  `idempotency_conflict`, `research_access_denied`,
  `research_requires_authentication`.
