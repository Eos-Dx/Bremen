"""v2 research deployment authorization (namespace-scoped standing policy).

Every key here is a throwaway TEST-ONLY ed25519 key generated in the test's
tmp dir; every model, policy and record is synthetic.  The production
root-ownership rule is exercised unpatched in its own test; elsewhere the
tmp files are made acceptable the same way the v1 tests do it (monkeypatch
of ``deploy._owner_controlled``), never by weakening the check itself.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from bremen.release_pipeline import cli, deploy
from bremen.release_pipeline.context import ENV_VARS, read_json
from bremen.release_pipeline.errors import StageBlocked

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None,
                                reason="ssh-keygen (OpenSSH >= 8.1) required")

_REAL_OWNER_CONTROLLED = deploy._owner_controlled
NOW = datetime(2030, 1, 15, 12, 0, 0, tzinfo=UTC)
MODEL = "research.team-a.synthetic-model"
URI = f"models:/{MODEL}/4"
DIGEST = "a" * 64
REQ = "b" * 64


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _keygen(path: Path) -> Path:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test-only",
                    "-f", str(path)], check=True, capture_output=True)
    return path


def _pub(key: Path) -> str:
    return " ".join(key.with_name(key.name + ".pub").read_text().split()[:2])


def _ssh_sign(path: Path, key: Path, namespace: str) -> None:
    path.with_name(path.name + ".sig").unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", namespace, str(path)],
                   check=True, capture_output=True)


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.owner = _keygen(root / "owner")
        self.other = _keygen(root / "other")
        self.pipeline = _keygen(root / "pipeline")
        self.anchor = root / "allowed_signers"
        self.anchor.write_text(
            f'test-owner namespaces="xrd-deployment-authorization,'
            f'{deploy.POLICY_SIGNATURE_NAMESPACE}" {_pub(self.owner)}\n')
        self.policy_path = root / "policy" / "research-deployment-policy.json"
        self.policy_path.parent.mkdir()
        self.n = 0

    def policy(self, *, signer: Path | None = None, **override: Any) -> dict[str, Any]:
        body = {
            "schema": "xrd.research-deployment-policy.v1",
            "policy_id": "test-policy-1",
            "issuer": "test-owner",
            "issued_at": _ts(NOW - timedelta(days=1)),
            "expires_at": _ts(NOW + timedelta(days=30)),
            "environment": "research-staging",
            "pipeline_signers": [{"principal": "test-pipeline", "public_key": _pub(self.pipeline)}],
            "namespaces": [
                {"namespace": "team-a", "members": ["alice-test"], "approval": "auto"},
                {"namespace": "team-m", "members": ["bob-test"], "approval": "manual"},
            ],
            "conditions": {"qualification": "PASS", "completeness": "PASS"},
            "revoked_policy_sha256": [],
        }
        body.update(override)
        body = {k: v for k, v in body.items() if v is not _DROP}
        self.policy_path.write_text(json.dumps(body))
        _ssh_sign(self.policy_path, signer or self.owner, deploy.POLICY_SIGNATURE_NAMESPACE)
        return body

    @property
    def policy_sha(self) -> str:
        return hashlib.sha256(self.policy_path.read_bytes()).hexdigest()

    def record(self, *, key: Path | None = None, sign: bool = True, **override: Any) -> str:
        body = {
            "schema": "xrd.deployment-authorization.v2", "basis": "policy",
            "policy_sha256": self.policy_sha, "environment": "research-staging",
            "model_uri": URI, "manifest_sha256": DIGEST, "namespace": "team-a",
            "requested_by": "alice-test", "request_id": REQ, "approval": {"mode": "auto"},
            "issued_at": _ts(NOW), "signer": "test-pipeline",
        }
        body.update(override)
        body = {k: v for k, v in body.items() if v is not _DROP}
        self.n += 1
        path = self.root / f"record-{self.n}.json"
        path.write_text(json.dumps(body))
        if sign:
            _ssh_sign(path, key or self.pipeline, deploy.RECORD_SIGNATURE_NAMESPACE)
        return str(path)

    def check(self, record: str, *, uri: str = URI, digest: str = DIGEST,
              environment: str = "research-staging", policy: str | None = "",
              now: datetime = NOW) -> dict[str, Any]:
        return deploy.check_authorization(
            record, model_uri=uri, manifest_sha256=digest, environment=environment,
            allowed_signers=str(self.anchor),
            policy=str(self.policy_path) if policy == "" else policy, now=now)


_DROP = object()


@pytest.fixture()
def env(tmp_path, monkeypatch) -> Env:
    monkeypatch.setattr(deploy, "_owner_controlled", lambda path: True)
    e = Env(tmp_path / "v2")
    e.policy()
    return e


def _refused(env: Env, record: str, match: str, **kw: Any) -> None:
    with pytest.raises(StageBlocked) as exc:
        env.check(record, **kw)
    assert exc.value.reason_code == "DEPLOYMENT_NOT_AUTHORIZED", exc.value
    assert match in exc.value.detail, exc.value.detail


# --- accepted --------------------------------------------------------------


def test_valid_auto_record(env):
    out = env.check(env.record())
    assert out["schema"] == "xrd.deployment-authorization.v2"
    assert out["policy_sha256"] == env.policy_sha and out["namespace"] == "team-a"
    assert out["approval"] == {"mode": "auto", "approved_by": None}
    assert out["signature_namespace"] == "xrd-research-deploy-record"
    assert out["policy_signature_namespace"] == "xrd-research-deployment-policy"
    assert out["signer_key_fingerprint"].startswith("SHA256:")
    assert out["policy_signer_key_fingerprint"].startswith("SHA256:")
    assert out["policy_signer_key_fingerprint"] != out["signer_key_fingerprint"]


def test_valid_manual_record_with_approver(env):
    uri = "models:/research.team-m.synthetic-model/1"
    out = env.check(env.record(model_uri=uri, namespace="team-m", requested_by="bob-test",
                               approval={"mode": "manual", "approved_by": "test-approver"}),
                    uri=uri)
    assert out["approval"] == {"mode": "manual", "approved_by": "test-approver"}


# --- approval --------------------------------------------------------------


def test_manual_without_approver_refused(env):
    uri = "models:/research.team-m.synthetic-model/1"
    for approval in ({"mode": "manual"}, {"mode": "manual", "approved_by": ""},
                     {"mode": "manual", "approved_by": None}):
        _refused(env, env.record(model_uri=uri, namespace="team-m", requested_by="bob-test",
                                 approval=approval), "no approved_by", uri=uri)


def test_approval_mode_must_match_namespace(env):
    _refused(env, env.record(approval={"mode": "manual", "approved_by": "x"}),
             "approval mode does not match")
    _refused(env, env.record(approval={"mode": "auto", "approved_by": "x"}),
             "must not carry approved_by")
    _refused(env, env.record(approval={"mode": "auto", "extra": 1}), "approval has unknown")


# --- namespace / membership ------------------------------------------------


def test_unauthorized_namespace_refused(env):
    uri = "models:/research.team-z.synthetic-model/1"
    _refused(env, env.record(model_uri=uri, namespace="team-z"),
             "namespace is not authorized", uri=uri)


def test_requester_not_member_refused(env):
    _refused(env, env.record(requested_by="mallory-test"), "not a member")
    # member of another namespace does not carry over
    _refused(env, env.record(requested_by="bob-test"), "not a member")


@pytest.mark.parametrize("name", ["xrd-synthetic-generic-b", "research.team-a", "research..x",
                                  "research.Team-A.x", "research.team-a.", "other.team-a.x"])
def test_model_in_no_namespace_refused(env, name):
    uri = f"models:/{name}/1"
    _refused(env, env.record(model_uri=uri), "in no research namespace", uri=uri)


def test_model_outside_record_namespace_refused(env):
    uri = "models:/research.team-m.synthetic-model/1"
    _refused(env, env.record(model_uri=uri), "outside the record namespace", uri=uri)


# --- policy validity / lifetime / revocation ------------------------------


def test_expired_policy_refused(env):
    _refused(env, env.record(), "expired", now=NOW + timedelta(days=30))
    _refused(env, env.record(), "expired", now=NOW + timedelta(days=60))


def test_not_yet_valid_policy_refused(env):
    _refused(env, env.record(), "not yet valid", now=NOW - timedelta(days=2))


def test_lifetime_over_90_days_refused(env):
    env.policy(issued_at=_ts(NOW - timedelta(days=1)),
               expires_at=_ts(NOW - timedelta(days=1) + timedelta(days=90, seconds=1)))
    _refused(env, env.record(), "lifetime exceeds 90 days")
    env.policy(issued_at=_ts(NOW - timedelta(days=1)),
               expires_at=_ts(NOW - timedelta(days=1) + timedelta(days=90)))
    assert env.check(env.record())["policy_sha256"] == env.policy_sha


def test_replaced_policy_revokes_older_records(env):
    old = env.record()
    env.policy(policy_id="test-policy-2")
    _refused(env, old, "superseded or revoked")
    assert env.check(env.record())["policy_id"] == "test-policy-2"


def test_record_naming_a_revoked_older_policy_refused(env):
    older = env.policy_sha
    old_record = env.record()
    env.policy(policy_id="test-policy-2", revoked_policy_sha256=[older])
    _refused(env, old_record, "superseded or revoked")
    _refused(env, env.record(policy_sha256=older), "superseded or revoked")
    assert env.check(env.record())["policy_id"] == "test-policy-2"


def test_current_policy_digest_in_revocation_list_refused(env, monkeypatch):
    """A file cannot list its own digest; simulate it at parse time to prove
    the explicit list is consulted for the current policy too."""
    record = env.record()
    monkeypatch.setattr(deploy.json, "loads", _loads_with_revocation(env.policy_sha))
    _refused(env, record, "listed in revoked_policy_sha256")


def _loads_with_revocation(sha: str):
    real = json.loads

    def loads(data, *a, **k):
        out = real(data, *a, **k)
        if isinstance(out, dict) and out.get("schema") == "xrd.research-deployment-policy.v1":
            out["revoked_policy_sha256"] = [sha]
        return out
    return loads


def test_policy_environment_must_be_research_staging(env):
    env.policy(environment="production")
    _refused(env, env.record(), "policy environment is not research-staging")


@pytest.mark.parametrize("override,match", [
    ({"extra_field": 1}, "policy has unknown fields: extra_field"),
    ({"conditions": _DROP}, "policy is missing fields: conditions"),
    ({"namespaces": [{"namespace": "team-a", "members": ["a"], "approval": "auto", "x": 1}]},
     "namespaces entry has unknown"),
    ({"namespaces": [{"namespace": "team-a", "members": ["a"], "approval": "auto"},
                     {"namespace": "team-a", "members": ["b"], "approval": "auto"}]}, "not unique"),
    ({"namespaces": [{"namespace": "team-a", "members": [], "approval": "auto"}]}, "no valid members"),
    ({"namespaces": [{"namespace": "Team_A", "members": ["a"], "approval": "auto"}]}, "name is invalid"),
    ({"pipeline_signers": [{"principal": "p", "public_key": "ssh-rsa AAAA"}]}, "not an ssh-ed25519"),
    ({"pipeline_signers": [{"principal": "p\nevil", "public_key": "ssh-ed25519 AAAA"}]},
     "principal is invalid"),
    ({"conditions": {"qualification": "PASS"}}, "conditions must be exactly"),
    ({"revoked_policy_sha256": ["nothex"]}, "revoked_policy_sha256 is not"),
    ({"issued_at": "2030-01-14 12:00:00"}, "not an RFC3339 UTC"),
])
def test_policy_shape_refused(env, override, match):
    env.policy(**override)
    _refused(env, env.record(), match)


def test_policy_signed_by_non_owner_key_refused(env):
    env.policy(signer=env.other)
    _refused(env, env.record(), "standing policy signature invalid")


def test_policy_signed_by_pipeline_key_refused(env):
    env.policy(signer=env.pipeline)
    _refused(env, env.record(), "standing policy signature invalid")


def test_policy_issuer_must_match_anchor_principal(env):
    env.policy(issuer="someone-else")
    _refused(env, env.record(), "standing policy signature invalid")


def test_policy_edited_after_signing_refused(env):
    body = json.loads(env.policy_path.read_text())
    body["namespaces"][0]["members"].append("mallory-test")
    env.policy_path.write_text(json.dumps(body))
    _refused(env, env.record(requested_by="mallory-test"), "standing policy signature invalid")


def test_missing_policy_configuration_refused(env):
    _refused(env, env.record(), "no standing deployment policy configured (XRD_DEPLOY_POLICY)",
             policy=None)
    _refused(env, env.record(), "absolute path", policy="relative/policy.json")
    assert "XRD_DEPLOY_POLICY" in ENV_VARS


def test_policy_must_be_root_owned_production_check(env, monkeypatch):
    monkeypatch.setattr(deploy, "_owner_controlled", _REAL_OWNER_CONTROLLED)
    _refused(env, env.record(), "standing policy is not owner-controlled")


# --- record ----------------------------------------------------------------


def test_record_signed_by_key_not_in_pipeline_signers_refused(env):
    _refused(env, env.record(key=env.other), "signature invalid for policy pipeline_signers")
    # the owner key is not a pipeline signer either
    _refused(env, env.record(key=env.owner), "signature invalid for policy pipeline_signers")


def test_record_signer_principal_must_match(env):
    _refused(env, env.record(signer="other-pipeline"),
             "signature invalid for policy pipeline_signers")


def test_unsigned_record_refused(env):
    _refused(env, env.record(sign=False), "not signed by a pipeline signer")


def test_record_signed_under_wrong_namespace_refused(env):
    path = Path(env.record(sign=False))
    _ssh_sign(path, env.pipeline, deploy.POLICY_SIGNATURE_NAMESPACE)
    _refused(env, str(path), "signature invalid for policy pipeline_signers")


def test_record_edited_after_signing_refused(env):
    path = Path(env.record())
    body = json.loads(path.read_text())
    body["requested_by"] = "bob-test"
    path.write_text(json.dumps(body))
    _refused(env, str(path), "signature invalid")


def test_wrong_environment_refused(env):
    _refused(env, env.record(), "restricted to research-staging", environment="production")
    _refused(env, env.record(environment="production"),
             "environment is not the research-staging deploy target")


def test_digest_mismatch_refused(env):
    _refused(env, env.record(manifest_sha256="c" * 64), "manifest_sha256 does not match")


def test_model_uri_mismatch_refused(env):
    _refused(env, env.record(model_uri=f"models:/{MODEL}/5"), "model_uri does not match")


@pytest.mark.parametrize("override,match", [
    ({"extra_field": 1}, "deploy record has unknown fields: extra_field"),
    ({"request_id": _DROP}, "deploy record is missing fields: request_id"),
    ({"basis": "owner"}, "basis is not policy"),
    ({"request_id": "short"}, "request_id is not a sha256"),
    ({"signer": "bad principal"}, "signer is not a valid principal"),
    ({"issued_at": "yesterday"}, "not an RFC3339 UTC"),
    ({"approval": {"mode": "sometimes"}}, "approval mode is not auto|manual"),
])
def test_record_shape_refused(env, override, match):
    _refused(env, env.record(**override), match)


# --- v1 stays on the unchanged path ---------------------------------------


def test_v1_record_still_takes_the_v1_path(env):
    """A v1 record is judged by v1 rules: the policy is irrelevant to it."""
    path = env.root / "v1.json"
    statement = "synthetic test statement"
    path.write_text(json.dumps({
        "schema": "xrd.deployment-authorization.v1", "model_uri": URI, "manifest_sha256": DIGEST,
        "environment": "research-staging", "issuer": "test-owner", "statement": statement,
        "statement_sha256": hashlib.sha256(statement.encode()).hexdigest()}))
    _ssh_sign(path, env.owner, deploy.AUTHORIZATION_SIGNATURE_NAMESPACE)
    out = env.check(str(path), policy=None)
    assert set(out) == {"authorization_sha256", "issuer", "statement_sha256", "environment",
                        "signer_key_fingerprint", "signature_namespace"}
    assert out["signature_namespace"] == "xrd-deployment-authorization"
    # a v1 record signed by the pipeline key is refused exactly as before
    _ssh_sign(path, env.pipeline, deploy.AUTHORIZATION_SIGNATURE_NAMESPACE)
    with pytest.raises(StageBlocked) as exc:
        env.check(str(path), policy=None)
    assert exc.value.detail == "owner signature invalid for this record and issuer"


# --- end to end through deploy_stage: duplicates & digest conflicts --------


def _load_v1_suite():
    spec = importlib.util.spec_from_file_location(
        "_release_pipeline_v1_suite", Path(__file__).with_name("test_release_pipeline.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


v1 = _load_v1_suite()
pipeline = v1.pipeline  # reuse the v1 offline pipeline fixture unchanged


@pytest.fixture()
def research_model(monkeypatch):
    spec = dict(v1.SPEC["B"], name="research.team-a.synthetic-b")
    monkeypatch.setitem(v1.SPEC, "B", spec)
    return spec


def _deploy(ctx, record: str) -> tuple[int, str | None, str]:
    code = cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=record),
                         force=True)  # each call is a new deploy request on the same run
    report = ctx.load_stage_report("deploy", require_success=False)
    return code, report.get("reason_code"), report.get("detail") or ""


def test_deploy_stage_v2_duplicate_and_digest_conflict(research_model, pipeline, monkeypatch):
    e = Env(pipeline["tmp"] / "v2")
    e.policy(issued_at=_ts(datetime.now(UTC) - timedelta(days=1)),
             expires_at=_ts(datetime.now(UTC) + timedelta(days=30)))
    monkeypatch.setenv("XRD_DEPLOY_ALLOWED_SIGNERS", str(e.anchor))
    monkeypatch.setenv("XRD_DEPLOY_POLICY", str(e.policy_path))
    ctx = v1._published(pipeline)
    ctx = v1._ctx(ctx.run_id, ctx.model_uri)
    digest = ctx.load_stage_report("publish")["manifest_sha256"]
    uri = f"models:/{research_model['name']}/{research_model['version']}"
    assert ctx.model_uri == uri
    # a member of another namespace is refused before anything is written
    code, reason, detail = _deploy(ctx, e.record(model_uri=uri, manifest_sha256=digest,
                                                 requested_by="bob-test"))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "not a member" in detail
    assert not (pipeline["tmp"] / "deploy").exists()
    # valid auto record deploys; the receipt carries the v2 attribution
    record = e.record(model_uri=uri, manifest_sha256=digest)
    assert _deploy(ctx, record)[0] == 0
    first = ctx.load_stage_report("deploy")["results"]
    root = pipeline["tmp"] / "deploy" / "research-staging"
    receipt = read_json(root / "receipts" / f"{first['receipt_sha256']}.json")
    assert receipt["authorization"]["requested_by"] == "alice-test"
    assert receipt["authorization"]["policy_sha256"] == e.policy_sha
    # duplicate (same digest, new request) is the existing idempotent no-op
    assert _deploy(ctx, e.record(model_uri=uri, manifest_sha256=digest, request_id="d" * 64))[0] == 0
    again = ctx.load_stage_report("deploy")["results"]
    assert again["journal_entry_sha256"] is None
    assert again["receipt_sha256"] == first["receipt_sha256"]
    assert len(list((root / "receipts").glob("*.json"))) == 1
    # a different digest for the same model/version is refused (receipts),
    # even with an otherwise valid record for that digest
    conflicting = "e" * 64
    publish = ctx.load_stage_report("publish")
    publish["manifest_sha256"] = conflicting
    ctx.write_stage_report("publish", publish)
    code, reason, detail = _deploy(ctx, e.record(model_uri=uri, manifest_sha256=conflicting))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED")
    assert "different release digest is already deployed" in detail
    assert len(list((root / "receipts").glob("*.json"))) == 1


def test_deploy_stage_v2_requires_runner_policy(research_model, pipeline, monkeypatch):
    e = Env(pipeline["tmp"] / "v2")
    monkeypatch.setenv("XRD_DEPLOY_ALLOWED_SIGNERS", str(e.anchor))
    monkeypatch.delenv("XRD_DEPLOY_POLICY", raising=False)
    ctx = v1._published(pipeline)
    e.policy()
    digest = ctx.load_stage_report("publish")["manifest_sha256"]
    code, reason, detail = _deploy(ctx, e.record(model_uri=ctx.model_uri, manifest_sha256=digest))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "XRD_DEPLOY_POLICY" in detail
    assert not (pipeline["tmp"] / "deploy").exists()
