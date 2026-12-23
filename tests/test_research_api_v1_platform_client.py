"""Cross-check: the platform research SDK client against the real Bremen app.

Optional.  Runs only when the platform tracking package
(``xrd_ml_tracking.research_client``) is importable, e.g. by adding its
source directory to ``PYTHONPATH`` for a local run; Bremen does not depend on
it, so this module skips cleanly in Bremen CI.  The client talks to the real
FastAPI app through a transport adapter wrapping ``TestClient`` (no network),
with the same synthetic fixtures as ``test_research_api_v1``.
"""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest

rc = pytest.importorskip("xrd_ml_tracking.research_client")

from bremen.platform.models import research  # noqa: E402
from bremen.platform.research import api_v1  # noqa: E402
from tests.test_research_api_v1 import MODEL_ID, RELEASE_ID, WORKER_DIGEST, _setup  # noqa: E402


class AppTransport:
    """``transport(method, url, headers, body, timeout) -> HttpResponse`` over FastAPI TestClient."""

    def __init__(self, client):
        self.client = client

    def __call__(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        r = self.client.request(method, target, headers=headers, content=body)
        return rc.HttpResponse(r.status_code, dict(r.headers), r.content)


@pytest.fixture()
def sdk(monkeypatch, tmp_path):
    ns = _setup(monkeypatch, tmp_path)
    token = ns.headers["Authorization"].split(" ", 1)[1]
    ns.sdk = rc.ResearchClient(rc.ResearchApi("http://localhost"), token=token,
                               transport=AppTransport(ns.client), sleep=lambda s: None)
    yield ns
    ns.auth_config._reset_auth_config()
    research.set_research_catalog_for_tests(None)
    api_v1.set_hooks_for_tests(None)


def _source_id(sdk):
    [source] = sdk.sdk.list_sources()["sources"]
    return source["source_id"]


def test_sdk_discovers_models(sdk):
    [model] = sdk.sdk.list_models()["models"]
    assert model["model_id"] == MODEL_ID


def test_sdk_completed_engineering_check(sdk):
    job = sdk.sdk.submit(MODEL_ID, rc.engineering_check("SYN-ACCEPT-01"))
    assert job["replayed"] is False
    sdk.sdk.wait(job["job_id"])
    res = sdk.sdk.result(job["job_id"])
    assert res.status == "COMPLETED" and res.outcome == "EVALUATED" and res.synthetic
    assert res.server_ranking_eligible is False
    assert res.model_version == "1" and res.release_id == RELEASE_ID
    assert res.executed_release_digest == WORKER_DIGEST and res.executed_release_attribution == "WORKER_VERIFIED"
    assert res.extractor["status"] == "NOT_APPLICABLE_RELEASE_FIXTURE"


def test_sdk_refused_real_source_job(sdk):
    job = sdk.sdk.submit(MODEL_ID, rc.research_source(_source_id(sdk)))
    res = sdk.sdk.result(sdk.sdk.wait(job["job_id"])["job_id"])
    assert res.status == "REFUSED" and res.refusal_code == "study_authorization_required"
    assert res.outcome is None and res.units == ()
    assert res.model_id == MODEL_ID and res.model_version == "1" and res.release_id == RELEASE_ID
    assert sdk.runtime.calls == [] and sdk.extractor.calls == []


def test_sdk_idempotent_replay(sdk):
    source = rc.research_source(_source_id(sdk))
    first = sdk.sdk.submit(MODEL_ID, source)
    again = sdk.sdk.submit(MODEL_ID, source)
    assert again["replayed"] is True and again["job_id"] == first["job_id"]
    assert again["payload_sha256"] == first["payload_sha256"]


def test_sdk_conflict_is_409(sdk):
    sdk.sdk.submit(MODEL_ID, rc.engineering_check("SYN-ACCEPT-01"), request_id="req-sdk-conflict-1")
    with pytest.raises(rc.IdempotencyConflict) as exc:
        sdk.sdk.submit(MODEL_ID, rc.research_source(_source_id(sdk)), request_id="req-sdk-conflict-1")
    assert exc.value.http_status == 409 and exc.value.error_code == "idempotency_conflict"
