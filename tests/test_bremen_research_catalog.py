"""Research namespace: separate research catalog, discovery isolation, API, page.

Synthetic data only.  No network, no real releases, no Worker subprocess.
"""

from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bremen.auth import create_access_token
from bremen.config import AuthConfig
from bremen.contracts.model_runtime import (
    ModelValidation,
    RuntimePrediction,
)
from bremen.platform.models import research
from bremen.platform.models.discovery import discover_models
from bremen.platform.models.release_cache import InstalledRelease
from tests.test_ir04_release_cache import build_manifest, build_release_files
from tests.test_s3_model_discovery import _make_s3_client

BUCKET = "research-bucket"
RESEARCH_PREFIX = "models/research/"
RESEARCH_URI = f"s3://{BUCKET}/{RESEARCH_PREFIX}"
PRODUCTION_URI = f"s3://{BUCKET}/models/production/"
MODEL_ID = "research-model-a"
RELEASE_ID = "research-model-a-v1"
SECRET = "r" * 48


def _release():
    files = build_release_files()
    files["golden_tests/fixtures/SYN-ACCEPT-01.h5"] = b"synthetic-accept"
    files["golden_tests/fixtures/SYN-REJECT-01.h5"] = b"synthetic-reject"
    doc = build_manifest(files, release_id=RELEASE_ID, model_id=MODEL_ID)
    doc["model"]["workflow_id"] = research.RESEARCH_WORKFLOW_ID
    for name in ("SYN-ACCEPT-01.h5", "SYN-REJECT-01.h5"):
        rel = f"golden_tests/fixtures/{name}"
        doc["golden_tests"].append({
            "role": "golden_fixture", "relative_path": rel,
            "s3_key": f"releases/{RELEASE_ID}/{rel}",
            "sha256": hashlib.sha256(files[rel]).hexdigest(), "size_bytes": len(files[rel]),
        })
    cases = {"cases": [
        {"case_id": "syn-accept-01", "fixture_release_path": "golden_tests/fixtures/SYN-ACCEPT-01.h5",
         "expected": {"status": "ok", "probability": 0.75, "prediction": 1, "threshold_applied": 0.5}},
        {"case_id": "syn-reject-01", "fixture_release_path": "golden_tests/fixtures/SYN-REJECT-01.h5",
         "expected": {"status": "error", "error_code": "INPUT_INVALID", "safe_reason": "REJ_SHAPE"}},
    ]}
    files["golden_tests/cases.json"] = json.dumps(cases).encode()
    for ref in doc["golden_tests"]:
        if ref["relative_path"] == "golden_tests/cases.json":
            ref["sha256"] = hashlib.sha256(files["golden_tests/cases.json"]).hexdigest()
            ref["size_bytes"] = len(files["golden_tests/cases.json"])
    return files, doc


def _discovery_manifest(manifest_bytes: bytes, *, model_id=MODEL_ID, workflow_id=None,
                        runtime_release=True, release_id=RELEASE_ID) -> dict:
    data = {
        "model_id": model_id, "display_name": "Research model A",
        "workflow_id": workflow_id or research.RESEARCH_WORKFLOW_ID,
        "model_version": "1", "artifact_type": "xrd.runtime_release",
        "feature_schema_version": "v0.1", "clinical_stage": "research reference only",
    }
    if runtime_release:
        data["runtime_release"] = {
            "schema_version": "bremen.inference-release.v1", "release_id": release_id,
            "manifest_key": f"{RESEARCH_PREFIX}releases/{release_id}/manifest.json",
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        }
    return data


def _objects(extra: dict[str, bytes] | None = None):
    files, doc = _release()
    manifest_bytes = json.dumps(doc, sort_keys=True).encode()
    objects = {ref["s3_key"]: files[ref["relative_path"]] for ref in doc["files"] + doc["golden_tests"]}
    objects[f"{RESEARCH_PREFIX}releases/{RELEASE_ID}/manifest.json"] = manifest_bytes
    objects[f"{RESEARCH_PREFIX}{MODEL_ID}/manifest.json"] = json.dumps(_discovery_manifest(manifest_bytes)).encode()
    objects.update(extra or {})
    return objects, files, doc, manifest_bytes


