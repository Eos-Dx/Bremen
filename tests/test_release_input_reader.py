"""IR-08 input_reader: additive manifest block and bitwise reference comparison."""

from __future__ import annotations

import pytest

from bremen.contracts.inference_release import (
    InferenceReleaseContractError,
    validate_release_manifest,
)
from bremen.release_pipeline.input_reference import compare_reference

SHA_A, SHA_B = "a" * 64, "b" * 64
BLOCK = {"container_format": "xrd-session", "schema_version": "0.3", "adapter": "xrd_session_v03",
         "adapter_version": "v1", "reference_fixture_sha256": SHA_A, "reference_expected_sha256": SHA_B}


def _raw(values=(1.5, 2.25), valid=(True, True)):
    return {"fixture_sha256": SHA_A, "expected_sha256": SHA_B,
            "inventory": {"status": "OK", "adapter": {"name": "xrd_session_v03", "version": "v1"}},
            "preparation": {"status": "OK"},
            "measurements": [{"measurement_id": "sha256:f", "status": "OK",
                              "values_float64_hex": [float(v).hex() for v in values], "valid": list(valid)}]}


def _expected(values=(1.5, 2.25), valid=(True, True)):
    return {"measurements": [{"measurement_id": "sha256:f", "status": "OK",
                              "values_float64_hex": [float(v).hex() for v in values], "valid": list(valid)}]}


def test_bitwise_match_passes():
    assert compare_reference(_raw(), _expected(), BLOCK)["PASS"] is True


def test_any_bit_difference_fails():
    assert compare_reference(_raw(values=(1.5, 2.2500000000000004)), _expected(), BLOCK)["PASS"] is False


def test_invalid_cells_nan_on_both_sides_pass_and_mask_is_exact():
    nan = float("nan")
    assert compare_reference(_raw((1.5, nan), (True, False)), _expected((1.5, nan), (True, False)), BLOCK)["PASS"]
    assert not compare_reference(_raw((1.5, nan), (True, False)), _expected((1.5, nan), (True, True)), BLOCK)["PASS"]


@pytest.mark.parametrize("mutate", [
    lambda r: r.__setitem__("fixture_sha256", "c" * 64),
    lambda r: r["inventory"]["adapter"].__setitem__("version", "v2"),
    lambda r: r["preparation"].__setitem__("status", "NO_EVALUABLE_UNITS"),
    lambda r: r.__setitem__("measurements", []),
])
def test_identity_or_execution_drift_fails_closed(mutate):
    raw = _raw()
    mutate(raw)
    assert compare_reference(raw, _expected(), BLOCK)["PASS"] is False


def test_not_executed_fails_closed():
    assert compare_reference(None, _expected(), BLOCK)["PASS"] is False
    assert compare_reference({"error": "ModuleNotFoundError: h5py"}, _expected(), BLOCK)["PASS"] is False


def test_manifest_without_input_reader_unchanged():
    from bremen.contracts import inference_release as ir

    assert "input_reader" in ir._ALLOWED_TOP_LEVEL_FIELDS
    assert ir.InferenceReleaseManifest.__dataclass_fields__["input_reader"].default is None


def test_validate_input_reader_block_rules():
    from bremen.contracts.inference_release import _validate_input_reader

    ok = _validate_input_reader(dict(BLOCK))
    assert ok.adapter == "xrd_session_v03" and ok.reference_fixture_sha256 == SHA_A
    for bad in ({**BLOCK, "extra": 1}, {k: v for k, v in BLOCK.items() if k != "adapter"},
                {**BLOCK, "reference_fixture_sha256": "x"}, {**BLOCK, "schema_version": "v0.3"}):
        with pytest.raises(InferenceReleaseContractError):
            _validate_input_reader(bad)


def test_existing_manifests_without_block_still_validate():
    from tests.test_inference_release_contract import (
        _manifest_with_feature_library,
        _valid_manifest,
    )

    assert validate_release_manifest(_valid_manifest()).input_reader is None
    assert validate_release_manifest(_manifest_with_feature_library()).input_reader is None


def test_input_reader_parses_and_requires_feature_library():
    from tests.test_inference_release_contract import (
        _manifest_with_feature_library,
        _valid_manifest,
    )

    parsed = validate_release_manifest({**_manifest_with_feature_library(), "input_reader": dict(BLOCK)})
    assert parsed.input_reader is not None and parsed.input_reader.adapter_version == "v1"
    with pytest.raises(InferenceReleaseContractError):
        validate_release_manifest({**_valid_manifest(), "input_reader": dict(BLOCK)})


def test_worker_wheels_staged_only_by_locked_sha256(tmp_path):
    import hashlib

    from bremen.release_pipeline.errors import StageBlocked
    from bremen.release_pipeline.worker import WORKER_LOCK_RELATIVE, stage_worker_wheels

    mirror, snap = tmp_path / "mirror", tmp_path / "snap"
    mirror.mkdir()
    (mirror / "pkg-1.0.0-py3-none-any.whl").write_bytes(b"wheel")
    (mirror / "other-1.0.0-py3-none-any.whl").write_bytes(b"other")
    digest = hashlib.sha256(b"wheel").hexdigest()
    lock = snap / WORKER_LOCK_RELATIVE
    lock.parent.mkdir(parents=True)
    lock.write_text(f"# comment\npkg==1.0.0 --hash=sha256:{digest}\n")
    staged = stage_worker_wheels(snap, mirror)
    assert [s["wheel"] for s in staged] == ["pkg-1.0.0-py3-none-any.whl"]
    assert sorted(p.name for p in (snap / "worker-wheels").iterdir()) == ["pkg-1.0.0-py3-none-any.whl"]
    lock.write_text("pkg==1.0.0 --hash=sha256:" + "0" * 64 + "\n")
    with pytest.raises(StageBlocked):
        stage_worker_wheels(snap, mirror)
