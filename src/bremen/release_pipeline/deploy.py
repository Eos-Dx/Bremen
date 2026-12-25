"""Stages 8-10 — private publication, research deployment, rollback.

Publication (8): the built release is re-verified file by file against its
manifest (no undeclared files) and copied, read-only, to the immutable
content-addressed entry ``$XRD_PRIVATE_STORE/releases/<manifest_sha256>/``
with a ``PUBLICATION_RECEIPT.json``.  Re-publishing identical bytes is a
no-op; different bytes under the same digest is impossible by construction
and any mismatch is a ``PUBLICATION_CONFLICT``.  No S3/ECR/remote.

Deployment (9): namespace ``research-staging`` only.  The pointer for a model
is the *active entry* of its append-only, hash-chained journal
``$XRD_DEPLOY_ROOT/research-staging/<model_id>.jsonl``
(``bremen.release-attribution.v1``, reused ``AttributionJournal``); the
lifecycle state written is ``READY`` (attribution is not activation —
``ACTIVE``/production is rejected by the journal itself).  Each deployment
writes a receipt ``receipts/<receipt_sha256>.json`` and regenerates the
discovery view ``catalog.json`` (``runtime_release`` references validated by
the existing discovery validator).  The deployment is then exercised inside
the Worker image: catalog discovery -> ReleaseCache install -> authorized
golden-fixture inference -> version attribution.

Rollback (10): the pointer reverts to the previous journal entry for the
model (``ROLLBACK``) or to no executable release (``deactivate``); restore
re-activates a receipt (``RESTORE``).  The chain is verified after every
transition; history is never rewritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bremen.ml_plugin.feature_vector import NON_CLINICAL_STATUS_LABELS
from bremen.platform.models.release_attribution import (
    AttributionJournal,
    AttributionRejected,
    verify_release_dir,
)
from bremen.release_pipeline.context import (
    RunContext,
    read_json,
    sha256_file,
    utc_now,
    write_json,
)
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from bremen.release_pipeline.l6_driver import ReleaseLayoutError, release_layout

__all__ = [
    "NAMESPACE",
    "deploy_stage",
    "deploy_verify_stage",
    "publish_stage",
    "rollback_stage",
    "verify_release_files",
]

NAMESPACE = "research-staging"
DEPLOYMENT_STATE = "DEPLOYED_RESEARCH_STAGING"
LIFECYCLE_STATE = "READY"
FORBIDDEN_STATES = frozenset({"ACTIVE", "PRODUCTION", "CLINICAL", "PROMOTED"})
RECEIPT_SCHEMA = "xrd.release-pipeline.deployment-receipt.v1"
PUBLICATION_SCHEMA = "xrd.release-pipeline.publication-receipt.v1"
CATALOG_SCHEMA = "xrd.release-pipeline.research-catalog.v1"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def verify_release_files(release: Path) -> dict[str, Any]:
    """Every declared file exists with its hash/size; nothing undeclared."""
    manifest = read_json(release / "manifest.json")
    declared = {ref["relative_path"]: ref for ref in manifest["files"] + manifest["golden_tests"]}
    present = {
        p.relative_to(release).as_posix() for p in release.rglob("*") if p.is_file()
    } - {"manifest.json"}
    if present != set(declared):
        raise StageFailed("PUBLICATION_VERIFY_FAILED", "declared/present file sets differ")
    total = 0
    for relative, ref in declared.items():
        path = release / relative
        if sha256_file(path) != ref["sha256"] or path.stat().st_size != ref["size_bytes"]:
            raise StageFailed("PUBLICATION_VERIFY_FAILED", relative)
        total += ref["size_bytes"]
    return {"files": len(declared) + 1, "bytes": total + (release / "manifest.json").stat().st_size}


def _read_only(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


CAVEAT_LABELS = frozenset({"SOURCE_NOT_ATTESTED_PRE_CONTRACT"})


def _labels_ok(labels: list[str]) -> None:
    if (
        len(labels) < 3 or labels[0] not in NON_CLINICAL_STATUS_LABELS
        or labels[2] != "NOT_CLINICALLY_VALIDATED"
        or any(caveat not in CAVEAT_LABELS for caveat in labels[3:])
    ):
        raise StageBlocked("LABELS_INVALID", "non-clinical labels required for research-staging")


def _receipt_sha(body: dict[str, Any]) -> str:
    content = {k: v for k, v in body.items() if k != "receipt_sha256"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _ns_root(ctx: RunContext, namespace: str) -> Path:
    if namespace != NAMESPACE:
        raise StageBlocked("DEPLOY_NAMESPACE_FORBIDDEN", namespace)
    root = ctx.env.deploy_root / namespace
    (root / "receipts").mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _journal(root: Path, model_id: str) -> AttributionJournal:
    return AttributionJournal(str(root / f"{model_id}.jsonl"))


def _verify_chain(journal: AttributionJournal) -> int:
    try:
        return journal.verify()
    except AttributionRejected as exc:
        raise StageFailed("JOURNAL_CORRUPT", exc.reason) from None


def _published_dir(ctx: RunContext, receipt: dict[str, Any]) -> Path:
    return ctx.env.store / "releases" / receipt["manifest_sha256"] / receipt["release_id"]


def _attribution_record(receipt: dict[str, Any], *, executable: bool = True) -> dict[str, Any]:
    return {
        "release_id": receipt["release_id"],
        "release_manifest_sha256": receipt["manifest_sha256"] if executable else None,
        "registered_model": receipt["model"]["registered_name"],
        "model_version": receipt["model"]["version"],
        "estimator_sha256": receipt["model"]["artifact_sha256"],
        "contract_id": receipt["contract_id"],
        "status_label": receipt["labels"][0],
        "scientific_status": receipt["labels"][1],
        "lifecycle_state": LIFECYCLE_STATE if executable else "METADATA_ONLY",
        "executable": executable,
    }


def rebuild_catalog(ctx: RunContext, root: Path) -> dict[str, Any]:
    """Discovery view derived only from the journals and receipts (written)."""
    catalog = derive_catalog(root, store=ctx.env.store)
    write_json(root / "catalog.json", catalog)
    return catalog


def release_manifest_key(store: Path | None, manifest_sha256: str, release_id: str) -> str:
    """The manifest's object key in the exact layout its own manifest binds (fail closed).

    Every manifest-bound object key is ``<prefix>releases/<release_id>/<path>`` with one shared prefix
    (``""`` for legacy releases, the research-catalog prefix for new ones); the manifest itself lives
    beside them. Without a store the legacy root layout is assumed (pre-layout callers only).
    """
    if store is None:
        return f"releases/{release_id}/manifest.json"
    path = Path(store) / "releases" / manifest_sha256 / release_id / "manifest.json"
    try:
        manifest_bytes = path.read_bytes()
        if hashlib.sha256(manifest_bytes).hexdigest() != manifest_sha256:
            raise StageFailed("RELEASE_LAYOUT_INVALID", "published manifest does not match its digest")
        prefix = release_layout(json.loads(manifest_bytes), release_id)
    except (OSError, ValueError, ReleaseLayoutError) as exc:
        if isinstance(exc, StageFailed):
            raise
        raise StageFailed("RELEASE_LAYOUT_INVALID", str(exc)[:200]) from None
    return f"{prefix}releases/{release_id}/manifest.json"


def derive_catalog(root: Path, store: Path | None = None) -> dict[str, Any]:
    """Discovery view derived only from the journals, receipts and published manifests (not written)."""
    from bremen.platform.models.discovery import _validate_runtime_release_extension

    models = []
    for journal_path in sorted(root.glob("*.jsonl")):
        journal = AttributionJournal(str(journal_path))
        _verify_chain(journal)
        active = journal.active()
        if not active or not active.get("executable"):
            continue
        receipt = _find_receipt(root, active["release_manifest_sha256"], active["registered_model"])
        reference = {
            "schema_version": "bremen.inference-release.v1",
            "release_id": active["release_id"],
            "manifest_key": release_manifest_key(store, active["release_manifest_sha256"], active["release_id"]),
            "manifest_sha256": active["release_manifest_sha256"],
        }
        _validate_runtime_release_extension(reference)
        state = DEPLOYMENT_STATE
        if state in FORBIDDEN_STATES or active["lifecycle_state"] in FORBIDDEN_STATES:
            raise StageBlocked("DEPLOY_STATE_FORBIDDEN", state)
        models.append({
            "model_id": active["registered_model"],
            "model_version": active["model_version"],
            "deployment_state": state,
            "lifecycle_state": active["lifecycle_state"],
            "receipt_sha256": receipt["receipt_sha256"],
            "runtime_release": reference,
            "labels": receipt["labels"],
        })
    return {"schema": CATALOG_SCHEMA, "namespace": root.name, "models": models,
            "clinical_use": "NOT_AUTHORIZED", "generated_utc": utc_now()}


def _sync_research(ctx: RunContext, catalog: dict[str, Any], s3_client: Any = None) -> dict[str, Any]:
    """Mirror the namespace into Bremen's research catalog (no-op if unset)."""
    from bremen.release_pipeline.research_catalog import sync_research_catalog

    return sync_research_catalog(ctx, catalog, s3_client=s3_client)


