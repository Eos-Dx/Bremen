"""Synthetic, structurally faithful ``xrd-session`` 0.3 containers for tests.

Everything here is generated: subject labels, uuids, frames and PONI text are
synthetic.  Frames are tiny byte strings starting with the Bruker GFRM magic
(``FORMAT :``) unless a real fabio-written frame is requested.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import h5py
import numpy as np

STR = h5py.string_dtype("utf-8")

PONI_TEXT = """# Nota: C-Order, 1 refers to the Y axis, 2 to the X axis
# Synthetic PONI for tests
poni_version: 2.1
Detector: Detector
Detector_config: {"pixel1": 7.5e-05, "pixel2": 7.5e-05, "max_shape": [12, 8], "orientation": 3}
Distance: 0.15
Poni1: 0.0004
Poni2: 0.0003
Rot1: 0.0
Rot2: 0.0
Rot3: 0.0
Wavelength: 1.54e-10
"""


def fake_gfrm(tag: str) -> bytes:
    return b"FORMAT :        100" + b" " * 61 + tag.encode("utf-8")


def real_gfrm(seed: int = 0, shape: tuple[int, int] = (12, 8)) -> bytes:
    """A minimal valid GFRM frame written by fabio (requires fabio)."""
    import os
    import tempfile

    from fabio.bruker100image import Bruker100Image

    data = (np.arange(shape[0] * shape[1], dtype=np.int32).reshape(shape) + seed) % 97
    fd, path = tempfile.mkstemp(suffix=".gfrm")
    os.close(fd)
    try:
        Bruker100Image(data=data).write(path)
        return Path(path).read_bytes()
    finally:
        os.unlink(path)


@dataclass
class SetSpec:
    name: str
    category: str
    type_name: str
    frame: bytes
    poni: str | None = PONI_TEXT
    position: str | None = None
    derived: tuple[str, ...] = ()  # e.g. ("raw/data", "integration/q", "measurement_data")
    detector_key: str = "det_1_ash12x8"


@dataclass
class SessionSpec:
    uid: str
    category: str
    sets: list[SetSpec]
    subject: str | None = None
    sample_type: str | None = None
    depends_on: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


def _write_session(group: h5py.Group, spec: SessionSpec) -> None:
    group.attrs["NX_class"] = "NXentry"
    group.attrs["category"] = spec.category
    group.attrs["session_uid"] = spec.uid
    group.attrs["status"] = "COMPLETED"
    if spec.subject is not None:
        sample = group.create_group("sample")
        sample.create_dataset("patient_name", data=spec.subject, dtype=STR)
        sample.create_dataset("sample_type", data=spec.sample_type or "", dtype=STR)
        sample.create_dataset("name", data="synthetic", dtype=STR)
    if spec.depends_on:
        deps = [{"role": "calibration", "session_uid": u, "session_pk": 1} for u in spec.depends_on]
        group.create_dataset("dependencies", data=json.dumps(deps), dtype=STR)
    inst = group.create_group("instrument")
    inst.create_dataset("wavelength", data=1.54)
    ds = inst.create_group("detector_sets/ds_1_ash12x8-set")
    ds.attrs["detector_set_id"] = "ds_1"
    det = ds.create_group("detectors/det_1_ash12x8")
    det.attrs["detector_id"] = "det_1"
    det.attrs["manufacturer"] = "Synthetic"
    det.attrs["model"] = "SYN-12x8"
    for name, value, units in (("x_pixel_count", 8, "px"), ("y_pixel_count", 12, "px"),
                               ("x_pixel_size", 75.0, "um"), ("y_pixel_size", 75.0, "um")):
        item = det.create_dataset(name, data=value)
        item.attrs["units"] = units
    sets = group.create_group("sets")
    for s in spec.sets:
        sg = sets.create_group(s.name)
        sg.attrs["measurement_type_category"] = s.category
        sg.attrs["measurement_type_name"] = s.type_name
        sg.attrs["detector_set_id"] = "ds_1"
        sg.attrs["set_uid"] = f"{spec.uid}-{s.name}"
        sg.attrs["created_at"] = "2000-01-01T00:00:00Z"
        sg.attrs["is_approved"] = "True"
        sg["detector_set"] = h5py.SoftLink(ds.name)
        acq = sg.create_group("acquisition")
        exp = acq.create_dataset("exposure_time", data=10.0)
        exp.attrs["units"] = "s"
        if s.poni is not None:
            sg.create_group("artifacts").create_dataset("poni", data=s.poni, dtype=STR)
        if s.position is not None:
            md = {"omniscan": {"position": s.position, "is_rescan": False}}
            sg.create_dataset("metadata", data=json.dumps(md), dtype=STR)
        qc = sg.create_group("qc/qc_1_symmetry")
        qc.attrs["check_name"] = "symmetry"
        qc.attrs["verdict"] = "PASS"
        mg = sg.create_group(f"measurements/{s.detector_key}")
        mg.attrs["detector_id"] = "det_1"
        mg.attrs["file_path"] = "synthetic.gfrm"
        mg.create_dataset("raw_file", data=np.frombuffer(s.frame, dtype=np.uint8))
        for derived in s.derived:
            if derived == "measurement_data":
                mg.create_dataset("data", data=np.zeros((12, 8), dtype=np.float32))
            else:
                sg.create_dataset(derived, data=np.zeros((4,), dtype=np.float64))


def write_container(path: Path, sessions: list[SessionSpec], *, fmt: str = "xrd-session",
                    schema_version: str = "0.3", layout: str = "combined") -> Path:
    with h5py.File(path, "w") as h5:
        h5.attrs["format"] = fmt
        h5.attrs["schema_version"] = schema_version
        h5.attrs["container_type"] = "combined" if layout == "combined" else "session"
        if layout == "combined":
            root = h5.create_group("sessions")
            for spec in sessions:
                wrapper = root.create_group(spec.uid)
                wrapper.attrs["session_uid"] = spec.uid
                _write_session(wrapper.create_group("session"), spec)
        elif layout == "single":
            _write_session(h5.create_group("session"), sessions[0])
        elif layout == "archive":
            archive = h5.create_group("archive_1")
            for spec in sessions:
                _write_session(archive.create_group(spec.uid), spec)
        else:  # pragma: no cover
            raise ValueError(layout)
    return path


CAL_UID = "00000000-0000-4000-8000-000000000001"
SAMPLE_UID_L = "00000000-0000-4000-8000-000000000002"
SAMPLE_UID_R = "00000000-0000-4000-8000-000000000003"


def standard_sessions(*, frame=fake_gfrm) -> list[SessionSpec]:
    """One calibration session + LEFT/RIGHT sample sessions of one subject."""
    cal = SessionSpec(CAL_UID, "CALIBRATION", [
        SetSpec("set_001_silver_behenate", "CALIBRATION", "Silver Behenate", frame("cal-agbh")),
    ])
    sessions = [cal]
    for uid, side in ((SAMPLE_UID_L, "LEFT BREAST"), (SAMPLE_UID_R, "RIGHT BREAST")):
        sets = [
            SetSpec(f"set_00{i}_sample_main", "SAMPLE", "Sample Main",
                    frame(f"{side}-{i}"), position=f"P{i}")
            for i in (1, 2, 3)
        ]
        sets.append(SetSpec("set_004_sample_transmission", "ANALYTICAL", "Sample Transmission",
                            frame(f"{side}-tr")))
        sessions.append(SessionSpec(uid, "SAMPLE", sets, subject="SYNTH-SUBJECT-A",
                                    sample_type=side, depends_on=(CAL_UID,)))
    return sessions
