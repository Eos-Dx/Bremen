"""XRD Production API: API-level end-to-end acceptance, Stage A (local; synthetic engineering fixture only).

Every step is an HTTP call against the real Bremen app. Promotions are real signed records (ssh-keygen) that
the real L2 projection (``sync_production_catalog``) writes into an in-memory S3 with ETag semantics; the
real release cache verifies the manifests; Research API v1 business logic runs the jobs. A fake runtime
stands in for the Model Runner and reports the digest of the release the cache installed.

The positive path runs on the ENGINEERING tier with a SYNTHETIC fixture (labelled ENGINEERING_TEST_ONLY,
approved_model false). The production tier is exercised for isolation and refusal only: no synthetic
release is ever labelled an approved empirical production model.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from bremen.platform.models import production_xrd as px
from bremen.platform.models import research
from bremen.platform.models.release_cache import InstalledRelease, ReleaseCache
from bremen.platform.research import api_v1
from bremen.platform.research.sources import (
    ENV_EXECUTION_LOCATION,
    ResearchSourceRegistry,
)
from bremen.release_pipeline import production_promotion as pp
from bremen.release_pipeline.errors import StageFailed
from tests.test_ir04_release_cache import build_manifest, build_release_files
from tests.test_release_pipeline_production_promotion import CasS3
from tests.test_release_pipeline_research_catalog import BUCKET
from tests.test_research_api_v1 import (
    MODEL_ID,
    FakeRuntime,
    _auth,
    _bearer,
    _feature_vector,
)
from tests.test_research_feature_preparation import FakeExtractor, records

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required")

ENG_PREFIX = "models/xrd-engineering/"
PROD_PREFIX = "models/xrd-production/"
ENG_URI, PROD_URI = f"s3://{BUCKET}/{ENG_PREFIX}", f"s3://{BUCKET}/{PROD_PREFIX}"
ENG = "/demo/api/production-engineering/xrd/v1"
PROD = "/demo/api/production/xrd/v1"
FIXTURE = "SYN-ACCEPT-01"
T0 = datetime(2027, 1, 10, 12, 0, 0, tzinfo=UTC)


def ts(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


class Cache(ReleaseCache):
    """Real manifest/config verification (inherited); ``install`` lays the files out locally, no venv."""

    def __init__(self, root, s3, releases):
        super().__init__(root=str(root / "cache"), catalog_uri=ENG_URI, s3_client=s3)
        self.releases, self.root, self.installed, self.on_install = releases, root, [], None

    def install(self, entry, **_):
        rr = entry.get_runtime_release()
        rel = self.releases[rr["release_id"]]
        d = self.root / "installed" / rr["release_id"]
        for path, body in rel["files"].items():
            (d / path).parent.mkdir(parents=True, exist_ok=True)
            (d / path).write_bytes(body)
        self.installed.append(rr["manifest_sha256"])
        if self.on_install:
            hook, self.on_install = self.on_install, None
            hook()
        return InstalledRelease(rr["release_id"], entry.model_id, rr["manifest_sha256"], str(d), "/bin/false",
                                rel["doc"])


class ReconcileCache:
    """The release cache as the reconciler drives it: install marks the digest READY (no venv here)."""

    def __init__(self, root, ready, fail=()):
        self.root, self.ready, self.fail = str(root), ready, set(fail)

    def read_ready(self, digest):
        return {"digest": digest} if digest in self.ready else None

    def install(self, entry):
        from bremen.platform.models.release_cache import ReleaseCacheError

        digest = entry.get_runtime_release()["manifest_sha256"]
        if digest in self.fail:
            raise ReleaseCacheError("golden_test_failed")
        self.ready.add(digest)


class Runtime(FakeRuntime):
    """Reports the digest of the release the cache actually installed for this run."""

    def __init__(self, cache):
        super().__init__()
        self.cache = cache

    @property
    def digest(self):
        return self.cache.installed[-1] if self.cache.installed else None

    @digest.setter
    def digest(self, _value):
        pass


class World:
    def __init__(self, tmp, monkeypatch):
        from bremen.api.http import auth_config
        from bremen.api.http.app import create_app

        self.tmp, self.s3, self.now = tmp, CasS3(), [T0]
        self.store, self.releases, self.n = tmp / "store", {}, 0
        self.keys = {}
        for tier in ("engineering", "production"):
            key = tmp / f"{tier}-key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", tier, "-f", str(key)], check=True)
            pub = " ".join(Path(f"{key}.pub").read_text().split()[:2])
            anchor = tmp / f"{tier}-allowed_signers"
            anchor.write_text(f'xrd-promotion@{tier} namespaces="{pp.TIERS[tier]["namespace"]}" {pub}\n')
            self.keys[tier] = (key, anchor)
        self.cache = Cache(tmp, self.s3, self.releases)
        self.ready, self.blocked = set(), set()
        self.revoked = tmp / "revoked.txt"
        self.revoked.write_text("")
        self.catalogs = {}
        for tier, uri in (("engineering", ENG_URI), ("production", PROD_URI)):
            cat = px.ProductionXrdCatalog(catalog_uri=uri, s3_client=self.s3, refresh_seconds=0, tier=tier,
                                          allowed_signers=str(self.keys[tier][1]), revoked_file=str(self.revoked),
                                          now=lambda: self.now[0], ready=lambda d: d in self.ready)
            cat._cache = self.cache if tier == "engineering" else Cache(tmp, self.s3, self.releases)
            px.set_tier_catalog_for_tests(tier, cat)
            self.catalogs[tier] = cat
        self.runtime = Runtime(self.cache)
        env = {ENV_EXECUTION_LOCATION: "local"}
        api_v1.set_hooks_for_tests(api_v1.Hooks(extractor_records=records(FakeExtractor()), runtime=self.runtime,
                                                background=False, sources=ResearchSourceRegistry(env)))
        monkeypatch.setenv("BREMEN_XRD_ENGINEERING_USERS", "operator")
        monkeypatch.setenv("BREMEN_XRD_PRODUCTION_USERS", "operator")
        auth_config._reset_auth_config()
        auth_config._auth_config = _auth()
        self.client, self.h = TestClient(create_app()), _bearer()

    # -- releases (the research pipeline's output: objects already in S3 at their research keys) ----------
    def release(self, version, *, upload=True):
        rid = f"{MODEL_ID}-r{version}"
        files = build_release_files()
        files["configs/runtime.json"] = json.dumps({"feature_vector": _feature_vector()}).encode()
        rel = f"golden_tests/fixtures/{FIXTURE}.h5"
        files[rel] = f"synthetic-accept-v{version}".encode()
        doc = build_manifest(files, release_id=rid, model_id=MODEL_ID)
        doc["model"]["workflow_id"] = research.RESEARCH_WORKFLOW_ID
        doc["model"]["model_version"] = str(version)
        doc["golden_tests"].append({"role": "golden_fixture", "relative_path": rel, "s3_key": f"releases/{rid}/{rel}",
                                    "sha256": hashlib.sha256(files[rel]).hexdigest(), "size_bytes": len(files[rel])})
        doc["scientific_metadata"]["preprocessing_release"] = "synthetic-preprocessing-0.0.1"
        raw = json.dumps(doc, sort_keys=True).encode()
        digest = hashlib.sha256(raw).hexdigest()
        d = self.store / "releases" / digest / rid
        for path, body in files.items():
            (d / path).parent.mkdir(parents=True, exist_ok=True)
            (d / path).write_bytes(body)
        (d / "manifest.json").write_bytes(raw)
        if upload:
            for ref in doc["files"] + doc["golden_tests"]:
                self.s3.objects[ref["s3_key"]] = files[ref["relative_path"]]
                self.s3.meta[ref["s3_key"]] = {"sha256": ref["sha256"]}
        self.releases[rid] = {"files": files, "doc": doc, "digest": digest}
        return SimpleNamespace(version=str(version), rid=rid, digest=digest)

    def record(self, r, tier="engineering", **over):
        t = pp.TIERS[tier]
        rec = {"schema": pp.RECORD_SCHEMA, "environment": t["environment"], "record_id": "r" * 64,
               "promoted_by": "researcher-a", "authentication": "mlflow-basic-auth via console-gateway",
               "model_permission": "MANAGE", "author": "researcher-a", "model": MODEL_ID,
               "model_uri": f"models:/{MODEL_ID}/{r.version}", "version": r.version, "release_id": r.rid,
               "manifest_sha256": r.digest, "toc_sha256": "0" * 64, "data_origin": t["data_origin"],
               "intended_use": "API_INFRASTRUCTURE_TEST", "evidence": [], "research_receipt_sha256": "a" * 64,
               "clinical_authorization": None, "policy_id": "engineering-fixture-policy", "policy_sha256": "b" * 64,
               "gates": [{"id": g, "result": "PASS"} for g in pp.GATES], "supersedes": None,
               "issued_at": ts(self.now[0] - timedelta(minutes=5)), "expires_at": ts(self.now[0] + timedelta(days=30)),
               "signer": f"xrd-promotion@{tier}"}
        rec.update(over)
        self.n += 1
        path = self.tmp / f"record-{self.n}.json"
        path.write_text(json.dumps(rec, sort_keys=True, indent=2) + "\n")
        subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(self.keys[tier][0]), "-n", t["namespace"],
                        str(path)], check=True, capture_output=True)
        return {"record_path": str(path), "signature_path": f"{path}.sig"}

    def promote(self, items, tier="engineering", uri=ENG_URI, *, reconcile=True):
        """The one click, after the controller signed: projection, then (by default) one reconciler pass."""
        out = pp.sync_production_catalog(records=items, store=self.store, catalog_uri=uri,
                                         allowed_signers=self.keys[tier][1], s3_client=self.s3, now=self.now[0],
                                         tier=tier)
        if reconcile:
            self.reconcile()
        return out

    def reconcile(self, tier="engineering"):
        """One pass of Bremen's existing release reconciler over this tier's served + candidate entries."""
        from bremen.platform.models.release_reconciler import ReleaseReconciler

        cat = self.catalogs[tier]
        cache = ReconcileCache(self.tmp / "rc", self.ready, self.blocked)
        ReleaseReconciler(lambda: [(f"xrd-{tier}-candidates", cat.reconcile_entries(), cache)]).reconcile_once()

    def get(self, path, base=ENG, **kw):
        return self.client.get(base + path, headers=kw.pop("headers", self.h), **kw)

    def job(self, request_id, base=ENG, **body):
        payload = {"request_id": request_id, "model_id": MODEL_ID,
                   "source": {"kind": "engineering_check", "fixture_id": FIXTURE}, **body}
        return self.client.post(base + "/jobs", headers=self.h, json=payload)

    def events(self):
        return [json.loads(self.s3.objects[k]) for k, _ in self.s3.puts if f"{pp.EVENTS_DIR}/" in k]


@pytest.fixture()
def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    yield world
    for tier in ("engineering", "production"):
        px.set_tier_catalog_for_tests(tier, None)
    api_v1.set_hooks_for_tests(None)


def _active(w, base=ENG):
    models = w.get("/models", base).json()["models"]
    return [(m["model_id"], m["active_version"], m["promotion"]["manifest_sha256"]) for m in models]


# --------------------------------------------------------------------------------------------------------
# Stage A, steps 1-11 (PRODUCTION_SERVING_PLAN.md section 7)
# --------------------------------------------------------------------------------------------------------


def test_step1_2_access_and_empty_catalog(w, monkeypatch):
    from bremen.api.http import auth_config

    assert w.client.get(ENG + "/models").status_code == 401
    monkeypatch.setenv("BREMEN_XRD_ENGINEERING_USERS", "someone-else")
    assert w.get("/models").json()["error"] == "xrd_production_access_denied"
    monkeypatch.delenv("BREMEN_XRD_ENGINEERING_USERS")
    assert w.get("/models").status_code == 403  # unset = nobody
    monkeypatch.setenv("BREMEN_XRD_ENGINEERING_USERS", "operator")
    body = w.get("/models").json()
    assert body["models"] == [] and body["environment"] == "ENGINEERING_TEST_ONLY" and body["approved_model"] is False
    r = w.job("req-empty-0001")
    assert (r.status_code, r.json()["error"]) == (404, "xrd_model_not_promoted")
    auth_config._auth_config = _auth(enabled=False)
    assert w.get("/models").status_code == 503


def test_step3_4_promote_then_serve_with_release_identity(w):
    v1 = w.release(1)
    w.promote([w.record(v1)])
    [m] = w.get("/models").json()["models"]
    assert (m["model_id"], m["active_version"]) == (MODEL_ID, "1")
    assert m["promotion"]["manifest_sha256"] == v1.digest and m["promotion"]["promoted_by"] == "researcher-a"
    assert m["promotion"]["clinical_use_authorized"] is False and m["readiness"]["status"] == "READY"
    detail = w.get(f"/models/{MODEL_ID}").json()
    assert detail["input_requirements"] and detail["clinical_use"] == "NOT_APPROVED"
    assert detail["label"] == "ENGINEERING_TEST_ONLY"
    r = w.job("req-v1-0000001")
    assert r.status_code == 202
    job = w.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "COMPLETED" and job["promotion"]["model_version"] == "1"
    assert job["release_identity"] == {"promoted_manifest_sha256": v1.digest, "executed_manifest_digests": [v1.digest],
                                       "executed_matches_promoted": True}
    assert job["input_label"] == api_v1.ENGINEERING_LABEL


def test_step5_replace_while_a_job_is_queued_keeps_that_job_on_its_version(w, monkeypatch):
    import dataclasses
    import threading

    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    api_v1.set_hooks_for_tests(dataclasses.replace(api_v1.hooks(), background=True))
    gate, done, original = threading.Event(), threading.Event(), api_v1._run_job

    def held(catalog, job):  # the job is admitted and queued; it starts only when the gate opens
        gate.wait(10)
        try:
            original(catalog, job)
        finally:
            done.set()

    monkeypatch.setattr(api_v1, "_run_job", held)
    r = w.job("req-inflight-01")
    assert r.status_code == 202 and r.json()["promotion"]["model_version"] == "1"
    w.promote([w.record(v2)])  # the switch lands after admission, before the job starts
    assert _active(w) == [(MODEL_ID, "2", v2.digest)]  # same endpoint, new version
    gate.set()
    assert done.wait(10)
    job = w.get(f"/jobs/{r.json()['job_id']}").json()
    assert job["status"] == "COMPLETED"
    assert job["release_identity"]["executed_manifest_digests"] == [v1.digest]  # ran what it was admitted with
    assert job["release_identity"]["executed_matches_promoted"] is True
    monkeypatch.setattr(api_v1, "_run_job", original)
    api_v1.set_hooks_for_tests(dataclasses.replace(api_v1.hooks(), background=False))
    r2 = w.get(f"/jobs/{w.job('req-after-0001').json()['job_id']}").json()
    assert r2["release_identity"]["executed_manifest_digests"] == [v2.digest]
    ev = w.events()[-1]
    assert (ev["outcome"], ev["actor"], ev["previous"]["model_version"], ev["new"]["model_version"]) == (
        "REPLACED", "researcher-a", "1", "2")
    assert (ev["previous"]["manifest_sha256"], ev["new"]["manifest_sha256"]) == (v1.digest, v2.digest)


def test_step5b_activation_waits_for_readiness_on_this_host(w):
    """The S3 pointer switched; this host keeps serving v1 until v2 is READY (reconciler: install + golden tests)."""
    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    w.promote([w.record(v2)], reconcile=False)
    detail = w.get(f"/models/{MODEL_ID}").json()
    assert detail["active_version"] == "1"
    assert detail["promotion"]["candidate"] == {"model_version": "2", "manifest_sha256": v2.digest,
                                                "record_sha256": detail["promotion"]["candidate"]["record_sha256"],
                                                "status": "PREPARING"}
    r = w.get(f"/jobs/{w.job('req-prep-00001').json()['job_id']}").json()
    assert r["release_identity"]["executed_manifest_digests"] == [v1.digest]
    w.reconcile()
    detail = w.get(f"/models/{MODEL_ID}").json()
    assert detail["active_version"] == "2" and detail["promotion"]["candidate"] is None


def test_step5c_a_candidate_that_fails_readiness_never_activates(w):
    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    w.blocked.add(v2.digest)  # e.g. a golden test fails on this host
    w.promote([w.record(v2)])
    w.reconcile()
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    assert w.get(f"/models/{MODEL_ID}").json()["promotion"]["candidate"]["model_version"] == "2"


def test_step6b_disable_and_rollback_keep_queued_jobs_on_their_admitted_version(w, monkeypatch):
    import dataclasses
    import threading

    v1, v2 = w.release(1), w.release(2)
    i1 = w.record(v1)
    w.promote([i1])
    w.promote([w.record(v2)])
    api_v1.set_hooks_for_tests(dataclasses.replace(api_v1.hooks(), background=True))
    original = api_v1._run_job
    for action, expect in (("rollback", v2.digest), ("disable", v1.digest)):
        gate, done = threading.Event(), threading.Event()

        def held(catalog, job, gate=gate, done=done):
            gate.wait(10)
            try:
                original(catalog, job)
            finally:
                done.set()

        monkeypatch.setattr(api_v1, "_run_job", held)
        r = w.job(f"req-{action}-held1")
        w.promote([w.record(v1)] if action == "rollback" else [])
        gate.set()
        assert done.wait(10)
        job = w.get(f"/jobs/{r.json()['job_id']}").json()
        assert job["release_identity"]["executed_manifest_digests"] == [expect], action  # never substituted
        assert job["promotion"]["manifest_sha256"] == expect
        if action == "rollback":
            assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    assert _active(w) == []


def test_step6_failed_verification_keeps_serving_previous(w):
    v1 = w.release(1)
    w.promote([w.record(v1)])
    v3 = w.release(3, upload=False)
    with pytest.raises(StageFailed):
        w.promote([w.record(v3)])
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]


def test_step6c_missing_signature_verifier_fails_closed_not_500(w, monkeypatch, tmp_path):
    """Without ssh-keygen in the runtime, nothing is admitted and the API answers normally (never a 500)."""
    v1 = w.release(1)
    w.promote([w.record(v1)])
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    with monkeypatch.context() as m:
        m.setattr(pp, "VERIFIER_PATH", str(tmp_path / "no-ssh-keygen-here"))
        r = w.get("/models")
        assert r.status_code == 200 and r.json()["models"] == []
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]


def test_runtime_image_ships_the_signature_verifier():
    """The runtime image must contain ssh-keygen: promotion records are verified with it at admission."""
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    base = dockerfile.split("FROM python:3.13-slim AS base", 1)[1].split("\nFROM ", 1)[0]
    assert "openssh-client" in base
    assert "FROM base AS production" in dockerfile


def test_step7_concurrent_promotions_one_wins_api_serves_winner(w):
    v1, v2, v3 = w.release(1), w.release(2), w.release(3)
    w.promote([w.record(v1)])
    winner = w.record(v2)
    w.s3.before_put = lambda _s3: w.promote([winner])
    with pytest.raises(StageFailed) as exc:
        w.promote([w.record(v3)])
    assert exc.value.reason_code == "PRODUCTION_PROMOTION_CONFLICT"
    assert _active(w) == [(MODEL_ID, "2", v2.digest)]


def test_step8_explicit_version_and_rollback(w):
    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    w.promote([w.record(v2)])
    r = w.job("req-pin-000001", version="1")
    assert (r.status_code, r.json()["error"], r.json()["active_version"]) == (409, "xrd_version_not_active", "2")
    assert w.get(f"/models/{MODEL_ID}/versions/1").status_code == 409
    assert w.get(f"/models/{MODEL_ID}/versions/2").json()["active_version"] == "2"
    assert w.job("req-pin-000002", version="2").status_code == 202
    w.promote([w.record(v1)])  # rollback: promote the retained previous version again
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    assert w.events()[-1]["outcome"] == "ROLLED_BACK"
    assert w.get(f"/models/{MODEL_ID}").json()["promotion"]["previous"]["model_version"] == "2"


def test_step9_disable_enable_expiry_revocation(w):
    v1 = w.release(1)
    item = w.record(v1)
    w.promote([item])
    w.promote([])  # disable
    assert _active(w) == [] and w.job("req-disabled-01").status_code == 404
    w.promote([item])  # enable: no re-copy
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    sha = hashlib.sha256(Path(item["record_path"]).read_bytes()).hexdigest()
    w.revoked.write_text(sha + "\n")
    assert _active(w) == [] and w.job("req-revoked-01").status_code == 404
    w.revoked.write_text("")
    cat = w.catalogs["engineering"]
    cat.registry(force=True)
    cat.refresh_seconds, cat.check_seconds = 10**9, None  # no rediscovery: only the request-time check can refuse
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    w.now[0] = T0 + timedelta(days=31)  # past expires_at
    assert _active(w) == [] and w.job("req-expired-01").status_code == 404
    w.revoked.write_text(sha + "\n")  # revocation is also re-read per request
    w.now[0] = T0
    assert _active(w) == []


def test_step10_isolation(w):
    v1 = w.release(1)
    # An engineering (synthetic) record copied into the production catalog never verifies there.
    w.promote([w.record(v1)], tier="engineering", uri=PROD_URI)
    assert w.get("/models", PROD).json()["models"] == []
    assert w.get("/models", PROD).json()["environment"] == "PRODUCTION_SERVING"
    # Production records can't be made from synthetic releases: the projection refuses the tier mismatch.
    with pytest.raises(Exception):  # noqa: B017 - StageBlocked from verify_record
        w.promote([w.record(v1, tier="engineering")], tier="production", uri=PROD_URI)
    # Engineering tier only runs release fixtures.
    w.promote([w.record(v1)])
    r = w.job("req-realsrc-001", source={"kind": "research_source", "source_id": "abc"})
    assert r.status_code == 400
    # Cache-eviction protection: own key, research and MRI-triage entries untouched.
    from bremen.platform.models import release_cache

    w.get("/models")
    assert "xrd-engineering" in release_cache._CATALOG_RELEASES
    assert v1.digest not in release_cache._CATALOG_RELEASES.get("research", frozenset())


def test_step10_existing_routes_unchanged(w, monkeypatch):
    """Route diff: the only additions are the two XRD production prefixes."""
    from bremen.api.http import app as app_module
    from bremen.api.http.routers import production_xrd

    with_new = {(r.path, tuple(sorted(r.methods or ()))) for r in w.client.app.routes}
    monkeypatch.setattr(production_xrd, "register", lambda app, version=None: None)
    baseline = {(r.path, tuple(sorted(r.methods or ()))) for r in app_module.create_app().routes}
    added = with_new - baseline
    assert baseline <= with_new
    assert added and all(p.startswith((PROD, ENG)) for p, _ in added)


def test_step11_openapi_served_committed_and_responses_conform(w):
    root = Path(__file__).resolve().parents[1] / "docs" / "api"
    for base, name in ((PROD, "xrd-production-api-v1.openapi.json"),
                       (ENG, "xrd-production-engineering-api-v1.openapi.json")):
        served = w.get("/openapi.json", base).json()
        assert served == json.loads((root / name).read_text()), f"regenerate docs/api/{name}"
    doc = w.get("/openapi.json", ENG).json()
    schemas = doc["components"]["schemas"]
    v1 = w.release(1)
    w.promote([w.record(v1)])
    model = w.get(f"/models/{MODEL_ID}").json()
    job = w.get(f"/jobs/{w.job('req-schema-0001').json()['job_id']}").json()
    envelope = schemas["Envelope"]["required"]
    for body, part in ((model, schemas["Model"]["allOf"][1]), (job, schemas["Job"]["allOf"][1])):
        assert set(envelope) <= set(body) and set(part["required"]) <= set(body)
    assert set(schemas["Promotion"]["required"]) <= set(model["promotion"])


def test_f1_future_dated_record_keeps_the_previous_release_until_it_becomes_valid(w):
    """Signer clock ahead: the new record is NOT_YET_VALID (never "expired"); the previous release keeps serving."""
    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    ahead = w.now[0] + timedelta(seconds=15)
    future = w.record(v2, issued_at=ts(ahead))
    with pytest.raises(Exception, match="PROMOTION_RECORD_NOT_YET_VALID|not yet valid"):
        pp.verify_record(Path(future["record_path"]).read_bytes(), Path(future["signature_path"]).read_bytes(),
                         allowed_signers=w.keys["engineering"][1], now=w.now[0], tier="engineering")
    w.now[0], base = ahead, w.now[0]
    w.promote([future], reconcile=False)  # the projection ran on the fast clock
    w.now[0] = base
    w.catalogs["engineering"].registry(force=True)
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]  # not unavailable
    assert w.job("req-f1-keep-0001").status_code == 202
    w.now[0] = ahead + timedelta(seconds=1)
    w.reconcile()
    w.catalogs["engineering"].registry(force=True)
    assert _active(w) == [(MODEL_ID, "2", v2.digest)]


def test_f1_retention_never_outlives_disable_revocation_or_expiry(w):
    v1, v2 = w.release(1), w.release(2)
    item = w.record(v1)
    w.promote([item])
    cat = w.catalogs["engineering"]
    future = w.record(v2, issued_at=ts(w.now[0] + timedelta(hours=1)))
    w.now[0], base = w.now[0] + timedelta(hours=1), w.now[0]
    w.promote([future], reconcile=False)
    w.now[0] = base
    cat.registry(force=True)
    assert _active(w) == [(MODEL_ID, "1", v1.digest)]
    w.revoked.write_text(hashlib.sha256(Path(item["record_path"]).read_bytes()).hexdigest() + "\n")
    cat.registry(force=True)
    assert _active(w) == []  # the retained record's own revocation still wins
    w.revoked.write_text("")
    cat.registry(force=True)
    w.now[0] = base + timedelta(days=31)  # retained record expired
    cat.registry(force=True)
    assert _active(w) == []
    w.now[0] = base
    w.promote([])  # explicit disable removes the pointer: nothing is retained
    cat.registry(force=True)
    assert _active(w) == []


def test_f1_minor_skew_activates_immediately(w):
    """A record dated within ISSUED_AT_SKEW (5 s) ahead is admitted at once; beyond it, the previous release stays."""
    v1, v2 = w.release(1), w.release(2)
    w.promote([w.record(v1)])
    minor = w.record(v2, issued_at=ts(w.now[0] + pp.ISSUED_AT_SKEW - timedelta(seconds=1)))
    w.promote([minor])
    w.catalogs["engineering"].registry(force=True)
    assert _active(w) == [(MODEL_ID, "2", v2.digest)]
    assert pp.ISSUED_AT_SKEW == timedelta(seconds=5)
