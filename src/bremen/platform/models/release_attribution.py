"""Append-only release attribution journal (research-reference releases).

An *attribution* binds a Model Release to its registry lineage:

    release (manifest sha256) -> registered model + version -> estimator sha256
                              -> output contract id, status label

The journal is an append-only, hash-chained JSON Lines file.  Each accepted
transition (``ATTRIBUTE``, ``ROLLBACK``, ``RESTORE``) appends one entry; the
*active* attribution is derived from the last entry.  Nothing is ever
rewritten or deleted, so rollback preserves history.

Boundaries:

- Attribution is not activation.  The only lifecycle states accepted here are
  PUBLISHED / VERIFIED / READY; ``ACTIVE`` (catalog pointer switch) is a
  separately authorized operator step and is rejected with
  ``ATTR_STATE_NOT_APPROVED``.
- Only the status label ``RESEARCH_REFERENCE_ONLY`` is accepted
  (``ATTR_STATUS_NOT_APPROVED`` otherwise).
- An executable attribution must match a READY release on disk: manifest
  digest (``ATTR_DIGEST_MISMATCH``), model id/version
  (``ATTR_MODEL_MISMATCH`` / ``ATTR_VERSION_MISMATCH``), and the artifact
  bytes declared by the manifest (``ATTR_ARTIFACT_TAMPERED``).
- A metadata-only attribution (no release digest) is never executable.

Rejected requests are returned as ``AttributionRejected`` with a fixed reason
code and never modify the journal.  No MLflow, S3 or network access.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Mapping
from typing import Any

__all__ = [
    "APPROVED_LIFECYCLE_STATES",
    "APPROVED_STATUS_LABELS",
    "JOURNAL_SCHEMA",
    "REASON_CODES",
    "AttributionJournal",
    "AttributionRejected",
    "verify_release_dir",
]

JOURNAL_SCHEMA = "bremen.release-attribution.v1"
#: Non-clinical status labels only (research reference, research candidate,
#: engineering compatibility test).  Any clinical/active label is rejected.
APPROVED_STATUS_LABELS = frozenset({
    "RESEARCH_REFERENCE_ONLY", "RESEARCH_CANDIDATE", "ENGINEERING_TEST_ONLY",
})
APPROVED_LIFECYCLE_STATES = frozenset({"PUBLISHED", "VERIFIED", "READY", "METADATA_ONLY"})
REASON_CODES = frozenset({
    "ATTR_ARTIFACT_TAMPERED",
    "ATTR_DIGEST_MISMATCH",
    "ATTR_ESTIMATOR_MISMATCH",
    "ATTR_INVALID",
    "ATTR_JOURNAL_CORRUPT",
    "ATTR_MODEL_MISMATCH",
    "ATTR_NO_SUCH_ENTRY",
    "ATTR_NOT_EXECUTABLE",
    "ATTR_STATE_NOT_APPROVED",
    "ATTR_STATUS_NOT_APPROVED",
    "ATTR_VERSION_MISMATCH",
})
_ACTIONS = frozenset({"ATTRIBUTE", "ROLLBACK", "RESTORE"})
_DIGEST = re.compile(r"^[a-f0-9]{64}$")
_REQUIRED = (
    "release_id", "release_manifest_sha256", "registered_model", "model_version",
    "estimator_sha256", "contract_id", "status_label", "scientific_status",
    "lifecycle_state", "executable",
)


class AttributionRejected(Exception):
    """A rejected attribution request; ``reason`` is a fixed reason code."""

    def __init__(self, reason: str) -> None:
        if reason not in REASON_CODES:  # pragma: no cover - programming error
            reason = "ATTR_INVALID"
        self.reason = reason
        super().__init__(reason)


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_record(record: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(record, Mapping) or set(record) != set(_REQUIRED):
        raise AttributionRejected("ATTR_INVALID")
    data = dict(record)
    if data["status_label"] not in APPROVED_STATUS_LABELS:
        raise AttributionRejected("ATTR_STATUS_NOT_APPROVED")
    if data["lifecycle_state"] not in APPROVED_LIFECYCLE_STATES:
        raise AttributionRejected("ATTR_STATE_NOT_APPROVED")
    if not isinstance(data["executable"], bool):
        raise AttributionRejected("ATTR_INVALID")
    if not isinstance(data["estimator_sha256"], str) or not _DIGEST.match(
        data["estimator_sha256"]
    ):
        raise AttributionRejected("ATTR_INVALID")
    for key in ("release_id", "registered_model", "model_version", "contract_id",
                "scientific_status"):
        if not isinstance(data[key], str) or not data[key]:
            raise AttributionRejected("ATTR_INVALID")
    digest = data["release_manifest_sha256"]
    if data["executable"]:
        if not isinstance(digest, str) or not _DIGEST.match(digest):
            raise AttributionRejected("ATTR_INVALID")
        if data["lifecycle_state"] == "METADATA_ONLY":
            raise AttributionRejected("ATTR_INVALID")
    else:
        if digest is not None or data["lifecycle_state"] != "METADATA_ONLY":
            raise AttributionRejected("ATTR_INVALID")
    return data


def verify_release_dir(record: Mapping[str, Any], release_dir: str) -> None:
    """Verify an executable attribution against a release directory on disk."""
    manifest_path = os.path.join(release_dir, "manifest.json")
    try:
        manifest_digest = _sha256_file(manifest_path)
        with open(manifest_path, "r", encoding="utf-8") as stream:
            manifest = json.load(stream)
    except Exception:  # noqa: BLE001 - fail closed with a fixed reason
        raise AttributionRejected("ATTR_DIGEST_MISMATCH") from None
    if manifest_digest != record["release_manifest_sha256"]:
        raise AttributionRejected("ATTR_DIGEST_MISMATCH")
    model = manifest.get("model", {})
    if manifest.get("release_id") != record["release_id"]:
        raise AttributionRejected("ATTR_MODEL_MISMATCH")
    if model.get("model_id") != record["registered_model"]:
        raise AttributionRejected("ATTR_MODEL_MISMATCH")
    if str(model.get("model_version")) != record["model_version"]:
        raise AttributionRejected("ATTR_VERSION_MISMATCH")
    if manifest.get("scientific_metadata", {}).get("artifact_checksum") != record[
        "estimator_sha256"
    ]:
        raise AttributionRejected("ATTR_ESTIMATOR_MISMATCH")
    artifacts = [ref for ref in manifest.get("files", []) if ref.get("role") == "model_artifact"]
    if len(artifacts) != 1:
        raise AttributionRejected("ATTR_ARTIFACT_TAMPERED")
    ref = artifacts[0]
    path = os.path.join(release_dir, *str(ref.get("relative_path", "")).split("/"))
    try:
        actual = _sha256_file(path)
    except Exception:  # noqa: BLE001 - fail closed with a fixed reason
        raise AttributionRejected("ATTR_ARTIFACT_TAMPERED") from None
    if actual != ref.get("sha256") or actual != record["estimator_sha256"]:
        raise AttributionRejected("ATTR_ARTIFACT_TAMPERED")



class AttributionJournal:
    """Append-only, hash-chained attribution journal stored as JSON Lines."""

    def __init__(self, path: str) -> None:
        self.path = path

    # -- reading -----------------------------------------------------------

    def entries(self) -> list[dict[str, Any]]:
        if not os.path.isfile(self.path):
            return []
        entries: list[dict[str, Any]] = []
        with open(self.path, "r", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    entries.append(json.loads(line))
        self._verify_chain(entries)
        return entries

    @staticmethod
    def _verify_chain(entries: list[dict[str, Any]]) -> None:
        previous = "0" * 64
        for index, entry in enumerate(entries, start=1):
            body = {k: v for k, v in entry.items() if k != "entry_sha256"}
            if entry.get("schema_version") != JOURNAL_SCHEMA:
                raise AttributionRejected("ATTR_JOURNAL_CORRUPT")
            if entry.get("seq") != index or entry.get("prev_entry_sha256") != previous:
                raise AttributionRejected("ATTR_JOURNAL_CORRUPT")
            if hashlib.sha256(_canonical(body)).hexdigest() != entry.get("entry_sha256"):
                raise AttributionRejected("ATTR_JOURNAL_CORRUPT")
            previous = entry["entry_sha256"]

    def verify(self) -> int:
        """Verify the hash chain; return the number of entries."""
        return len(self.entries())

    def active(self) -> dict[str, Any] | None:
        entries = self.entries()
        return dict(entries[-1]["attribution"]) if entries else None

    def history(self) -> list[dict[str, Any]]:
        return [
            {
                "seq": e["seq"], "action": e["action"], "reason": e["reason"],
                "target_seq": e["target_seq"], "entry_sha256": e["entry_sha256"],
                "recorded_at": e["recorded_at"],
                "release_id": e["attribution"]["release_id"],
                "model_version": e["attribution"]["model_version"],
                "release_manifest_sha256": e["attribution"]["release_manifest_sha256"],
                "executable": e["attribution"]["executable"],
            }
            for e in self.entries()
        ]

    def executable_release(self) -> dict[str, Any]:
        """The active attribution if executable, else ``ATTR_NOT_EXECUTABLE``."""
        active = self.active()
        if not active or not active.get("executable"):
            raise AttributionRejected("ATTR_NOT_EXECUTABLE")
        return active

    # -- writing (append-only) -----------------------------------------------

    def _append(
        self, *, action: str, attribution: Mapping[str, Any], reason: str,
        target_seq: int | None,
    ) -> dict[str, Any]:
        if action not in _ACTIONS:
            raise AttributionRejected("ATTR_INVALID")
        entries = self.entries()
        body = {
            "schema_version": JOURNAL_SCHEMA,
            "seq": len(entries) + 1,
            "action": action,
            "attribution": dict(attribution),
            "reason": reason,
            "target_seq": target_seq,
            "prev_entry_sha256": entries[-1]["entry_sha256"] if entries else "0" * 64,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        body["entry_sha256"] = hashlib.sha256(_canonical(body)).hexdigest()
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(body, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return body

    def attribute(
        self, record: Mapping[str, Any], *, release_dir: str | None = None,
        reason: str = "attribute",
    ) -> dict[str, Any]:
        data = _validate_record(record)
        if data["executable"]:
            if release_dir is None:
                raise AttributionRejected("ATTR_DIGEST_MISMATCH")
            verify_release_dir(data, release_dir)
        return self._append(action="ATTRIBUTE", attribution=data, reason=reason,
                            target_seq=None)

    def _reactivate(
        self, *, action: str, target_seq: int, release_dir: str | None, reason: str,
    ) -> dict[str, Any]:
        entries = self.entries()
        if not 1 <= target_seq <= len(entries):
            raise AttributionRejected("ATTR_NO_SUCH_ENTRY")
        data = _validate_record(entries[target_seq - 1]["attribution"])
        if data["executable"]:
            if release_dir is None:
                raise AttributionRejected("ATTR_DIGEST_MISMATCH")
            verify_release_dir(data, release_dir)
        return self._append(action=action, attribution=data, reason=reason,
                            target_seq=target_seq)

    def rollback(
        self, target_seq: int, *, release_dir: str | None = None, reason: str = "rollback",
    ) -> dict[str, Any]:
        return self._reactivate(action="ROLLBACK", target_seq=target_seq,
                                release_dir=release_dir, reason=reason)

    def deactivate(
        self, record: Mapping[str, Any], *, reason: str = "rollback to none",
    ) -> dict[str, Any]:
        """Roll back to *no executable release*.

        Appends a ``ROLLBACK`` entry whose attribution is a metadata-only
        (non-executable) record of the same model; afterwards
        ``executable_release()`` raises ``ATTR_NOT_EXECUTABLE``.
        """
        data = _validate_record(record)
        if data["executable"]:
            raise AttributionRejected("ATTR_INVALID")
        return self._append(action="ROLLBACK", attribution=data, reason=reason,
                            target_seq=None)

    def restore(
        self, target_seq: int, *, release_dir: str | None = None, reason: str = "restore",
    ) -> dict[str, Any]:
        return self._reactivate(action="RESTORE", target_seq=target_seq,
                                release_dir=release_dir, reason=reason)
