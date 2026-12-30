"""Production promotion (L2): independent record verification and write-once catalog projection.

Real ssh-keygen keys; an in-memory S3 (the research-catalog test fake); a real publication-store layout."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bremen.platform.models.discovery import _discover_package_directories
from bremen.release_pipeline import production_promotion as pp
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from tests.test_release_pipeline_research_catalog import BUCKET, FakeS3


def _precondition_failed():
    err = Exception("PreconditionFailed")
    err.response = {"Error": {"Code": "PreconditionFailed"}}
    return err


class CasS3(FakeS3):
    """FakeS3 with S3 ETag semantics: If-Match / If-None-Match on put, If-Match on delete."""

    before_put = None  # test hook: runs just before a pointer write (simulates a concurrent writer)

    def etag(self, key):
        return '"' + hashlib.md5(self.objects[key]).hexdigest() + '"'  # S3 single-part ETag

    # The scoped catalog role (docs: least-privilege policy) as S3 would enforce it, for the stage under test:
    # ListBucket only under the catalog's ``xrd-`` prefix, so reading an absent key is 403, never 404; pointer
    # writes and deletes must be conditional; write-once copies must use If-None-Match.
    role_prefix = None  # set by World: the catalog prefix the role is scoped to
    denied: list[tuple[str, str]]

    def _deny(self, op, key):
        self.denied = getattr(self, "denied", [])
        self.denied.append((op, key))
        err = Exception("AccessDenied")
        err.response = {"Error": {"Code": "AccessDenied"}}
        raise err

    def _scoped(self, key):
        return self.role_prefix is not None and key.startswith(self.role_prefix)

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects and self.role_prefix is not None:
            self._deny("GetObject(absent)", Key)
        out = super().get_object(Bucket=Bucket, Key=Key)
        return {**out, "ETag": self.etag(Key)}

    def list_objects_v2(self, *, Bucket, Prefix, MaxKeys=1000):
        if self.role_prefix is not None and not Prefix.startswith(self.role_prefix + "xrd-"):
            self._deny("ListBucket", Prefix)
        keys = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
        return {"Contents": [{"Key": k} for k in keys]}

    def put_object(self, *, Bucket, Key, Body, IfMatch=None, **kw):
        if self.before_put and "/xrd-" in Key and Key.endswith("/manifest.json") and "xrd-releases" not in Key:
            hook, self.before_put = self.before_put, None
            hook(self)
        if self._scoped(Key):
            immutable = Key.startswith((self.role_prefix + "xrd-releases/", self.role_prefix + "xrd-promotions/"))
            if (immutable and kw.get("IfNoneMatch") != "*") or (IfMatch is None and kw.get("IfNoneMatch") is None):
                self._deny("PutObject(unconditional)", Key)
        if IfMatch is not None and (Key not in self.objects or self.etag(Key) != IfMatch):
            raise _precondition_failed()
        super().put_object(Bucket=Bucket, Key=Key, Body=Body, **kw)

    def delete_object(self, *, Bucket, Key, IfMatch=None):
        if self._scoped(Key) and (IfMatch is None or Key.startswith(
                (self.role_prefix + "xrd-releases/", self.role_prefix + "xrd-promotions/"))):
            self._deny("DeleteObject", Key)
        if IfMatch is not None and (Key not in self.objects or self.etag(Key) != IfMatch):
            raise _precondition_failed()
        super().delete_object(Bucket=Bucket, Key=Key)

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required")

PREFIX = "models/production/"
URI = f"s3://{BUCKET}/{PREFIX}"
RESEARCH = "models/research/releases/"
NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=UTC)
MODEL = "research.xrd.example.candidate"


def ts(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.s3 = tmp, CasS3()
        self.s3.role_prefix = PREFIX  # every stage call goes through the scoped-role rules
        self.key = tmp / "promo"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "promo", "-f", str(self.key)], check=True)
        pub = " ".join(Path(f"{self.key}.pub").read_text().split()[:2])
        self.anchor = tmp / "promotion_allowed_signers"
        self.anchor.write_text(f'xrd-promotion@controller-test namespaces="{pp.RECORD_NAMESPACE}" {pub}\n')
        self.store = tmp / "store"
        self.n = 0

    def release(self, version: str = "2", *, upload: bool = True) -> tuple[str, str, str]:
        rid = f"{MODEL}-v{version}"
        toc = json.dumps({"dataset": {"synthetic": False}, "v": version}).encode()
        files = {"provenance/training_output_contract.json": toc, "model/model.pkl": f"model-{version}".encode(),
                 "configs/runtime.json": json.dumps({"feature_vector": {"threshold": 0.5}}).encode()}
        roles = {"configs/runtime.json": "config"}
        entries = [{"relative_path": p, "sha256": hashlib.sha256(b).hexdigest(), "s3_key": f"{RESEARCH}{rid}/{p}",
                    "role": roles.get(p, "artifact")} for p, b in files.items()]
        manifest = {"schema_version": "bremen.inference-release.v1", "release_id": rid,
                    "model": {"model_id": MODEL, "model_version": version, "workflow_id": "xrd-research"},
                    "files": entries, "golden_tests": []}
        raw = json.dumps(manifest, sort_keys=True).encode()
        digest = hashlib.sha256(raw).hexdigest()
        d = self.store / "releases" / digest / rid
        for p, b in files.items():
            (d / p).parent.mkdir(parents=True, exist_ok=True)
            (d / p).write_bytes(b)
        (d / "manifest.json").write_bytes(raw)
        if upload:  # the research catalog sync wrote these, write-once, earlier
            for e in entries:
                self.s3.objects[e["s3_key"]] = files[e["relative_path"]]
                self.s3.meta[e["s3_key"]] = {"sha256": e["sha256"]}
        return digest, rid, hashlib.sha256(toc).hexdigest()

    def record(self, digest: str, rid: str, toc_sha: str, version: str = "2", **over) -> dict[str, str]:
        rec = {"schema": pp.RECORD_SCHEMA, "environment": "production", "record_id": "r" * 64,
               "promoted_by": "researcher-a", "authentication": "mlflow-basic-auth via console-gateway",
               "model_permission": "MANAGE", "author": "researcher-a", "model": MODEL,
               "model_uri": f"models:/{MODEL}/{version}", "version": version, "release_id": rid,
               "manifest_sha256": digest, "toc_sha256": toc_sha, "data_origin": "EMPIRICAL",
               "intended_use": "RESEARCH_USE_PRODUCTION",
               "evidence": [{"kind": "SCIENTIFIC_VALIDATION_REPORT", "sha256": "e" * 64, "store_key": "evidence/x"}],
               "research_receipt_sha256": "a" * 64, "clinical_authorization": None, "policy_id": "p",
               "policy_sha256": "b" * 64, "gates": [{"id": g, "result": "PASS"} for g in pp.GATES],
               "supersedes": None, "issued_at": ts(NOW - timedelta(hours=1)),
               "expires_at": ts(NOW + timedelta(days=180)), "signer": "xrd-promotion@controller-test"}
        rec.update(over)
        self.n += 1
        path = self.tmp / f"record-{self.n}.json"
        path.write_text(json.dumps(rec, sort_keys=True, indent=2) + "\n")
        subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(self.key), "-n", pp.RECORD_NAMESPACE, str(path)],
                       check=True, capture_output=True)
        return {"record_path": str(path), "signature_path": f"{path}.sig"}

    def sync(self, records, **kw):
        return pp.sync_production_catalog(records=records, store=self.store, catalog_uri=URI,
                                          allowed_signers=self.anchor, s3_client=self.s3, now=kw.pop("now", NOW), **kw)


@pytest.fixture()
def w(tmp_path):
    return World(tmp_path)


def test_projection_writes_manifest_record_pointer_and_never_touches_release_objects(w):
    digest, rid, toc = w.release()
    before = {k: v for k, v in w.s3.objects.items() if k.startswith(RESEARCH)}
    item = w.record(digest, rid, toc)
    out = w.sync([item])
    rec_sha = hashlib.sha256(Path(item["record_path"]).read_bytes()).hexdigest()
    pointer_key = f"{PREFIX}xrd-{MODEL}/manifest.json"
    assert out["models"] == [pointer_key]
    assert {k: v for k, v in w.s3.objects.items() if k.startswith(RESEARCH)} == before  # read-only
    assert all(not k.startswith(RESEARCH) for k, _ in w.s3.puts)
    manifest_key = f"{PREFIX}xrd-releases/{rid}/manifest.json"
    assert hashlib.sha256(w.s3.objects[manifest_key]).hexdigest() == digest  # exact verified bytes
    assert w.s3.objects[f"{PREFIX}xrd-promotions/{rec_sha}.json"] == Path(item["record_path"]).read_bytes()
    pointer = json.loads(w.s3.objects[pointer_key])
    assert pointer["runtime_release"] == {"schema_version": "bremen.inference-release.v1", "release_id": rid,
                                          "manifest_key": manifest_key, "manifest_sha256": digest}
    assert pointer["promotion"]["record_sha256"] == rec_sha
    assert all(sse == "AES256" for _, sse in w.s3.puts)
    # Idempotent: a rerun writes nothing new and verifies what exists.
    n = len(w.s3.puts)
    again = w.sync([item])
    assert len(w.s3.puts) == n and again["pointers_unchanged"] == [pointer_key]
    # Admission binds pointer and record.
    rec = pp.admit_pointer(pointer, Path(item["record_path"]).read_bytes(), Path(item["signature_path"]).read_bytes(),
                           allowed_signers=w.anchor, now=NOW)
    assert rec["manifest_sha256"] == digest


def test_discovery_sees_only_the_pointer_as_a_package(w):
    digest, rid, toc = w.release()
    w.sync([w.record(digest, rid, toc)])
    dirs = {d.name: d for d in _discover_package_directories(w.s3, BUCKET, PREFIX)}
    assert set(dirs) == {f"xrd-{MODEL}"} and dirs[f"xrd-{MODEL}"].has_manifest  # copies at depth > 2 are no packages


def test_inactive_record_retires_only_this_projections_pointers(w):
    digest, rid, toc = w.release()
    w.sync([w.record(digest, rid, toc)])
    other = f"{PREFIX}xrd-not-ours/manifest.json"
    w.s3.objects[other] = json.dumps({"schema_version": "something-else"}).encode()
    out = w.sync([])  # record disabled / expired / revoked upstream: no longer in the active set
    assert out["retired"] == [f"{PREFIX}xrd-{MODEL}/manifest.json"]
    assert other in w.s3.objects
    assert any(k.startswith(f"{PREFIX}xrd-promotions/") for k in w.s3.objects)  # audit copies stay


def test_record_verification_refusals(w):
    digest, rid, toc = w.release()
    cases = [
        (w.record(digest, rid, toc, data_origin="SYNTHETIC"), "PROMOTION_RECORD_INVALID"),
        (w.record(digest, rid, toc, gates=[{"id": g, "result": "PASS"} for g in pp.GATES[:-1]]), "PROMOTION_RECORD_INVALID"),
        (w.record(digest, rid, toc, environment="research-staging"), "PROMOTION_RECORD_INVALID"),
        (w.record(digest, rid, toc, expires_at=ts(NOW - timedelta(seconds=1)),
                  issued_at=ts(NOW - timedelta(days=2))), "PROMOTION_RECORD_EXPIRED"),
    ]
    for item, code in cases:
        with pytest.raises(StageBlocked) as exc:
            w.sync([item])
        assert exc.value.reason_code == code
    item = w.record(digest, rid, toc)
    sha = hashlib.sha256(Path(item["record_path"]).read_bytes()).hexdigest()
    with pytest.raises(StageBlocked) as exc:
        w.sync([item], revoked=[sha])
    assert exc.value.reason_code == "PROMOTION_RECORD_REVOKED"
    tampered = Path(item["record_path"])
    tampered.write_text(tampered.read_text().replace('"researcher-a"', '"mallory"', 1))
    with pytest.raises(StageBlocked) as exc:
        w.sync([item])
    assert exc.value.reason_code == "PROMOTION_RECORD_UNTRUSTED"
    assert not any(k.startswith(PREFIX) for k in w.s3.objects)  # nothing was written for any refusal


def test_wrong_namespace_signature_is_untrusted(w):
    digest, rid, toc = w.release()
    item = w.record(digest, rid, toc)
    Path(item["signature_path"]).unlink()
    subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(w.key), "-n", "xrd-research-deploy-record",
                    item["record_path"]], check=True, capture_output=True)
    with pytest.raises(StageBlocked) as exc:
        w.sync([item])
    assert exc.value.reason_code == "PROMOTION_RECORD_UNTRUSTED"


def test_release_must_verify_locally_and_remotely(w):
    digest, rid, toc = w.release()
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(digest, rid, "0" * 64)])  # record names another contract
    assert exc.value.reason_code == "PROMOTED_RELEASE_MISMATCH"
    d2, r2, t2 = w.release("3", upload=False)  # objects absent at their research keys
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(d2, r2, t2, version="3")])
    assert exc.value.reason_code == "PROMOTED_RELEASE_OBJECT_UNVERIFIED"
    (w.store / "releases" / digest / rid / "model" / "model.pkl").write_bytes(b"tampered")
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(digest, rid, toc)])
    assert exc.value.reason_code == "PROMOTED_RELEASE_MISMATCH"


def test_two_active_records_for_one_model_conflict(w):
    d2, r2, t2 = w.release("2")
    d3, r3, t3 = w.release("3")
    with pytest.raises(StageBlocked) as exc:
        w.sync([w.record(d2, r2, t2), w.record(d3, r3, t3, version="3")])
    assert exc.value.reason_code == "PRODUCTION_MODEL_CONFLICT"


def test_existing_immutable_object_with_other_bytes_fails(w):
    digest, rid, toc = w.release()
    w.s3.objects[f"{PREFIX}xrd-releases/{rid}/manifest.json"] = b"other bytes"
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(digest, rid, toc)])
    assert exc.value.reason_code == "RESEARCH_CATALOG_CONFLICT"


def test_admission_refuses_a_pointer_bound_to_another_record(w):
    digest, rid, toc = w.release()
    item = w.record(digest, rid, toc)
    w.sync([item])
    pointer = json.loads(w.s3.objects[f"{PREFIX}xrd-{MODEL}/manifest.json"])
    pointer["runtime_release"]["manifest_sha256"] = "f" * 64
    with pytest.raises(StageBlocked):
        pp.admit_pointer(pointer, Path(item["record_path"]).read_bytes(), Path(item["signature_path"]).read_bytes(),
                         allowed_signers=w.anchor, now=NOW)


class _Env(dict):
    def __init__(self, store, **kw):
        super().__init__(**kw)
        self.store = store


def test_stage_fails_closed_without_configuration(w, tmp_path):
    from types import SimpleNamespace
    digest, rid, toc = w.release()
    records = tmp_path / "active.json"
    records.write_text(json.dumps([w.record(digest, rid, toc)]))
    for env, code in (({}, "PRODUCTION_CATALOG_NOT_CONFIGURED"),
                      ({pp.CATALOG_ENV: URI}, "PROMOTION_RECORD_UNTRUSTED"),
                      ({pp.CATALOG_ENV: URI, pp.ANCHOR_ENV: str(w.anchor)}, "PRODUCTION_CATALOG_CREDENTIALS_REQUIRED")):
        ctx = SimpleNamespace(env=_Env(w.store, **env))
        with pytest.raises(StageBlocked) as exc:
            pp.production_catalog_sync_stage(ctx, records_file=str(records), now=NOW)
        assert exc.value.reason_code == code
    assert w.s3.puts == []  # nothing contacted
    ctx = SimpleNamespace(env=_Env(w.store, **{pp.CATALOG_ENV: URI, pp.ANCHOR_ENV: str(w.anchor)}))
    out = pp.production_catalog_sync_stage(ctx, records_file=str(records), s3_client=w.s3, now=NOW)
    assert out["results"]["production_catalog"]["status"] == "synced"


def test_cli_registers_the_stage():
    from bremen.release_pipeline import cli
    args = cli._parser().parse_args(["production-catalog-sync", "--run-id", "r1", "--records-file", "/x.json"])
    assert (args.command, args.records_file) == ("production-catalog-sync", "/x.json")


POINTER = f"{PREFIX}xrd-{MODEL}/manifest.json"


def _live(w):
    return json.loads(w.s3.objects[POINTER])


def _events(w):
    return [json.loads(w.s3.objects[k]) for k, _ in w.s3.puts if f"{pp.EVENTS_DIR}/" in k]  # write order


def test_replace_keeps_previous_until_checks_pass_then_switches_atomically(w):
    d2, r2, t2 = w.release("2")
    w.sync([w.record(d2, r2, t2)])
    # v3 fails verification (objects not in S3): v2 keeps serving, pointer untouched.
    d3, r3, t3 = w.release("3", upload=False)
    item3 = w.record(d3, r3, t3, version="3")
    before = w.s3.objects[POINTER]
    with pytest.raises(StageFailed):
        w.sync([item3])
    assert w.s3.objects[POINTER] == before and _live(w)["model_version"] == "2"
    assert not any(r3 in k for k in w.s3.objects)  # nothing of v3 was written
    # v3's objects arrive (the research catalog sync); now the switch happens, same endpoint/pointer key.
    w.release("3")
    out = w.sync([item3])
    live = _live(w)
    assert out["pointers"] == [POINTER] and live["model_version"] == "3"
    assert live["runtime_release"]["manifest_sha256"] == d3  # exact qualified digest, no rebuild
    assert live["promotion"]["previous"]["manifest_sha256"] == d2
    assert f"{PREFIX}xrd-releases/{r2}/manifest.json" in w.s3.objects  # previous kept for rollback
    ev = _events(w)[-1]
    assert (ev["outcome"], ev["actor"], ev["previous"]["model_version"], ev["new"]["model_version"]) == (
        "REPLACED", "researcher-a", "2", "3")
    assert ev["new"]["manifest_sha256"] == d3 and ev["previous"]["record_sha256"]


def test_rollback_repoints_to_the_retained_previous_release(w):
    d2, r2, t2 = w.release("2")
    d3, r3, t3 = w.release("3")
    w.sync([w.record(d2, r2, t2)])
    w.sync([w.record(d3, r3, t3, version="3")])
    out = w.sync([w.record(d2, r2, t2)])  # rollback = promote v2 again (new record, same digest)
    assert _live(w)["runtime_release"]["manifest_sha256"] == d2
    assert f"{PREFIX}xrd-releases/{r2}/manifest.json" in out["verified_existing"]  # bytes reused, not rewritten
    assert _events(w)[-1]["outcome"] == "ROLLED_BACK"


def test_concurrent_conflicting_promotion_loses_without_switching(w):
    d2, r2, t2 = w.release("2")
    d3, r3, t3 = w.release("3")
    w.sync([w.record(d2, r2, t2)])
    winner = {}

    def other_writer(s3):  # another promotion switches the pointer between our read and our write
        body = json.dumps({**_live(w), "model_version": "9", "schema_version": pp.POINTER_SCHEMA}).encode()
        s3.objects[POINTER] = body
        winner["body"] = body

    w.s3.before_put = other_writer
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(d3, r3, t3, version="3")])
    assert exc.value.reason_code == "PRODUCTION_PROMOTION_CONFLICT"
    assert w.s3.objects[POINTER] == winner["body"]  # the winner's pointer is intact
    assert _events(w)[-1]["outcome"] == "CONFLICT"


def test_retire_is_conditional_and_recorded(w):
    d2, r2, t2 = w.release("2")
    w.sync([w.record(d2, r2, t2)])
    w.sync([])
    assert POINTER not in w.s3.objects and _events(w)[-1]["outcome"] == "RETIRED"
    assert f"{PREFIX}xrd-releases/{r2}/manifest.json" in w.s3.objects  # re-enable needs no re-copy


def test_research_catalog_discovery_serves_the_production_pointer_unchanged(w):
    """The production API reuses Bremen's research catalog loader: same discovery rules, other prefix."""
    from bremen.platform.models.discovery import discover_models
    from bremen.platform.models.research import RESEARCH_WORKFLOW_IDS

    d2, r2, t2 = w.release("2")
    w.sync([w.record(d2, r2, t2)])
    res = discover_models(URI, _s3_client=w.s3, allowed_workflow_ids=RESEARCH_WORKFLOW_IDS,
                          require_runtime_release=True)
    assert [(e.model_id, e.workflow_id) for e in res.entries] == [(MODEL, "xrd-research")]
    assert res.rejected_count == 0


