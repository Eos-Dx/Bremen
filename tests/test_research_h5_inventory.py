"""Research measurement inventory for xrd-session 0.3 (synthetic containers only)."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import h5py
import pytest

from bremen.platform.sources import legacy_layouts
from bremen.platform.sources.preflight import H5ContainerError
from bremen.platform.sources.xrd_session_inventory import (
    ROLE_TISSUE,
    STATUS_OK,
    STATUS_UNSUPPORTED_SCHEMA,
    XrdSessionV03InventoryAdapter,
    build_measurement_inventory,
    parse_poni,
)
from tests.synthetic_xrd_session import (
    CAL_UID,
    SAMPLE_UID_L,
    SessionSpec,
    SetSpec,
    fake_gfrm,
    real_gfrm,
    standard_sessions,
    write_container,
)

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture()
def container(tmp_path):
    return write_container(tmp_path / "synthetic.h5", standard_sessions())


def test_inventory_of_combined_container(container):
    inv = build_measurement_inventory(container)
    assert inv.status == STATUS_OK and inv.supported
    assert inv.adapter_name == "xrd_session_v03"
    assert inv.identity["format"] == "xrd-session" and inv.identity["schema_version"] == "0.3"
    assert inv.source_sha256 == hashlib.sha256(container.read_bytes()).hexdigest()
    report = inv.report
    assert report["counts"] == {"sessions": 3, "sets": 9, "measurements": 9,
                                "distinct_subject_labels": 1, "sets_without_measurements": 0}
    assert report["measurements_by_role"] == {"CALIBRATION": 1, "TISSUE_SAMPLE": 6, "ANALYTICAL": 2}
    assert report["sessions_by_category"] == {"CALIBRATION": 1, "SAMPLE": 2}
    assert report["frame_formats"] == {"bruker_gfrm": 9}
    assert report["poni"]["sets_without_poni"] == 0
    assert report["calibration_dependencies"]["measurements_with_unresolved_dependencies"] == 0
    assert report["derived_representations"] == {"present": {}, "used_as_input": False}
    assert report["tissue"]["organ_units"] == 2
    assert report["tissue"]["by_side"] == {"LEFT": 3, "RIGHT": 3}
    assert report["tissue"]["by_position"] == {"P1": 2, "P2": 2, "P3": 2}

    tissue = [m for m in inv.measurements if m.role == ROLE_TISSUE]
    m = tissue[0]
    raw = inv.frame_bytes(m)
    assert m.measurement_id == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert m.frame.frame_format == "bruker_gfrm" and m.frame.n_bytes == len(raw)
    assert m.poni is not None and m.poni.complete and m.poni.parsed["Distance"] == 0.15
    assert m.detector["x_pixel_count"] == {"value": 8, "units": "px"}
    assert m.acquisition["exposure_time"] == {"value": 10.0, "units": "s"}
    assert m.calibration_session_uids == (CAL_UID,) and m.calibration_dependencies_resolved is True
    assert m.container_qc == (("symmetry", "PASS"),)
    assert m.validity["mask_datasets"] == ()
    assert m.subject_label == "SYNTH-SUBJECT-A"
    assert "SYNTH-SUBJECT-A" not in repr(m)


def test_summary_is_aggregate_only(container):
    summary = build_measurement_inventory(container).summary()
    text = json.dumps(summary)
    for forbidden in ("SYNTH-SUBJECT-A", SAMPLE_UID_L, "/sessions/", str(container), "sha256:"):
        assert forbidden not in text


@pytest.mark.parametrize("layout", ["single", "archive"])
def test_single_session_and_archive_layouts(tmp_path, layout):
    sessions = standard_sessions()
    if layout == "single":
        sessions = sessions[1:2]
    path = write_container(tmp_path / "c.h5", sessions, layout=layout,
                           fmt="xrd-session-archive" if layout == "archive" else "xrd-session")
    inv = build_measurement_inventory(path)
    assert inv.status == STATUS_OK
    assert inv.report["counts"]["sessions"] == len(sessions)
    assert inv.report["measurements_by_role"]["TISSUE_SAMPLE"] == 3 * (len(sessions) - (layout == "archive"))


@pytest.mark.parametrize("fmt,version,reason", [
    ("xrd-other", "0.3", "container_format_unsupported"),
    ("xrd-session", "0.2", "schema_version_unsupported"),
    ("xrd-session", "0.4", "schema_version_unsupported"),
])
def test_unsupported_schema_is_explicit(tmp_path, fmt, version, reason):
    path = write_container(tmp_path / "c.h5", standard_sessions(), fmt=fmt, schema_version=version)
    inv = build_measurement_inventory(path)
    assert inv.status == STATUS_UNSUPPORTED_SCHEMA and not inv.supported
    assert reason in inv.reasons and inv.measurements == ()


def test_detector_scoped_v1_is_reported_unsupported(tmp_path):
    path = tmp_path / "legacy.h5"
    with h5py.File(path, "w") as h5:
        group = h5.create_group("SYNTHETIC_GROUP")
        group.attrs["layout_version"] = "detector_scoped_v1"
        group.create_dataset("frame", data=[[1.0, 2.0], [3.0, 4.0]])
    inv = build_measurement_inventory(path)
    assert inv.status == STATUS_UNSUPPORTED_SCHEMA
    assert "legacy_layout_unsupported:detector_scoped_v1" in inv.reasons
    assert "container_format_missing" in inv.reasons


def test_non_hdf5_and_missing_file(tmp_path):
    bad = tmp_path / "x.h5"
    bad.write_bytes(b"not hdf5")
    assert build_measurement_inventory(bad).reasons == ("container_not_hdf5",)
    assert build_measurement_inventory(tmp_path / "missing.h5").reasons == ("container_unreadable",)


def test_derived_representations_are_reported_not_used(tmp_path):
    sessions = standard_sessions()
    first = sessions[1].sets[0]
    first.derived = ("raw/data", "integration/q", "integration/i", "measurement_data")
    path = write_container(tmp_path / "c.h5", sessions)
    inv = build_measurement_inventory(path)
    present = inv.report["derived_representations"]["present"]
    assert present == {"raw/data": 1, "integration/q": 1, "integration/i": 1,
                       "measurements/det_#_ash#x#/data": 1}
    assert inv.report["derived_representations"]["used_as_input"] is False
    record = next(m for m in inv.measurements if m.set_name == first.name and m.session_uid == SAMPLE_UID_L)
    assert record.frame.h5_path.endswith("/raw_file")
    assert inv.frame_bytes(record) == first.frame


def test_duplicate_frames_missing_poni_and_unresolved_dependency(tmp_path):
    sessions = standard_sessions()
    sessions[2].sets[0].frame = sessions[1].sets[0].frame  # same frame in two sessions
    sessions[1].sets[1].poni = None
    sessions[1].depends_on = ("00000000-0000-4000-8000-0000000000ff",)
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions))
    dup = inv.report["duplicates"]
    assert dup == {"duplicate_frame_groups": 1, "measurements_in_duplicate_groups": 2,
                   "cross_session_duplicate_groups": 1}
    assert inv.report["poni"]["sets_without_poni"] == 1
    assert inv.report["poni"]["tissue_measurements_missing_poni"] == 1
    assert inv.report["calibration_dependencies"]["measurements_with_unresolved_dependencies"] == 4


def test_unknown_frame_format_and_bad_poni(tmp_path):
    sessions = standard_sessions()
    sessions[1].sets[0].frame = b"\x00\x01not-a-gfrm"
    sessions[1].sets[1].poni = "poni_version: 2.1\nDistance: abc\n"
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions))
    assert inv.report["frame_formats"] == {"bruker_gfrm": 8, "unknown": 1}
    errors = inv.report["poni"]["parse_errors"]
    assert errors["poni_value_not_numeric:Distance"] == 1
    assert errors["poni_key_missing:Poni1"] == 1


def test_parse_poni_does_not_derive_geometry():
    info = parse_poni("Distance: 0.1\nPoni1: 0\nPoni2: 0\nRot1: 0\nRot2: 0\nRot3: 0\nWavelength: 1e-10\n")
    assert info.complete and set(info.parsed) == {"Distance", "Poni1", "Poni2", "Rot1", "Rot2", "Rot3", "Wavelength"}


def test_optional_frame_decode_with_fabio(tmp_path):
    pytest.importorskip("fabio")
    sessions = standard_sessions(frame=lambda tag: real_gfrm(seed=len(tag) + sum(tag.encode())))
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions), decode_frames=True)
    decode = inv.report["frame_decode"]
    assert decode["status"] == {"ok": 9}
    assert decode["decoded_shapes"] == {"(12, 8)|int32": 9}


def test_failed_decode_is_reported(tmp_path):
    pytest.importorskip("fabio")
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", standard_sessions()),
                                      decode_frames=True)
    assert set(inv.report["frame_decode"]["status"]) == {"failed"}


# --- MRI layout behaviour unchanged --------------------------------------------


def test_mri_layout_detection_is_unchanged(container):
    assert [a.name for a in legacy_layouts._BUILTIN_ADAPTERS] == [
        "canonical", "calibration_sample", "session_layout", "matador_raw",
    ]
    with h5py.File(container, "r") as h5:
        with pytest.raises(H5ContainerError):
            legacy_layouts.detect_layout(h5)
        adapter = legacy_layouts.detect_inventory_adapter(h5)
    assert isinstance(adapter, XrdSessionV03InventoryAdapter)
    assert adapter not in legacy_layouts._BUILTIN_ADAPTERS


def test_inventory_adapter_refuses_mri_prediction_context(container):
    adapter = XrdSessionV03InventoryAdapter()
    with h5py.File(container, "r") as h5:
        with pytest.raises(H5ContainerError, match="research_inventory_only"):
            adapter.resolve_prediction_context(h5, "a", "b")
        with pytest.raises(H5ContainerError, match="research_inventory_only"):
            adapter.normalize_to_canonical(h5)


def test_inventory_adapter_registration_is_idempotent():
    before = legacy_layouts.inventory_adapters()
    legacy_layouts.register_inventory_adapter(XrdSessionV03InventoryAdapter())
    assert legacy_layouts.inventory_adapters() == before
    with pytest.raises(TypeError):
        legacy_layouts.register_inventory_adapter(legacy_layouts.CanonicalH5LayoutAdapter())


def test_h5_reader_never_imports_an_extractor(container):
    source = (SRC / "bremen/platform/sources/xrd_session_inventory.py").read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(m.startswith(("bremen.platform.research", "importlib")) for m in imported)
    code = (
        "import sys; from bremen.platform.sources.xrd_session_inventory import build_measurement_inventory;"
        f"inv = build_measurement_inventory({str(container)!r});"
        "assert inv.status == 'OK';"
        "assert not any(k.startswith('bremen.platform.research') for k in sys.modules), 'extractor loaded'"
    )
    subprocess.run([sys.executable, "-c", code], check=True, env={"PYTHONPATH": str(SRC)},
                   capture_output=True, text=True)


def test_sample_session_without_recognised_side(tmp_path):
    sessions = standard_sessions()
    sessions[1] = SessionSpec(SAMPLE_UID_L, "SAMPLE", [
        SetSpec("set_001_sample_main", "SAMPLE", "Sample Main", fake_gfrm("x"))],
        subject="SYNTH-SUBJECT-B", sample_type="UNKNOWN ORGAN", depends_on=(CAL_UID,))
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions))
    assert inv.report["sample_sessions_missing_side"] == 1
    record = next(m for m in inv.measurements if m.session_uid == SAMPLE_UID_L)
    assert record.side is None  # never guessed