# --- discovery isolation ------------------------------------------------------


def test_production_discovery_never_accepts_the_research_workflow():
    objects, *_ = _objects()
    prod = {k.replace(RESEARCH_PREFIX, "models/production/"): v for k, v in objects.items()}
    result = discover_models(PRODUCTION_URI, _s3_client=_make_s3_client(prod))
    assert [e.model_id for e in result.entries] == []
    assert result.rejected_count == 1


def test_research_discovery_accepts_only_research_runtime_releases():
    objects, *_ = _objects({
        f"{RESEARCH_PREFIX}triage/manifest.json": json.dumps(
            _discovery_manifest(b"x", model_id="triage-model", workflow_id="aramina")).encode(),
        f"{RESEARCH_PREFIX}legacy/manifest.json": json.dumps(
            _discovery_manifest(b"x", model_id="legacy-model", runtime_release=False)).encode(),
    })
    catalog = research.ResearchCatalog(RESEARCH_URI, s3_client=_make_s3_client(objects))
    registry = catalog.registry()
    assert [e.model_id for e in registry.available_entries] == [MODEL_ID]
    assert registry.rejected_count == 2


def test_new_publications_appear_after_refresh_without_code_change():
    objects, *_ = _objects()
    now = [0.0]
    catalog = research.ResearchCatalog(RESEARCH_URI, refresh_seconds=60,
                                       s3_client=_make_s3_client(objects), clock=lambda: now[0])
    assert len(catalog.registry().available_entries) == 1
    second = _discovery_manifest(b"y", model_id="research-model-b", release_id="research-model-b-v1")
    objects[f"{RESEARCH_PREFIX}research-model-b/manifest.json"] = json.dumps(second).encode()
    now[0] = 30.0
    assert len(catalog.registry().available_entries) == 1  # cached
    now[0] = 61.0
    assert {e.model_id for e in catalog.registry().available_entries} == {MODEL_ID, "research-model-b"}


class _CountingS3:
    """Wraps the fake client, counting listings and object downloads."""

    def __init__(self, inner):
        self._inner = inner
        self.listings = 0
        self.gets = 0
        self.fail_listing = False

    def get_paginator(self, name):
        if self.fail_listing:
            raise RuntimeError("listing unavailable")
        self.listings += 1
        return self._inner.get_paginator(name)

    def get_object(self, **kw):
        self.gets += 1
        return self._inner.get_object(**kw)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _change_checked_catalog(objects, now):
    client = _CountingS3(_make_s3_client(objects))
    catalog = research.ResearchCatalog(RESEARCH_URI, refresh_seconds=300, check_seconds=15,
                                       s3_client=client, clock=lambda: now[0])
    return catalog, client


def test_change_check_discovers_a_new_publication_within_the_check_interval():
    objects, *_ = _objects()
    now = [0.0]
    catalog, _ = _change_checked_catalog(objects, now)
    assert len(catalog.registry().available_entries) == 1
    second = _discovery_manifest(b"y", model_id="research-model-b", release_id="research-model-b-v1")
    objects[f"{RESEARCH_PREFIX}research-model-b/manifest.json"] = json.dumps(second).encode()
    now[0] = 10.0
    assert len(catalog.registry().available_entries) == 1  # within the check interval
    now[0] = 16.0
    assert {e.model_id for e in catalog.registry().available_entries} == {MODEL_ID, "research-model-b"}


def test_change_check_detects_a_withdrawn_publication():
    objects, *_ = _objects()
    now = [0.0]
    catalog, _ = _change_checked_catalog(objects, now)
    assert len(catalog.registry().available_entries) == 1
    del objects[f"{RESEARCH_PREFIX}{MODEL_ID}/manifest.json"]
    now[0] = 16.0
    assert catalog.registry().available_entries == ()


