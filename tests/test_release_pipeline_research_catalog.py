"""Release pipeline -> Bremen research catalog -> Bremen research discovery.

Owner-authorized research-staging deployments are mirrored into the research
catalog that Bremen's research namespace discovers.  Synthetic models only;
the S3 bucket is an in-memory fake.
"""

from __future__ import annotations

import hashlib
import io
import json
from functools import partial

import pytest

from bremen.platform.models import research
from bremen.release_pipeline import cli, deploy
from bremen.release_pipeline.context import read_json
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from bremen.release_pipeline.research_catalog import (
    POINTER_SCHEMA,
    sync_research_catalog,
)
from tests.test_release_pipeline import _authz, _published, pipeline  # noqa: F401 - fixture

BUCKET = "research-bucket"
PREFIX = "models/research/"
URI = f"s3://{BUCKET}/{PREFIX}"


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.meta: dict[str, dict] = {}
        self.puts: list[tuple[str, str | None]] = []
        self.deleted: list[str] = []

    def head_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Metadata": dict(self.meta.get(Key, {}))}

    def get_object(self, *, Bucket, Key):
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, ServerSideEncryption=None, Metadata=None, IfNoneMatch=None):
        assert Bucket == BUCKET
        if IfNoneMatch == "*" and Key in self.objects:
            err = Exception("PreconditionFailed")
            err.response = {"Error": {"Code": "PreconditionFailed"}}
            raise err
        self.objects[Key] = bytes(Body)
        self.meta[Key] = dict(Metadata or {})
        self.puts.append((Key, ServerSideEncryption))

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)
        self.deleted.append(Key)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket=None, Prefix=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix or ""))
        yield {"Contents": [{"Key": k, "Size": len(self.objects[k])} for k in keys]}


@pytest.fixture()
def s3(monkeypatch, tmp_path):
    """The catalog-sync workflow's view: a scoped session-credentials file is present."""
    fake = FakeS3()
    import boto3

    from bremen.release_pipeline import research_catalog as rc

    def no_default_chain(*a, **k):
        raise AssertionError("default AWS credential chain must never be used")

    monkeypatch.setattr(boto3, "client", no_default_chain)
    monkeypatch.setattr(rc, "scoped_s3_client", lambda path: fake)
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_CREDENTIALS_FILE", str(tmp_path / "session.credentials"))
    return fake


def _deploy(pipeline, key="B"):  # noqa: F811
    ctx = _published(pipeline, key)
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=_authz(ctx))) == 0
    assert ctx.load_stage_report("deploy")["results"]["research_catalog"] == {"status": "awaiting_verification"}
    # the mirror deploy_verify_stage performs once the deployment is verified
    root = ctx.env.deploy_root / deploy.NAMESPACE
    ctx.research_sync = deploy._sync_research(ctx, json.loads((root / "catalog.json").read_text()))
    return ctx


