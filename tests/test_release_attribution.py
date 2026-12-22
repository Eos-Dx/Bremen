"""Append-only release attribution journal (synthetic release directories)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bremen.platform.models.release_attribution import (
    AttributionJournal,
    AttributionRejected,
)

EST = hashlib.sha256(b"synthetic-estimator").hexdigest()


def _release(tmp_path: Path, name: str = "rel", *, version: str = "2") -> tuple[Path, str]:
    root = tmp_path / name
    (root / "model").mkdir(parents=True)
    (root / "model" / "m.joblib").write_bytes(b"synthetic-estimator")
    manifest = {
        "release_id": "syn-release", "model": {"model_id": "syn-model", "model_version": version},
        "scientific_metadata": {"artifact_checksum": EST},
        "files": [{"role": "model_artifact", "relative_path": "model/m.joblib", "sha256": EST}],
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    return root, hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()


def _record(digest, *, version="2", executable=True, state="READY",
            status="RESEARCH_REFERENCE_ONLY"):
    return {
        "release_id": "syn-release",
        "release_manifest_sha256": digest if executable else None,
        "registered_model": "syn-model",
        "model_version": version,
        "estimator_sha256": EST,
        "contract_id": "SYN-OC-1",
        "status_label": status,
        "scientific_status": "SCIENTIFIC_HYPOTHESIS_NOT_SUPPORTED",
        "lifecycle_state": state if executable else "METADATA_ONLY",
        "executable": executable,
    }


def test_attribute_rollback_restore_preserves_history(tmp_path):
    release, digest = _release(tmp_path)
    journal = AttributionJournal(str(tmp_path / "j.jsonl"))
    journal.attribute(_record(None, version="1", executable=False))
    journal.attribute(_record(digest), release_dir=str(release))
    assert journal.active()["model_version"] == "2"
    assert journal.executable_release()["release_manifest_sha256"] == digest

    journal.rollback(1)
    assert journal.active()["model_version"] == "1"
    with pytest.raises(AttributionRejected) as info:
        journal.executable_release()
    assert info.value.reason == "ATTR_NOT_EXECUTABLE"

    journal.restore(2, release_dir=str(release))
    assert journal.active()["model_version"] == "2"
    history = journal.history()
    assert [h["action"] for h in history] == ["ATTRIBUTE", "ATTRIBUTE", "ROLLBACK", "RESTORE"]
    assert [h["target_seq"] for h in history] == [None, None, 1, 2]
    assert journal.verify() == 4


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda r, d: {**r, "release_manifest_sha256": "f" * 64}, "ATTR_DIGEST_MISMATCH"),
        (lambda r, d: {**r, "model_version": "1"}, "ATTR_VERSION_MISMATCH"),
        (lambda r, d: {**r, "estimator_sha256": "e" * 64}, "ATTR_ESTIMATOR_MISMATCH"),
        (lambda r, d: {**r, "lifecycle_state": "ACTIVE"}, "ATTR_STATE_NOT_APPROVED"),
        (lambda r, d: {**r, "status_label": "CLINICAL"}, "ATTR_STATUS_NOT_APPROVED"),
        (lambda r, d: {**r, "extra": 1}, "ATTR_INVALID"),
    ],
)
def test_rejections_do_not_modify_journal(tmp_path, mutate, reason):
    release, digest = _release(tmp_path)
    journal = AttributionJournal(str(tmp_path / "j.jsonl"))
    with pytest.raises(AttributionRejected) as info:
        journal.attribute(mutate(_record(digest), digest), release_dir=str(release))
    assert info.value.reason == reason
    assert journal.entries() == []


def test_tampered_artifact_rejected(tmp_path):
    release, digest = _release(tmp_path)
    (release / "model" / "m.joblib").write_bytes(b"synthetic-estimatoR")
    journal = AttributionJournal(str(tmp_path / "j.jsonl"))
    with pytest.raises(AttributionRejected) as info:
        journal.attribute(_record(digest), release_dir=str(release))
    assert info.value.reason == "ATTR_ARTIFACT_TAMPERED"


def test_restore_reverifies_release(tmp_path):
    release, digest = _release(tmp_path)
    journal = AttributionJournal(str(tmp_path / "j.jsonl"))
    journal.attribute(_record(None, version="1", executable=False))
    journal.attribute(_record(digest), release_dir=str(release))
    journal.rollback(1)
    (release / "model" / "m.joblib").write_bytes(b"tampered")
    with pytest.raises(AttributionRejected) as info:
        journal.restore(2, release_dir=str(release))
    assert info.value.reason == "ATTR_ARTIFACT_TAMPERED"
    assert journal.active()["model_version"] == "1"
    with pytest.raises(AttributionRejected) as info:
        journal.rollback(9)
    assert info.value.reason == "ATTR_NO_SUCH_ENTRY"


def test_journal_tampering_detected(tmp_path):
    release, digest = _release(tmp_path)
    path = tmp_path / "j.jsonl"
    journal = AttributionJournal(str(path))
    journal.attribute(_record(None, version="1", executable=False))
    journal.attribute(_record(digest), release_dir=str(release))
    lines = path.read_text().splitlines()
    entry = json.loads(lines[0])
    entry["attribution"]["model_version"] = "9"
    path.write_text(json.dumps(entry) + "\n" + lines[1] + "\n")
    with pytest.raises(AttributionRejected) as info:
        journal.active()
    assert info.value.reason == "ATTR_JOURNAL_CORRUPT"


def test_metadata_only_must_not_claim_digest(tmp_path):
    journal = AttributionJournal(str(tmp_path / "j.jsonl"))
    record = _record(None, version="1", executable=False)
    record["release_manifest_sha256"] = "a" * 64
    with pytest.raises(AttributionRejected) as info:
        journal.attribute(record)
    assert info.value.reason == "ATTR_INVALID"