def test_tiers_never_accept_each_others_records(w):
    """Engineering (synthetic fixture) and production records differ in namespace, environment and origin."""
    digest, rid, toc = w.release()
    eng_anchor = w.tmp / "eng_allowed_signers"
    pub = " ".join(Path(f"{w.key}.pub").read_text().split()[:2])
    eng_anchor.write_text(f'xrd-promotion@controller-test namespaces="{pp.TIERS["engineering"]["namespace"]}" {pub}\n')
    item = w.record(digest, rid, toc, environment="engineering", data_origin="SYNTHETIC")
    Path(item["signature_path"]).unlink()
    subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(w.key), "-n", pp.TIERS["engineering"]["namespace"],
                    item["record_path"]], check=True, capture_output=True)
    data, sig = Path(item["record_path"]).read_bytes(), Path(item["signature_path"]).read_bytes()
    rec = pp.verify_record(data, sig, allowed_signers=eng_anchor, now=NOW, tier="engineering")
    assert rec["_tier"] == "engineering"
    with pytest.raises(StageBlocked):  # the production tier refuses it even with a key that signs both
        pp.verify_record(data, sig, allowed_signers=eng_anchor, now=NOW)
    prod = w.record(digest, rid, toc)
    pdata, psig = Path(prod["record_path"]).read_bytes(), Path(prod["signature_path"]).read_bytes()
    with pytest.raises(StageBlocked):
        pp.verify_record(pdata, psig, allowed_signers=w.anchor, now=NOW, tier="engineering")