def test_unchanged_catalog_is_only_listed_never_rediscovered():
    objects, *_ = _objects()
    now = [0.0]
    catalog, client = _change_checked_catalog(objects, now)
    first = catalog.registry()
    gets_after_discovery = client.gets
    for t in (16.0, 32.0, 48.0, 64.0):
        now[0] = t
        assert catalog.registry() is first
    assert client.gets == gets_after_discovery  # no object downloads
    assert client.listings >= 4


def test_failed_change_check_keeps_the_current_catalog():
    objects, *_ = _objects()
    now = [0.0]
    catalog, client = _change_checked_catalog(objects, now)
    first = catalog.registry()
    client.fail_listing = True
    now[0] = 16.0
    assert catalog.registry() is first


def test_check_interval_configuration():
    assert research._check_seconds({}) == research.DEFAULT_CHECK_SECONDS == 15
    assert research._check_seconds({research.ENV_RESEARCH_CHECK_SECONDS: "1"}) == research.MIN_CHECK_SECONDS
    assert research._check_seconds({research.ENV_RESEARCH_CHECK_SECONDS: "0"}) is None
    assert research._check_seconds({research.ENV_RESEARCH_CHECK_SECONDS: "x"}) == 15
    assert research._refresh_seconds({}) == research.DEFAULT_REFRESH_SECONDS == 300


@pytest.mark.parametrize("uri,expected", [
    ("s3://research-bucket/models/production/", "research_catalog_overlaps_production"),
    ("s3://research-bucket/models/production/research/", "research_catalog_overlaps_production"),
    ("s3://research-bucket/models/", "research_catalog_overlaps_production"),
    ("https://example.invalid/catalog/", "research_catalog_invalid"),
])
def test_research_catalog_must_be_separate_from_production(uri, expected):
    env = {research.ENV_RESEARCH_CATALOG_URI: uri, research.ENV_PRODUCTION_CATALOG_URI: PRODUCTION_URI}
    with pytest.raises(research.ResearchCatalogError) as exc:
        research.research_catalog_uri(env)
    assert exc.value.category == expected


def test_research_catalog_uri_optional_and_distinct():
    assert research.research_catalog_uri({}) is None
    env = {research.ENV_RESEARCH_CATALOG_URI: RESEARCH_URI, research.ENV_PRODUCTION_CATALOG_URI: PRODUCTION_URI}
    assert research.research_catalog_uri(env) == RESEARCH_URI


# --- API -------------------------------------------------------------------------


