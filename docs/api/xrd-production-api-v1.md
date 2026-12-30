# XRD Production API v1

Serving of promoted XRD research releases for API testing and application integration. Research is the pre-production environment; a qualified research release is promoted (one click, under the owner's standing delegation policy) by the release controller and switched in atomically. **Serving is not clinical-use approval**: every response says `clinical_use: NOT_APPROVED`.

| Tier | Prefix | Serves | `environment` |
|---|---|---|---|
| production | `/demo/api/production/xrd/v1` | empirical releases promoted under the production namespace | `PRODUCTION_SERVING` |
| engineering | `/demo/api/production-engineering/xrd/v1` | the synthetic fixture only, to test the infrastructure | `ENGINEERING_TEST_ONLY` (`approved_model: false`) |

The tiers are isolated by catalog prefix, trust anchor, signing namespace, record environment and data origin. A record of one tier never verifies in the other. The MRI-triage API, registry and catalog are unchanged.

OpenAPI: `GET <prefix>/openapi.json`, committed as `xrd-production-api-v1.openapi.json` and `xrd-production-engineering-api-v1.openapi.json`.

## Access

Bremen authentication with a bearer token (`503` when authentication is not configured, `401` without or with an invalid token). The user must be listed in the tier's user list, otherwise `403`:

- `BREMEN_XRD_PRODUCTION_USERS` (production tier);
- `BREMEN_XRD_ENGINEERING_USERS` (engineering tier).

Both are comma-separated. **Unset means nobody.**

Jobs run under a tier-scoped owner (`xrd-production:<user>`). They never mix with research jobs or research idempotency keys. A real-source job needs a study authorization that names this owner.

## Configuration

| Variable | Meaning |
|---|---|
| `BREMEN_XRD_PRODUCTION_CATALOG_URI` / `BREMEN_XRD_ENGINEERING_CATALOG_URI` | the tier's catalog prefix. It must not overlap the MRI-triage, research or other-tier catalog (`503 xrd_catalog_overlaps_another_catalog`). Unset: `404 xrd_production_not_configured` |
| `BREMEN_XRD_PROMOTION_ALLOWED_SIGNERS` / `BREMEN_XRD_ENGINEERING_ALLOWED_SIGNERS` | Bremen's own trust anchor (absolute path; `namespaces="xrd-production-promotion"` / `"xrd-production-promotion-engineering"`). Missing: `503 xrd_trust_anchor_missing` |
| `BREMEN_XRD_PROMOTION_TRUST` / `BREMEN_XRD_ENGINEERING_PROMOTION_TRUST` | The same trust anchor given inline, for hosts whose container takes no extra mounts: `allowed_signers` lines (separated by `;`), `ed25519` public keys only, each restricted to exactly the tier's own namespace. Bremen writes it to an owner-only file. Setting both forms: `503 xrd_trust_anchor_ambiguous`; any other content: `503 xrd_trust_anchor_invalid`. The host CD passes only the engineering keys through (`ops/deployment/controller.py`); production keys are added only with production activation |
| `BREMEN_XRD_PROMOTION_REVOKED` / `BREMEN_XRD_ENGINEERING_REVOKED` | optional file of revoked record digests, re-read per request; unreadable means nothing is served |

**Time prerequisite.** The signing controller host and the Bremen host must run standard NTP time synchronisation. Bremen tolerates at most 5 s of forward skew on a record's `issued_at` (`ISSUED_AT_SKEW`). A record dated further ahead is refused as `PROMOTION_RECORD_NOT_YET_VALID`, and the previously authorized release keeps serving until it becomes valid. Expiry, revocation, signature and disable checks have no tolerance.

## Endpoints

| Method and path | Result |
|---|---|
| `GET /models` | promoted models: `model_id`, `active_version`, `promotion` (record digest, release id, manifest digest, intended use, promoted by and at, expiry, previous version), `readiness` (`READY` / `UNAVAILABLE` + reasons), `input_requirements` |
| `GET /models/{model_id}` | one model |
| `GET /models/{model_id}/versions/{version}` | `200` only for the active version; otherwise `409 xrd_version_not_active` with `active_version`. There is no fallback |
| `GET /sources/{source_id}/schema?model_id=` | input schema discovery, production tier only. Study authorization is required for real sources (Research API v1 rules) |
| `POST /jobs` | `{request_id, model_id, source, version?, units?}`. The `version` pins the expected active version (`409` if it is not active). The job runs the version admitted at submission, even if a switch happens before it starts. Idempotent by `request_id`. The engineering tier accepts only `{"kind": "engineering_check", "fixture_id": ...}` sources |
| `GET /jobs/{job_id}` | status (`QUEUED`, `RUNNING`, `COMPLETED`, `REFUSED`, `FAILED`, `HELD`), the Research API v1 result, `promotion`, and `release_identity` `{promoted_manifest_sha256, executed_manifest_digests, executed_matches_promoted}` |

## Version lifecycle

- **One pointer per logical model**, so the endpoint names the model, never a version.
- **Replacement:** the new version is fully verified while the previous one keeps serving. The pointer is then switched with a compare-and-swap.
- **Rollback:** promoting the previous version again. Its bytes are retained, and nothing is rebuilt.
- **Disable:** retires the pointer. Enable re-points with no re-copy.
- **Expiry and revocation** are enforced on every request.
- **Audit:** every switch writes an immutable event (`xrd-promotions/events/`) with the actor, the previous and new version, digests and the outcome (`PROMOTED`, `REPLACED`, `ROLLED_BACK`, `RETIRED`, `CONFLICT`).