def test_readiness_refuses_a_release_without_its_runtime_contract(w):
    digest, rid, toc = w.release()
    d = w.store / "releases" / digest / rid
    (d / "configs" / "runtime.json").write_text(json.dumps({"feature_vector": {}}))
    m = json.loads((d / "manifest.json").read_bytes())
    for f in m["files"]:  # keep the file digest consistent so only readiness can refuse
        if f["relative_path"] == "configs/runtime.json":
            f["sha256"] = hashlib.sha256((d / "configs" / "runtime.json").read_bytes()).hexdigest()
            w.s3.objects[f["s3_key"]] = (d / "configs" / "runtime.json").read_bytes()
            w.s3.meta[f["s3_key"]] = {"sha256": f["sha256"]}
    raw = json.dumps(m, sort_keys=True).encode()
    d2 = w.store / "releases" / hashlib.sha256(raw).hexdigest() / rid
    d2.parent.mkdir(parents=True)
    d.rename(d2)
    (d2 / "manifest.json").write_bytes(raw)
    with pytest.raises(StageFailed) as exc:
        w.sync([w.record(hashlib.sha256(raw).hexdigest(), rid, toc)])
    assert exc.value.reason_code == "PROMOTED_RELEASE_NOT_READY"
    assert not any(k.startswith(PREFIX) for k in w.s3.objects)  # nothing written, nothing switched


