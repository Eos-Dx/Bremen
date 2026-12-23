"""Real-data research inference: authorization file, gated schema inspection,
scoring hold / preflight, data-use class, batches, labeled evaluation.

Synthetic only: generated H5 containers, a fake extractor, a fake Worker
runtime and synthetic labels.  No real container, release or label source.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

import h5py
import pytest

from bremen.platform.models import research
from bremen.platform.research import api_v1
from bremen.platform.research import authorization as authz
from bremen.platform.research import feature_extractors as fx
from bremen.platform.research.feature_preparation import prepare_research_features
from bremen.platform.research.sources import (
    ENV_EXECUTION_LOCATION,
    ENV_SOURCE_DIR,
)
from bremen.platform.sources.xrd_session_inventory import build_measurement_inventory
from tests.synthetic_xrd_session import fake_gfrm, standard_sessions, write_container
from tests.test_research_api_v1 import (
    MODEL_ID,
    SUBJECT,
    V1,
    _bearer,
    _conforms,
    _job,
    _setup,
    _source_id,
)
from tests.test_research_feature_preparation import (
    CONTRACT,
    FakeExtractor,
    N,
    feature_vector,
    records,
)

STAGING_ENV = api_v1.ENV_PREFLIGHT_STAGING_DIR


@pytest.fixture()
def api(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path)
    ns.hooks.env = {}
    yield ns
    ns.auth_config._reset_auth_config()
    research.set_research_catalog_for_tests(None)
    api_v1.set_hooks_for_tests(None)


def _document(digests, **extra):
    doc = {
        "schema": authz.AUTHORIZATION_SCHEMA,
        "authorization_id": "AUTH-SYNTHETIC-0001",
        "study_id": "STUDY-SYNTHETIC",
        "issued_at": "2026-01-01T00:00:00Z",
        "expires_at": None,
        "execution_location": "local",
        "data_scope": "read_only",
        "operations": ["schema_inspection", "inference"],
        "sources": [{"sha256": d, "data_use_class": "REPLAY_PREVIOUSLY_USED_DATA"} for d in digests],
        "issuer_reference": {"id": "SYNTHETIC-OWNER-SCOPE", "sha256": "e" * 64},
        "marking": "RESEARCH_ONLY",
    }
    doc.update(extra)
    return doc


def _write(tmp_path, doc, mode=0o400, name="authorization.json"):
    path = tmp_path / name
    if path.exists():
        os.chmod(path, 0o600)
    data = json.dumps(doc, sort_keys=True).encode()
    path.write_bytes(data)
    os.chmod(path, mode)
    return path, hashlib.sha256(data).hexdigest()


def _env(path, pin, location="local"):
    env = {authz.ENV_AUTHORIZATION_FILE: str(path), authz.ENV_AUTHORIZATION_SHA256: pin}
    if location:
        env[ENV_EXECUTION_LOCATION] = location
    return env


def _use_file(api, doc, **kw):
    path, pin = _write(api.tmp_path, doc, **kw)
    env = {**api.env, **_env(path, pin)}
    api.hooks.authorization_provider = authz.FileAuthorizationProvider(env)
    return env


# --- authorization file -------------------------------------------------------------


def test_authorization_file_loads_with_pinned_digest(tmp_path):
    path, pin = _write(tmp_path, _document(["a" * 64]))
    value = authz.load_authorization_file(_env(path, pin))
    assert value.study_id == "STUDY-SYNTHETIC" and value.authorization_id == "AUTH-SYNTHETIC-0001"
    assert value.operations == frozenset({"schema_inspection", "inference"})
    assert value.permits("inference", "a" * 64) and value.permits("schema_inspection", "a" * 64)
    assert not value.permits("labeled_evaluation", "a" * 64)
    assert not value.permits("inference", "b" * 64)
    assert value.data_use_class("a" * 64) == "REPLAY_PREVIOUSLY_USED_DATA"
    assert value.data_use_class("b" * 64) == "UNDECLARED"
    assert dict(value.reference)["id"] == "SYNTHETIC-OWNER-SCOPE"
    assert authz.load_authorization_file({}) is None  # not configured


@pytest.mark.parametrize("change,category", [
    (lambda env: env.update({authz.ENV_AUTHORIZATION_SHA256: "f" * 64}), "authorization_sha256_mismatch"),
    (lambda env: env.pop(authz.ENV_AUTHORIZATION_SHA256), "authorization_sha256_pin_missing"),
    (lambda env: env.pop(ENV_EXECUTION_LOCATION), "authorization_refused_on_hosted_deployment"),
    (lambda env: env.update({ENV_EXECUTION_LOCATION: "hosted"}), "authorization_refused_on_hosted_deployment"),
    (lambda env: env.update({authz.ENV_AUTHORIZATION_FILE: "/nonexistent/x.json"}), "authorization_file_unreadable"),
])
def test_authorization_file_refusals(tmp_path, change, category):
    path, pin = _write(tmp_path, _document(["a" * 64]))
    env = _env(path, pin)
    change(env)
    with pytest.raises(authz.AuthorizationFileError) as exc:
        authz.load_authorization_file(env)
    assert exc.value.category == category


def test_group_writable_authorization_file_is_refused(tmp_path):
    path, pin = _write(tmp_path, _document(["a" * 64]), mode=0o620)
    with pytest.raises(authz.AuthorizationFileError) as exc:
        authz.load_authorization_file(_env(path, pin))
    assert exc.value.category == "authorization_file_writable_by_others"


@pytest.mark.parametrize("extra,category", [
    ({"unexpected": 1}, "unknown_fields"),
    ({"schema": "other"}, "schema_unsupported"),
    ({"execution_location": "hosted"}, "execution_location_not_local"),
    ({"data_scope": "read_write"}, "data_scope_not_read_only"),
    ({"operations": ["inference", "retrain"]}, "operations_invalid"),
    ({"operations": []}, "operations_invalid"),
    ({"sources": [{"sha256": "A" * 64}]}, "source_sha256_invalid"),
    ({"sources": [{"sha256": "a" * 64, "path": "/data/x.h5"}]}, "source_invalid"),
    ({"sources": [{"sha256": "a" * 64, "data_use_class": "GUESSED"}]}, "data_use_class_invalid"),
    ({"sources": [{"sha256": "a" * 64, "label_source_ref": "labels-1"}]},
     "label_source_without_labeled_evaluation"),
    ({"expires_at": "2025-01-01T00:00:00Z"}, "expires_before_issued"),
    ({"issued_at": "2026-01-01T00:00:00"}, "issued_at_timezone_required"),
    ({"marking": "CLINICAL"}, "marking_invalid"),
])
def test_authorization_document_is_strict(extra, category):
    with pytest.raises(authz.AuthorizationFileError) as exc:
        authz.parse_authorization(_document(["a" * 64], **extra))
    assert exc.value.category == category


def test_expired_authorization_admits_nothing(tmp_path):
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    doc = _document(["a" * 64], issued_at="2026-01-01T00:00:00Z", expires_at=past)
    path, pin = _write(tmp_path, doc)
    provider = authz.FileAuthorizationProvider(_env(path, pin))
    assert provider("u", "rs-x", "a" * 64) is None
    assert provider.status()["status"] == "EXPIRED"


def test_model_and_subject_restrictions():
    value = authz.parse_authorization(_document(["a" * 64], models=["m-1"], subjects=["alice"]))
    assert value.permits("inference", "a" * 64, model_id="m-1", subject="alice")
    assert not value.permits("inference", "a" * 64, model_id="m-2", subject="alice")
    assert not value.permits("inference", "a" * 64, model_id="m-1", subject="bob")


def test_authorization_status_endpoint_is_aggregate(api):
    body = api.client.get(f"{V1}/authorization", headers=api.headers).json()
    assert body["status"] in ("NOT_CONFIGURED", "PROVIDER") and body["issued_by_bremen"] is False
    _use_file(api, _document([api.digest]))
    body = api.client.get(f"{V1}/authorization", headers=api.headers).json()
    assert body["status"] == "ACTIVE" and body["sources_count"] == 1
    assert body["authorization"]["operations"] == ["inference", "schema_inspection"]
    text = json.dumps(body)
    assert api.digest not in text and str(api.tmp_path) not in text
    model = api.client.get(f"{V1}/models/{MODEL_ID}", headers=api.headers).json()
    assert model["input_requirements"]["study_authorization"] == "LOCAL_AUTHORIZATION_ACTIVE"


def test_refused_authorization_file_keeps_the_gate_closed(api):
    _use_file(api, _document([api.digest]))
    api.hooks.authorization_provider = authz.FileAuthorizationProvider(
        {**api.hooks.authorization_provider.env, authz.ENV_AUTHORIZATION_SHA256: "0" * 64})
    sid = _source_id(api)
    assert api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers).status_code == 403
    job = _job(api, {"kind": "research_source", "source_id": sid}).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "study_authorization_required"
    status = api.client.get(f"{V1}/authorization", headers=api.headers).json()
    assert status == {**status, "status": "REFUSED", "reason": "authorization_sha256_mismatch"}


# --- file-authorized end-to-end, data-use class ------------------------------------


def test_file_authorized_schema_inspection_and_job(api):
    _use_file(api, _document([api.digest]))
    sid = _source_id(api)
    schema = api.client.get(f"{V1}/sources/{sid}/schema", headers=api.headers, params={"model_id": MODEL_ID})
    assert schema.status_code == 200 and schema.json()["model_compatibility"]["execution"] == "AUTHORIZED"
    assert SUBJECT not in schema.text
    job = _job(api, {"kind": "research_source", "source_id": sid}).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"
    assert job["data_use_class"] == "REPLAY_PREVIOUSLY_USED_DATA"
    assert job["ranking_eligible"] is False  # replay never supports a performance claim
    assert job["authorization"]["authorization_id"] == "AUTH-SYNTHETIC-0001"
    assert {r["input_source"]["data_use_class"] for r in job["results"]} == {"REPLAY_PREVIOUSLY_USED_DATA"}
    _conforms(job)


def test_independent_data_is_ranking_eligible(api):
    doc = _document([api.digest])
    doc["sources"][0]["data_use_class"] = "INDEPENDENT"
    _use_file(api, doc)
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["data_use_class"] == "INDEPENDENT" and job["ranking_eligible"] is True


def test_results_are_withheld_once_the_authorization_no_longer_applies(api):
    _use_file(api, _document([api.digest]))
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["results"]
    api.hooks.authorization_provider = lambda owner, source_id, d: None
    again = api.client.get(f"{V1}/jobs/{job['job_id']}", headers=api.headers).json()
    assert again["results"] == [] and again["results_withheld"] == "study_authorization_no_longer_valid"
    assert again["context"]["preparation"]["status"] == "OK"


def test_subject_restriction_applies_to_jobs(api, monkeypatch):
    from bremen.api.http.routers import research as router

    monkeypatch.setenv(router.ENV_RESEARCH_USERS, "operator,researcher-b")
    _use_file(api, _document([api.digest], subjects=["operator"]))
    sid = _source_id(api)
    theirs = _job(api, {"kind": "research_source", "source_id": sid}, headers=_bearer("researcher-b")).json()
    assert theirs["status"] == "REFUSED"
    assert api.client.get(f"{V1}/sources/{sid}/schema", headers=_bearer("researcher-b")).status_code == 403


# --- scoring hold and preflight ----------------------------------------------------


def test_scoring_hold_stops_after_preflight(api):
    _use_file(api, _document([api.digest]))
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: f"other-model, {MODEL_ID}"}
    model = api.client.get(f"{V1}/models/{MODEL_ID}", headers=api.headers).json()
    assert model["scoring"]["status"] == "HELD" and model["scoring"]["hold"]["code"] == "scientific_contract_pending"
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "HELD" and job["outcome"] is None and job["refusal"] is None
    assert job["hold"]["code"] == "scientific_contract_pending" and job["hold"]["model_id"] == MODEL_ID
    assert job["ranking_eligible"] is False and job["finished_at"]
    assert api.runtime.calls == [] and api.cache.installs == 0  # no Worker, no release install
    pre = job["context"]["preflight"]
    assert pre["units_total"] == 2 and pre["units_ready"] == 2 and pre["units_not_evaluable"] == 0
    assert pre["release_installed"] is False and pre["worker_invoked"] is False
    assert pre["worker_input_rows_total"] == 6 and pre["measurements_by_status"] == {"OK": 6}
    assert pre["worker_input_contract"]["n_features"] == N
    assert pre["aggregation_contract"]["worker_rows"] == "one_row_per_valid_measurement"
    assert pre["aggregation_contract"]["worker_aggregation"] == "median"
    assert pre["staging"] == {"retained": False, "reason": "not_configured"}
    for result in job["results"]:
        assert result["status"] == "PREFLIGHT_READY" and result["reasons"] == ["scientific_contract_pending"]
        assert result["research_score"] is None and result["predicted_class"] is None
        assert result["executed_release"]["attribution"] == "NO_WORKER_EXECUTION"
        assert len(result["provenance"]["worker_input_sha256"]) == 64
        assert result["provenance"]["worker_input_rows"] == 3
    _conforms(job)
    text = json.dumps(job)
    assert SUBJECT not in text and str(api.tmp_path) not in text


def test_explicit_preflight_completes_even_when_scoring_is_held(api):
    _use_file(api, _document([api.digest]))
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: MODEL_ID}
    body = {"request_id": "req-pre-held1", "model_id": MODEL_ID, "operation": "preflight",
            "source": {"kind": "research_source", "source_id": _source_id(api)}}
    job = api.client.post(f"{V1}/jobs", headers=api.headers, json=body).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "PREFLIGHT_COMPLETE" and job["hold"] is None
    assert {r["reasons"] == [] for r in job["results"]} == {True}
    assert api.runtime.calls == [] and api.cache.installs == 0


def test_hold_for_another_model_does_not_hold(api):
    _use_file(api, _document([api.digest]))
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: "other-model"}
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "EVALUATED"


def test_preflight_operation_and_private_staging(api, tmp_path):
    _use_file(api, _document([api.digest]))
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    api.hooks.env = {**api.env, STAGING_ENV: str(staging)}
    body = {"request_id": "req-pre-0001", "model_id": MODEL_ID, "operation": "preflight",
            "source": {"kind": "research_source", "source_id": _source_id(api)}}
    job = api.client.post(f"{V1}/jobs", headers=api.headers, json=body).json()
    assert job["status"] == "COMPLETED" and job["outcome"] == "PREFLIGHT_COMPLETE" and job["hold"] is None
    assert job["operation"] == "preflight" and api.runtime.calls == [] and api.cache.installs == 0
    assert job["context"]["preflight"]["staging"] == {"retained": True, "reason": None}
    job_dir = staging / job["job_id"]
    assert oct(job_dir.stat().st_mode & 0o777) == "0o700"
    for result in job["results"]:
        uid = result["analysis_unit_id"]
        worker = job_dir / f"{uid}.worker-input.h5"
        assert hashlib.sha256(worker.read_bytes()).hexdigest() == result["provenance"]["worker_input_sha256"]
        assert oct(worker.stat().st_mode & 0o777) == "0o600"
        with h5py.File(worker, "r") as h5:
            assert h5.attrs["schema"] == "bremen.feature-vector-h5.v1" and h5["features"].shape == (3, N)
        with h5py.File(job_dir / f"{uid}.measurements.h5", "r") as h5:
            assert h5.attrs["schema"] == "bremen.research.preflight-measurements.v1"
            assert h5["values"].shape == (3, N) and h5["valid"][()].all()
    _conforms(job)
    # Same request id, different operation: conflict.
    body["operation"] = "inference"
    assert api.client.post(f"{V1}/jobs", headers=api.headers, json=body).status_code == 409


def test_staging_directory_must_be_private(api, tmp_path):
    _use_file(api, _document([api.digest]))
    staging = tmp_path / "open-staging"
    staging.mkdir()
    os.chmod(staging, 0o755)
    api.hooks.env = {**api.env, STAGING_ENV: str(staging), api_v1.ENV_SCORING_HOLD: MODEL_ID}
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    assert job["context"]["preflight"]["staging"] == {"retained": False, "reason": "not_private"}
    assert list(staging.iterdir()) == []
    api.hooks.env = {STAGING_ENV: str(tmp_path), api_v1.ENV_SCORING_HOLD: MODEL_ID}  # hosted
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}, request_id="req-hosted-01").json()
    assert job["context"]["preflight"]["staging"]["reason"] == "refused_on_hosted_deployment"


def test_preflight_reports_not_evaluable_reasons_in_aggregate(api):
    _use_file(api, _document([api.digest]))
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: MODEL_ID}
    api.extractor.behaviour = lambda m: {"values": [1.0, float("nan"), 2.0], "valid": [True, False, True],
                                         "qc": {}, "provenance": {}, "status": "OK", "reasons": []}
    job = _job(api, {"kind": "research_source", "source_id": _source_id(api)}).json()
    pre = job["context"]["preflight"]
    assert pre["units_ready"] == 0 and pre["measurements_partially_valid"] == 6
    assert pre["not_evaluable_units_by_reason"] == {"measurement_not_evaluable:feature_dims_invalid": 2}
    assert {r["status"] for r in job["results"]} == {"NOT_EVALUABLE"}


def test_engineering_check_cannot_be_preflighted(api):
    body = {"request_id": "req-eng-pre1", "model_id": MODEL_ID, "operation": "preflight",
            "source": {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"}}
    r = api.client.post(f"{V1}/jobs", headers=api.headers, json=body)
    assert r.status_code == 400 and r.json()["error"] == "invalid_operation"


# --- batches --------------------------------------------------------------------------


def _two_sources(api):
    from pathlib import Path

    second = write_container(Path(api.env[ENV_SOURCE_DIR]) / "second.h5",
                             standard_sessions(frame=lambda tag: fake_gfrm("second-" + tag)))
    digests = [api.digest, hashlib.sha256(second.read_bytes()).hexdigest()]
    listing = api.client.get(f"{V1}/sources", headers=api.headers).json()["sources"]
    return [s["source_id"] for s in listing], digests


def _batch(api, sources, request_id="req-batch-001", **extra):
    body = {"request_id": request_id, "model_id": MODEL_ID,
            "sources": [{"kind": "research_source", "source_id": s} for s in sources], **extra}
    return api.client.post(f"{V1}/batches", headers=api.headers, json=body)


def test_batch_runs_one_job_per_source_with_progress(api):
    ids, digests = _two_sources(api)
    _use_file(api, _document(digests))
    r = _batch(api, ids)
    assert r.status_code == 202
    batch = r.json()
    assert batch["schema"] == "bremen.research-batch.v1" and batch["status"] == "COMPLETED"
    assert batch["progress"] == {"total": 2, "finished": 2, "by_status": {"COMPLETED": 2}}
    assert sorted(j["source_id"] for j in batch["jobs"]) == sorted(ids)
    for entry in batch["jobs"]:
        job = api.client.get(f"{V1}/jobs/{entry['job_id']}", headers=api.headers).json()
        assert job["batch_id"] == batch["batch_id"] and job["outcome"] == "EVALUATED"
        _conforms(job)
    again = _batch(api, ids)
    assert again.status_code == 200 and again.json()["batch_id"] == batch["batch_id"]
    conflict = _batch(api, ids[:1])
    assert conflict.status_code == 409 and conflict.json()["error"] == "idempotency_conflict"
    got = api.client.get(f"{V1}/batches/{batch['batch_id']}", headers=api.headers)
    assert got.status_code == 200 and got.json()["batch_id"] == batch["batch_id"]
    assert api.client.get(f"{V1}/batches/{batch['batch_id']}", headers=_bearer("x")).status_code == 403


def test_batch_children_are_authorized_individually(api):
    ids, digests = _two_sources(api)
    _use_file(api, _document(digests[:1]))
    batch = _batch(api, ids).json()
    assert batch["progress"]["by_status"] == {"COMPLETED": 1, "REFUSED": 1}


def test_batch_hold_reports_held_children(api):
    ids, digests = _two_sources(api)
    _use_file(api, _document(digests))
    api.hooks.env = {api_v1.ENV_SCORING_HOLD: MODEL_ID}
    batch = _batch(api, ids, operation="inference").json()
    assert batch["progress"]["by_status"] == {"HELD": 2} and batch["status"] == "COMPLETED"
    assert api.runtime.calls == []


@pytest.mark.parametrize("sources,status,error", [
    ([], 400, "invalid_sources"),
    ([{"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"}], 400, "engineering_check_not_allowed_here"),
    ([{"kind": "research_source", "source_id": "rs-unknown"}], 404, "research_source_not_found"),
    ([{"kind": "research_source", "source_id": "rs-x", "path": "/x"}], 403, "study_authorization_required"),
])
def test_batch_validation(api, sources, status, error):
    r = api.client.post(f"{V1}/batches", headers=api.headers,
                        json={"request_id": "req-batch-bad", "model_id": MODEL_ID, "sources": sources})
    assert r.status_code == status and r.json()["error"] == error


def test_batch_rejects_duplicate_sources(api):
    sid = _source_id(api)
    r = _batch(api, [sid, sid])
    assert r.status_code == 400 and r.json()["error"] == "duplicate_sources"


# --- labeled evaluation ----------------------------------------------------------------


def _evaluation(api, reference="synthetic-labels-1", request_id="req-eval-0001"):
    body = {"request_id": request_id, "model_id": MODEL_ID,
            "source": {"kind": "research_source", "source_id": _source_id(api)},
            "label_source": {"reference": reference}}
    return api.client.post(f"{V1}/evaluations", headers=api.headers, json=body)


def _labeled_doc(api, reference="synthetic-labels-1"):
    doc = _document([api.digest], operations=["inference", "labeled_evaluation"])
    doc["sources"][0].update(label_source_ref=reference, data_use_class="INDEPENDENT")
    return doc


def test_labeled_evaluation_requires_its_own_grant(api):
    _use_file(api, _document([api.digest]))  # inference only
    job = _evaluation(api).json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "labeled_evaluation_authorization_required"
    assert api.runtime.calls == [] and api.extractor.calls == []


def test_labeled_evaluation_requires_the_declared_label_source(api):
    _use_file(api, _labeled_doc(api))
    job = _evaluation(api, reference="other-labels").json()
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "labeled_evaluation_authorization_required"


def test_labeled_evaluation_refuses_without_a_label_provider(api):
    _use_file(api, _labeled_doc(api))
    job = _evaluation(api).json()  # production default: no label provider
    assert job["status"] == "REFUSED" and job["refusal"]["code"] == "label_source_unavailable"
    assert api.runtime.calls == []


def test_labeled_evaluation_returns_aggregate_counts_only(api):
    _use_file(api, _labeled_doc(api))
    seen = {}

    def labels(reference, digest):
        seen.update(reference=reference, digest=digest)
        prep = prepare_research_features(build_measurement_inventory(api.container), feature_vector(),
                                         extractor_records=records(FakeExtractor()))
        return {u.analysis_unit_id: i % 2 for i, u in enumerate(prep.units)}

    api.hooks.label_provider = labels
    job = _evaluation(api).json()
    assert seen == {"reference": "synthetic-labels-1", "digest": api.digest}
    assert job["status"] == "COMPLETED" and job["operation"] == "labeled_evaluation"
    ev = job["evaluation"]
    assert ev["units_total"] == 2 and ev["units_labeled"] == 2 and ev["units_labeled_evaluated"] == 2
    # The fake Worker predicts class 1 for every unit: one TP, one FP.
    assert ev["confusion_at_frozen_threshold"] == {"tp": 1, "fp": 1, "tn": 0, "fn": 0}
    assert ev["performance_claim"] == "ELIGIBLE_INDEPENDENT_EVALUATION"
    assert all(not ({"label", "labels", "true_class"} & set(r)) for r in job["results"])
    _conforms(job)


def test_labeled_evaluation_rejects_engineering_checks(api):
    body = {"request_id": "req-eval-eng1", "model_id": MODEL_ID,
            "source": {"kind": "engineering_check", "fixture_id": "SYN-ACCEPT-01"},
            "label_source": {"reference": "x"}}
    r = api.client.post(f"{V1}/evaluations", headers=api.headers, json=body)
    assert r.status_code == 400 and r.json()["error"] == "engineering_check_not_allowed_here"


# --- extractor interface bridge ------------------------------------------------------


class LibraryStyleExtractor(FakeExtractor):
    """Declares roles in lineage.rules, dims in requirements.output and a
    two-argument geometry helper, like a packaged scientific extractor."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._requirements = {"analysis_unit": "MEASUREMENT", "output": {"dims": N},
                              "geometry_families": ["family-a"]}
        self._lineage["rules"] = {"roles": ["TISSUE_SAMPLE"]}

    def lineage_sha256(self):
        return fx.canonical_sha256(self.lineage())

    @staticmethod
    def geometry_family_from_poni(poni_text, image_shape):
        raise AssertionError("needs the decoded frame shape")

    def extract(self, m):
        out = super().extract(m)
        assert m["geometry_family"] is None  # derived by the extractor itself
        out["provenance"] = {"geometry_family": "family-a"}
        return out


