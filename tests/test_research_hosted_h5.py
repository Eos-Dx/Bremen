"""Research models on the existing hosted H5 catalog (additive; synthetic data only).

The hosted catalog (``GET /demo/api/h5/containers``) is served from a fake S3
listing; ``stage_h5_input`` is replaced by a local copy of an in-test
synthetic container into the staging directory it is given.  The Model Runner
is the fake runtime of the v1 tests.  No network, no real containers.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from bremen.platform.models import research
from bremen.platform.research import api_v1, hosted_h5
from bremen.platform.research.sources import BLOCKER_HOSTED, ENV_EXECUTION_LOCATION
from bremen.platform.sources import registry
from tests.synthetic_xrd_session import standard_sessions, write_container
from tests.test_research_api_v1 import (
    MODEL_ID,
    RELEASE_ID,
    REQUIRED_RESULT_FIELDS,
    SUBJECT,
    THRESHOLD,
    V1,
    WORKER_DIGEST,
    _bearer,
    _setup,
)

HOSTED = "/demo/api/research/hosted/v1"
DOC = Path(__file__).resolve().parents[1] / "docs" / "api" / "research-api-v1-hosted.openapi.json"
KEY = "hosted-demo/container-a.h5"


@pytest.fixture()
def api(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path, location="hosted")
    monkeypatch.setenv(ENV_EXECUTION_LOCATION, "hosted")
    monkeypatch.setenv("BREMEN_DEMO_H5_BUCKET", "hosted-bucket")
    monkeypatch.setenv("BREMEN_DEMO_H5_PREFIX", "hosted-demo/")
    ns.objects = {KEY: ns.container}
    ns.staged = []

    def fake_list(bucket, prefix):
        assert (bucket, prefix) == ("hosted-bucket", "hosted-demo/")
        return [{"id": key, "filename": os.path.basename(key), "size_bytes": path.stat().st_size,
                 "last_modified": "2026-12-01T00:00:00Z", "patient_display_name": "SYNTH",
                 "workflow_id": "bremen"} for key, path in ns.objects.items()]

    def fake_stage(uri, staging_dir="/nonexistent", expected_checksum=None, *, s3_client=None):
        assert uri.startswith("s3://hosted-bucket/hosted-demo/")
        key = uri.split("/", 3)[3]
        dest = Path(staging_dir) / os.path.basename(key)
        shutil.copyfile(ns.objects[key], dest)
        ns.staged.append(str(staging_dir))
        return dest

    from bremen.platform.sources import demo_storage

    monkeypatch.setattr(demo_storage, "_list_s3_containers", fake_list)
    monkeypatch.setattr("bremen.h5_inputs.stage_h5_input", fake_stage)
    registry.reset_for_tests()
    hosted_h5.set_hooks_for_tests(None)
    yield ns
    hosted_h5.set_hooks_for_tests(None)
    registry.reset_for_tests()
    ns.auth_config._reset_auth_config()
    research.set_research_catalog_for_tests(None)
    api_v1.set_hooks_for_tests(None)


def _catalog_source(api):
    body = api.client.get("/demo/api/h5/containers", headers=api.headers).json()
    [container] = body["containers"]
    return container["source_id"]


def _job(api, sid, request_id="hosted-req-0001", headers=None, **extra):
    body = {"request_id": request_id, "model_id": MODEL_ID, "source": {"kind": "hosted_h5_source", "source_id": sid}}
    body.update(extra)
    return api.client.post(f"{HOSTED}/jobs", headers=headers or api.headers, json=body)


def test_v1_still_refuses_research_sources_on_hosted(api):
    body = api.client.get(f"{V1}/sources", headers=api.headers).json()
    assert body["blocker"] == BLOCKER_HOSTED and body["sources"] == []


def test_routes_require_the_research_user_gate(api, monkeypatch):
    from bremen.api.http.routers import research as router

    sid = _catalog_source(api)
    for method, path, kw in [("get", f"{HOSTED}/openapi.json", {}),
                             ("get", f"{HOSTED}/sources/{sid}/compatibility?model_id={MODEL_ID}", {}),
                             ("post", f"{HOSTED}/jobs", {"json": {}}), ("get", f"{HOSTED}/jobs/rh-x", {})]:
        assert getattr(api.client, method)(path, **kw).status_code == 401
    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "someone-else")
    r = api.client.get(f"{HOSTED}/sources/{sid}/compatibility?model_id={MODEL_ID}", headers=api.headers)
    assert r.status_code == 403 and r.json()["error"] == "research_access_denied"
    assert _job(api, sid).status_code == 403 and api.staged == []


def test_compatibility_uses_the_feature_contract(api):
    sid = _catalog_source(api)
    r = api.client.get(f"{HOSTED}/sources/{sid}/compatibility?model_id={MODEL_ID}", headers=api.headers)
    assert r.status_code == 200
    body = r.json()
    assert body["model_compatibility"]["status"] == "COMPATIBLE"
    assert body["model_compatibility"]["execution"] == "AUTHORIZED"
    assert body["data_use_class"] == "UNDECLARED" and body["research_only"] is True
    assert body["authorization"]["execution_location"] == "hosted"
    assert body["authorization"]["data_scope"] == "read_only"
    assert "labeled_evaluation" not in body["authorization"]["operations"]
    assert api.staged and not any(os.path.exists(d) for d in api.staged)  # temp copy removed


def test_unsupported_schema_is_not_compatible_and_never_scored(api, tmp_path):
    bad = write_container(tmp_path / "old.h5", standard_sessions(), schema_version="0.2")
    api.objects = {KEY: bad}
    sid = _catalog_source(api)
    body = api.client.get(f"{HOSTED}/sources/{sid}/compatibility?model_id={MODEL_ID}", headers=api.headers).json()
    assert body["model_compatibility"]["status"] == "NOT_COMPATIBLE"
    assert "container_schema_unsupported" in body["model_compatibility"]["reasons"]
    job = _job(api, sid).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "UNAVAILABLE" and job["results"] == []
    assert not [c for c in api.runtime.calls if c[0] == "predict"]


def test_hosted_job_runs_through_the_worker_with_release_attribution(api):
    sid = _catalog_source(api)
    r = _job(api, sid)
    assert r.status_code == 202
    job = api.client.get(f"{HOSTED}/jobs/{r.json()['job_id']}", headers=api.headers).json()
    assert job["schema"] == api_v1.RESULT_SCHEMA and job["job_id"].startswith("rh-")
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"
    assert job["data_use_class"] == "UNDECLARED" and job["ranking_eligible"] is False
    assert job["research_only"] is True and job["clinical_use"] == research.CLINICAL_USE
    assert job["input_label"] == "REAL_H5_SOURCE"
    assert job["authorization"]["basis"] == hosted_h5.POLICY_BASIS
    assert len(job["results"]) == 2
    for result in job["results"]:
        assert REQUIRED_RESULT_FIELDS <= set(result)
        assert result["status"] == "EVALUATED"
        assert result["model"] == {"model_id": MODEL_ID, "model_version": "1", "release_id": RELEASE_ID}
        assert result["executed_release"] == {"manifest_digest": WORKER_DIGEST, "attribution": "WORKER_VERIFIED",
                                              "source": "worker_result"}
        assert result["input_source"]["kind"] == "hosted_h5_source"
        assert result["input_source"]["data_use_class"] == "UNDECLARED"
        assert result["research_score_kind"] == "research_score_not_clinical_probability"
        assert result["frozen_threshold"]["value"] == THRESHOLD and result["threshold_applied"] == THRESHOLD
    assert len([c for c in api.runtime.calls if c[0] == "predict"]) == 2
    text = json.dumps(job)
    assert SUBJECT not in text and KEY not in text and "hosted-bucket" not in text and str(api.tmp_path) not in text
    assert not any(os.path.exists(d) for d in api.staged)
    # Hosted jobs live in their own store: v1 job lookup is unchanged.
    assert api.client.get(f"{V1}/jobs/{job['job_id']}", headers=api.headers).status_code == 404
    # The MRI one-shot semantics of the catalog id are untouched (not consumed).
    assert _job(api, sid, request_id="hosted-req-0002").status_code == 202


def test_scoring_hold_is_honoured(api):
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: MODEL_ID, ENV_EXECUTION_LOCATION: "hosted"}
    job = _job(api, _catalog_source(api)).json()
    assert job["status"] == "HELD" and job["hold"]["code"] == api_v1.HOLD_CODE
    assert not [c for c in api.runtime.calls if c[0] == "predict"]
    assert job["context"]["preflight"]["staging"]["retained"] is False


@pytest.mark.parametrize("source", [
    {"kind": "hosted_h5_source", "source_id": "../etc/passwd"},
    {"kind": "hosted_h5_source", "source_id": "s3://hosted-bucket/hosted-demo/container-a.h5"},
    {"kind": "research_source", "source_id": "abc"},
    {"kind": "hosted_h5_source", "source_id": "abc", "path": "/tmp/x.h5"},
])
def test_client_cannot_name_paths_or_keys(api, source):
    r = api.client.post(f"{HOSTED}/jobs", headers=api.headers,
                        json={"request_id": "hosted-req-0009", "model_id": MODEL_ID, "source": source})
    assert r.status_code == 400 and api.staged == []


def test_unknown_catalog_id_is_unavailable(api):
    job = _job(api, "00000000-0000-0000-0000-000000000000").json()
    assert job["status"] == "FAILED" and job["error"] == hosted_h5.HOSTED_SOURCE_UNAVAILABLE


def test_jobs_are_scoped_to_their_owner(api, monkeypatch):
    from bremen.api.http.routers import research as router

    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "operator,researcher-b")
    job = _job(api, _catalog_source(api)).json()
    assert api.client.get(f"{HOSTED}/jobs/{job['job_id']}", headers=_bearer("researcher-b")).status_code == 404


def test_idempotency(api):
    sid = _catalog_source(api)
    first = _job(api, sid).json()
    again = _job(api, sid)
    assert again.status_code == 200 and again.json()["job_id"] == first["job_id"]
    assert _job(api, sid, operation="preflight").status_code == 409


def test_hosted_openapi_is_served_and_committed_and_v1_document_unchanged(api):
    from bremen.api.http.routers.research_hosted import openapi_document

    served = api.client.get(f"{HOSTED}/openapi.json", headers=api.headers).json()
    assert served == openapi_document()
    assert json.loads(DOC.read_text()) == served, "regenerate docs/api/research-api-v1-hosted.openapi.json"
    documented = {(m.upper(), p) for p, ops in served["paths"].items() for m in ops}
    live = {(m, r.path) for r in api.client.app.routes if getattr(r, "path", "").startswith(HOSTED)
            for m in getattr(r, "methods", ())}
    assert documented == live