def test_stage_reads_its_configuration_through_the_real_pipeline_env(w, tmp_path):
    """The runner's environment contract carries the new variables (PipelineEnv allowlist)."""
    from types import SimpleNamespace

    from bremen.release_pipeline.context import PipelineEnv

    digest, rid, toc = w.release()
    item = w.record(digest, rid, toc)
    export = tmp_path / "export" / "production"
    (export / "records").mkdir(parents=True)
    for k in ("record_path", "signature_path"):
        Path(item[k]).rename(export / "records" / Path(item[k]).name)
    names = {k: f"records/{Path(item[k]).name}" for k in ("record_path", "signature_path")}
    (export / "active.json").write_text(json.dumps({"tier": "production", "records": [names]}))
    env = PipelineEnv.from_environ({"XRD_PRIVATE_STORE": str(w.store), pp.CATALOG_ENV: URI,
                                    pp.ANCHOR_ENV: str(w.anchor), "UNRELATED": "x"})
    assert env.get(pp.CATALOG_ENV) == URI and env.get(pp.ANCHOR_ENV) == str(w.anchor)
    out = pp.production_catalog_sync_stage(SimpleNamespace(env=env), records_file=str(export / "active.json"),
                                           s3_client=w.s3, now=NOW)
    assert out["results"]["production_catalog"]["models"] == [f"{PREFIX}xrd-{MODEL}/manifest.json"]
    escape = export / "escape.json"
    escape.write_text(json.dumps({"tier": "production", "records": [{"record_path": "../../x.json",
                                                                     "signature_path": "../../x.json.sig"}]}))
    with pytest.raises(StageBlocked):
        pp.production_catalog_sync_stage(SimpleNamespace(env=env), records_file=str(escape), s3_client=w.s3, now=NOW)
    wrong = export / "wrong-tier.json"
    wrong.write_text(json.dumps({"tier": "engineering", "records": [names]}))
    with pytest.raises(StageBlocked):
        pp.production_catalog_sync_stage(SimpleNamespace(env=env), records_file=str(wrong), s3_client=w.s3, now=NOW)


def test_ssh_verify_without_ssh_keygen_is_a_structured_refusal(monkeypatch, tmp_path):
    from bremen.release_pipeline.errors import StageBlocked
    monkeypatch.setattr(pp, "VERIFIER_PATH", str(tmp_path))
    with pytest.raises(StageBlocked) as exc:
        pp.ssh_verify(b"{}", b"sig", allowed_signers=str(tmp_path / "a"), principal="p", namespace="n")
    assert exc.value.reason_code == "PROMOTION_VERIFIER_UNAVAILABLE"
