"""Production promotion (MLOPS-MODEL-LIFECYCLE-02, design rev 3 step L2): verify and project.

Input: ``xrd.production-promotion-record.v1`` records signed by the release controller's promotion key
(namespace ``xrd-production-promotion``) for releases already in the private publication store.

Bremen verifies each record INDEPENDENTLY of the controller (:func:`verify_record`) against its own
root-owned trust anchor (``allowed_signers`` restricted to the promotion namespace), then projects the
active set into a production catalog prefix:

- release objects are NEVER copied or written. A release manifest names its objects by absolute ``s3_key``
  and the manifest bytes are the release identity (content-addressed), so a copy under another prefix would
  be a different release. Every object must already exist at its key with the manifest's sha256 (read-only
  check); production reads the exact qualified bytes the research deployment read.
- the exact verified manifest bytes are written once at ``<prefix>xrd-releases/<release_id>/manifest.json``
  (the release cache requires the manifest key beneath its own catalog prefix);
- the record and its signature are written once at ``<prefix>xrd-promotions/<record_sha256>.json[.sig]``;
- one pointer per promoted model at ``<prefix>xrd-<model_id>/manifest.json`` carries ``runtime_release`` and
  the additive ``promotion`` extension ``{record_key, record_sha256, intended_use, expires_at}``;
- pointers this projection owns (schema ``xrd.production-catalog-pointer.v1``) whose record is no longer active
  (disabled, expired, revoked, superseded) are retired. Nothing else is ever deleted.

Every write is write-once (``If-None-Match: *``) except the mutable pointer. Destination-independent: the
catalog URI is configuration. Admission at runtime uses :func:`admit_pointer` (same checks, plus the binding
between pointer and record); where promoted models run is an owner decision and is not wired here.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import sha256_file
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from bremen.release_pipeline.research_catalog import (
    SSE,
    _bucket_prefix,
    _existing_sha,
    _put_once,
    _sha,
)

RECORD_SCHEMA = "xrd.production-promotion-record.v1"
RECORD_NAMESPACE = "xrd-production-promotion"
POINTER_SCHEMA = "xrd.production-catalog-pointer.v1"
POINTER_ARTIFACT_TYPE = "xrd.runtime_release"
RELEASES_DIR, RECORDS_DIR, POINTER_PREFIX = "xrd-releases", "xrd-promotions", "xrd-"
GATES = tuple(f"P{i}" for i in range(1, 11))
# Tiers: the production tier admits only empirical releases under the production namespace. The engineering
# tier exists only to test the serving infrastructure with a synthetic fixture: its own namespace, its own
# trust anchor, its own catalog, SYNTHETIC only, labelled ENGINEERING_TEST_ONLY. Neither tier accepts the
# other's records (namespace, environment and data origin all differ).
PRODUCTION, ENGINEERING = "production", "engineering"
TIERS = {
    PRODUCTION: {"namespace": RECORD_NAMESPACE, "environment": "production", "data_origin": "EMPIRICAL"},
    ENGINEERING: {"namespace": "xrd-production-promotion-engineering", "environment": "engineering",
                  "data_origin": "SYNTHETIC"},
}
MAX_RECORD_BYTES = 65536
HEX64 = re.compile(r"^[0-9a-f]{64}$")
TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
PRINCIPAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._+-]{0,127}$")
RECORD_FIELDS = {"schema", "environment", "record_id", "promoted_by", "authentication", "model_permission",
                 "author", "model", "model_uri", "version", "release_id", "manifest_sha256", "toc_sha256",
                 "data_origin", "intended_use", "evidence", "research_receipt_sha256", "clinical_authorization",
                 "policy_id", "policy_sha256", "gates", "supersedes", "issued_at", "expires_at", "signer"}


def _ts(value: Any) -> datetime:
    if not isinstance(value, str) or not TS.fullmatch(value):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "timestamp")
    return datetime.fromisoformat(value)


VERIFIER_PATH = "/usr/bin:/bin"


def ssh_verify(data: bytes, sig: bytes, *, allowed_signers: str, principal: str, namespace: str) -> bool:
    """``ssh-keygen -Y verify``. A missing or hung verifier refuses (fail closed) with a structured code."""
    keygen = shutil.which("ssh-keygen", path=VERIFIER_PATH)
    if keygen is None:
        raise StageBlocked("PROMOTION_VERIFIER_UNAVAILABLE", "ssh-keygen unavailable: record signature not verified")
    with tempfile.TemporaryDirectory(prefix="bremen-promo-verify-") as d:
        sp = Path(d) / "record.sig"
        sp.write_bytes(sig)
        try:
            proc = subprocess.run([keygen, "-Y", "verify", "-f", allowed_signers, "-I", principal,
                                   "-n", namespace, "-s", str(sp)], input=data, capture_output=True, timeout=30,
                                  env={"PATH": VERIFIER_PATH}, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StageBlocked("PROMOTION_VERIFIER_UNAVAILABLE", type(exc).__name__) from None
        return proc.returncode == 0


def _tier(tier: str) -> dict[str, str]:
    if tier not in TIERS:
        raise StageBlocked("PROMOTION_RECORD_INVALID", "unknown tier")
    return TIERS[tier]


# Tolerated forward skew of the signing controller's clock, applied ONLY to issued_at (not-before).
# Expiry, revocation, signature and disable checks are never relaxed. Hosts must run standard NTP.
ISSUED_AT_SKEW = timedelta(seconds=5)


def verify_record(data: bytes, sig: bytes, *, allowed_signers: Path, now: datetime | None = None,
                  revoked: Iterable[str] = (), verify: Callable[..., bool] = ssh_verify,
                  tier: str = PRODUCTION) -> dict[str, Any]:
    """The record, or StageBlocked(PROMOTION_RECORD_INVALID / _UNTRUSTED / _EXPIRED / _REVOKED)."""
    if not data or len(data) > MAX_RECORD_BYTES or not sig:
        raise StageBlocked("PROMOTION_RECORD_INVALID", "record or signature missing")
    try:
        rec = json.loads(data)
    except ValueError:
        raise StageBlocked("PROMOTION_RECORD_INVALID", "not JSON") from None
    if not isinstance(rec, dict) or set(rec) != RECORD_FIELDS:
        raise StageBlocked("PROMOTION_RECORD_INVALID", "fields")
    t = _tier(tier)
    if rec["schema"] != RECORD_SCHEMA or rec["environment"] != t["environment"]:
        raise StageBlocked("PROMOTION_RECORD_INVALID", "schema or environment")
    if not PRINCIPAL.fullmatch(str(rec["signer"])) or not PRINCIPAL.fullmatch(str(rec["promoted_by"])):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "principal")
    if not all(HEX64.fullmatch(str(rec[k])) for k in ("manifest_sha256", "toc_sha256", "policy_sha256",
                                                      "research_receipt_sha256")):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "digest")
    if rec["data_origin"] != t["data_origin"]:
        raise StageBlocked("PROMOTION_RECORD_INVALID", f"this tier admits only {t['data_origin']} releases")
    if [g.get("id") for g in rec["gates"]] != list(GATES) or any(g.get("result") != "PASS" for g in rec["gates"]):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "every gate P1-P10 must have passed")
    if rec["model_uri"] != f"models:/{rec['model']}/{rec['version']}":
        raise StageBlocked("PROMOTION_RECORD_INVALID", "model identity")
    if not verify(data, sig, allowed_signers=str(allowed_signers), principal=rec["signer"], namespace=t["namespace"]):
        raise StageBlocked("PROMOTION_RECORD_UNTRUSTED", "signature does not verify against Bremen's promotion anchor")
    sha = hashlib.sha256(data).hexdigest()
    if sha in set(revoked):
        raise StageBlocked("PROMOTION_RECORD_REVOKED", sha[:16])
    issued, expires = _ts(rec["issued_at"]), _ts(rec["expires_at"])
    now = now or datetime.now(UTC)
    if now < issued - ISSUED_AT_SKEW:  # signer clock ahead beyond tolerance: not yet valid, never "expired"
        raise StageBlocked("PROMOTION_RECORD_NOT_YET_VALID", rec["issued_at"])
    if now >= expires:
        raise StageBlocked("PROMOTION_RECORD_EXPIRED", rec["expires_at"])
    return {**rec, "_sha256": sha, "_tier": tier}


def _release(store: Path, rec: dict[str, Any]) -> tuple[dict[str, Any], bytes, Path]:
    release_dir = store / "releases" / rec["manifest_sha256"] / rec["release_id"]
    try:
        raw = (release_dir / "manifest.json").read_bytes()
    except OSError:
        raise StageBlocked("PROMOTED_RELEASE_MISSING", rec["release_id"][:80]) from None
    if _sha(raw) != rec["manifest_sha256"]:
        raise StageFailed("PROMOTED_RELEASE_MISMATCH", "manifest digest")
    manifest = json.loads(raw)
    m = manifest.get("model") or {}
    if (m.get("model_id") != rec["model"] or str(m.get("model_version")) != str(rec["version"])
            or manifest.get("release_id") != rec["release_id"]):
        raise StageFailed("PROMOTED_RELEASE_MISMATCH", "release identity differs from the record")
    for entry in list(manifest["files"]) + list(manifest["golden_tests"]):
        rel = entry["relative_path"]
        if rel.startswith("/") or ".." in rel.split("/") or sha256_file(release_dir / rel) != entry["sha256"]:
            raise StageFailed("PROMOTED_RELEASE_MISMATCH", rel[:80])
        if rel == "provenance/training_output_contract.json" and entry["sha256"] != rec["toc_sha256"]:
            raise StageFailed("PROMOTED_RELEASE_MISMATCH", "training-output contract differs from the record")
    return manifest, raw, release_dir


RUNTIME_CONFIG = "configs/runtime.json"


def readiness(manifest: dict[str, Any], release_dir: Path, pointer: dict[str, Any]) -> None:
    """Pre-activation readiness, before the pointer may switch (StageFailed PROMOTED_RELEASE_NOT_READY).

    - the pointer passes Bremen's own discovery validation for the research workflow (it will be served);
    - the release declares its runtime contract (``configs/runtime.json``, role ``config``) with a
      ``feature_vector`` block and a numeric threshold: what the serving API reads to accept input and to
      report a result. Without it the model would be listed but UNAVAILABLE.
    The serving host adds its own readiness (install, compatibility, golden tests) before it serves."""
    from bremen.platform.models.discovery import _validate_discovery_fields
    from bremen.platform.models.research import RESEARCH_WORKFLOW_IDS

    try:
        _validate_discovery_fields(dict(pointer), allowed_workflow_ids=RESEARCH_WORKFLOW_IDS,
                                   require_runtime_release=True)
    except ValueError as exc:
        raise StageFailed("PROMOTED_RELEASE_NOT_READY", f"pointer: {str(exc)[:100]}") from None
    if not any(f.get("relative_path") == RUNTIME_CONFIG and f.get("role") == "config" for f in manifest["files"]):
        raise StageFailed("PROMOTED_RELEASE_NOT_READY", "release declares no runtime contract")
    try:
        fv = json.loads((release_dir / RUNTIME_CONFIG).read_text(encoding="utf-8")).get("feature_vector")
    except (OSError, ValueError, AttributeError):
        fv = None
    threshold = fv.get("threshold") if isinstance(fv, dict) else None
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise StageFailed("PROMOTED_RELEASE_NOT_READY", "runtime contract has no feature_vector threshold")


def pointer_for(rec: dict[str, Any], manifest: dict[str, Any], prefix: str) -> tuple[str, dict[str, Any]]:
    model_id = manifest["model"]["model_id"]
    if model_id in (RELEASES_DIR, RECORDS_DIR):
        raise StageBlocked("PRODUCTION_POINTER_INVALID", "reserved name")
    pointer = {
        "schema_version": POINTER_SCHEMA,
        "model_id": model_id,
        "display_name": model_id[:80],
        "workflow_id": manifest["model"]["workflow_id"],
        "model_version": str(manifest["model"]["model_version"]),
        "artifact_type": POINTER_ARTIFACT_TYPE,
        "feature_schema_version": "v0.1",
        "clinical_stage": ("engineering test only" if rec["_tier"] == ENGINEERING
                           else rec["intended_use"].replace("_", " ").lower()),
        "research_labels": ["ENGINEERING_TEST_ONLY"] if rec["_tier"] == ENGINEERING else [],
        "runtime_release": {"schema_version": "bremen.inference-release.v1", "release_id": rec["release_id"],
                            "manifest_key": f"{prefix}{RELEASES_DIR}/{rec['release_id']}/manifest.json",
                            "manifest_sha256": rec["manifest_sha256"]},
        "promotion": {"record_key": f"{prefix}{RECORDS_DIR}/{rec['_sha256']}.json",
                      "record_sha256": rec["_sha256"], "intended_use": rec["intended_use"],
                      "expires_at": rec["expires_at"], "tier": rec["_tier"], "promoted_by": rec["promoted_by"],
                      "issued_at": rec["issued_at"]},
    }
    return f"{prefix}{POINTER_PREFIX}{model_id}/manifest.json", pointer


EVENT_SCHEMA = "xrd.production-switch-event.v1"
EVENTS_DIR = f"{RECORDS_DIR}/events"


def _missing(exc: BaseException) -> bool:
    code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound") or isinstance(exc, KeyError)


def _precondition(exc: BaseException) -> bool:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", "")) in ("PreconditionFailed", "412")


def _read_pointer(s3: Any, bucket: str, key: str) -> tuple[str | None, dict[str, Any] | None]:
    """(ETag, pointer) of the live pointer, or (None, None) when there is none.

    Existence comes from a prefix-scoped listing, not from a 404: the catalog role has ``ListBucket`` only
    under its own ``xrd-`` prefix, and S3 answers a read of an absent key with 403 unless the caller may list
    it. A pointer created between the listing and the switch is caught by the ``If-None-Match`` CAS."""
    try:
        listing = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=2)
    except Exception:  # noqa: BLE001 - boto3 raises ClientError subclasses
        raise StageFailed("PRODUCTION_CATALOG_UNAVAILABLE", "list_objects_v2") from None
    if not any(o.get("Key") == key for o in listing.get("Contents", [])):
        return None, None
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - boto3 raises ClientError subclasses
        if _missing(exc):
            return None, None
        raise StageFailed("PRODUCTION_CATALOG_UNAVAILABLE", "get_object") from None
    try:
        return obj.get("ETag"), json.loads(obj["Body"].read())
    except ValueError:
        raise StageBlocked("PRODUCTION_POINTER_INVALID", "live pointer is not JSON") from None


def _identity(pointer: dict[str, Any] | None) -> dict[str, Any] | None:
    if not pointer:
        return None
    rr, promo = pointer.get("runtime_release") or {}, pointer.get("promotion") or {}
    return {"model_version": pointer.get("model_version"), "release_id": rr.get("release_id"),
            "manifest_sha256": rr.get("manifest_sha256"), "record_sha256": promo.get("record_sha256")}


def _event(s3: Any, bucket: str, prefix: str, *, model: str, outcome: str, actor: str | None,
           previous: dict[str, Any] | None, new: dict[str, Any] | None, at: datetime,
           summary: dict[str, list[str]]) -> None:
    """Immutable audit event (write-once): who, previous and new identity with digests, outcome."""
    body = (json.dumps({"schema": EVENT_SCHEMA, "model": model, "outcome": outcome, "actor": actor, "at": _fmt(at),
                        "previous": previous, "new": new}, indent=2, sort_keys=True) + "\n").encode()
    tag = (new or previous or {}).get("record_sha256") or "none"
    key = f"{prefix}{EVENTS_DIR}/{at.strftime('%Y%m%dT%H%M%SZ')}-{outcome.lower()}-{tag[:16]}-{_sha(body)[:12]}.json"
    _put_once(s3, bucket, key, body, summary)
    summary["events"].append(key)


def _fmt(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kind(previous: dict[str, Any] | None, version: str) -> str:
    if previous is None:
        return "PROMOTED"
    old = str(previous.get("model_version") or "")
    return "ROLLED_BACK" if old.isdigit() and version.isdigit() and int(version) < int(old) else "REPLACED"


def sync_production_catalog(*, records: list[dict[str, str]], store: Path, catalog_uri: str, allowed_signers: Path,
                            s3_client: Any, revoked: Iterable[str] = (), now: datetime | None = None,
                            verify: Callable[..., bool] = ssh_verify, tier: str = PRODUCTION) -> dict[str, Any]:
    """Project the ACTIVE records (``[{record_path, signature_path}]``) into the production catalog prefix.

    Atomic version replacement within one logical model identity (one stable pointer key per model):

    1. Verify EVERYTHING first, writing nothing: every record (signature, gates, validity, revocation), its
       release in the private store, and every release object at its manifest ``s3_key`` (read-only). The live
       pointer keeps serving the previous version throughout; a failure leaves production untouched.
    2. Write the immutable, non-discoverable copies (manifest bytes, record, signature; write-once). The
       previous version's copies are never removed, so rollback re-points to bytes already verified.
    3. Switch with a compare-and-swap on the pointer (``If-Match`` the ETag read, or ``If-None-Match: *``
       when absent): a concurrent conflicting promotion makes exactly one writer win; the loser changes
       nothing and records ``CONFLICT``. Retiring a pointer is a conditional delete on its ETag.
    4. Append an immutable switch event: actor, previous and new version, release id, digests, outcome.
    """
    bucket, prefix = _bucket_prefix(catalog_uri)
    now = now or datetime.now(UTC)
    summary: dict[str, list[str]] = {"uploaded": [], "verified_existing": [], "pointers": [], "pointers_unchanged": [],
                                     "retired": [], "release_objects_verified": [], "events": [], "conflicts": []}
    planned: dict[str, dict[str, Any]] = {}
    for item in records:  # phase 1: verify, no writes
        data, sig = Path(item["record_path"]).read_bytes(), Path(item["signature_path"]).read_bytes()
        rec = verify_record(data, sig, allowed_signers=allowed_signers, now=now, revoked=revoked, verify=verify,
                            tier=tier)
        manifest, raw, release_dir = _release(store, rec)
        for entry in list(manifest["files"]) + list(manifest["golden_tests"]):
            key = entry["s3_key"]
            if key.startswith("/") or ".." in key.split("/"):
                raise StageBlocked("PROMOTED_RELEASE_KEY_INVALID", "s3_key")
            if _existing_sha(s3_client, bucket, key) != entry["sha256"]:  # read-only: never copied or written
                raise StageFailed("PROMOTED_RELEASE_OBJECT_UNVERIFIED", entry["relative_path"][:80])
            summary["release_objects_verified"].append(key)
        pointer_key, pointer = pointer_for(rec, manifest, prefix)
        readiness(manifest, release_dir, pointer)
        if pointer_key in planned:
            raise StageBlocked("PRODUCTION_MODEL_CONFLICT", "more than one active promotion for one model")
        planned[pointer_key] = {"rec": rec, "data": data, "sig": sig, "raw": raw, "pointer": pointer}
    for pointer_key, p in sorted(planned.items()):  # phases 2-4, per model
        rec, pointer = p["rec"], p["pointer"]
        etag, live = _read_pointer(s3_client, bucket, pointer_key)
        if live is not None and live.get("schema_version") != POINTER_SCHEMA:
            raise StageBlocked("PRODUCTION_POINTER_INVALID", "a pointer this projection does not own holds the key")
        if live is not None and (live.get("promotion") or {}).get("record_sha256") == rec["_sha256"]:
            summary["pointers_unchanged"].append(pointer_key)
            summary["pointers"].append(pointer_key)
            continue
        _put_once(s3_client, bucket, pointer["runtime_release"]["manifest_key"], p["raw"], summary)
        _put_once(s3_client, bucket, pointer["promotion"]["record_key"], p["data"], summary)
        _put_once(s3_client, bucket, pointer["promotion"]["record_key"] + ".sig", p["sig"], summary)
        previous = _identity(live)
        pointer["promotion"]["previous"] = previous
        body = (json.dumps(pointer, indent=2, sort_keys=True) + "\n").encode()
        cond = {"IfMatch": etag} if etag is not None else {"IfNoneMatch": "*"}
        new = _identity(pointer)
        try:
            s3_client.put_object(Bucket=bucket, Key=pointer_key, Body=body, ServerSideEncryption=SSE,
                                 Metadata={"sha256": _sha(body)}, **cond)
        except Exception as exc:  # noqa: BLE001 - boto3 raises ClientError subclasses
            if not _precondition(exc):
                raise StageFailed("PRODUCTION_CATALOG_UNAVAILABLE", "put_object") from None
            _event(s3_client, bucket, prefix, model=rec["model"], outcome="CONFLICT", actor=rec["promoted_by"],
                   previous=previous, new=new, at=now, summary=summary)
            summary["conflicts"].append(pointer_key)
            continue
        _event(s3_client, bucket, prefix, model=rec["model"], outcome=_kind(previous, str(rec["version"])),
               actor=rec["promoted_by"], previous=previous, new=new, at=now, summary=summary)
        summary["pointers"].append(pointer_key)
    for page in s3_client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}{POINTER_PREFIX}"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            parts = key[len(prefix):].split("/")
            if len(parts) != 2 or parts[1] != "manifest.json" or parts[0] in (RELEASES_DIR, RECORDS_DIR) or key in planned:
                continue
            etag, live = _read_pointer(s3_client, bucket, key)
            if live is None or live.get("schema_version") != POINTER_SCHEMA:  # only pointers this projection created
                continue
            try:
                s3_client.delete_object(Bucket=bucket, Key=key, **({"IfMatch": etag} if etag else {}))
            except Exception as exc:  # noqa: BLE001
                if not _precondition(exc):
                    raise StageFailed("PRODUCTION_CATALOG_UNAVAILABLE", "delete_object") from None
                summary["conflicts"].append(key)
                continue
            _event(s3_client, bucket, prefix, model=str(live.get("model_id")), outcome="RETIRED", actor=None,
                   previous=_identity(live), new=None, at=now, summary=summary)
            summary["retired"].append(key)
    if summary["conflicts"]:
        raise StageFailed("PRODUCTION_PROMOTION_CONFLICT", "a concurrent promotion changed the pointer; nothing switched",
                          payload={"conflicts": sorted(summary["conflicts"]), "events": summary["events"]})
    return {"status": "synced", "bucket_prefix": f"s3://{bucket}/{prefix}",
            "models": sorted(planned), **{k: sorted(set(v)) for k, v in summary.items()}}


def admit_pointer(pointer: dict[str, Any], record: bytes, sig: bytes, *, allowed_signers: Path,
                  now: datetime | None = None, revoked: Iterable[str] = (),
                  verify: Callable[..., bool] = ssh_verify, tier: str = PRODUCTION) -> dict[str, Any]:
    """Runtime admission of one promoted pointer: valid record, bound to exactly this pointer's release."""
    if pointer.get("schema_version") != POINTER_SCHEMA or not isinstance(pointer.get("promotion"), dict):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "not a promoted pointer")
    rec = verify_record(record, sig, allowed_signers=allowed_signers, now=now, revoked=revoked, verify=verify,
                        tier=tier)
    promo, rr = pointer["promotion"], pointer.get("runtime_release") or {}
    if (promo.get("record_sha256") != rec["_sha256"] or rr.get("manifest_sha256") != rec["manifest_sha256"]
            or rr.get("release_id") != rec["release_id"] or pointer.get("model_id") != rec["model"]
            or promo.get("intended_use") != rec["intended_use"] or promo.get("expires_at") != rec["expires_at"]
            or promo.get("tier", PRODUCTION) != tier
            or str(pointer.get("model_version")) != str(rec["version"])):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "pointer is not bound to this record")
    return rec