def test_deploy_mirrors_into_the_research_catalog_and_bremen_discovers_it(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    report = ctx.research_sync
    assert report["status"] == "synced"
    model_id = ctx.load_stage_report("deploy")["results"]["catalog_models"][0][0]
    pointer_key = f"{PREFIX}{model_id}/manifest.json"
    assert report["pointers"] == [pointer_key]

    # Every object written with server-side encryption.
    assert s3.puts and all(sse == "AES256" for _, sse in s3.puts)
    # Release objects at their manifest s3_key with identical bytes.
    release = ctx.from_store_key(ctx.load_stage_report("publish")["outputs"]["release"])
    manifest_bytes = (release / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    for ref in manifest["files"] + manifest["golden_tests"]:
        assert hashlib.sha256(s3.objects[ref["s3_key"]]).hexdigest() == ref["sha256"]
    manifest_key = f"{PREFIX}releases/{manifest['release_id']}/manifest.json"
    assert s3.objects[manifest_key] == manifest_bytes
    # New releases are laid out inside the research catalog scope: nothing is written outside it.
    release_keys = {ref["s3_key"] for ref in manifest["files"] + manifest["golden_tests"]}
    assert all(k.startswith(f"{PREFIX}releases/{manifest['release_id']}/") for k in release_keys)
    assert all(k.startswith(PREFIX) for k in s3.objects)

    # The same objects are what Bremen's research namespace discovers.
    catalog = research.ResearchCatalog(URI, s3_client=s3)
    [entry] = catalog.registry().available_entries
    assert entry.model_id == model_id and entry.workflow_id == "xrd-research"
    verified = catalog.release_cache().verified_manifest(entry)
    assert verified["release_id"] == manifest["release_id"]
    pointer = json.loads(s3.objects[pointer_key])
    assert pointer["schema_version"] == POINTER_SCHEMA
    assert pointer["deployment_state"] == "DEPLOYED_RESEARCH_STAGING"
    assert pointer["research_labels"][2] == "NOT_CLINICALLY_VALIDATED"


def test_not_configured_is_a_no_op(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.delenv("XRD_RESEARCH_CATALOG_URI", raising=False)
    ctx = _deploy(pipeline)
    assert ctx.research_sync == {"status": "not_configured"}
    assert s3.objects == {}


def test_resync_is_idempotent_and_needs_no_redeploy(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    first = dict(s3.objects)
    receipts = sorted((pipeline["tmp"] / "deploy" / "research-staging" / "receipts").iterdir())
    assert cli.run_stage(ctx, "research-catalog-sync",
                         partial(deploy.research_catalog_sync_stage, ctx), force=True) == 0
    result = ctx.load_stage_report("research-catalog-sync")["results"]["research_catalog"]
    assert result["uploaded"] == [] and result["releases_unchanged"] and result["pointers_unchanged"]
    assert s3.objects == first
    assert sorted((pipeline["tmp"] / "deploy" / "research-staging" / "receipts").iterdir()) == receipts


def test_immutable_release_object_conflict_fails(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    release_key = next(k for k in s3.objects if k.startswith(f"{PREFIX}releases/") and "/model/" in k)
    s3.objects[release_key] = b"tampered"
    s3.meta[release_key] = {"sha256": hashlib.sha256(b"tampered").hexdigest()}
    manifest_copy = next(k for k in s3.objects if k.startswith(f"{PREFIX}releases/") and k.endswith("/manifest.json"))
    del s3.objects[manifest_copy]  # force a full (non-skipped) re-verification
    root = pipeline["tmp"] / "deploy" / "research-staging"
    with pytest.raises(StageFailed) as exc:
        sync_research_catalog(ctx, deploy.derive_catalog(root), s3_client=s3)
    assert exc.value.reason_code == "RESEARCH_CATALOG_CONFLICT"


def test_rollback_retires_the_pointer_but_keeps_releases(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    model_id = ctx.load_stage_report("deploy")["results"]["catalog_models"][0][0]
    pointer_key = f"{PREFIX}{model_id}/manifest.json"
    releases = {k for k in s3.objects if k != pointer_key}
    assert cli.run_stage(ctx, "rollback", partial(deploy.rollback_stage, ctx, model_id=model_id),
                         force=True) == 0
    assert pointer_key not in s3.objects and s3.deleted == [pointer_key]
    assert releases <= set(s3.objects)
    assert research.ResearchCatalog(URI, s3_client=s3).registry().available_entries == ()


def test_foreign_pointers_are_never_retired(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    s3.objects[f"{PREFIX}hand-made/manifest.json"] = json.dumps({"schema_version": "other"}).encode()
    _deploy(pipeline)
    assert f"{PREFIX}hand-made/manifest.json" in s3.objects and s3.deleted == []


def test_sync_stage_refuses_a_stale_namespace_and_missing_configuration(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    root = pipeline["tmp"] / "deploy" / "research-staging"
    stale = read_json(root / "catalog.json")
    stale["models"] = []
    (root / "catalog.json").write_text(json.dumps(stale))
    with pytest.raises(StageFailed) as exc:
        deploy.research_catalog_sync_stage(ctx, s3_client=s3)
    assert exc.value.reason_code == "RESEARCH_STAGING_CATALOG_STALE"
    monkeypatch.delenv("XRD_RESEARCH_CATALOG_URI")


@pytest.mark.parametrize("uri", ["s3://research-bucket/", "https://example.invalid/x/"])
def test_research_catalog_needs_a_dedicated_s3_prefix(pipeline, s3, monkeypatch, uri):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", uri)
    ctx = _published(pipeline, "B")
    with pytest.raises(StageBlocked) as exc:
        deploy.deploy_stage(ctx, authorization=_authz(ctx))
    assert exc.value.reason_code == "RESEARCH_CATALOG_URI_INVALID"


# --- scoped credentials (MLOPS-SELF-SERVICE-CATALOG-02) -------------------------------------------

def test_deploy_job_without_scoped_credentials_defers_and_never_uses_default_chain(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    monkeypatch.delenv("XRD_RESEARCH_CATALOG_CREDENTIALS_FILE")
    import boto3.session

    monkeypatch.setattr(boto3.session, "Session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no session")))
    ctx = _deploy(pipeline)
    report = ctx.research_sync
    assert report["status"] == "deferred" and s3.objects == {}
    with pytest.raises(StageBlocked) as exc:
        deploy.research_catalog_sync_stage(ctx)
    assert exc.value.reason_code == "RESEARCH_CATALOG_CREDENTIALS_REQUIRED"


def test_release_objects_are_conditional_creates(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    calls = []
    real = s3.put_object

    def spy(**kw):
        calls.append((kw["Key"], kw.get("IfNoneMatch")))
        return real(**kw)

    monkeypatch.setattr(s3, "put_object", spy)
    _deploy(pipeline)
    immutable = [k for k, _ in calls if not (k.startswith(PREFIX) and k.count("/") == PREFIX.count("/") + 1)]
    assert immutable and all(dict(calls)[k] == "*" for k in immutable)


def _cred_file(tmp_path, *, mode=0o600, expiration=None, token="tok"):
    import datetime as dt

    exp = expiration or (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    p = tmp_path / "session.credentials"
    p.write_text(f"[xrd-research-catalog]\naws_access_key_id = ASIAX\naws_secret_access_key = sec\n"
                 f"aws_session_token = {token}\nexpiration = {exp}\n")
    p.chmod(mode)
    return p


def test_scoped_client_uses_only_the_session_file(tmp_path):
    from bremen.release_pipeline.research_catalog import scoped_s3_client

    seen = {}

    class Session:
        def __init__(self, **kw):
            seen.update(kw)

        def client(self, name):
            return ("client", name)

    assert scoped_s3_client(str(_cred_file(tmp_path)), session_factory=Session) == ("client", "s3")
    assert seen["aws_session_token"] == "tok" and seen["aws_access_key_id"] == "ASIAX"


@pytest.mark.parametrize("kw", [{"mode": 0o644}, {"expiration": "2020-01-01T00:00:00Z"}, {"token": ""}])
def test_scoped_client_refuses_unsafe_or_expired_files(tmp_path, kw):
    from bremen.release_pipeline.research_catalog import scoped_s3_client

    with pytest.raises(StageBlocked) as exc:
        scoped_s3_client(str(_cred_file(tmp_path, **kw)), session_factory=lambda **k: None)
    assert exc.value.reason_code == "RESEARCH_CATALOG_CREDENTIALS_INVALID"
    assert "sec" not in str(exc.value)



# --- release layout (MLOPS-SELF-SERVICE-CATALOG-04) --------------------------------------------------

def _legacy_release(pipeline, monkeypatch):  # noqa: F811
    """A release built BEFORE the scoped layout (no catalog configured at build time)."""
    monkeypatch.delenv("XRD_RESEARCH_CATALOG_URI", raising=False)
    ctx = _deploy(pipeline)
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx.env.values["XRD_RESEARCH_CATALOG_URI"] = URI  # catalog configured later (runner profile change)
    release = ctx.from_store_key(ctx.load_stage_report("publish")["outputs"]["release"])
    manifest = json.loads((release / "manifest.json").read_bytes())
    return ctx, release, manifest


def test_legacy_release_keeps_root_keys_and_is_never_written(pipeline, s3, monkeypatch):  # noqa: F811
    ctx, release, manifest = _legacy_release(pipeline, monkeypatch)
    refs = manifest["files"] + manifest["golden_tests"]
    assert all(r["s3_key"].startswith(f"releases/{manifest['release_id']}/") for r in refs)
    for r in refs:  # already published at the historical location (as for existing releases)
        s3.objects[r["s3_key"]] = (release / r["relative_path"]).read_bytes()
        s3.meta[r["s3_key"]] = {"sha256": r["sha256"]}
    s3.puts.clear()
    assert cli.run_stage(ctx, "research-catalog-sync", partial(deploy.research_catalog_sync_stage, ctx),
                         force=True) == 0
    written = {k for k, _ in s3.puts}
    assert written and all(k.startswith(PREFIX) for k in written)  # manifest copy + pointer only
    result = ctx.load_stage_report("research-catalog-sync")["results"]["research_catalog"]
    assert set(result["verified_existing"]) == {r["s3_key"] for r in refs}
    # second sync: the manifest copy exists unchanged -> the legacy objects are not read again
    s3.puts.clear()
    reads = []
    real_head = s3.head_object
    monkeypatch.setattr(s3, "head_object", lambda **kw: (reads.append(kw["Key"]), real_head(**kw))[1])
    deploy.research_catalog_sync_stage(ctx)
    assert not any(k.startswith("releases/") for k in reads) and s3.puts == []


def test_missing_legacy_object_fails_without_writing(pipeline, s3, monkeypatch):  # noqa: F811
    ctx, release, manifest = _legacy_release(pipeline, monkeypatch)
    s3.puts.clear()
    with pytest.raises(StageFailed) as exc:
        deploy.research_catalog_sync_stage(ctx)
    assert exc.value.reason_code == "RESEARCH_LEGACY_RELEASE_UNVERIFIED"
    assert s3.puts == []


def test_discovery_ignores_release_payloads_under_the_prefix(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    assert any(k.startswith(f"{PREFIX}releases/") for k in s3.objects)
    entries = research.ResearchCatalog(URI, s3_client=s3).registry().available_entries
    model_id = ctx.load_stage_report("deploy")["results"]["catalog_models"][0][0]
    assert [e.model_id for e in entries] == [model_id]


def test_builder_default_layout_is_unchanged(tmp_path):
    from bremen.release_build.assemble import _file_ref

    f = tmp_path / "x.bin"
    f.write_bytes(b"x")
    assert _file_ref(role="r", relative_path="a/x.bin", release_id="m-v1", path=f)["s3_key"] == "releases/m-v1/a/x.bin"
    assert _file_ref(role="r", relative_path="a/x.bin", release_id="m-v1", path=f,
                     key_prefix="p/q/")["s3_key"] == "p/q/releases/m-v1/a/x.bin"
    for bad in ("/abs/", "no-slash", "a/../b/", "a//b/"):
        with pytest.raises(ValueError):
            _file_ref(role="r", relative_path="x", release_id="m-v1", path=f, key_prefix=bad)


def test_deploy_stage_never_mirrors_before_verification(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _published(pipeline, "B")
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=_authz(ctx))) == 0
    assert ctx.load_stage_report("deploy")["results"]["research_catalog"] == {"status": "awaiting_verification"}
    assert s3.objects == {} and s3.puts == []


def test_catalog_manifest_key_is_manifest_bound(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _deploy(pipeline)
    root = ctx.env.deploy_root / deploy.NAMESPACE
    [model] = json.loads((root / "catalog.json").read_text())["models"]
    release = ctx.from_store_key(ctx.load_stage_report("publish")["outputs"]["release"])
    manifest = json.loads((release / "manifest.json").read_text())
    key = model["runtime_release"]["manifest_key"]
    assert key == manifest["files"][0]["s3_key"].rsplit("releases/", 1)[0] + f"releases/{manifest['release_id']}/manifest.json"
    assert key.startswith(PREFIX)  # new layout: inside the research-catalog scope


def test_failed_verification_reverts_the_pointer(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _published(pipeline, "B")
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=_authz(ctx))) == 0
    failing = {"checks": {"installation_ready": False}, "attribution": {}, "discovery": {}, "install_seconds": None,
               "golden": {"total": 0}, "raw": {}}
    monkeypatch.setattr(deploy, "_smoke", lambda *a, **k: failing)
    assert cli.run_stage(ctx, "deploy-verify", partial(deploy.deploy_verify_stage, ctx), force=True) != 0
    report = ctx.load_stage_report("deploy-verify", require_success=False)
    assert report["reason_code"] == "DEPLOY_VERIFY_FAILED"
    assert report["results"]["pointer_reverted"] == "ROLLBACK_TO_NONE"
    root = ctx.env.deploy_root / deploy.NAMESPACE
    assert json.loads((root / "catalog.json").read_text())["models"] == []  # nothing discoverable
    assert s3.objects == {}  # never mirrored
    entries = [json.loads(x) for x in next(root.glob("*.jsonl")).read_text().splitlines()]
    assert [e["action"] for e in entries] == ["ATTRIBUTE", "ROLLBACK"]  # history kept, append-only


def test_verification_uses_a_freshly_derived_catalog(pipeline, s3, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XRD_RESEARCH_CATALOG_URI", URI)
    ctx = _published(pipeline, "B")
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=_authz(ctx))) == 0
    root = ctx.env.deploy_root / deploy.NAMESPACE
    good = json.loads((root / "catalog.json").read_text())
    stale = json.loads(json.dumps(good))
    stale["models"][0]["runtime_release"]["manifest_key"] = "releases/stale/manifest.json"
    (root / "catalog.json").write_text(json.dumps(stale))
    seen = {}

    def smoke(ctx_, root_, receipt, **k):
        seen["key"] = json.loads((root_ / "catalog.json").read_text())["models"][0]["runtime_release"]["manifest_key"]
        return {"checks": {"ok": True}, "attribution": {}, "discovery": {}, "install_seconds": 1.0,
                "golden": {"total": 1}, "raw": {}}

    monkeypatch.setattr(deploy, "_smoke", smoke)
    assert cli.run_stage(ctx, "deploy-verify", partial(deploy.deploy_verify_stage, ctx), force=True) == 0
    assert seen["key"] == good["models"][0]["runtime_release"]["manifest_key"]
    assert ctx.load_stage_report("deploy-verify")["results"]["research_catalog"]["status"] == "synced"