def research_catalog_sync_stage(ctx: RunContext, *, namespace: str = NAMESPACE,
                                s3_client: Any = None) -> dict[str, Any]:
    """Re-mirror the current namespace without deploying anything.

    The view is re-derived from the verified journals and receipts and must
    equal the namespace's ``catalog.json``; nothing under the deploy root is
    written.
    """
    if namespace != NAMESPACE:
        raise StageBlocked("DEPLOY_NAMESPACE_FORBIDDEN", namespace)
    root = ctx.env.deploy_root / namespace
    if not (root / "catalog.json").is_file():
        raise StageBlocked("RESEARCH_STAGING_EMPTY", "no research-staging catalog")
    derived = derive_catalog(root, store=ctx.env.store)
    on_disk = read_json(root / "catalog.json")
    if derived["models"] != on_disk.get("models"):
        raise StageFailed("RESEARCH_STAGING_CATALOG_STALE", "catalog.json differs from journals")
    result = _sync_research(ctx, derived, s3_client)
    if result.get("status") == "not_configured":
        raise StageBlocked("RESEARCH_CATALOG_NOT_CONFIGURED", "XRD_RESEARCH_CATALOG_URI")
    if result.get("status") == "deferred":
        raise StageBlocked("RESEARCH_CATALOG_CREDENTIALS_REQUIRED", "XRD_RESEARCH_CATALOG_CREDENTIALS_FILE")
    return {"results": {"namespace": namespace, "research_catalog": result}}


def _find_receipt(root: Path, manifest_sha: str, model_id: str) -> dict[str, Any]:
    hits = []
    for path in sorted((root / "receipts").glob("*.json")):
        body = read_json(path)
        if body.get("manifest_sha256") == manifest_sha and body["model"]["registered_name"] == model_id:
            if _receipt_sha(body) != body.get("receipt_sha256") or path.stem != body["receipt_sha256"]:
                raise StageFailed("JOURNAL_CORRUPT", "receipt hash")
            hits.append(body)
    if not hits:
        raise StageFailed("JOURNAL_CORRUPT", "no receipt for active pointer")
    return hits[-1]


# ---------------------------------------------------------------------------
# Stage 8 — publish
# ---------------------------------------------------------------------------


def publish_stage(ctx: RunContext) -> dict[str, Any]:
    resolve = ctx.load_stage_report("resolve")
    resolved = read_json(ctx.from_store_key(resolve["outputs"]["resolved"]))
    ctx.labels = list(resolved["labels"])
    build = ctx.load_stage_report("build")
    ctx.release_id, ctx.manifest_sha256 = build["release_id"], build["manifest_sha256"]
    onnx = ctx.load_stage_report("onnx", require_success=False)
    if onnx.get("status") not in ("succeeded", "skipped"):
        raise StageBlocked("PREVIOUS_STAGE_NOT_SUCCEEDED", "onnx")
    qualify = ctx.load_stage_report("qualify")
    worker = ctx.load_stage_report("worker-validate")
    source = ctx.from_store_key(build["outputs"]["release_dir"])
    if sha256_file(source / "manifest.json") != build["manifest_sha256"]:
        raise StageFailed("PUBLICATION_VERIFY_FAILED", "manifest digest")
    stats = verify_release_files(source)
    entry = ctx.env.store / "releases" / build["manifest_sha256"]
    final = entry / build["release_id"]
    reused = False
    if final.is_dir():
        if sha256_file(final / "manifest.json") != build["manifest_sha256"]:
            raise StageFailed("PUBLICATION_CONFLICT", "existing entry differs")
        verify_release_files(final)
        reused = True
    else:
        staging = ctx.env.store / "releases" / f".staging-{ctx.run_id}"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(source, staging / build["release_id"])
        verify_release_files(staging / build["release_id"])
        entry.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(staging / build["release_id"], final)
        shutil.rmtree(staging, ignore_errors=True)
        _read_only(final)
    receipt = {
        "schema": PUBLICATION_SCHEMA,
        "release_id": build["release_id"],
        "manifest_sha256": build["manifest_sha256"],
        "model": {"registered_name": resolved["registered_name"], "version": resolved["version"],
                  "model_uri": resolved["model_uri"], "artifact_sha256": resolved["artifact"]["sha256"]},
        "training_output_contract_sha256": resolved["toc"]["sha256_file_bytes"],
        "plugin_wheel_sha256": build["results"]["plugin_wheel_sha256"],
        "file_count": stats["files"],
        "total_bytes": stats["bytes"],
        "onnx": onnx.get("results", {}).get("model_onnx_sha256") or onnx.get("reason_code"),
        "worker_image_id": worker["results"]["image"]["image_id"],
        "stage_reports": {s: ctx.report_sha256(s) for s in
                          ("resolve", "build", "onnx", "qualify", "worker-validate")},
        "golden": {"qualify": qualify.get("counts", {}).get("golden"),
                   "worker": worker.get("counts", {}).get("golden")},
        "labels": list(ctx.labels),
        "destination": "private content-addressed store (no remote, no registry)",
        "pipeline_run_id": ctx.run_id,
        "runner_id": ctx.env.get("XRD_RUNNER_ID"),
        "workflow_run_id": ctx.env.get("XRD_WORKFLOW_RUN_ID"),
        "published_utc": utc_now(),
    }
    receipt["receipt_sha256"] = _receipt_sha(receipt)
    receipt_path = entry / f"PUBLICATION_RECEIPT-{receipt['receipt_sha256'][:16]}.json"
    write_json(receipt_path, receipt)
    with open(ctx.env.store / "releases" / "INDEX.jsonl", "a", encoding="utf-8") as stream:
        stream.write(json.dumps({k: receipt[k] for k in (
            "release_id", "manifest_sha256", "receipt_sha256", "published_utc", "pipeline_run_id")},
            sort_keys=True) + "\n")
    return {
        "outputs": {"release": ctx.store_key(final), "publication_receipt": ctx.store_key(receipt_path)},
        "results": {"publication_receipt_sha256": receipt["receipt_sha256"], "reused_existing": reused,
                    **stats},
        "release_id": build["release_id"], "manifest_sha256": build["manifest_sha256"],
    }