CATALOG_ENV = "XRD_PRODUCTION_CATALOG_URI"
CREDENTIALS_ENV = "XRD_PRODUCTION_CATALOG_CREDENTIALS_FILE"
CREDENTIALS_SECTION = "xrd-production-catalog"
ANCHOR_ENV = "XRD_PROMOTION_ALLOWED_SIGNERS"
STAGE_ENV = {  # per tier: catalog URI, trust anchor, credentials file, credentials section
    PRODUCTION: (CATALOG_ENV, ANCHOR_ENV, CREDENTIALS_ENV, CREDENTIALS_SECTION),
    ENGINEERING: ("XRD_ENGINEERING_CATALOG_URI", "XRD_ENGINEERING_PROMOTION_ALLOWED_SIGNERS",
                  "XRD_ENGINEERING_CATALOG_CREDENTIALS_FILE", "xrd-engineering-catalog"),
}


def production_catalog_sync_stage(ctx: Any, *, records_file: str, s3_client: Any = None,
                                  now: datetime | None = None, tier: str = PRODUCTION) -> dict[str, Any]:
    """CLI stage. ``records_file``: the controller's active set ``[{record_path, signature_path, ...}]``.

    Fail closed: no catalog URI, no trust anchor or no scoped credentials file -> blocked, nothing contacted.
    Never the default AWS credential chain."""
    from bremen.release_pipeline.research_catalog import scoped_s3_client

    _tier(tier)
    catalog_env, anchor_env, creds_env, creds_section = STAGE_ENV[tier]
    uri, anchor = ctx.env.get(catalog_env), ctx.env.get(anchor_env)
    if not uri:
        raise StageBlocked("PRODUCTION_CATALOG_NOT_CONFIGURED", catalog_env)
    if not anchor or not Path(anchor).is_absolute() or not Path(anchor).is_file():
        raise StageBlocked("PROMOTION_RECORD_UNTRUSTED", f"{anchor_env} must name Bremen's promotion trust anchor")
    other = STAGE_ENV[ENGINEERING if tier == PRODUCTION else PRODUCTION]
    if ctx.env.get(other[0]) and _bucket_prefix(ctx.env.get(other[0])) == _bucket_prefix(uri):
        raise StageBlocked("PRODUCTION_CATALOG_NOT_CONFIGURED", "production and engineering catalogs must differ")
    try:
        records = json.loads(Path(records_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "records file unreadable") from None
    if isinstance(records, dict) and records.get("tier") not in (None, tier):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "records file is for another tier")
    if isinstance(records, dict):  # the console's export: {"tier", "records": [...]} with paths relative to it
        base = Path(records_file).resolve().parent
        records = records.get("records")
        if not isinstance(records, list):
            raise StageBlocked("PROMOTION_RECORD_INVALID", "records file has no records list")
        resolved = []
        for r in records:
            if not isinstance(r, dict) or not {"record_path", "signature_path"} <= set(r):
                raise StageBlocked("PROMOTION_RECORD_INVALID", "records file must list record_path/signature_path")
            paths = [(base / str(r[k])).resolve() for k in ("record_path", "signature_path")]
            if any(base not in p.parents for p in paths):
                raise StageBlocked("PROMOTION_RECORD_INVALID", "record paths must stay inside the export")
            resolved.append({"record_path": str(paths[0]), "signature_path": str(paths[1])})
        records = resolved
    if not isinstance(records, list) or not all(isinstance(r, dict) and {"record_path", "signature_path"} <= set(r)
                                                 for r in records):
        raise StageBlocked("PROMOTION_RECORD_INVALID", "records file must list record_path/signature_path")
    if s3_client is None:
        creds = ctx.env.get(creds_env)
        if not creds:
            raise StageBlocked("PRODUCTION_CATALOG_CREDENTIALS_REQUIRED", creds_env)
        s3_client = scoped_s3_client(creds, section=creds_section)
    result = sync_production_catalog(records=records, store=ctx.env.store, catalog_uri=uri,
                                     allowed_signers=Path(anchor), s3_client=s3_client, now=now, tier=tier)
    return {"results": {"production_catalog": {**result, "tier": tier}}}