def test_library_style_extractor_declarations_are_bridged(inventory_path):
    ext = LibraryStyleExtractor()
    selected = fx.select_extractor(CONTRACT, records=records(ext))
    assert selected.requirements["roles"] == ["TISSUE_SAMPLE"] and selected.requirements["n_features"] == N
    assert selected.requirements["declared_by"] == {"roles": "lineage.rules.roles",
                                                    "n_features": "requirements.output.dims"}
    assert selected.geometry_family("Distance: 1", None) == fx.GEOMETRY_FAMILY_DEFERRED
    prep = prepare_research_features(build_measurement_inventory(inventory_path), feature_vector(),
                                     extractor_records=records(ext))
    assert prep.status == "OK" and len(prep.units) == 2  # organ units despite the extractor's MEASUREMENT
    assert prep.provenance["aggregation_contract"]["analysis_unit"] == "organ"
    assert prep.provenance["aggregation_contract"]["analysis_unit_source"] == "default"
    assert {m.geometry_family for u in prep.units for m in u.measurements} == {"family-a"}
    assert {m["role"] for m in ext.calls} == {"TISSUE_SAMPLE"}


def test_extractor_lineage_digest_must_match():
    class Lying(FakeExtractor):
        def lineage_sha256(self):
            return "0" * 64

    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor(CONTRACT, records=records(Lying()))
    assert exc.value.reason == "lineage_digest_mismatch"


def test_release_invalid_measurement_policy_overrides_default(inventory_path):
    ext = FakeExtractor(behaviour=lambda m: {"values": [1.0, float("nan"), 2.0], "valid": [True, False, True],
                                             "qc": {}, "provenance": {}, "status": "OK", "reasons": []}
                        if m["frame_bytes"][-1] % 2 else None)
    prep = prepare_research_features(build_measurement_inventory(inventory_path),
                                     feature_vector(invalid_measurement_policy="exclude"),
                                     extractor_records=records(ext))
    assert prep.provenance["aggregation_contract"]["invalid_measurement_policy_source"] == "release"
    assert all(u.status == "OK" or u.reasons == ("insufficient_measurements",) for u in prep.units)


@pytest.fixture()
def inventory_path(tmp_path):
    return write_container(tmp_path / "c.h5", standard_sessions())