# ---------------------------------------------------------------------------
# Stage 9 — deploy (research-staging)
# ---------------------------------------------------------------------------


def _smoke(ctx: RunContext, root: Path, receipt: dict[str, Any], *, image: str,
           platform: str, workdir: Path) -> dict[str, Any]:
    from bremen.release_pipeline.worker import run_driver

    grs = ctx.env.store / "releases" / receipt["manifest_sha256"] / "grs" / "grs.json"
    raw = run_driver(
        ctx, image=image, platform=platform,
        store_root=ctx.env.store / "releases" / receipt["manifest_sha256"],
        grs=grs,
        catalog=root, cache_root=root / "cache", workdir=workdir,
        params={"mode": "deploy-smoke", "release_id": receipt["release_id"],
                "model_id": receipt["model"]["registered_name"],
                "model_version": receipt["model"]["version"],
                "workflow_id": receipt["workflow_id"], "grs_block_id": receipt["grs_block_id"],
                "tolerance": receipt["tolerance"]},
    )
    cases = raw.get("grs_cases", [])
    accepts = [c for c in cases if c["category"] == "accept"]
    discovery = raw.get("discovery", {})
    attribution = {
        "requirements_model_version": raw.get("requirements", {}).get("model_version")
        == receipt["model"]["version"],
        "requirements_model_id": raw.get("requirements", {}).get("model_id")
        == receipt["model"]["registered_name"],
        "results_registered_model": all(c.get("registered_model") == receipt["model"]["registered_name"]
                                        for c in accepts),
        "results_model_version": all(c.get("model_version") == receipt["model"]["version"] for c in accepts),
        "results_estimator_sha256": all(c.get("estimator_sha256") == receipt["model"]["artifact_sha256"]
                                        for c in accepts),
        "results_labels": all([c.get("status_label"), c.get("scientific_status"),
                               c.get("clinical_validation")] == receipt["labels"][:3] for c in accepts),
        "ready_marker_digest": (raw.get("ready_marker") or {}).get("manifest_sha256")
        == receipt["manifest_sha256"],
    }
    checks = {
        "network_none": raw.get("harness", {}).get("network_probe") == "UNREACHABLE",
        "discovery": discovery.get("manifest_sha256") == receipt["manifest_sha256"]
        and discovery.get("deployment_state") == DEPLOYMENT_STATE
        and discovery.get("model_version") == receipt["model"]["version"],
        "installation_ready": bool(raw.get("install", {}).get("installed")),
        "golden_inference": bool(cases) and all(c.get("PASS") for c in cases),
        "version_attribution": all(attribution.values()),
    }
    return {"checks": checks, "attribution": attribution,
            "golden": {"passed": sum(bool(c.get("PASS")) for c in cases), "total": len(cases)},
            "install_seconds": raw.get("install", {}).get("seconds"),
            "discovery": discovery, "raw": raw}


AUTHORIZATION_SCHEMA = "xrd.deployment-authorization.v1"
#: OpenSSH signature namespace of owner deployment authorizations
#: (``ssh-keygen -Y sign -n xrd-deployment-authorization``).
AUTHORIZATION_SIGNATURE_NAMESPACE = "xrd-deployment-authorization"
ALLOWED_SIGNERS_ENV = "XRD_DEPLOY_ALLOWED_SIGNERS"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ISSUER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,127}$")
_KEY_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def _not_authorized(detail: str) -> StageBlocked:
    return StageBlocked("DEPLOYMENT_NOT_AUTHORIZED", detail)


def _owner_controlled(path: Path) -> bool:
    """True when the resolved file and every parent directory are owned by
    root and writable by nobody else, so no unprivileged process (the
    pipeline, the runner, a release controller) can create, replace or edit
    the trust anchor."""
    try:
        resolved = path.resolve(strict=True)
        for node in (resolved, *resolved.parents):
            info = node.stat()
            if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return False
    except (OSError, RuntimeError):
        return False
    return True


def _load_trust_anchor(allowed_signers: str | None) -> Path:
    if not allowed_signers:
        raise _not_authorized(f"no owner trust anchor configured ({ALLOWED_SIGNERS_ENV})")
    signers = Path(allowed_signers)
    if not signers.is_absolute() or not signers.is_file():
        raise _not_authorized("owner trust anchor is not an absolute path to a file")
    if not _owner_controlled(signers):
        raise _not_authorized("owner trust anchor is not owner-controlled "
                              "(file and parents must be root-owned, not group/world-writable)")
    return signers


