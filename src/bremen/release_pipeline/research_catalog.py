"""Mirror the research-staging namespace into Bremen's research catalog (S3).

The research-staging view derived by :func:`deploy.derive_catalog` (journals +
owner-authorized receipts) stays the authority.  This module only
projects it into the format Bremen's existing discovery reads, at
``XRD_RESEARCH_CATALOG_URI``:

- release objects at their manifest ``s3_key`` (write-once; an existing
  object must have identical sha256, otherwise the sync fails);
- the exact verified manifest bytes at ``<prefix>releases/<release_id>/manifest.json``
  (write-once);
- one discovery pointer per active model at ``<prefix><model_id>/manifest.json``
  (validated with Bremen's own discovery validator before upload);
- pointers this sync created for models that are no longer active are
  retired (the immutable release objects are never deleted).

Every object is written with server-side encryption.  Not configured
(``XRD_RESEARCH_CATALOG_URI`` empty) -> no-op.  Never touches any key outside
the research prefix except the release objects named by verified manifests.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from bremen.release_pipeline.context import RunContext, sha256_file
from bremen.release_pipeline.errors import StageBlocked, StageFailed

RESEARCH_CATALOG_ENV = "XRD_RESEARCH_CATALOG_URI"
RESEARCH_WORKFLOW_ID = "xrd-research"
POINTER_ARTIFACT_TYPE = "xrd.runtime_release"
POINTER_SCHEMA = "xrd.research-catalog-pointer.v1"
SSE = "AES256"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bucket_prefix(uri: str) -> tuple[str, str]:
    from bremen.platform.models.discovery import _validate_catalog_uri

    try:
        bucket, prefix = _validate_catalog_uri(uri)
    except ValueError:
        raise StageBlocked("RESEARCH_CATALOG_URI_INVALID", "s3:// URI required") from None
    if not prefix:
        raise StageBlocked("RESEARCH_CATALOG_URI_INVALID", "a dedicated prefix is required")
    return bucket, prefix


def _existing_sha(client: Any, bucket: str, key: str) -> str | None:
    try:
        head = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - boto3 raises ClientError subclasses
        code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound") or isinstance(exc, KeyError):
            return None
        raise StageFailed("RESEARCH_CATALOG_UNAVAILABLE", "head_object") from None
    declared = (head.get("Metadata") or {}).get("sha256")
    if declared:
        return declared
    body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
    return _sha(body)


def _put_once(client: Any, bucket: str, key: str, body: bytes, summary: dict[str, list[str]]) -> None:
    digest = _sha(body)
    existing = _existing_sha(client, bucket, key)
    if existing is not None:
        if existing != digest:
            raise StageFailed("RESEARCH_CATALOG_CONFLICT", "immutable object differs")
        summary["verified_existing"].append(key)
        return
    client.put_object(Bucket=bucket, Key=key, Body=body, ServerSideEncryption=SSE,
                      Metadata={"sha256": digest})
    summary["uploaded"].append(key)


def _pointer(model: dict[str, Any], manifest: dict[str, Any], manifest_key: str) -> dict[str, Any]:
    from bremen.platform.models.discovery import _validate_discovery_fields

    labels = list(model.get("labels") or [])
    pointer = {
        "schema_version": POINTER_SCHEMA,
        "model_id": manifest["model"]["model_id"],
        "display_name": manifest["model"]["model_id"][:80],
        "workflow_id": manifest["model"]["workflow_id"],
        "model_version": str(manifest["model"]["model_version"]),
        "artifact_type": POINTER_ARTIFACT_TYPE,
        "feature_schema_version": "v0.1",
        "clinical_stage": (labels[0] if labels else "RESEARCH").replace("_", " ").lower(),
        "research_labels": labels,
        "deployment_state": model.get("deployment_state"),
        "receipt_sha256": model.get("receipt_sha256"),
        "runtime_release": {
            "schema_version": "bremen.inference-release.v1",
            "release_id": manifest["release_id"],
            "manifest_key": manifest_key,
            "manifest_sha256": model["runtime_release"]["manifest_sha256"],
        },
    }
    try:
        _validate_discovery_fields(dict(pointer), allowed_workflow_ids=frozenset({RESEARCH_WORKFLOW_ID}),
                                   require_runtime_release=True)
    except ValueError as exc:
        raise StageBlocked("RESEARCH_POINTER_INVALID", str(exc)[:120]) from None
    return pointer


def sync_research_catalog(ctx: RunContext, catalog: dict[str, Any], *, s3_client: Any = None) -> dict[str, Any]:
    uri = ctx.env.get(RESEARCH_CATALOG_ENV)
    if not uri:
        return {"status": "not_configured"}
    bucket, prefix = _bucket_prefix(uri)
    if catalog.get("clinical_use") != "NOT_AUTHORIZED":
        raise StageBlocked("RESEARCH_CATALOG_SCOPE", "clinical_use must be NOT_AUTHORIZED")
    if s3_client is None:
        from boto3 import client as _client

        s3_client = _client("s3")
    summary: dict[str, list[str]] = {"uploaded": [], "verified_existing": [], "pointers": [], "retired": []}
    active_ids = set()
    for model in catalog.get("models", []):
        ref = model["runtime_release"]
        release_dir = ctx.env.store / "releases" / ref["manifest_sha256"] / ref["release_id"]
        manifest_bytes = (release_dir / "manifest.json").read_bytes()
        if _sha(manifest_bytes) != ref["manifest_sha256"]:
            raise StageFailed("RESEARCH_RELEASE_MISMATCH", "manifest digest")
        manifest = json.loads(manifest_bytes)
        if manifest["model"]["workflow_id"] != RESEARCH_WORKFLOW_ID:
            raise StageBlocked("RESEARCH_WORKFLOW_REQUIRED", manifest["model"]["workflow_id"])
        for entry in list(manifest["files"]) + list(manifest["golden_tests"]):
            path = release_dir / entry["relative_path"]
            if sha256_file(path) != entry["sha256"]:
                raise StageFailed("RESEARCH_RELEASE_MISMATCH", entry["relative_path"])
            key = entry["s3_key"]
            if key.startswith("/") or ".." in key.split("/") or not key.startswith(f"releases/{ref['release_id']}/"):
                raise StageBlocked("RESEARCH_RELEASE_KEY_INVALID", "s3_key outside the release")
            _put_once(s3_client, bucket, key, path.read_bytes(), summary)
        manifest_key = f"{prefix}releases/{ref['release_id']}/manifest.json"
        _put_once(s3_client, bucket, manifest_key, manifest_bytes, summary)
        pointer = _pointer(model, manifest, manifest_key)
        pointer_key = f"{prefix}{pointer['model_id']}/manifest.json"
        body = (json.dumps(pointer, indent=2, sort_keys=True) + "\n").encode()
        s3_client.put_object(Bucket=bucket, Key=pointer_key, Body=body, ServerSideEncryption=SSE,
                             Metadata={"sha256": _sha(body)})
        summary["pointers"].append(pointer_key)
        active_ids.add(pointer["model_id"])
    # Retire pointers this sync owns for models no longer active.
    paginator = s3_client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            rest = item["Key"][len(prefix):]
            parts = rest.split("/")
            if len(parts) != 2 or parts[1] != "manifest.json" or parts[0] == "releases" or parts[0] in active_ids:
                continue
            existing = json.loads(s3_client.get_object(Bucket=bucket, Key=item["Key"])["Body"].read())
            if existing.get("schema_version") == POINTER_SCHEMA:
                s3_client.delete_object(Bucket=bucket, Key=item["Key"])
                summary["retired"].append(item["Key"])
    return {"status": "synced", "bucket_prefix": f"s3://{bucket}/{prefix}",
            "models": sorted(active_ids), **{k: sorted(v) for k, v in summary.items()}}
