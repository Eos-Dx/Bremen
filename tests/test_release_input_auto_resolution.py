"""Automatic release-input resolution from the private extractor registry (by TOC feature contract)."""

from __future__ import annotations

import hashlib
import json

import pytest

from bremen.release_pipeline.errors import StageBlocked
from bremen.release_pipeline.release_inputs import registry_dir, resolve_release_inputs

FEATURE_SET = "XF.EXAMPLE.CONTRACT@1"
WHEEL = "example_features-1.0.0-py3-none-any.whl"


def _register(store, *, wheel_bytes=b"wheel", declared_sha=None, contract=FEATURE_SET, input_reader=True,
              entry_version=1):
    files = {WHEEL: wheel_bytes}
    spec = {"schema_version": "bremen.release-feature-library-input.v1", "distribution": "example-features",
            "version": "1.0.0", "contract": contract, "wheel_filename": WHEEL,
            "wheel_sha256": declared_sha or hashlib.sha256(wheel_bytes).hexdigest(), "requirements": []}
    files["feature_library.json"] = json.dumps(spec).encode()
    if input_reader:
        files["input_reader.json"] = json.dumps({"schema_version_input": "xrd.input-reader-input.v1"}).encode()
    entry_doc = json.dumps({"schema": "xrd.extractor-registry-entry.v1", "feature_contract": contract,
                            "entry_version": entry_version,
                            "files": {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}}).encode()
    entry = registry_dir(store, FEATURE_SET) / hashlib.sha256(entry_doc).hexdigest()
    entry.mkdir(parents=True)
    (entry / "ENTRY.json").write_bytes(entry_doc)
    for name, data in files.items():
        (entry / name).write_bytes(data)
    return entry


def test_registry_entry_is_staged_and_verified(tmp_path):
    store, release = tmp_path / "store", tmp_path / "store" / "feature_libraries" / "rel-v1"
    entry = _register(store)
    out = resolve_release_inputs(store, release, FEATURE_SET)
    assert out["source"] == "extractor_registry"
    assert out["entry_version"] == 1 and out["entry_sha256"] == entry.name
    assert sorted(out["files"]) == sorted(["feature_library.json", WHEEL, "input_reader.json"])
    assert (release / WHEEL).read_bytes() == b"wheel"
    assert out["files"][WHEEL] == hashlib.sha256(b"wheel").hexdigest()


def test_explicit_release_input_takes_precedence(tmp_path):
    store, release = tmp_path / "store", tmp_path / "rel"
    _register(store)
    release.mkdir()
    (release / "feature_library.json").write_text("{}")
    out = resolve_release_inputs(store, release, FEATURE_SET)
    assert out["source"] == "release_input"
    assert not (release / WHEEL).exists()


def test_no_registry_entry_stages_nothing(tmp_path):
    out = resolve_release_inputs(tmp_path / "store", tmp_path / "rel", FEATURE_SET)
    assert out["source"] == "none"
    assert not (tmp_path / "rel").exists()


def test_input_reader_is_optional(tmp_path):
    store = tmp_path / "store"
    _register(store, input_reader=False)
    out = resolve_release_inputs(store, tmp_path / "rel", FEATURE_SET)
    assert "input_reader.json" not in out["files"]


@pytest.mark.parametrize("kwargs", [
    {"declared_sha": "0" * 64},          # wheel bytes differ from the registered declaration
    {"contract": "XF.OTHER@1"},          # entry registered for another contract
])
def test_inconsistent_registry_entry_blocks(tmp_path, kwargs):
    store = tmp_path / "store"
    _register(store, **kwargs)
    with pytest.raises(StageBlocked):
        resolve_release_inputs(store, tmp_path / "rel", FEATURE_SET)


def test_missing_wheel_blocks(tmp_path):
    store = tmp_path / "store"
    entry = _register(store)
    (entry / WHEEL).unlink()
    with pytest.raises(StageBlocked):
        resolve_release_inputs(store, tmp_path / "rel", FEATURE_SET)


def test_second_entry_under_same_contract_blocks_silent_replacement(tmp_path):
    store = tmp_path / "store"
    _register(store)
    _register(store, wheel_bytes=b"replacement wheel", entry_version=2)
    with pytest.raises(StageBlocked) as exc:
        resolve_release_inputs(store, tmp_path / "rel", FEATURE_SET)
    assert exc.value.reason_code == "EXTRACTOR_REGISTRY_AMBIGUOUS"


@pytest.mark.parametrize("tamper", [
    lambda e: (e / WHEEL).write_bytes(b"swapped"),                       # file replaced in place
    lambda e: (e / "extra.whl").write_bytes(b"x"),                       # unlisted file added
    lambda e: (e / "ENTRY.json").write_text((e / "ENTRY.json").read_text().replace('"entry_version": 1', '"entry_version": 9')),
])
def test_modified_entry_blocks(tmp_path, tamper):
    store = tmp_path / "store"
    tamper(_register(store))
    with pytest.raises(StageBlocked):
        resolve_release_inputs(store, tmp_path / "rel", FEATURE_SET)


def test_every_stage_reason_code_is_registered():
    """A raised code outside REASON_CODES degrades to INTERNAL_ERROR; keep the vocabulary complete."""
    import re
    from pathlib import Path

    from bremen.release_pipeline.errors import REASON_CODES

    root = Path(__file__).resolve().parents[1] / "src" / "bremen" / "release_pipeline"
    used = set()
    for path in root.rglob("*.py"):
        used |= set(re.findall(r'Stage(?:Blocked|Failed)\(\s*"([A-Z0-9_]+)"', path.read_text()))
    assert used - REASON_CODES == set()
