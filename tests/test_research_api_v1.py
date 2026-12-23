"""Research API v1 and the unified model selector (synthetic data only).

No network, no real releases, no Worker subprocess, no real containers: a fake
S3 client serves a synthetic release, a fake runtime stands in for the Model
Runner, a fake extractor for the scientific feature library, and H5
containers are generated in-test.  The study-authorization gate is only ever
opened by injecting an authorization through the test hooks.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import h5py
import pytest
from fastapi.testclient import TestClient

from bremen.auth import create_access_token
from bremen.config import AuthConfig
from bremen.contracts.model_runtime import ModelValidation, RuntimePrediction
from bremen.platform.models import research
from bremen.platform.models.release_cache import InstalledRelease, ReleaseCache, ReleaseCacheError
from bremen.platform.research import api_v1
from bremen.platform.research.sources import (
    BLOCKER_HOSTED,
    BLOCKER_NOT_CONFIGURED,
    ENV_EXECUTION_LOCATION,
    ENV_SOURCE_DIR,
    ENV_UPLOAD_ENABLED,
    UPLOAD_DISABLED,
    UPLOAD_REFUSED_HOSTED,
    ResearchSourceRegistry,
)
from tests.synthetic_xrd_session import standard_sessions, write_container
from tests.test_ir04_release_cache import build_manifest, build_release_files
from tests.test_research_feature_preparation import CONTRACT, N, ORDERING, FakeExtractor, records

BUCKET = "research-bucket"
PREFIX = "models/research/"
URI = f"s3://{BUCKET}/{PREFIX}"
MODEL_ID = "research-model-v1api"
RELEASE_ID = "research-model-v1api-r1"
SECRET = "s" * 48
WORKER_DIGEST = "d" * 64
THRESHOLD = 0.5
V1 = "/demo/api/research/v1"
SUBJECT = "SYNTH-SUBJECT-A"


def _feature_vector(threshold=THRESHOLD):
    return {"feature_set": CONTRACT, "n_features": N, "feature_ordering_sha256": ORDERING,
            "aggregation": "median", "threshold": threshold, "dtype": "float64",
            "contract_id": "synthetic-output-contract.v1", "status_label": "ENGINEERING_TEST_ONLY",
            "scientific_status": "synthetic", "clinical_validation": "not_clinically_validated"}


def _release(threshold=THRESHOLD):
    files = build_release_files()
    files["configs/runtime.json"] = json.dumps({"feature_vector": _feature_vector(threshold)}).encode()
    files["golden_tests/fixtures/SYN-ACCEPT-01.h5"] = b"synthetic-accept"
    doc = build_manifest(files, release_id=RELEASE_ID, model_id=MODEL_ID)
    doc["model"]["workflow_id"] = research.RESEARCH_WORKFLOW_ID
    doc["model"]["model_version"] = "1"
    rel = "golden_tests/fixtures/SYN-ACCEPT-01.h5"
    doc["golden_tests"].append({"role": "golden_fixture", "relative_path": rel,
                                "s3_key": f"releases/{RELEASE_ID}/{rel}",
                                "sha256": hashlib.sha256(files[rel]).hexdigest(), "size_bytes": len(files[rel])})
    doc["scientific_metadata"]["preprocessing_release"] = "synthetic-preprocessing-0.0.1"
    return files, doc


def _objects(threshold=THRESHOLD):
    files, doc = _release(threshold)
    manifest_bytes = json.dumps(doc, sort_keys=True).encode()
    objects = {ref["s3_key"]: files[ref["relative_path"]] for ref in doc["files"] + doc["golden_tests"]}
    objects[f"{PREFIX}releases/{RELEASE_ID}/manifest.json"] = manifest_bytes
    discovery = {
        "model_id": MODEL_ID, "display_name": "Research model (API v1)",
        "workflow_id": research.RESEARCH_WORKFLOW_ID, "model_version": "1",
        "artifact_type": "xrd.runtime_release", "feature_schema_version": "v0.1",
        "clinical_stage": "research reference only",
        "runtime_release": {"schema_version": "bremen.inference-release.v1", "release_id": RELEASE_ID,
                            "manifest_key": f"{PREFIX}releases/{RELEASE_ID}/manifest.json",
                            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()},
    }
    objects[f"{PREFIX}{MODEL_ID}/manifest.json"] = json.dumps(discovery).encode()
    return objects, files, doc, manifest_bytes


def _s3(objects):
    class Body:
        def __init__(self, data):
            self.data = data

        def read(self, n=None):
            return self.data if n is None else self.data[:n]

    class Client:
        def get_paginator(self, name):
            return self

        def paginate(self, Bucket=None, Prefix=None):
            yield {"Contents": sorted(({"Key": k, "Size": len(v)} for k, v in objects.items()
                                       if k.startswith(Prefix or "")), key=lambda x: x["Key"])}

        def get_object(self, Bucket=None, Key=None):
            if Key not in objects:
                raise KeyError(Key)
            return {"Body": Body(objects[Key])}

    return Client()


class Cache(ReleaseCache):
    """Real manifest/config verification; ``install`` writes the files locally (no venv)."""

    def __init__(self, root, files, doc, s3):
        super().__init__(root=os.path.join(root, "cache"), catalog_uri=URI, s3_client=s3)
        self.files, self.doc, self.release_root = files, doc, root
        self.installs = 0

    def install(self, entry, **_):
        self.installs += 1
        release_dir = os.path.join(self.release_root, "release")
        for rel, body in self.files.items():
            path = os.path.join(release_dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            Path(path).write_bytes(body)
        return InstalledRelease(RELEASE_ID, MODEL_ID, "a" * 64, release_dir, "/bin/false", self.doc)


class FakeRuntime:
    """Stands in for SubprocessRuntime; result shape of the contract feature-vector Worker."""

    def __init__(self):
        self.calls = []
        self.digest = WORKER_DIGEST
        self.result = {"probability": 0.75, "prediction": 1, "threshold_applied": THRESHOLD,
                       "decision": "SYNTHETIC_POSITIVE"}
        self.fail = None

    def validate_model_input(self, model_input):
        self.calls.append(("validate", os.path.basename(model_input.container_path)))
        if self.fail:
            return ModelValidation(compatible=False, safe_reason=self.fail, release_digest=self.digest)
        return ModelValidation(compatible=True, release_digest=self.digest)

    def predict_model(self, model_input, on_features=None):
        path = model_input.container_path
        shape = None
        if path.endswith(".h5") and h5py.is_hdf5(path):
            with h5py.File(path, "r") as h5:
                shape = h5["features"].shape
        self.calls.append(("predict", os.path.basename(path), shape))
        return RuntimePrediction(workflow_id=model_input.workflow_id, model_id=MODEL_ID, model_version="1",
                                 result=dict(self.result), release_digest=self.digest)


def _auth(enabled=True):
    return AuthConfig(enabled=enabled, username="operator", password_hash="$argon2id$x",
                      jwt_secret=SECRET, jwt_issuer="t", jwt_audience="t",
                      access_ttl_seconds=900, refresh_ttl_seconds=3600)


def _bearer(user="operator"):
    return {"Authorization": f"Bearer {create_access_token(_auth(), user)}"}


def _setup(monkeypatch, tmp_path, *, threshold=THRESHOLD, location="local", extractors=None):
    from bremen.api.http import auth_config
    from bremen.api.http.app import create_app
    from bremen.api.http.routers import research as router

    objects, files, doc, manifest_bytes = _objects(threshold)
    s3 = _s3(objects)
    catalog = research.ResearchCatalog(URI, s3_client=s3)
    cache = Cache(str(tmp_path), files, doc, s3)
    catalog._cache = cache
    runtime = FakeRuntime()
    src_dir = tmp_path / "approved-sources"
    src_dir.mkdir()
    container = write_container(src_dir / f"{SUBJECT}-container.h5", standard_sessions())
    env = {ENV_SOURCE_DIR: str(src_dir)}
    if location:
        env[ENV_EXECUTION_LOCATION] = location
    extractor = FakeExtractor()
    hooks = api_v1.Hooks(extractor_records=records(extractor) if extractors is None else extractors,
                         runtime=runtime, background=False, sources=ResearchSourceRegistry(env))
    monkeypatch.setenv(research.ENV_RESEARCH_CATALOG_URI, URI)
    monkeypatch.delenv(research.ENV_PRODUCTION_CATALOG_URI, raising=False)
    monkeypatch.delenv(router.ENV_RESEARCH_USERS, raising=False)
    research.set_research_catalog_for_tests(catalog)
    api_v1.set_hooks_for_tests(hooks)
    auth_config._reset_auth_config()
    auth_config._auth_config = _auth()
    return SimpleNamespace(client=TestClient(create_app()), headers=_bearer(), runtime=runtime, cache=cache,
                           hooks=hooks, env=env, container=container, extractor=extractor,
                           digest=hashlib.sha256(container.read_bytes()).hexdigest(),
                           manifest_digest=hashlib.sha256(manifest_bytes).hexdigest(),
                           auth_config=auth_config, tmp_path=tmp_path)


@pytest.fixture()
def api(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path)
    yield ns
    ns.auth_config._reset_auth_config()
    research.set_research_catalog_for_tests(None)
    api_v1.set_hooks_for_tests(None)


def _source_id(api):
    body = api.client.get(f"{V1}/sources", headers=api.headers).json()
    [source] = body["sources"]
    return source["source_id"]


def _job(api, source, request_id="req-0000001", headers=None, model_id=MODEL_ID):
    return api.client.post(f"{V1}/jobs", headers=headers or api.headers,
                           json={"request_id": request_id, "model_id": model_id, "source": source})


def _authorize(api, digest=None, study="synthetic-study"):
    api.hooks.authorization_provider = lambda owner, source_id, d: research.StudyAuthorization(
        study, frozenset({digest or api.digest}))


# --- authentication / authorization ------------------------------------------

ROUTES = [("get", f"{V1}/openapi.json", {}), ("get", f"{V1}/models", {}),
          ("get", f"{V1}/models/{MODEL_ID}", {}), ("get", f"{V1}/sources", {}),
          ("post", f"{V1}/sources", {"content": b"x", "headers": {"content-type": "application/x-hdf5"}}),
          ("get", f"{V1}/sources/rs-x/schema", {}),
          ("post", f"{V1}/jobs", {"json": {"request_id": "req-0000001"}}),
          ("get", f"{V1}/jobs/rj-x", {})]


@pytest.mark.parametrize("method,path,kw", ROUTES)
def test_every_route_requires_a_research_user(api, method, path, kw):
    kw = dict(kw)
    extra = kw.pop("headers", {})
    assert getattr(api.client, method)(path, headers=extra, **kw).status_code == 401
    r = getattr(api.client, method)(path, headers={**extra, **_bearer("someone-else")}, **kw)
    assert r.status_code == 403 and r.json()["error"] == "research_access_denied"
    api.auth_config._auth_config = _auth(enabled=False)
    r = getattr(api.client, method)(path, headers=extra, **kw)
    assert r.status_code == 503 and r.json()["error"] == "research_requires_authentication"
    assert api.runtime.calls == []


# --- model discovery ----------------------------------------------------------


def test_models_carry_identity_digest_and_input_requirements(api):
    body = api.client.get(f"{V1}/models", headers=api.headers).json()
    assert body["schema"] == "bremen.research-api.v1" and body["clinical_use"] == "NOT_AUTHORIZED"
    [model] = body["models"]
    assert model["model_id"] == MODEL_ID and model["model_version"] == "1"
    assert model["release_digest"] == api.manifest_digest
    req = model["input_requirements"]
    assert req["status"] == "AVAILABLE" and req["primary_input"] == "real_h5_container"
    assert req["feature_contract_id"] == CONTRACT and req["n_features"] == N
    assert req["required_extractor"]["status"] == "INSTALLED"
    assert req["required_extractor"]["installed"]["extractor_id"] == "synthetic-extractor"
    assert req["study_authorization"] == "NOT_ISSUED"
    assert model["frozen_threshold"] == {"value": THRESHOLD, "status": "AVAILABLE",
                                         "source": "release configs/runtime.json feature_vector.threshold",
                                         "access": "READ_ONLY_IDENTITY"}
    assert model["engineering_checks"]["label"] == "ENGINEERING_CHECK_ONLY"
    assert model["engineering_checks"]["ranking_eligible"] is False
    assert "manifest_key" not in json.dumps(body) and "s3_key" not in json.dumps(body)
    assert api.cache.installs == 0  # discovery never installs a release
    detail = api.client.get(f"{V1}/models/{MODEL_ID}", headers=api.headers).json()
    assert detail["input_requirements"] == req
    assert api.client.get(f"{V1}/models/unknown", headers=api.headers).status_code == 404


def test_frozen_threshold_is_read_from_the_release(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path, threshold=0.3125)
    try:
        [model] = ns.client.get(f"{V1}/models", headers=ns.headers).json()["models"]
        assert model["frozen_threshold"]["value"] == 0.3125
    finally:
        research.set_research_catalog_for_tests(None)
        api_v1.set_hooks_for_tests(None)
        ns.auth_config._reset_auth_config()


def test_missing_extractor_is_reported(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path, extractors=())
    try:
        [model] = ns.client.get(f"{V1}/models", headers=ns.headers).json()["models"]
        ext = model["input_requirements"]["required_extractor"]
        assert ext["status"] == "FEATURE_EXTRACTOR_UNAVAILABLE" and ext["installed"] is None
    finally:
        research.set_research_catalog_for_tests(None)
        api_v1.set_hooks_for_tests(None)
        ns.auth_config._reset_auth_config()


def test_verified_config_rejects_tampered_bytes(tmp_path):
    objects, files, doc, _ = _objects()
    objects[f"releases/{RELEASE_ID}/configs/runtime.json"] = b'{"feature_vector": {}}'
    s3 = _s3(objects)
    catalog = research.ResearchCatalog(URI, s3_client=s3)
    cache = ReleaseCache(root=str(tmp_path), catalog_uri=URI, s3_client=s3)
    entry = catalog.entry(MODEL_ID)
    with pytest.raises(ReleaseCacheError) as exc:
        cache.verified_config(entry, "configs/runtime.json")
    assert exc.value.category in ("release_file_size_mismatch", "release_file_checksum_mismatch")
    with pytest.raises(ReleaseCacheError):
        cache.verified_config(entry, "model/model.joblib")  # not a config


# --- sources and schema detection --------------------------------------------


def test_sources_are_opaque_references(api):
    body = api.client.get(f"{V1}/sources", headers=api.headers).json()
    assert body["status"] == "AVAILABLE" and body["synthetic_substitution"] is False
    [source] = body["sources"]
    assert source["source_id"].startswith("rs-") and source["kind"] == "local_h5_container"
    text = json.dumps(body)
    assert str(api.tmp_path) not in text and SUBJECT not in text and ".h5" not in text


def test_hosted_deployment_lists_no_sources_and_says_why(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path, location=None)
    try:
        body = ns.client.get(f"{V1}/sources", headers=ns.headers).json()
        assert body == {**body, "status": "UNAVAILABLE", "blocker": BLOCKER_HOSTED, "sources": [],
                        "execution_location": "hosted"}
        assert body["upload"] == {"enabled": False, "reason": UPLOAD_REFUSED_HOSTED}
    finally:
        research.set_research_catalog_for_tests(None)
        api_v1.set_hooks_for_tests(None)
        ns.auth_config._reset_auth_config()


def test_local_without_source_dir_reports_not_configured():
    reg = ResearchSourceRegistry({ENV_EXECUTION_LOCATION: "local"})
    assert reg.listing()["blocker"] == BLOCKER_NOT_CONFIGURED


@pytest.mark.parametrize("env,reason", [
    ({}, UPLOAD_REFUSED_HOSTED),
    ({ENV_UPLOAD_ENABLED: "true"}, UPLOAD_REFUSED_HOSTED),
    ({ENV_EXECUTION_LOCATION: "hosted", ENV_UPLOAD_ENABLED: "true"}, UPLOAD_REFUSED_HOSTED),
    ({ENV_EXECUTION_LOCATION: "local"}, UPLOAD_DISABLED),
])
def test_upload_refused_by_policy(api, env, reason, tmp_path):
    api.hooks.sources = ResearchSourceRegistry({ENV_SOURCE_DIR: str(tmp_path), **env})
    r = api.client.post(f"{V1}/sources", headers={**api.headers, "content-type": "application/x-hdf5"},
                        content=api.container.read_bytes())
    assert r.status_code == 403 and r.json()["error"] == reason
    assert not (tmp_path / "uploads").exists()


def test_upload_prepared_capability_when_explicitly_enabled_locally(api):
    api.hooks.sources = ResearchSourceRegistry({**api.env, ENV_UPLOAD_ENABLED: "true"})
    r = api.client.post(f"{V1}/sources", headers={**api.headers, "content-type": "application/x-hdf5"},
                        content=api.container.read_bytes())
    assert r.status_code == 201 and r.json()["source"]["source_id"].startswith("rs-")
    r = api.client.post(f"{V1}/sources", headers={**api.headers, "content-type": "application/x-hdf5"},
                        content=b"not an hdf5 file")
    assert r.status_code == 400 and r.json()["error"] == "research_upload_not_hdf5"


def test_schema_inspection_requires_a_study_authorization(api):
    sid = _source_id(api)
    for params in ({}, {"model_id": MODEL_ID}):
        r = api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers, params=params)
        assert r.status_code == 403 and r.json()["error"] == "study_authorization_required"
    _authorize(api, digest="0" * 64)  # another container
    r = api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers)
    assert r.status_code == 403
    api.hooks.authorization_provider = lambda owner, source_id, d: research.StudyAuthorization(
        "s", frozenset({api.digest}), operations=frozenset({"inference"}))  # no schema_inspection
    assert api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers).status_code == 403
    assert api.extractor.calls == [] and api.runtime.calls == []


def test_schema_detection_returns_only_the_aggregate_report(api):
    sid = _source_id(api)
    api.hooks.authorization_provider = lambda owner, source_id, d: research.StudyAuthorization(
        "s", frozenset({api.digest}), operations=frozenset({"schema_inspection"}),
        data_use_classes=((api.digest, "REPLAY_PREVIOUSLY_USED_DATA"),))
    r = api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers, params={"model_id": MODEL_ID})
    assert r.status_code == 200
    body = r.json()
    assert body["source_sha256"] == api.digest
    assert body["data_use_class"] == "REPLAY_PREVIOUSLY_USED_DATA"
    assert body["authorization"]["operations"] == ["schema_inspection"]
    assert body["compatibility"]["status"] == "OK"
    assert body["compatibility"]["report"]["counts"]["measurements"] > 0
    assert body["model_compatibility"]["status"] == "COMPATIBLE"
    assert body["model_compatibility"]["execution"] == "study_authorization_required"  # no inference grant
    text = json.dumps(body)
    assert SUBJECT not in text and str(api.tmp_path) not in text and "LEFT BREAST" not in text
    assert api.runtime.calls == [] and api.extractor.calls == []
    assert api.client.get(f"{V1}/sources/rs-unknown/schema", headers=api.headers).status_code == 404


# --- jobs: gate closed ----------------------------------------------------------


def test_real_source_job_is_refused_without_study_authorization(api):
    sid = _source_id(api)
    r = _job(api, {"kind": "research_source", "source_id": sid})
    assert r.status_code == 202
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "study_authorization_required"
    assert job["results"] == [] and job["ranking_eligible"] is False and job["input_label"] == "REAL_H5_SOURCE"
    assert api.runtime.calls == [] and api.extractor.calls == [] and api.cache.installs == 0


def test_authorization_for_another_container_does_not_open_the_gate(api):
    _authorize(api, digest="0" * 64)
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "study_authorization_required"
    assert api.runtime.calls == []


def test_default_provider_never_authorizes():
    assert api_v1.Hooks().authorization_provider("operator", "rs-x", "0" * 64) is None


@pytest.mark.parametrize("body,status,error", [
    ({"request_id": "short", "model_id": MODEL_ID, "source": {"kind": "engineering_check", "fixture_id": "x"}},
     400, "invalid_request_id"),
    ({"request_id": "req-0000001", "model_id": MODEL_ID, "source": {"kind": "upload"}}, 400, "invalid_source"),
    ({"request_id": "req-0000001", "model_id": MODEL_ID, "container_path": "/tmp/x.h5",
      "source": {"kind": "engineering_check", "fixture_id": "x"}}, 403, "study_authorization_required"),
    ({"request_id": "req-0000001", "model_id": MODEL_ID,
      "source": {"kind": "research_source", "source_id": "rs-x", "patient_id": "P"}},
     403, "study_authorization_required"),
    ({"request_id": "req-0000001", "model_id": MODEL_ID,
      "source": {"kind": "research_source", "source_id": "rs-unknown"}}, 404, "research_source_not_found"),
    ({"request_id": "req-0000001", "model_id": "nope",
      "source": {"kind": "engineering_check", "fixture_id": "x"}}, 404, "research_model_not_found"),
])
def test_job_request_validation(api, body, status, error):
    r = api.client.post(f"{V1}/jobs", headers=api.headers, json=body)
    assert r.status_code == status and r.json()["error"] == error
    assert api.runtime.calls == []


def test_non_json_job_input_requires_study_authorization(api):
    r = api.client.post(f"{V1}/jobs", headers=api.headers, files={"file": ("x.h5", b"data")})
    assert r.status_code == 403 and r.json()["error"] == "study_authorization_required"


# --- idempotency ------------------------------------------------------------------


def test_idempotency_same_payload_same_job_different_payload_conflict(api):
    sid = _source_id(api)
    first = _job(api, {"kind": "research_source", "source_id": sid}, request_id="req-idem-0001")
    again = _job(api, {"kind": "research_source", "source_id": sid}, request_id="req-idem-0001")
    assert first.status_code == 202 and again.status_code == 200
    assert first.json()["job_id"] == again.json()["job_id"]
    assert first.json()["request_id"] == again.json()["request_id"] == "req-idem-0001"
    assert first.json()["http_request_id"] != "req-idem-0001"
    conflict = _job(api, {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"}, request_id="req-idem-0001")
    assert conflict.status_code == 409 and conflict.json()["error"] == "idempotency_conflict"
    other = _job(api, {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"}, request_id="req-idem-0002")
    assert other.status_code == 202 and other.json()["job_id"] != first.json()["job_id"]


def test_jobs_are_scoped_to_their_owner(api, monkeypatch):
    from bremen.api.http.routers import research as router

    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "operator,researcher-b")
    sid = _source_id(api)
    mine = _job(api, {"kind": "research_source", "source_id": sid}, request_id="req-owner-001").json()
    theirs = _job(api, {"kind": "research_source", "source_id": sid}, request_id="req-owner-001",
                  headers=_bearer("researcher-b"))
    assert theirs.status_code == 202 and theirs.json()["job_id"] != mine["job_id"]
    r = api.client.get(f"{V1}/jobs/{mine['job_id']}", headers=_bearer("researcher-b"))
    assert r.status_code == 404


# --- jobs: authorized happy path (test injection only) -------------------------


REQUIRED_RESULT_FIELDS = {
    "model", "executed_release", "input_source", "feature_schema", "extractor", "lineage_sha256",
    "preprocessing", "research_score", "predicted_class", "frozen_threshold", "qc", "provenance",
    "qualification", "status", "reasons",
}


def test_authorized_real_source_job_returns_structured_results(api):
    _authorize(api)
    sid = _source_id(api)
    r = _job(api, {"kind": "research_source", "source_id": sid})
    assert r.status_code == 202
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"
    # No data-use class declared by the authorization: never ranking eligible.
    assert job["data_use_class"] == "UNDECLARED" and job["ranking_eligible"] is False
    assert job["input_label"] == "REAL_H5_SOURCE" and job["operation"] == "inference"
    assert job["progress"]["phase"] == "done" and job["progress"]["units_processed"] == 2
    assert len(job["results"]) == 2  # one per organ unit
    for result in job["results"]:
        assert REQUIRED_RESULT_FIELDS <= set(result)
        assert result["status"] == "EVALUATED" and result["reasons"] == []
        assert result["model"] == {"model_id": MODEL_ID, "model_version": "1", "release_id": RELEASE_ID}
        assert result["executed_release"] == {"manifest_digest": WORKER_DIGEST, "attribution": "WORKER_VERIFIED",
                                              "source": "worker_result"}
        assert result["input_source"] == {"kind": "research_source", "source_id": sid,
                                          "source_sha256": api.digest, "synthetic": False,
                                          "data_use_class": "UNDECLARED"}
        assert result["feature_schema"]["feature_contract_id"] == CONTRACT
        assert result["extractor"]["extractor_id"] == "synthetic-extractor"
        assert result["extractor"]["status"] == "SELECTED" and result["extractor"]["contract_id"] == CONTRACT
        assert result["lineage_sha256"] == result["extractor"]["lineage_digest"]
        assert result["preprocessing"]["preprocessing_release"] == "synthetic-preprocessing-0.0.1"
        assert result["research_score"] == 0.75 and result["predicted_class"] == 1
        assert result["research_score_kind"] == "research_score_not_clinical_probability"
        assert result["registered_class_label"] == "SYNTHETIC_POSITIVE"
        assert result["frozen_threshold"]["value"] == THRESHOLD and result["threshold_applied"] == THRESHOLD
        assert result["qualification"]["clinical_use"] == "NOT_AUTHORIZED"
        assert result["provenance"]["input_source_sha256"] == api.digest
        assert result["provenance"]["worker_input_sha256"]
    assert [c for c in api.runtime.calls if c[0] == "predict"] == [
        ("predict", f"{u['analysis_unit_id']}.h5", (3, N)) for u in job["results"]]
    assert job["provenance"]["study_id"] == "synthetic-study"
    text = json.dumps(job)
    assert SUBJECT not in text and str(api.tmp_path) not in text


def test_negative_prediction_is_a_real_evaluated_result(api):
    _authorize(api)
    api.runtime.result = {"probability": 0.2, "prediction": 0, "threshold_applied": THRESHOLD}
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert {r["status"] for r in job["results"]} == {"EVALUATED"}
    assert {r["predicted_class"] for r in job["results"]} == {0}


@pytest.mark.parametrize("mutate,reason", [
    (lambda rt: rt.result.update(threshold_applied=0.25), "threshold_mismatch"),
    (lambda rt: rt.result.pop("probability"), "research_score_missing"),
    (lambda rt: rt.result.pop("prediction"), "predicted_class_missing"),
    (lambda rt: setattr(rt, "digest", ""), "release_attribution_missing"),
    (lambda rt: setattr(rt, "fail", "REJ_SHAPE"), "REJ_SHAPE"),
])
def test_unavailable_results_are_never_negative(api, mutate, reason):
    _authorize(api)
    mutate(api.runtime)
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "UNAVAILABLE"
    assert job["ranking_eligible"] is False
    for result in job["results"]:
        assert result["status"] == "UNAVAILABLE" and reason in result["reasons"]
        assert result["research_score"] is None and result["predicted_class"] is None
        assert result["registered_class_label"] is None and result["threshold_applied"] is None


def test_not_evaluable_units_carry_reasons_and_no_score(api):
    _authorize(api)
    api.extractor.behaviour = lambda m: {"values": [1.0, float("nan"), 2.0], "valid": [True, False, True],
                                         "qc": {}, "provenance": {}, "status": "OK", "reasons": []}
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["outcome"] == "NOT_EVALUABLE"
    for result in job["results"]:
        assert result["status"] == "NOT_EVALUABLE" and result["reasons"]
        assert result["research_score"] is None and result["predicted_class"] is None
    assert not [c for c in api.runtime.calls if c[0] == "predict"]


def test_unsupported_container_is_unavailable_not_negative(api, tmp_path):
    _authorize(api, digest=None)
    src = Path(api.env[ENV_SOURCE_DIR])
    for p in src.iterdir():
        p.unlink()
    bad = write_container(src / "old.h5", standard_sessions(), schema_version="0.2")
    _authorize(api, digest=hashlib.sha256(bad.read_bytes()).hexdigest())
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "UNAVAILABLE" and job["results"] == []
    assert job["context"]["preparation"]["status"] == "UNSUPPORTED_SCHEMA"


# --- engineering checks -------------------------------------------------------------


def test_engineering_check_is_labelled_and_excluded_from_ranking(api):
    r = _job(api, {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"})
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"
    assert job["input_label"] == "ENGINEERING_CHECK_ONLY" and job["ranking_eligible"] is False
    [result] = job["results"]
    assert result["input_source"]["synthetic"] is True and result["input_source"]["label"] == "ENGINEERING_CHECK_ONLY"
    assert result["executed_release"]["manifest_digest"] == WORKER_DIGEST
    assert result["frozen_threshold"]["value"] == THRESHOLD
    assert result["extractor"] == {"status": "NOT_APPLICABLE_RELEASE_FIXTURE", "contract_id": CONTRACT,
                                   "extractor_id": None, "version": None, "lineage_digest": None,
                                   "entry_point": None}
    assert result["lineage_sha256"] is None


# --- UI: unified selector, research page, MRI unchanged ----------------------------


def test_unified_selector_has_separate_labelled_groups(api):
    r = api.client.get("/demo/models")
    assert r.status_code == 200
    html = r.text
    assert "MRI clinical models" in html and "Research models" in html
    assert "/demo/api/models'" in html and "/demo/api/research/v1" in html
    assert "/demo/control-room?workflow_id=" in html  # existing Model Runner flow
    assert "not a clinical probability" in html and "ENGINEERING CHECK ONLY" in html
    assert "Synthetic data is never substituted" in html


def test_research_page_primary_flow_is_real_sources(api):
    html = api.client.get("/demo/research").text
    assert "/demo/api/models'" not in html and "MRI clinical models" not in html
    assert "Run research job" in html and "Authorized source" in html
    # Synthetic fixtures only inside the labelled engineering-check section.
    assert html.index("Synthetic fixture") > html.index('class="engineering"')
    assert "Probability" not in html


def test_mri_start_page_and_catalog_unchanged(api):
    html = api.client.get("/demo").text
    assert "Should the patient continue to MRI?" in html and "Open Control Room" in html
    assert "fetch(baseUrl+'/demo/api/models')" in html and "/demo/api/research" not in html
    body = api.client.get("/demo/api/models").json()
    assert MODEL_ID not in json.dumps(body)


# --- OpenAPI ---------------------------------------------------------------------------

DOC = Path(__file__).resolve().parents[1] / "docs" / "api" / "research-api-v1.openapi.json"


def test_openapi_document_is_served_committed_and_complete(api):
    from bremen.api.http.routers.research_v1 import openapi_document
    from tests.research_route_inventory import RESEARCH_ROUTES

    served = api.client.get(f"{V1}/openapi.json", headers=api.headers).json()
    assert served == openapi_document()
    assert json.loads(DOC.read_text()) == served, "regenerate docs/api/research-api-v1.openapi.json"
    documented = {(m.upper(), p) for p, ops in served["paths"].items() for m in ops}
    declared = {(m, p) for m, p in RESEARCH_ROUTES if p.startswith(V1) and not p.endswith("openapi.json")}
    assert documented == declared


# --- documents conform to the declared OpenAPI schemas ------------------------------


def _check(doc, name, schemas, where):
    schema = schemas[name]
    missing = set(schema.get("required", ())) - set(doc)
    undeclared = set(doc) - set(schema["properties"])
    assert not missing and not undeclared, (where, name, sorted(missing), sorted(undeclared))
    for key, prop in schema["properties"].items():
        if "enum" in prop and key in doc:
            assert doc[key] in prop["enum"], (where, key, doc[key])


def _conforms(job):
    from bremen.api.http.routers.research_v1 import openapi_document

    schemas = openapi_document()["components"]["schemas"]
    _check(job, "Job", schemas, job["job_id"])
    _check(job["model"], "JobModel", schemas, "job.model")
    _check(job["context"]["model"], "JobModel", schemas, "context.model")
    if job["refusal"] is not None:
        _check(job["refusal"], "Refusal", schemas, "refusal")
    assert (job["outcome"] is not None) == (job["status"] == "COMPLETED")
    for result in job["results"]:
        _check(result, "Result", schemas, result["analysis_unit_id"])
        _check(result["extractor"], "Extractor", schemas, "extractor")


def test_refused_job_carries_model_identity_without_reading_the_source(api):
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "REFUSED" and job["outcome"] is None
    assert job["model_id"] == MODEL_ID
    assert job["model"] == {"model_id": MODEL_ID, "model_version": "1", "release_id": RELEASE_ID,
                            "catalog_release_digest": api.manifest_digest}
    assert job["context"]["model"] == job["model"]
    assert api.extractor.calls == [] and api.runtime.calls == [] and api.cache.installs == 0
    _conforms(job)


def test_job_and_result_documents_match_the_declared_schemas(api):
    _conforms(_job(api, {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"}, request_id="req-eng-0001").json())
    _authorize(api)
    _conforms(_job(api, {"kind": "research_source", "source_id": _source_id(api)}, request_id="req-ok-00001").json())
    api.runtime.fail = "REJ_SHAPE"
    _conforms(_job(api, {"kind": "research_source", "source_id": _source_id(api)}, request_id="req-una-0001").json())


def _job_units(api, units, request_id="units-request-0001"):
    body = {"request_id": request_id, "model_id": MODEL_ID,
            "source": {"kind": "research_source", "source_id": _source_id(api)}, "units": units}
    return api.client.post(f"{V1}/jobs", json=body, headers=api.headers)


def test_unit_selector_scores_only_the_selected_unit(api):
    _authorize(api)
    full = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    all_units = [u["analysis_unit_id"] for u in full["results"]]
    assert len(all_units) == 2
    api.runtime.calls.clear()
    r = _job_units(api, [all_units[1]])
    assert r.status_code == 202
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"
    assert [u["analysis_unit_id"] for u in job["results"]] == [all_units[1]]
    assert job["progress"]["units_total"] == 1 and job["progress"]["units_processed"] == 1
    assert job["context"]["unit_selection"] == [all_units[1]]
    assert [c for c in api.runtime.calls if c[0] == "predict"] == [("predict", f"{all_units[1]}.h5", (3, N))]
    # Same request_id + same selection replays; a different selection is a conflict.
    assert _job_units(api, [all_units[1]]).status_code == 200
    assert _job_units(api, [all_units[0]]).status_code == 409


def test_unit_selector_unknown_unit_is_refused_and_nothing_is_scored(api):
    _authorize(api)
    r = _job_units(api, ["unit-does-not-exist"], request_id="units-request-0002")
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "unit_selection_unknown"
    assert job["results"] == [] and not [c for c in api.runtime.calls if c[0] == "predict"]


def test_unit_selector_keeps_the_authorization_gate(api):
    r = _job_units(api, ["any-unit-id"], request_id="units-request-0003")
    job = api.client.get(f"{V1}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "study_authorization_required"


@pytest.mark.parametrize("units", [[], ["a"] * 2, ["x/y"], [1], "unit", [f"u{i}" for i in range(11)]])
def test_unit_selector_rejects_invalid_values(api, units):
    _authorize(api)
    assert _job_units(api, units, request_id="units-request-0004").status_code == 400


def test_unit_selector_is_not_allowed_for_engineering_checks(api):
    body = {"request_id": "units-request-0005", "model_id": MODEL_ID,
            "source": {"kind": "engineering_check", "fixture_id": "anything"}, "units": ["u1"]}
    assert api.client.post(f"{V1}/jobs", json=body, headers=api.headers).status_code == 400


def test_research_page_offers_preflight_unit_selection(api):
    html = api.client.get("/demo/research").text
    assert 'id="units-btn"' in html and 'id="units" multiple' in html
    assert "operation:'preflight'" in html and "{units:units}" in html
    # Units are only offered after an authorized preflight; none selected = default (all units).
    assert html.index('id="units-row" hidden') < html.index('id="source-msg"')


def test_research_page_requires_confirmation_for_full_container_run(api):
    html = api.client.get("/demo/research").text
    assert 'id="confirm-all"' in html and 'type="checkbox" id="confirm-all"> Score every unit' in html
    js = html[html.index("function runSource()"):html.index("function listUnits()")]
    # No units selected and no confirmation -> nothing is submitted.
    assert js.index("!units.length&&!(all&&all.checked)") < js.index("submitJob(")
    assert "checked" not in html[html.index('id="confirm-all"') - 40:html.index('id="confirm-all"')]