class FakeCache:
    def __init__(self, root, files, doc):
        self.root, self.files, self.doc = root, files, doc
        self.installs = 0

    def verified_manifest(self, entry):
        assert entry.model_id == MODEL_ID
        return self.doc

    def install(self, entry):
        self.installs += 1
        release_dir = os.path.join(self.root, "release")
        for rel, body in self.files.items():
            path = os.path.join(release_dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(body)
        return InstalledRelease(RELEASE_ID, MODEL_ID, "a" * 64, release_dir, "/bin/false", self.doc)


WORKER_DIGEST = "c" * 64


class FakeRuntime:
    """Stands in for SubprocessRuntime: accepts the accept fixture, rejects the other."""

    def __init__(self):
        self.calls = []
        # What the real SubprocessRuntime copies from the validated Worker
        # result envelope; deliberately different from the cache/catalog.
        self.digest = WORKER_DIGEST

    def validate_model_input(self, model_input):
        self.calls.append(("validate", model_input.workflow_id, os.path.basename(model_input.container_path)))
        if "REJECT" in model_input.container_path:
            return ModelValidation(compatible=False, safe_reason="REJ_SHAPE", release_digest=self.digest)
        return ModelValidation(compatible=True, release_digest=self.digest)

    def predict_model(self, model_input, on_features=None):
        self.calls.append(("predict", model_input.workflow_id, os.path.basename(model_input.container_path)))
        return RuntimePrediction(workflow_id=model_input.workflow_id, model_id=MODEL_ID, model_version="1",
                                 result={"probability": 0.75, "prediction": 1, "threshold_applied": 0.5,
                                         "path": "/should/not/leak"},
                                 release_digest=self.digest)


def _auth(enabled=True):
    return AuthConfig(enabled=enabled, username="operator", password_hash="$argon2id$x",
                      jwt_secret=SECRET, jwt_issuer="t", jwt_audience="t",
                      access_ttl_seconds=900, refresh_ttl_seconds=3600)


@pytest.fixture()
def api(monkeypatch, tmp_path):
    from bremen.api.http import auth_config
    from bremen.api.http.app import create_app

    objects, files, doc, _ = _objects()
    catalog = research.ResearchCatalog(RESEARCH_URI, s3_client=_make_s3_client(objects))
    cache = FakeCache(str(tmp_path), files, doc)
    catalog._cache = cache
    runtime = FakeRuntime()
    monkeypatch.setenv(research.ENV_RESEARCH_CATALOG_URI, RESEARCH_URI)
    monkeypatch.delenv(research.ENV_PRODUCTION_CATALOG_URI, raising=False)
    research.set_research_catalog_for_tests(catalog)
    original = research.start_fixture_run
    monkeypatch.setattr(research, "start_fixture_run",
                        lambda c, m, b, **kw: original(c, m, b, runtime=runtime, background=False))
    auth_config._reset_auth_config()
    auth_config._auth_config = _auth()
    client = TestClient(create_app())
    token = create_access_token(_auth(), "operator")
    yield SimpleNamespace(client=client, headers={"Authorization": f"Bearer {token}"},
                          runtime=runtime, cache=cache, auth_config=auth_config)
    auth_config._reset_auth_config()
    research.set_research_catalog_for_tests(None)


def test_research_api_closed_without_authentication_configuration(api):
    api.auth_config._auth_config = _auth(enabled=False)
    r = api.client.get("/demo/api/research/models")
    assert r.status_code == 503 and r.json()["error"] == "research_requires_authentication"


def test_research_api_requires_a_token(api):
    assert api.client.get("/demo/api/research/models").status_code == 401
    assert api.client.post("/demo/api/research/models/x/runs", json={"fixture_id": "a"}).status_code == 401


def _bearer(username):
    return {"Authorization": f"Bearer {create_access_token(_auth(), username)}"}


def test_research_api_admits_only_research_users(api, monkeypatch):
    from bremen.api.http.routers import research as router

    monkeypatch.delenv(router.ENV_RESEARCH_USERS, raising=False)
    # Default: only the configured Bremen account.
    assert api.client.get("/demo/api/research/models", headers=api.headers).status_code == 200
    other = _bearer("someone-else")
    for method, path, kw in (("get", "/demo/api/research/models", {}),
                             ("get", f"/demo/api/research/models/{MODEL_ID}", {}),
                             ("post", f"/demo/api/research/models/{MODEL_ID}/runs",
                              {"json": {"fixture_id": "SYN-ACCEPT-01"}}),
                             ("get", "/demo/api/research/runs/r-1", {})):
        r = getattr(api.client, method)(path, headers=other, **kw)
        assert r.status_code == 403 and r.json()["error"] == "research_access_denied", path
    assert api.runtime.calls == []
    # Explicit allowlist.
    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "researcher-a, researcher-b")
    assert api.client.get("/demo/api/research/models", headers=_bearer("researcher-b")).status_code == 200
    assert api.client.get("/demo/api/research/models", headers=api.headers).status_code == 403
    # Explicitly empty closes the namespace.
    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "")
    assert api.client.get("/demo/api/research/models", headers=_bearer("researcher-a")).status_code == 403


