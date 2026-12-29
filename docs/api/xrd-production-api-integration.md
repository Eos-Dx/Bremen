# XRD Production API: integration guide

How an application authenticates, discovers a promoted XRD model, submits inference and retrieves the result. The full reference is in `xrd-production-api-v1.md` and in the OpenAPI document (`GET <prefix>/openapi.json`).

The Python example below is **executed by the test suite** (`tests/test_xrd_production_api_guide.py`) against the Bremen app, on the engineering tier with its synthetic fixture. The curl lines make the same calls.

| Tier | Base path | Use it for |
|---|---|---|
| production | `/demo/api/production/xrd/v1` | integration with promoted empirical models (`environment: PRODUCTION_SERVING`) |
| engineering | `/demo/api/production-engineering/xrd/v1` | wiring and CI against the synthetic fixture (`ENGINEERING_TEST_ONLY`, `approved_model: false`) |

Serving is **not clinical-use approval**. Every response says `clinical_use: NOT_APPROVED`. Show research scores as research output, never as a clinical probability.

## 1. Authenticate

Your account must be in the tier's user list (`BREMEN_XRD_PRODUCTION_USERS` / `BREMEN_XRD_ENGINEERING_USERS`; ask the operator). Exchange the Bremen credentials for a short-lived bearer token. When it expires, refresh it with `POST /demo/api/auth/refresh` and `{"refresh_token": ...}`.

```bash
TOKEN=$(curl -sS -X POST "$BREMEN/demo/api/auth/token" -H 'Content-Type: application/json' \
  -d "{\"username\": \"$BREMEN_USER\", \"password\": \"$BREMEN_PASSWORD\"}" | jq -r .access_token)
```

Read the password from a secret store or the environment, never from source code or logs.

## 2. Discover the model and its input requirements

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$BREMEN$API/models"
curl -sS -H "Authorization: Bearer $TOKEN" "$BREMEN$API/models/$MODEL_ID"
curl -sS -H "Authorization: Bearer $TOKEN" "$BREMEN$API/models/$MODEL_ID/versions/$VERSION"   # 409 if not active
```

Use `active_version` and `promotion.manifest_sha256` as the identity you integrate against. Only submit when `readiness.status` is `READY`. `input_requirements` tells you what the model accepts. When `promotion.candidate` is not null, a newer promoted version is being prepared, and the active version keeps serving until it is ready.

## 3. Submit inference

```bash
curl -sS -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' "$BREMEN$API/jobs" \
  -d "{\"request_id\": \"app-$(uuidgen)\", \"model_id\": \"$MODEL_ID\", \"version\": \"$VERSION\",
       \"source\": {\"kind\": \"engineering_check\", \"fixture_id\": \"$FIXTURE_ID\"}}"
```

- `request_id` (8–128 characters: letters, digits, `._:-`, starting with a letter or digit) makes the call idempotent: resending it returns the same job. Use a new one per inference.
- `version` is optional. Set it to fail fast (`409 xrd_version_not_active`) if the model was replaced since you looked. Without it, the job runs the version active at submission.
- Whatever happens afterwards (a replacement, a rollback or a disable), a job keeps the version it was admitted with.
- **Engineering tier:** the source is a release fixture, `{"kind": "engineering_check", "fixture_id": ...}`, listed under `engineering_checks.fixtures` of the model.
- **Production tier:** the source is a registered H5 source, `{"kind": "research_source", "source_id": ...}`. It needs a study authorization naming your production owner `xrd-production:<user>` (`403 study_authorization_required` otherwise).

## 4. Retrieve the result

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$BREMEN$API/jobs/$JOB_ID"
```

Poll until `status` is terminal (`COMPLETED`, `FAILED`, `REFUSED`, `HELD`). On `COMPLETED`:

- each item of `results` has a `status` (`EVALUATED`, `NOT_EVALUABLE`, `UNAVAILABLE`). Only an `EVALUATED` result carries a score;
- check `release_identity.executed_matches_promoted` is `true`: the release that ran is the promoted digest;
- store `promotion.record_sha256` and `release_identity.executed_manifest_digests` with your result for traceability.

## 5. Tested example (Python, httpx)

```python
import time
import uuid


def run_inference(client, username, password, api, model_id, fixture_id):
    """Authenticate, discover, submit, poll, verify identity. Returns (job, model)."""
    token = client.post("/demo/api/auth/token", json={"username": username, "password": password})
    token.raise_for_status()
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}

    model = client.get(f"{api}/models/{model_id}", headers=headers).json()
    assert model["readiness"]["status"] == "READY", model["readiness"]
    version = model["active_version"]

    created = client.post(f"{api}/jobs", headers=headers, json={
        "request_id": f"app-{uuid.uuid4().hex[:24]}", "model_id": model_id, "version": version,
        "source": {"kind": "engineering_check", "fixture_id": fixture_id}})
    assert created.status_code in (200, 202), created.text
    job_id = created.json()["job_id"]

    for _ in range(120):
        job = client.get(f"{api}/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("COMPLETED", "FAILED", "REFUSED", "HELD"):
            break
        time.sleep(1)
    assert job["status"] == "COMPLETED", job.get("error") or job.get("refusal")
    assert job["release_identity"]["executed_matches_promoted"] is True
    assert job["promotion"]["model_version"] == version
    return job, model
```

Use it with `httpx.Client(base_url="https://<bremen-host>", timeout=30)`.

## 6. Errors you should handle

| HTTP | `error` | Meaning and action |
|---|---|---|
| 401 | (auth shape) | token missing or expired: refresh or re-authenticate |
| 403 | `xrd_production_access_denied` | your account is not a user of this tier |
| 403 | `study_authorization_required` | real-source input without a study authorization, or unexpected request fields |
| 404 | `xrd_model_not_promoted` | not promoted, disabled, expired or revoked |
| 404 | `xrd_job_not_found` | unknown job, or the job belongs to another user or tier |
| 409 | `xrd_version_not_active` | the version you pinned is no longer active (`active_version` tells you which is) |
| 409 | `idempotency_conflict` | `request_id` reused with a different body |
| 503 | `xrd_production_requires_authentication`, `xrd_trust_anchor_missing` | server-side configuration: contact the operator |
