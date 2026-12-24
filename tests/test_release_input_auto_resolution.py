"""Automatic release-input resolution from the private extractor registry (by TOC feature contract)."""

from __future__ import annotations

import hashlib
import json

import pytest

from bremen.release_pipeline.errors import StageBlocked
from bremen.release_pipeline.release_inputs import registry_dir, resolve_release_inputs

FEATURE_SET = "XF.EXAMPLE.CONTRACT@1"
WHEEL = "example_features-1.0.0-py3-none-any.whl"


def _register(store, *, wheel_bytes=b"wheel", declared_sha=None, contract=FEATURE_SET, input_reader=True):
    entry = registry_dir(store, FEATURE_SET)
    entry.mkdir(parents=True)
    (entry / WHEEL).write_bytes(wheel_bytes)
    spec = {"schema_version": "bremen.release-feature-library-input.v1", "distribution": "example-features",
            "version": "1.0.0", "contract": contract, "wheel_filename": WHEEL,
            "wheel_sha256": declared_sha or hashlib.sha256(wheel_bytes).hexdigest(), "requirements": []}
    (entry / "feature_library.json").write_text(json.dumps(spec))
    if input_reader:
        (entry / "input_reader.json").write_text(json.dumps({"schema_version_input": "xrd.input-reader-input.v1"}))
    return entry


def test_registry_entry_is_staged_and_verified(tmp_path):
    store, release = tmp_path / "store", tmp_path / "store" / "feature_libraries" / "rel-v1"
    _register(store)
    out = resolve_release_inputs(store, release, FEATURE_SET)
    assert out["source"] == "extractor_registry"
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