def test_forged_or_expired_tokens_are_refused(api):
    import jwt as pyjwt

    forged = pyjwt.encode({"sub": "operator", "token_type": "access", "iat": 0, "exp": 9e9, "jti": "x",
                           "iss": "t", "aud": "t"}, "wrong-secret-" * 4, algorithm="HS256")
    r = api.client.get("/demo/api/research/models", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401
    expired = pyjwt.encode({"sub": "operator", "token_type": "access", "iat": 0, "exp": 1, "jti": "x",
                            "iss": "t", "aud": "t"}, SECRET, algorithm="HS256")
    r = api.client.get("/demo/api/research/models", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401


def test_research_api_not_configured(api, monkeypatch):
    monkeypatch.delenv(research.ENV_RESEARCH_CATALOG_URI)
    r = api.client.get("/demo/api/research/models", headers=api.headers)
    assert r.status_code == 404 and r.json()["error"] == "research_catalog_not_configured"


def test_list_research_models(api):
    body = api.client.get("/demo/api/research/models", headers=api.headers).json()
    assert body["namespace"] == "research" and body["research_only"] is True
    assert body["clinical_use"] == "NOT_AUTHORIZED"
    [model] = body["models"]
    assert model["model_id"] == MODEL_ID and model["workflow_id"] == "xrd-research"
    assert model["execution_scope"] == "synthetic_fixtures_only"
    assert model["real_data_execution"] == "requires_study_authorization"
    assert "manifest_key" not in json.dumps(body)


def test_research_models_never_enter_the_mri_triage_catalog(api):
    body = api.client.get("/demo/api/models").json()
    assert MODEL_ID not in json.dumps(body)


def test_model_detail_lists_release_fixtures(api):
    r = api.client.get(f"/demo/api/research/models/{MODEL_ID}", headers=api.headers)
    assert r.status_code == 200
    detail = r.json()
    ids = [f["fixture_id"] for f in detail["fixtures"]]
    assert {"SYN-ACCEPT-01", "SYN-REJECT-01"} <= set(ids) and ids == sorted(ids)
    assert all(f["synthetic"] for f in detail["fixtures"])
    assert api.client.get("/demo/api/research/models/unknown", headers=api.headers).status_code == 404


def test_fixture_run_uses_the_model_runner_and_reports_golden_reference(api):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers,
                        json={"fixture_id": "SYN-ACCEPT-01"})
    assert r.status_code == 202
    run = api.client.get(f"/demo/api/research/runs/{r.json()['run_id']}", headers=api.headers).json()
    assert run["status"] == "completed" and run["input_kind"] == "synthetic_fixture"
    assert run["result"]["status"] == "completed"
    assert run["result"]["payload"]["result"] == {"probability": 0.75, "prediction": 1, "threshold_applied": 0.5}
    assert run["golden_reference"]["case_id"] == "syn-accept-01"
    assert ("predict", "xrd-research", "SYN-ACCEPT-01.h5") in api.runtime.calls
    assert api.cache.installs == 1


def test_rejected_fixture_is_reported_as_a_safe_rejection(api):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers,
                        json={"fixture_id": "SYN-REJECT-01"})
    run = api.client.get(f"/demo/api/research/runs/{r.json()['run_id']}", headers=api.headers).json()
    assert run["status"] == "completed"
    assert run["result"]["status"] == "failed"
    assert run["result"]["payload"]["safe_reason"] == "REJ_SHAPE"
    assert run["golden_reference"]["expected"]["safe_reason"] == "REJ_SHAPE"


@pytest.mark.parametrize("body", [
    {"fixture_id": "SYN-ACCEPT-01", "container_path": "/tmp/x.h5"},
    {"fixture_id": "SYN-ACCEPT-01", "s3_uri": "s3://bucket/key"},
    {"fixture_id": "SYN-ACCEPT-01", "patient_id": "P-1"},
    {"h5_source": "upload"},
])
def test_any_non_fixture_input_requires_study_authorization(api, body):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers, json=body)
    assert r.status_code == 403 and r.json()["error"] == "study_authorization_required"
    assert api.runtime.calls == []