def verify_owner_signature(record_bytes: bytes, signature: Path, *, issuer: str,
                           allowed_signers: Path,
                           namespace: str = AUTHORIZATION_SIGNATURE_NAMESPACE) -> str:
    """Verify an OpenSSH signature over the exact record bytes.

    The signing key must be listed for ``issuer`` in the owner's
    allowed-signers file under the deployment-authorization namespace.
    Returns the verified key fingerprint.  Any failure BLOCKS.
    """
    if not _ISSUER.fullmatch(issuer):
        raise _not_authorized("issuer is not a valid signer principal")
    if not signature.is_file():
        raise _not_authorized("authorization record is not signed by the owner")
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise _not_authorized("ssh-keygen unavailable: owner signature cannot be verified")
    try:
        proc = subprocess.run(  # fixed argv, no shell
            [keygen, "-Y", "verify", "-f", str(allowed_signers), "-I", issuer,
             "-n", namespace, "-s", str(signature)],
            input=record_bytes, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise _not_authorized("owner signature verification could not run") from None
    found = _KEY_FINGERPRINT.search(proc.stdout.decode("utf-8", "replace"))
    if proc.returncode != 0 or not found:
        raise _not_authorized("owner signature invalid for this record and issuer")
    return found.group(0)


def check_authorization(path: str | None, *, model_uri: str, manifest_sha256: str,
                        environment: str, allowed_signers: str | None = None,
                        policy: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Owner deployment authorization gate (``xrd.deployment-authorization.v1``).

    The record must name exactly this immutable model version, this release
    digest and this environment, carry an issuer and a statement hash, AND be
    signed by the owner: an OpenSSH signature (``<record>.sig``, namespace
    ``xrd-deployment-authorization``) by a key listed for that issuer in the
    owner's allowed-signers file.  That trust anchor comes from the runner
    environment (``XRD_DEPLOY_ALLOWED_SIGNERS``), never from the request, and
    must be root-owned so no unprivileged process can add its own key.  A
    caller that can write files but does not hold an owner signing key (for
    example a release controller) therefore cannot produce an approval.  The
    pipeline never creates or signs such a record; without a matching one the
    deploy stage BLOCKS with ``DEPLOYMENT_NOT_AUTHORIZED`` before writing
    anything.
    """
    if not path:
        raise _not_authorized("no --authorization record supplied")
    file = Path(path)
    try:
        record_bytes = file.read_bytes()
        record = json.loads(record_bytes)
    except (OSError, ValueError):
        raise _not_authorized("authorization record unreadable") from None
    if isinstance(record, dict) and record.get("schema") == AUTHORIZATION_SCHEMA_V2:
        return _check_authorization_v2(
            file, record_bytes, record, model_uri=model_uri, manifest_sha256=manifest_sha256,
            environment=environment, allowed_signers=allowed_signers, policy=policy, now=now)
    statement = record.get("statement") if isinstance(record, dict) else None
    checks = {
        "schema": isinstance(record, dict) and record.get("schema") == AUTHORIZATION_SCHEMA,
        "model_uri": isinstance(record, dict) and record.get("model_uri") == model_uri,
        "manifest_sha256": isinstance(record, dict) and record.get("manifest_sha256") == manifest_sha256,
        "environment": isinstance(record, dict) and record.get("environment") == environment,
        "issuer": isinstance(record, dict) and isinstance(record.get("issuer"), str)
        and bool(record["issuer"].strip()),
        "statement_sha256": isinstance(record, dict)
        and bool(_HEX64.fullmatch(str(record.get("statement_sha256", ""))))
        and (statement is None or hashlib.sha256(str(statement).encode("utf-8")).hexdigest()
             == record["statement_sha256"]),
    }
    if not all(checks.values()):
        raise _not_authorized("authorization record does not match: "
                              + ",".join(k for k, v in checks.items() if not v))
    signers = _load_trust_anchor(allowed_signers)
    fingerprint = verify_owner_signature(
        record_bytes, file.with_name(file.name + ".sig"), issuer=record["issuer"],
        allowed_signers=signers,
    )
    return {"authorization_sha256": hashlib.sha256(record_bytes).hexdigest(),
            "issuer": record["issuer"], "statement_sha256": record["statement_sha256"],
            "environment": environment, "signer_key_fingerprint": fingerprint,
            "signature_namespace": AUTHORIZATION_SIGNATURE_NAMESPACE}


# ---------------------------------------------------------------------------
# v2: namespace-scoped standing policy (additive; v1 above is unchanged)
# ---------------------------------------------------------------------------

AUTHORIZATION_SCHEMA_V2 = "xrd.deployment-authorization.v2"
POLICY_SCHEMA = "xrd.research-deployment-policy.v1"
#: OpenSSH namespace of the owner-signed standing policy (``<policy>.sig``).
POLICY_SIGNATURE_NAMESPACE = "xrd-research-deployment-policy"
#: OpenSSH namespace of pipeline-signed v2 deploy records (``<record>.sig``).
RECORD_SIGNATURE_NAMESPACE = "xrd-research-deploy-record"
#: Runner-profile variable naming the current standing policy file.
POLICY_ENV = "XRD_DEPLOY_POLICY"
#: The only environment a policy, a v2 record or a pipeline signer may name.
POLICY_ENVIRONMENT = "research-staging"
POLICY_MAX_LIFETIME_SECONDS = 90 * 24 * 3600
_POLICY_REQUIRED = frozenset({"schema", "policy_id", "issuer", "issued_at", "expires_at",
                              "environment", "pipeline_signers", "namespaces", "conditions"})
_POLICY_OPTIONAL = frozenset({"revoked_policy_sha256"})
_RECORD_FIELDS = frozenset({"schema", "basis", "policy_sha256", "environment", "model_uri",
                            "manifest_sha256", "namespace", "requested_by", "request_id",
                            "approval", "issued_at", "signer"})
_NAMESPACE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_RESEARCH_MODEL = re.compile(r"research\.([a-z0-9][a-z0-9-]{0,39})\.([A-Za-z0-9._-]+)")
_ED25519_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}")
_RFC3339_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z")


def _utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not _RFC3339_UTC.fullmatch(value):
        raise _not_authorized(f"{field} is not an RFC3339 UTC timestamp")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError:
        raise _not_authorized(f"{field} is not an RFC3339 UTC timestamp") from None


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _load_policy(policy: str | None) -> tuple[Path, bytes]:
    if not policy:
        raise _not_authorized(f"no standing deployment policy configured ({POLICY_ENV})")
    file = Path(policy)
    if not file.is_absolute() or not file.is_file():
        raise _not_authorized("standing policy is not an absolute path to a file")
    if not _owner_controlled(file):
        raise _not_authorized("standing policy is not owner-controlled "
                              "(file and parents must be root-owned, not group/world-writable)")
    try:
        return file, file.read_bytes()
    except OSError:
        raise _not_authorized("standing policy unreadable") from None


def _validate_policy(body: Any, now: datetime) -> dict[str, Any]:
    """Shape, environment and validity window of a signature-verified policy."""
    keys = set(body)
    if keys - _POLICY_REQUIRED - _POLICY_OPTIONAL:
        raise _not_authorized("policy has unknown fields: "
                              + ",".join(sorted(keys - _POLICY_REQUIRED - _POLICY_OPTIONAL)))
    if _POLICY_REQUIRED - keys:
        raise _not_authorized("policy is missing fields: " + ",".join(sorted(_POLICY_REQUIRED - keys)))
    if body["schema"] != POLICY_SCHEMA:
        raise _not_authorized("policy schema is not " + POLICY_SCHEMA)
    if not _nonempty_str(body["policy_id"]):
        raise _not_authorized("policy_id is empty")
    if body["environment"] != POLICY_ENVIRONMENT:
        raise _not_authorized(f"policy environment is not {POLICY_ENVIRONMENT}")
    issued, expires = _utc(body["issued_at"], "policy issued_at"), _utc(body["expires_at"],
                                                                         "policy expires_at")
    if expires <= issued:
        raise _not_authorized("policy expires_at is not after issued_at")
    if (expires - issued).total_seconds() > POLICY_MAX_LIFETIME_SECONDS:
        raise _not_authorized("policy lifetime exceeds 90 days")
    if now < issued:
        raise _not_authorized("policy is not yet valid")
    if now >= expires:
        raise _not_authorized("policy has expired")
    if body["conditions"] != {"qualification": "PASS", "completeness": "PASS"}:
        raise _not_authorized("policy conditions must be exactly qualification=PASS, completeness=PASS")
    signers = body["pipeline_signers"]
    if not isinstance(signers, list) or not signers:
        raise _not_authorized("policy pipeline_signers is empty")
    for signer in signers:
        if not isinstance(signer, dict) or set(signer) != {"principal", "public_key"}:
            raise _not_authorized("policy pipeline_signers entry has unknown or missing fields")
        if not isinstance(signer["principal"], str) or not _ISSUER.fullmatch(signer["principal"]):
            raise _not_authorized("policy pipeline_signers principal is invalid")
        if not isinstance(signer["public_key"], str) or not _ED25519_KEY.fullmatch(signer["public_key"]):
            raise _not_authorized("policy pipeline_signers public_key is not an ssh-ed25519 key")
    namespaces = body["namespaces"]
    if not isinstance(namespaces, list) or not namespaces:
        raise _not_authorized("policy namespaces is empty")
    seen: dict[str, dict[str, Any]] = {}
    for entry in namespaces:
        if not isinstance(entry, dict) or set(entry) != {"namespace", "members", "approval"}:
            raise _not_authorized("policy namespaces entry has unknown or missing fields")
        name = entry["namespace"]
        if not isinstance(name, str) or not _NAMESPACE.fullmatch(name):
            raise _not_authorized("policy namespace name is invalid")
        if name in seen:
            raise _not_authorized(f"policy namespace {name} is not unique")
        members = entry["members"]
        if not isinstance(members, list) or not members or not all(_nonempty_str(m) for m in members):
            raise _not_authorized(f"policy namespace {name} has no valid members")
        if entry["approval"] not in ("auto", "manual"):
            raise _not_authorized(f"policy namespace {name} approval is not auto|manual")
        seen[name] = entry
    revoked = body.get("revoked_policy_sha256", [])
    if not isinstance(revoked, list) or not all(isinstance(h, str) and _HEX64.fullmatch(h)
                                                for h in revoked):
        raise _not_authorized("policy revoked_policy_sha256 is not a list of sha256 digests")
    return seen


def _validate_record_shape(record: dict[str, Any]) -> None:
    keys = set(record)
    if keys - _RECORD_FIELDS:
        raise _not_authorized("deploy record has unknown fields: "
                              + ",".join(sorted(keys - _RECORD_FIELDS)))
    if _RECORD_FIELDS - keys:
        raise _not_authorized("deploy record is missing fields: "
                              + ",".join(sorted(_RECORD_FIELDS - keys)))
    if record["basis"] != "policy":
        raise _not_authorized("deploy record basis is not policy")
    for field in ("policy_sha256", "manifest_sha256", "request_id"):
        if not isinstance(record[field], str) or not _HEX64.fullmatch(record[field]):
            raise _not_authorized(f"deploy record {field} is not a sha256 hex digest")
    for field in ("model_uri", "namespace", "requested_by", "environment"):
        if not _nonempty_str(record[field]):
            raise _not_authorized(f"deploy record {field} is empty")
    if not isinstance(record["signer"], str) or not _ISSUER.fullmatch(record["signer"]):
        raise _not_authorized("deploy record signer is not a valid principal")
    _utc(record["issued_at"], "deploy record issued_at")
    approval = record["approval"]
    if not isinstance(approval, dict) or "mode" not in approval or set(approval) - {"mode", "approved_by"}:
        raise _not_authorized("deploy record approval has unknown or missing fields")
    if approval["mode"] not in ("auto", "manual"):
        raise _not_authorized("deploy record approval mode is not auto|manual")


def _verify_pipeline_signature(file: Path, record_bytes: bytes, record: dict[str, Any],
                               signers: list[dict[str, str]]) -> str:
    """Verify the record against an allowed-signers file built only from the
    verified policy's ``pipeline_signers`` (namespace-restricted)."""
    with tempfile.TemporaryDirectory(prefix="xrd-pipeline-signers-") as tmp:
        allowed = Path(tmp) / "allowed_signers"
        allowed.write_text("".join(
            f'{s["principal"]} namespaces="{RECORD_SIGNATURE_NAMESPACE}" {s["public_key"]}\n'
            for s in signers), encoding="utf-8")
        signature = file.with_name(file.name + ".sig")
        if not signature.is_file():
            raise _not_authorized("deploy record is not signed by a pipeline signer")
        try:
            return verify_owner_signature(record_bytes, signature, issuer=record["signer"],
                                          allowed_signers=allowed,
                                          namespace=RECORD_SIGNATURE_NAMESPACE)
        except StageBlocked:
            raise _not_authorized("deploy record signature invalid for policy pipeline_signers "
                                  "and record signer") from None


def _check_authorization_v2(file: Path, record_bytes: bytes, record: dict[str, Any], *,
                            model_uri: str, manifest_sha256: str, environment: str,
                            allowed_signers: str | None, policy: str | None,
                            now: datetime | None) -> dict[str, Any]:
    """``xrd.deployment-authorization.v2`` gate: a pipeline-signed record
    derived from the owner-signed standing policy named by the runner
    (``XRD_DEPLOY_POLICY``).  research-staging only; every failure BLOCKS
    with ``DEPLOYMENT_NOT_AUTHORIZED``."""
    now = now or datetime.now(UTC)
    if environment != POLICY_ENVIRONMENT:
        raise _not_authorized(f"v2 authorization is restricted to {POLICY_ENVIRONMENT}")
    # 1. record shape
    _validate_record_shape(record)
    # 2. owner-controlled policy, signed by its issuer under the owner anchor
    policy_file, policy_bytes = _load_policy(policy)
    try:
        body = json.loads(policy_bytes)
    except ValueError:
        raise _not_authorized("standing policy unreadable") from None
    if not isinstance(body, dict) or not isinstance(body.get("issuer"), str):
        raise _not_authorized("standing policy has no issuer")
    anchor = _load_trust_anchor(allowed_signers)
    try:
        policy_fingerprint = verify_owner_signature(
            policy_bytes, policy_file.with_name(policy_file.name + ".sig"), issuer=body["issuer"],
            allowed_signers=anchor, namespace=POLICY_SIGNATURE_NAMESPACE)
    except StageBlocked:
        raise _not_authorized("standing policy signature invalid for the owner anchor "
                              "and policy issuer") from None
    # 3. validity, lifetime, environment (and shape)
    namespaces = _validate_policy(body, now)
    # 4. revocation: only the current policy bytes are honoured
    policy_sha256 = hashlib.sha256(policy_bytes).hexdigest()
    if record["policy_sha256"] != policy_sha256:
        raise _not_authorized("deploy record policy_sha256 does not match the current policy "
                              "(superseded or revoked)")
    if policy_sha256 in body.get("revoked_policy_sha256", []):
        raise _not_authorized("current policy is listed in revoked_policy_sha256")
    # 5. pipeline signature
    record_fingerprint = _verify_pipeline_signature(file, record_bytes, record,
                                                    body["pipeline_signers"])
    # 6. environment
    if record["environment"] != POLICY_ENVIRONMENT or record["environment"] != environment:
        raise _not_authorized("deploy record environment is not the research-staging deploy target")
    # 7. namespace and membership
    name = model_uri[len("models:/"):].rsplit("/", 1)[0] if model_uri.startswith("models:/") else ""
    parsed = _RESEARCH_MODEL.fullmatch(name)
    if parsed is None:
        raise _not_authorized("model name is in no research namespace (research.<ns>.<name>)")
    if parsed.group(1) != record["namespace"]:
        raise _not_authorized("model name is outside the record namespace")
    scope = namespaces.get(record["namespace"])
    if scope is None:
        raise _not_authorized("namespace is not authorized by the policy")
    if record["requested_by"] not in scope["members"]:
        raise _not_authorized("requested_by is not a member of the namespace")
    # 8. approval mode
    approval = record["approval"]
    if approval["mode"] != scope["approval"]:
        raise _not_authorized("approval mode does not match the namespace policy")
    approved_by = approval.get("approved_by")
    if approval["mode"] == "manual" and not _nonempty_str(approved_by):
        raise _not_authorized("manual approval has no approved_by")
    if approval["mode"] == "auto" and approved_by is not None:
        raise _not_authorized("automatic approval must not carry approved_by")
    # 9. release identity
    if record["manifest_sha256"] != manifest_sha256:
        raise _not_authorized("deploy record manifest_sha256 does not match the release digest")
    if record["model_uri"] != model_uri:
        raise _not_authorized("deploy record model_uri does not match the release model")
    return {"schema": AUTHORIZATION_SCHEMA_V2, "basis": "policy",
            "authorization_sha256": hashlib.sha256(record_bytes).hexdigest(),
            "environment": environment,
            "policy_id": body["policy_id"], "policy_sha256": policy_sha256,
            "policy_issuer": body["issuer"], "policy_signer_key_fingerprint": policy_fingerprint,
            "policy_signature_namespace": POLICY_SIGNATURE_NAMESPACE,
            "namespace": record["namespace"], "requested_by": record["requested_by"],
            "request_id": record["request_id"],
            "approval": {"mode": approval["mode"], "approved_by": approved_by},
            "signer": record["signer"], "signer_key_fingerprint": record_fingerprint,
            "signature_namespace": RECORD_SIGNATURE_NAMESPACE}


def _refuse_digest_conflict(root: Path, model_id: str, version: str, manifest_sha256: str) -> None:
    """10. A different release digest for an already-deployed model version is
    refused (same digest stays the existing idempotent no-op)."""
    for path in sorted((root / "receipts").glob("*.json")):
        body = read_json(path)
        model = body.get("model") or {}
        if (model.get("registered_name") == model_id and str(model.get("version")) == version
                and body.get("manifest_sha256") != manifest_sha256):
            raise _not_authorized("a different release digest is already deployed for this "
                                  "model version")


def deploy_stage(ctx: RunContext, *, namespace: str = NAMESPACE,
                 authorization: str | None = None) -> dict[str, Any]:
    if namespace != NAMESPACE:
        raise StageBlocked("DEPLOY_NAMESPACE_FORBIDDEN", namespace)
    resolve = ctx.load_stage_report("resolve")
    resolved = read_json(ctx.from_store_key(resolve["outputs"]["resolved"]))
    ctx.labels = list(resolved["labels"])
    _labels_ok(ctx.labels)
    publish = ctx.load_stage_report("publish")
    ctx.release_id, ctx.manifest_sha256 = publish["release_id"], publish["manifest_sha256"]
    # Gate first: nothing is written under the deploy root without a match.
    authz = check_authorization(authorization, model_uri=resolved["model_uri"],
                                manifest_sha256=publish["manifest_sha256"], environment=namespace,
                                allowed_signers=ctx.env.get(ALLOWED_SIGNERS_ENV),
                                policy=ctx.env.get(POLICY_ENV))
    _check_research_catalog_uri(ctx)  # fail before anything is written, as before
    root = _ns_root(ctx, namespace)
    if authz.get("schema") == AUTHORIZATION_SCHEMA_V2:
        _refuse_digest_conflict(root, resolved["registered_name"], str(resolved["version"]),
                                publish["manifest_sha256"])
    worker = ctx.load_stage_report("worker-validate")
    ctx.release_id, ctx.manifest_sha256 = publish["release_id"], publish["manifest_sha256"]
    release = ctx.from_store_key(publish["outputs"]["release"])
    runtime = read_json(release / "configs" / "runtime.json")
    # keep the GRS next to the published entry (synthetic, non-sensitive) for smoke/rollback
    grs_dir = release.parent / "grs"
    if not (grs_dir / "grs.json").is_file():
        grs_dir.mkdir(exist_ok=True)
        shutil.copyfile(ctx.from_store_key(resolved["records"]["grs"]), grs_dir / "grs.json")
    model_id = resolved["registered_name"]
    journal = _journal(root, model_id)
    _verify_chain(journal)
    previous = journal.active()
    previous_receipt = None
    if previous and previous.get("executable"):
        previous_receipt = _find_receipt(root, previous["release_manifest_sha256"], model_id)["receipt_sha256"]
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "namespace": namespace,
        "authorization": authz,
        "deployment_state": DEPLOYMENT_STATE,
        "lifecycle_state": LIFECYCLE_STATE,
        "release_id": publish["release_id"],
        "manifest_sha256": publish["manifest_sha256"],
        "model": {"registered_name": model_id, "version": resolved["version"],
                  "model_uri": resolved["model_uri"], "artifact_sha256": resolved["artifact"]["sha256"]},
        "contract_id": resolved["output_contract"]["contract_id"],
        "workflow_id": runtime["feature_vector"]["workflow_id"],
        "grs_block_id": resolved["grs"]["block_id"],
        "tolerance": resolved["output_contract"]["tolerance_effective"],
        "labels": list(ctx.labels),
        "publication_receipt_sha256": publish["results"]["publication_receipt_sha256"],
        "worker_image_id": worker["results"]["image"]["image_id"],
        "stage_reports": {s: ctx.report_sha256(s) for s in
                          ("resolve", "build", "onnx", "qualify", "worker-validate", "publish")},
        "previous_receipt_sha256": previous_receipt,
        "pipeline_run_id": ctx.run_id,
        "runner_id": ctx.env.get("XRD_RUNNER_ID"),
        "workflow_run_id": ctx.env.get("XRD_WORKFLOW_RUN_ID"),
        "clinical_use": "NOT_AUTHORIZED",
        "activation": "NOT_ACTIVATED (research-staging pointer only)",
        "deployed_utc": utc_now(),
    }
    receipt["receipt_sha256"] = _receipt_sha(receipt)
    record = _attribution_record(receipt)
    try:
        verify_release_dir(record, str(release))
        if previous and previous.get("executable") and previous["release_manifest_sha256"] == receipt[
            "manifest_sha256"
        ]:
            entry = None  # pointer already on this release (idempotent)
        else:
            write_json(root / "receipts" / f"{receipt['receipt_sha256']}.json", receipt)
            entry = journal.attribute(record, release_dir=str(release),
                                      reason=f"deploy {ctx.run_id}")
    except AttributionRejected as exc:
        raise StageBlocked("DEPLOY_STATE_FORBIDDEN" if "STATE" in exc.reason or "STATUS" in exc.reason
                           else "DEPLOY_VERIFY_FAILED", exc.reason) from None
    if entry is None:
        receipt = _find_receipt(root, receipt["manifest_sha256"], model_id)
    catalog = rebuild_catalog(ctx, root)
    listed = [m for m in catalog["models"] if m["model_id"] == model_id]
    checks = {
        "catalog_pointer_is_release": bool(listed)
        and listed[0]["runtime_release"]["manifest_sha256"] == receipt["manifest_sha256"],
        "state_not_active": listed and listed[0]["deployment_state"] not in FORBIDDEN_STATES
        and listed[0]["lifecycle_state"] == LIFECYCLE_STATE,
        "labels_propagated": bool(listed) and listed[0]["labels"] == receipt["labels"],
    }
    payload = {
        "outputs": {"receipt": f"deploy:{namespace}/receipts/{receipt['receipt_sha256']}.json"},
        "results": {
            "namespace": namespace,
            "receipt_sha256": receipt["receipt_sha256"],
            "previous_receipt_sha256": receipt["previous_receipt_sha256"],
            "journal_entries": _verify_chain(journal),
            "journal_entry_sha256": entry["entry_sha256"] if entry else None,
            "catalog_models": [[m["model_id"], m["model_version"]] for m in catalog["models"]],
            "deployment_state": DEPLOYMENT_STATE,
            "lifecycle_state": LIFECYCLE_STATE,
            "checks": checks,
        },
    }
    if not all(checks.values()):
        payload["results"]["pointer_reverted"] = _revert_unverified(ctx, root, receipt)
        raise StageFailed("DEPLOY_VERIFY_FAILED",
                          ",".join(k for k, v in checks.items() if not v), payload=payload)
    # The research catalog is mirrored only after deploy-verify succeeds (deploy_verify_stage).
    payload["results"]["research_catalog"] = {"status": "awaiting_verification"}
    return payload


def _check_research_catalog_uri(ctx: RunContext) -> None:
    from bremen.release_pipeline.research_catalog import _bucket_prefix

    uri = ctx.env.get("XRD_RESEARCH_CATALOG_URI")
    if uri:
        _bucket_prefix(uri)


def _revert_unverified(ctx: RunContext, root: Path, receipt: dict[str, Any]) -> str | None:
    """A release whose deployment failed verification must not stay the model's catalog pointer.

    Appends (never rewrites) a journal transition back to the receipt's previous release, or to no
    executable release, and regenerates the catalog. Returns the action, or None if the pointer is
    not on this release."""
    model_id = receipt["model"]["registered_name"]
    journal = _journal(root, model_id)
    _verify_chain(journal)
    active = journal.active()
    if not active or not active.get("executable") or active["release_manifest_sha256"] != receipt["manifest_sha256"]:
        return None
    previous = receipt.get("previous_receipt_sha256")
    target = read_json(root / "receipts" / f"{previous}.json") if previous and (
        root / "receipts" / f"{previous}.json").is_file() else None
    seq = None
    if target is not None:
        seq = next((e["seq"] for e in reversed(journal.entries())
                    if e["attribution"].get("executable")
                    and e["attribution"].get("release_manifest_sha256") == target["manifest_sha256"]), None)
    if seq is not None:
        journal.rollback(seq, release_dir=str(_published_dir(ctx, target)),
                         reason=f"deployment verification failed {ctx.run_id}")
        action = "ROLLBACK_TO_PREVIOUS"
    else:
        journal.deactivate(_attribution_record(receipt, executable=False),
                           reason=f"deployment verification failed {ctx.run_id}")
        action = "ROLLBACK_TO_NONE"
    _verify_chain(journal)
    rebuild_catalog(ctx, root)
    return action


def deploy_verify_stage(ctx: RunContext, *, namespace: str = NAMESPACE) -> dict[str, Any]:
    """Discovery -> installation -> authorized golden inference -> attribution.

    Runs in the Worker image (``--network none``) against the live
    research-staging catalog; requires the ``deploy`` stage.
    """
    root = _ns_root(ctx, namespace)
    resolve = ctx.load_stage_report("resolve")
    ctx.labels = list(read_json(ctx.from_store_key(resolve["outputs"]["resolved"]))["labels"])
    deploy = ctx.load_stage_report("deploy")
    worker = ctx.load_stage_report("worker-validate")
    ctx.release_id, ctx.manifest_sha256 = deploy["release_id"], deploy["manifest_sha256"]
    receipt = read_json(root / "receipts" / f"{deploy['results']['receipt_sha256']}.json")
    if _receipt_sha(receipt) != receipt["receipt_sha256"]:
        raise StageFailed("JOURNAL_CORRUPT", "receipt hash")
    # Verify the catalog view as the journals, receipts and manifests define it now (a repeated
    # verification after a skipped, already-succeeded deploy must not reuse a stale catalog file).
    rebuild_catalog(ctx, root)
    try:
        smoke = _smoke(ctx, root, receipt, image=worker["results"]["image"]["image_id"],
                       platform=worker["results"]["image"]["platform"],
                       workdir=ctx.stage_dir("deploy-verify") / "smoke")
    except Exception:
        _revert_unverified(ctx, root, receipt)  # verification did not complete: never leave it active
        raise
    write_json(ctx.stage_dir("deploy-verify") / "DEPLOY_SMOKE.json", smoke["raw"])
    payload = {
        "outputs": {"smoke": ctx.store_key(ctx.stage_dir("deploy-verify") / "DEPLOY_SMOKE.json")},
        "results": {"namespace": namespace, "receipt_sha256": receipt["receipt_sha256"],
                    "checks": smoke["checks"], "attribution": smoke["attribution"],
                    "discovery": smoke["discovery"], "install_seconds": smoke["install_seconds"],
                    "worker_image_id": worker["results"]["image"]["image_id"]},
        "counts": {"golden": smoke["golden"]},
    }
    if not all(smoke["checks"].values()):
        payload["results"]["pointer_reverted"] = _revert_unverified(ctx, root, receipt)
        raise StageFailed("DEPLOY_VERIFY_FAILED",
                          ",".join(k for k, v in smoke["checks"].items() if not v), payload=payload)
    # verified: only now may the namespace be mirrored into the research catalog
    payload["results"]["research_catalog"] = _sync_research(ctx, read_json(root / "catalog.json"))
    return payload


# ---------------------------------------------------------------------------
# Stage 10 — rollback / restore
# ---------------------------------------------------------------------------


def rollback_stage(
    ctx: RunContext, *, model_id: str, to: str = "previous", namespace: str = NAMESPACE,
    restore: str | None = None, smoke: bool = False, image: str | None = None,
) -> dict[str, Any]:
    root = _ns_root(ctx, namespace)
    journal = _journal(root, model_id)
    entries_before = _verify_chain(journal)
    active = journal.active()
    if active is None:
        raise StageBlocked("ROLLBACK_NO_TARGET", "no deployment journal for model")
    current = (_find_receipt(root, active["release_manifest_sha256"], model_id)
               if active.get("executable") else None)
    entries = journal.entries()
    target_receipt: dict[str, Any] | None = None
    if restore:
        path = root / "receipts" / f"{restore}.json"
        if not path.is_file():
            raise StageBlocked("ROLLBACK_NO_TARGET", "receipt")
        target_receipt = read_json(path)
        seq = next((e["seq"] for e in reversed(entries)
                    if e["attribution"].get("release_manifest_sha256") == target_receipt["manifest_sha256"]),
                   None)
        if seq is None:
            raise StageBlocked("ROLLBACK_NO_TARGET", "receipt never deployed")
        release = _published_dir(ctx, target_receipt)
        action = "RESTORE"
        entry = journal.restore(seq, release_dir=str(release), reason=f"restore {ctx.run_id}")
    else:
        if to == "none" or (to == "previous" and current and not current.get("previous_receipt_sha256")):
            base = current
            if base is None:
                raise StageBlocked("ROLLBACK_NO_TARGET", "already at none")
            action = "ROLLBACK_TO_NONE"
            entry = journal.deactivate(_attribution_record(base, executable=False),
                                       reason=f"rollback to none {ctx.run_id}")
        else:
            wanted = current["previous_receipt_sha256"] if to == "previous" else to
            path = root / "receipts" / f"{wanted}.json"
            if not wanted or not path.is_file():
                raise StageBlocked("ROLLBACK_NO_TARGET", "previous receipt")
            target_receipt = read_json(path)
            seq = next((e["seq"] for e in reversed(entries)
                        if e["attribution"].get("release_manifest_sha256")
                        == target_receipt["manifest_sha256"]), None)
            if seq is None:
                raise StageBlocked("ROLLBACK_NO_TARGET", "target never deployed")
            action = "ROLLBACK"
            entry = journal.rollback(seq, release_dir=str(_published_dir(ctx, target_receipt)),
                                     reason=f"rollback {ctx.run_id}")
    entries_after = _verify_chain(journal)
    catalog = rebuild_catalog(ctx, root)
    listed = [m for m in catalog["models"] if m["model_id"] == model_id]
    ref = target_receipt or current
    if ref:
        ctx.model_uri = ref["model"]["model_uri"]
        ctx.labels = list(ref["labels"])
    checks = {
        "chain_verified": entries_after == entries_before + 1,
        "history_preserved": [e["entry_sha256"] for e in journal.entries()[:entries_before]]
        == [e["entry_sha256"] for e in entries],
        "pointer_matches_target": (
            (not listed) if target_receipt is None
            else bool(listed) and listed[0]["runtime_release"]["manifest_sha256"]
            == target_receipt["manifest_sha256"]
        ),
    }
    if target_receipt is not None:
        ctx.release_id, ctx.manifest_sha256 = target_receipt["release_id"], target_receipt["manifest_sha256"]
        try:
            verify_release_dir(_attribution_record(target_receipt), str(_published_dir(ctx, target_receipt)))
            checks["target_release_verified"] = True
        except AttributionRejected:
            checks["target_release_verified"] = False
    else:
        try:
            journal.executable_release()
            checks["no_executable_release"] = False
        except AttributionRejected:
            checks["no_executable_release"] = True
    golden = None
    if smoke and target_receipt is not None and image:
        result = _smoke(ctx, root, target_receipt, image=image, platform="linux/amd64",
                        workdir=ctx.stage_dir("rollback") / "smoke")
        checks.update({f"smoke_{k}": v for k, v in result["checks"].items()})
        golden = result["golden"]
    payload = {
        "results": {"action": action, "namespace": namespace, "model_id": model_id,
                    "from_receipt_sha256": current["receipt_sha256"] if current else None,
                    "to_receipt_sha256": target_receipt["receipt_sha256"] if target_receipt else None,
                    "journal_entry_sha256": entry["entry_sha256"],
                    "journal_entries": entries_after, "checks": checks},
    }
    if golden:
        payload["counts"] = {"golden": golden}
    if not all(checks.values()):
        raise StageFailed("ROLLBACK_VERIFY_FAILED",
                          ",".join(k for k, v in checks.items() if not v), payload=payload)
    payload["results"]["research_catalog"] = _sync_research(ctx, catalog)
    return payload