def test_uploads_require_study_authorization(api):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers,
                        files={"file": ("x.h5", b"data")})
    assert r.status_code == 403 and r.json()["error"] == "study_authorization_required"


@pytest.mark.parametrize("fixture_id", ["../../etc/passwd", "a/b", "", "NOT-IN-RELEASE"])
def test_only_fixtures_inside_the_release_run(api, fixture_id):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers,
                        json={"fixture_id": fixture_id})
    if r.status_code == 202:
        run = api.client.get(f"/demo/api/research/runs/{r.json()['run_id']}", headers=api.headers).json()
        assert run["status"] == "failed" and run["error"] == "fixture_not_in_release"
    else:
        assert r.status_code == 400
    assert not any(c[0] == "predict" for c in api.runtime.calls)


def test_unknown_run_is_404(api):
    assert api.client.get("/demo/api/research/runs/nope", headers=api.headers).status_code == 404


def test_research_page_is_separate_and_labelled(api):
    r = api.client.get("/demo/research")
    assert r.status_code == 200
    html = r.text
    assert "Research only" in html and "study authorization" in html
    assert "/demo/api/research/v1" in html and "/demo/api/models'" not in html
    assert "--accent:" in html  # shared design tokens


def test_production_discovery_default_unchanged():
    from bremen.platform.models import discovery

    assert discovery._ALLOWED_WORKFLOW_IDS == frozenset({"bremen", "aramina"})
    data = _discovery_manifest(b"z")
    with pytest.raises(ValueError):
        discovery._validate_discovery_fields(dict(data))
    assert discovery._validate_discovery_fields(
        dict(data), allowed_workflow_ids=research.RESEARCH_WORKFLOW_IDS, require_runtime_release=True,
    )["model_id"] == MODEL_ID
    with pytest.raises(ValueError):
        discovery._validate_discovery_fields(
            {k: v for k, v in data.items() if k != "runtime_release"},
            allowed_workflow_ids=research.RESEARCH_WORKFLOW_IDS, require_runtime_release=True,
        )


# ---------------------------------------------------------------------------
# Runtime release attribution: the exact manifest digest used by the Worker
# ---------------------------------------------------------------------------


def _run(api, fixture_id):
    r = api.client.post(f"/demo/api/research/models/{MODEL_ID}/runs", headers=api.headers,
                        json={"fixture_id": fixture_id})
    return api.client.get(f"/demo/api/research/runs/{r.json()['run_id']}", headers=api.headers).json()


@pytest.mark.parametrize("fixture_id", ["SYN-ACCEPT-01", "SYN-REJECT-01"])
def test_every_worker_run_records_the_worker_release_digest(api, fixture_id):
    run = _run(api, fixture_id)
    assert run["status"] == "completed"
    # From the Worker result, not from the cache ("a"*64) or catalog state.
    assert run["runtime_release"] == {"manifest_digest": WORKER_DIGEST, "attribution": "WORKER_VERIFIED",
                                      "source": "worker_result"}
    assert run["result"]["payload"]["release_digest"] == WORKER_DIGEST


def test_completed_result_without_worker_identity_is_not_reported(api):
    api.runtime.digest = ""
    run = _run(api, "SYN-ACCEPT-01")
    assert run["status"] == "failed" and run["error"] == "release_attribution_missing"
    assert run["result"] is None
    assert run["runtime_release"]["attribution"] == "MISSING" and run["runtime_release"]["manifest_digest"] is None


def test_failure_before_any_worker_execution_says_so(api, monkeypatch):
    def broken_install(entry):
        raise OSError("cache unavailable")

    monkeypatch.setattr(api.cache, "install", broken_install)
    run = _run(api, "SYN-ACCEPT-01")
    assert run["status"] == "failed"
    assert run["runtime_release"] == {"manifest_digest": None, "attribution": "NO_WORKER_EXECUTION", "source": None}
    assert api.runtime.calls == []
