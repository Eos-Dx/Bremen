"""Research measurement inventory for ``xrd-session`` / ``xrd-session-archive`` 0.3.

This is a *research-neutral* reader.  It does not resolve an MRI bilateral
:class:`~bremen.platform.sources.legacy_layouts.H5PredictionContext` and it is
not part of the clinical ``detect_layout`` order (MRI layout detection is
unchanged).  It produces a :class:`MeasurementInventory`: one record per
native detector frame with its identity, role, geometry text, calibration
metadata, grouping keys and a compatibility + QC report.

Rules (owner decision, research H5 integration):

- read-only; the container is never modified;
- the native measurement is the stored detector file (``raw_file``); derived
  representations present in a container (``raw/data``, ``measurements/*/data``,
  ``integration/q``, ``integration/i`` ...) are *reported*, never used as input;
- nothing is reconstructed, substituted or invented: missing PONI stays
  missing, missing side stays ``None``, unparsable metadata is reported;
- no feature mathematics lives here and no feature extractor is imported;
  geometry is parsed only as PONI key/value text;
- subject labels read from the container are opaque, confidential grouping
  keys: they are never logged and never appear in :meth:`summary`.

Supported identities: root ``format`` in ``{"xrd-session",
"xrd-session-archive"}`` with ``schema_version == "0.3"``.  Anything else is an
explicit ``UNSUPPORTED_SCHEMA`` result with reasons (including the legacy
``detector_scoped_v1`` layout).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import h5py

from bremen.platform.sources.legacy_layouts import (
    H5LayoutAdapter,
    H5PredictionContext,
    register_inventory_adapter,
)

_log = logging.getLogger(__name__)

INVENTORY_SCHEMA = "bremen.research.measurement-inventory.v1"
STATUS_OK = "OK"
STATUS_UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"

SUPPORTED_FORMATS = frozenset({"xrd-session", "xrd-session-archive"})
SUPPORTED_SCHEMA_VERSIONS = frozenset({"0.3"})
UNSUPPORTED_LEGACY_LAYOUTS = frozenset({"detector_scoped_v1"})

FRAME_FORMAT_BRUKER_GFRM = "bruker_gfrm"
FRAME_FORMAT_UNKNOWN = "unknown"
_GFRM_MAGIC = b"FORMAT :"

#: Bremen's normalized measurement-role vocabulary (aligned with the
#: scientific feature library's role names).  Only the exact container pair
#: (``SAMPLE``, ``Sample Main``) is the tissue measurement; everything else
#: keeps its container category.  The raw category/name are always kept.
ROLE_TISSUE = "TISSUE_SAMPLE"
_CATEGORY_ROLES = {
    "SAMPLE": "SAMPLE_OTHER",
    "ANALYTICAL": "ANALYTICAL",
    "CALIBRATION": "CALIBRATION",
    "SYSTEM": "SYSTEM",
}

#: Children of a set group that are part of the native 0.3 structure.
_NATIVE_SET_CHILDREN = frozenset(
    {"acquisition", "artifacts", "detector_set", "measurements", "metadata", "qc"}
)
#: Children of a measurement group that are the native frame (others are
#: derived representations).
_NATIVE_FRAME_DATASET = "raw_file"
_PONI_REQUIRED_KEYS = ("Distance", "Poni1", "Poni2", "Rot1", "Rot2", "Rot3", "Wavelength")
_PONI_FLOAT_KEYS = _PONI_REQUIRED_KEYS
_MASK_NAME_TOKENS = ("mask", "valid")


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PoniInfo:
    """PONI text of a set plus its key/value parse (no geometry derivation)."""

    text: str
    sha256: str
    parsed: Mapping[str, Any]
    parse_errors: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.parse_errors


@dataclass(frozen=True)
class FrameReference:
    """Reference to one native detector frame stored in the container."""

    h5_path: str
    frame_format: str
    n_bytes: int
    sha256: str
    decode_status: str = "not_attempted"  # not_attempted|ok|failed|decoder_unavailable
    decoded_shape: tuple[int, ...] | None = None
    decoded_dtype: str | None = None


@dataclass(frozen=True)
class MeasurementRecord:
    """One native measurement (one detector frame of one set)."""

    measurement_id: str  # "sha256:<frame digest>"
    session_uid: str | None
    session_category: str | None
    set_name: str
    set_uid: str | None
    category: str | None
    type_name: str | None
    role: str
    detector_key: str
    detector_id: str | None
    detector_set_id: str | None
    frame: FrameReference
    poni: PoniInfo | None
    detector: Mapping[str, Any]
    acquisition: Mapping[str, Any]
    acquired_at: str | None
    set_approved: bool | None
    container_qc: tuple[tuple[str, str | None], ...]
    validity: Mapping[str, Any]
    derived_representations: tuple[str, ...]
    #: Opaque, confidential grouping key (never logged, never summarized).
    subject_label: str | None = field(default=None, repr=False)
    side: str | None = None
    position: str | None = None
    is_rescan: bool | None = None
    calibration_session_uids: tuple[str, ...] = ()
    calibration_dependencies_resolved: bool | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class MeasurementInventory:
    """Research-neutral inventory of one container."""

    status: str
    adapter_name: str
    adapter_version: str
    identity: Mapping[str, Any]
    source_sha256: str | None
    measurements: tuple[MeasurementRecord, ...] = ()
    report: Mapping[str, Any] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    #: Local path used by :meth:`frame_bytes` (never part of :meth:`summary`).
    source_path: str | None = field(default=None, repr=False)

    @property
    def supported(self) -> bool:
        return self.status == STATUS_OK

    def frame_bytes(self, measurement: MeasurementRecord) -> bytes:
        """Read the native frame bytes of ``measurement`` (read-only open)."""
        if self.source_path is None:
            raise ValueError("inventory_has_no_source")
        with h5py.File(self.source_path, "r") as h5:
            data = bytes(h5[measurement.frame.h5_path][()])
        if "sha256:" + hashlib.sha256(data).hexdigest() != measurement.measurement_id:
            raise ValueError("frame_digest_mismatch")
        return data

    def summary(self) -> dict[str, Any]:
        """Aggregate-only, confidentiality-safe projection (no paths/labels)."""
        return {
            "schema": INVENTORY_SCHEMA,
            "status": self.status,
            "adapter": {"name": self.adapter_name, "version": self.adapter_version},
            "identity": dict(self.identity),
            "source_sha256": self.source_sha256,
            "reasons": list(self.reasons),
            "report": json.loads(json.dumps(self.report, default=str)),
        }


def unsupported(
    reasons: list[str] | tuple[str, ...],
    *,
    identity: Mapping[str, Any] | None = None,
    source_sha256: str | None = None,
    adapter_name: str = "none",
    adapter_version: str = "",
) -> MeasurementInventory:
    return MeasurementInventory(
        status=STATUS_UNSUPPORTED_SCHEMA,
        adapter_name=adapter_name,
        adapter_version=adapter_version,
        identity=dict(identity or {}),
        source_sha256=source_sha256,
        reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# Small safe readers
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if hasattr(value, "item") and not isinstance(value, str):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
    text = str(value).strip()
    return text or None


def _attr(obj: Any, key: str) -> str | None:
    try:
        return _text(obj.attrs.get(key))
    except Exception:  # noqa: BLE001 - unreadable attribute is "absent"
        return None


def _dataset_text(group: h5py.Group, name: str) -> str | None:
    item = group.get(name)
    if not isinstance(item, h5py.Dataset):
        return None
    try:
        return _text(item[()])
    except Exception:  # noqa: BLE001
        return None


def _json_dataset(group: h5py.Group, name: str) -> tuple[Any, bool]:
    """Return ``(value, present)``; ``value`` is ``None`` when unparsable."""
    text = _dataset_text(group, name)
    if text is None:
        return None, name in group
    try:
        return json.loads(text), True
    except ValueError:
        return None, True


def _scalar_with_units(group: h5py.Group, name: str) -> dict[str, Any] | None:
    item = group.get(name)
    if not isinstance(item, h5py.Dataset) or item.shape != ():
        return None
    try:
        value = item[()]
        value = value.item() if hasattr(value, "item") else value
    except Exception:  # noqa: BLE001
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return {"value": value, "units": _attr(item, "units")}


def parse_poni(text: str) -> PoniInfo:
    """Parse PONI key/value text.  Does not derive any geometry."""
    parsed: dict[str, Any] = {}
    errors: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if key in _PONI_FLOAT_KEYS:
            try:
                parsed[key] = float(value)
            except ValueError:
                errors.append(f"poni_value_not_numeric:{key}")
        elif key == "Detector_config":
            try:
                parsed[key] = json.loads(value)
            except ValueError:
                errors.append("poni_detector_config_not_json")
        else:
            parsed[key] = value
    for key in _PONI_REQUIRED_KEYS:
        if key not in parsed and f"poni_value_not_numeric:{key}" not in errors:
            errors.append(f"poni_key_missing:{key}")
    return PoniInfo(
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        parsed=parsed,
        parse_errors=tuple(errors),
    )


def _frame_format(head: bytes) -> str:
    return FRAME_FORMAT_BRUKER_GFRM if head.startswith(_GFRM_MAGIC) else FRAME_FORMAT_UNKNOWN


def _decode_gfrm(data: bytes) -> tuple[str, tuple[int, ...] | None, str | None]:
    """QC-only decode of a GFRM frame with fabio (optional dependency)."""
    try:
        from fabio.bruker100image import Bruker100Image
    except Exception:  # noqa: BLE001
        return "decoder_unavailable", None, None
    try:
        image = Bruker100Image().read(io.BytesIO(data))
        array = image.data
        return "ok", tuple(int(n) for n in array.shape), str(array.dtype)
    except Exception:  # noqa: BLE001 - never leak decoder internals
        return "failed", None, None


def _side_from_sample_type(value: str | None) -> str | None:
    if value is None:
        return None
    from bremen.platform.sources.legacy_layouts import _breast_type_to_side

    try:
        return _breast_type_to_side(value)
    except Exception:  # noqa: BLE001 - unrecognized side stays unknown
        return None


def _role(category: str | None, type_name: str | None) -> str:
    if category == "SAMPLE" and type_name == "Sample Main":
        return ROLE_TISSUE
    return _CATEGORY_ROLES.get(category or "", "UNKNOWN")


def _bool_attr(obj: Any, key: str) -> bool | None:
    text = _attr(obj, key)
    if text is None:
        return None
    lowered = text.lower()
    if lowered in ("true", "1"):
        return True
    if lowered in ("false", "0"):
        return False
    return None


# ---------------------------------------------------------------------------
# Identity / detection
# ---------------------------------------------------------------------------


def _find_legacy_layouts(h5: h5py.File) -> set[str]:
    found: set[str] = set()
    for obj in [h5, *(v for v in h5.values() if isinstance(v, h5py.Group))]:
        value = _attr(obj, "layout_version")
        if value is not None:
            found.add(value)
    return found


def container_identity(h5: h5py.File) -> dict[str, Any]:
    """Root identity; falls back to ``/session`` group attrs when root has none."""
    identity = {
        "format": _attr(h5, "format"),
        "schema_version": _attr(h5, "schema_version"),
        "container_type": _attr(h5, "container_type"),
        "identity_source": "root_attrs",
    }
    if identity["format"] is None and identity["schema_version"] is None:
        session = h5.get("session")
        if isinstance(session, h5py.Group):
            identity.update(
                format=_attr(session, "format"),
                schema_version=_attr(session, "schema_version"),
                container_type=_attr(session, "container_type"),
                identity_source="session_group_attrs",
            )
    legacy = sorted(_find_legacy_layouts(h5))
    if legacy:
        identity["layout_version"] = legacy
    return identity


def identity_problems(identity: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    for legacy in identity.get("layout_version", ()) or ():
        if legacy in UNSUPPORTED_LEGACY_LAYOUTS:
            reasons.append(f"legacy_layout_unsupported:{legacy}")
        else:
            reasons.append("legacy_layout_unknown")
    fmt = identity.get("format")
    version = identity.get("schema_version")
    if fmt not in SUPPORTED_FORMATS:
        reasons.append("container_format_unsupported" if fmt else "container_format_missing")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        reasons.append(
            "schema_version_unsupported" if version else "schema_version_missing"
        )
    return reasons


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SessionRef:
    group: h5py.Group
    archive_group_attrs: Mapping[str, Any]


def _session_groups(h5: h5py.File, fmt: str) -> Iterator[_SessionRef]:
    """Yield every session group (a group that holds a ``sets`` group)."""
    if fmt == "xrd-session":
        single = h5.get("session")
        if isinstance(single, h5py.Group) and isinstance(single.get("sets"), h5py.Group):
            yield _SessionRef(single, {})
        sessions = h5.get("sessions")
        if isinstance(sessions, h5py.Group):
            for key in sorted(sessions):
                wrapper = sessions[key]
                if not isinstance(wrapper, h5py.Group):
                    continue
                inner = wrapper.get("session")
                if isinstance(inner, h5py.Group) and isinstance(inner.get("sets"), h5py.Group):
                    yield _SessionRef(inner, {})
        return
    # xrd-session-archive: /<archive_group>/<session>/sets (upstream reader shape)
    for group_name in sorted(h5):
        archive_group = h5[group_name]
        if not isinstance(archive_group, h5py.Group):
            continue
        attrs = {k: _attr(archive_group, k) for k in archive_group.attrs}
        for session_name in sorted(archive_group):
            session = archive_group[session_name]
            if not isinstance(session, h5py.Group):
                continue
            if isinstance(session.get("sets"), h5py.Group):
                yield _SessionRef(session, attrs)
            elif isinstance(session.get("session"), h5py.Group) and isinstance(
                session["session"].get("sets"), h5py.Group
            ):
                yield _SessionRef(session["session"], attrs)


def _session_uid(session: h5py.Group) -> str | None:
    uid = _attr(session, "session_uid")
    if uid is None and session.parent is not None:
        uid = _attr(session.parent, "session_uid")
    return uid


def _calibration_dependencies(session: h5py.Group, archive_attrs: Mapping[str, Any]) -> tuple[tuple[str, ...], bool]:
    """Session uids this session depends on, and whether the list was readable."""
    uids: list[str] = []
    readable = True
    if "dependencies" in session:
        value, _ = _json_dataset(session, "dependencies")
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping) and _text(item.get("session_uid")):
                    uids.append(str(_text(item.get("session_uid"))))
        else:
            readable = False
    archive_uid = _text(archive_attrs.get("calibration_session_uid"))
    if archive_uid:
        uids.append(archive_uid)
    return tuple(dict.fromkeys(uids)), readable


def _detector_config(session: h5py.Group, detector_set_id: str | None, detector_id: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    sets = session.get("instrument/detector_sets")
    if not isinstance(sets, h5py.Group):
        return out
    for ds in sets.values():
        if not isinstance(ds, h5py.Group) or _attr(ds, "detector_set_id") != detector_set_id:
            continue
        detectors = ds.get("detectors")
        if not isinstance(detectors, h5py.Group):
            continue
        for det in detectors.values():
            if not isinstance(det, h5py.Group) or _attr(det, "detector_id") != detector_id:
                continue
            for key in ("manufacturer", "model", "material"):
                out[key] = _attr(det, key)
            for name in ("x_pixel_count", "y_pixel_count", "x_pixel_size", "y_pixel_size", "sensor_thickness"):
                out[name] = _scalar_with_units(det, name)
            return out
    return out


def _derived_names(group: h5py.Group, native: frozenset[str] | set[str]) -> list[str]:
    names: list[str] = []

    def walk(obj: h5py.Group, prefix: str) -> None:
        for key in obj:
            child = obj[key]
            rel = f"{prefix}{key}"
            if isinstance(child, h5py.Dataset):
                names.append(rel)
            elif isinstance(child, h5py.Group):
                walk(child, rel + "/")

    for key in group:
        if key in native:
            continue
        link = group.get(key, getlink=True)
        if isinstance(link, (h5py.SoftLink, h5py.ExternalLink)):
            continue  # references to other structure, not stored representations
        child = group[key]
        if isinstance(child, h5py.Dataset):
            names.append(key)
        elif isinstance(child, h5py.Group):
            walk(child, key + "/")
    return names


def _mask_like(group: h5py.Group) -> list[str]:
    found: list[str] = []

    def visit(name: str, obj: Any) -> None:
        last = name.rsplit("/", 1)[-1].lower()
        if isinstance(obj, h5py.Dataset) and any(tok in last for tok in _MASK_NAME_TOKENS):
            found.append(name)

    group.visititems(visit)
    return found


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class XrdSessionV03InventoryAdapter(H5LayoutAdapter):
    """``xrd-session`` / ``xrd-session-archive`` schema 0.3 inventory adapter.

    Research inventory only: the MRI prediction-context methods refuse
    explicitly, and this adapter is never part of :func:`detect_layout`.
    """

    name = "xrd_session_v03"
    version = "v1"

    def detect(self, h5_file: h5py.File) -> bool:
        identity = container_identity(h5_file)
        return identity.get("format") in SUPPORTED_FORMATS

    def resolve_prediction_context(self, h5_file, target_scan_ref, control_scan_ref) -> H5PredictionContext:
        from bremen.platform.sources.preflight import H5ContainerError

        raise H5ContainerError("research_inventory_only")

    def normalize_to_canonical(self, h5_file):
        from bremen.platform.sources.preflight import H5ContainerError

        raise H5ContainerError("research_inventory_only")

    # -- inventory --------------------------------------------------------

    def inventory(
        self,
        h5: h5py.File,
        *,
        source_sha256: str | None = None,
        source_path: str | None = None,
        decode_frames: bool = False,
    ) -> MeasurementInventory:
        identity = container_identity(h5)
        problems = identity_problems(identity)
        if problems:
            return unsupported(
                problems, identity=identity, source_sha256=source_sha256,
                adapter_name=self.name, adapter_version=self.version,
            )
        fmt = str(identity["format"])
        records: list[MeasurementRecord] = []
        counters: dict[str, Counter] = {
            k: Counter() for k in (
                "sessions_by_category", "sets_by_category", "sets_by_type",
                "measurements_by_role", "measurements_by_category",
                "measurements_by_detector", "frame_formats", "derived_representations",
                "other_artifacts", "decode_status", "decoded_shapes",
                "poni_parse_errors", "container_qc_verdicts", "notes",
            )
        }
        n_sessions = n_sets = 0
        sets_with_poni = sets_without_poni = sets_without_measurements = 0
        session_uids: set[str] = set()
        pending_dependencies: list[tuple[int, tuple[str, ...]]] = []
        sessions_missing_side = 0
        subjects: set[str] = set()
        mask_datasets = 0

        for ref in _session_groups(h5, fmt):
            session = ref.group
            n_sessions += 1
            uid = _session_uid(session)
            if uid:
                session_uids.add(uid)
            s_category = _attr(session, "category")
            counters["sessions_by_category"][s_category or "UNKNOWN"] += 1
            subject = _dataset_text(session, "sample/patient_name")
            sample_type = _dataset_text(session, "sample/sample_type")
            side = _side_from_sample_type(sample_type)
            if subject:
                subjects.add(subject)
            if s_category == "SAMPLE" and side is None:
                sessions_missing_side += 1
            deps, deps_readable = _calibration_dependencies(session, ref.archive_group_attrs)
            if not deps_readable:
                counters["notes"]["session_dependencies_unreadable"] += 1

            for set_name in sorted(session["sets"]):
                set_group = session["sets"][set_name]
                if not isinstance(set_group, h5py.Group):
                    continue
                n_sets += 1
                category = _attr(set_group, "measurement_type_category")
                type_name = _attr(set_group, "measurement_type_name")
                counters["sets_by_category"][category or "UNKNOWN"] += 1
                counters["sets_by_type"][f"{category}|{type_name}"] += 1
                notes: list[str] = []

                poni: PoniInfo | None = None
                artifacts = set_group.get("artifacts")
                if isinstance(artifacts, h5py.Group):
                    for art in artifacts:
                        if art != "poni":
                            counters["other_artifacts"][art] += 1
                    poni_text = _dataset_text(artifacts, "poni") if "poni" in artifacts else None
                    if poni_text:
                        poni = parse_poni(poni_text)
                        for err in poni.parse_errors:
                            counters["poni_parse_errors"][err] += 1
                if poni is None:
                    sets_without_poni += 1
                else:
                    sets_with_poni += 1

                metadata, md_present = _json_dataset(set_group, "metadata")
                position = is_rescan = None
                if md_present and metadata is None:
                    notes.append("set_metadata_unparsable")
                if isinstance(metadata, Mapping):
                    omniscan = metadata.get("omniscan")
                    if isinstance(omniscan, Mapping):
                        position = _text(omniscan.get("position"))
                        rescan = omniscan.get("is_rescan")
                        is_rescan = rescan if isinstance(rescan, bool) else None

                acquisition: dict[str, Any] = {}
                acq = set_group.get("acquisition")
                if isinstance(acq, h5py.Group):
                    for name in sorted(acq):
                        value = _scalar_with_units(acq, name)
                        if value is not None:
                            acquisition[name] = value

                container_qc: list[tuple[str, str | None]] = []
                qc = set_group.get("qc")
                if isinstance(qc, h5py.Group):
                    for check in sorted(qc):
                        check_group = qc[check]
                        name = _attr(check_group, "check_name") or check
                        verdict = _attr(check_group, "verdict")
                        container_qc.append((name, verdict))
                        counters["container_qc_verdicts"][f"{name}|{verdict}"] += 1

                derived = _derived_names(set_group, _NATIVE_SET_CHILDREN)
                masks = _mask_like(set_group)
                mask_datasets += len(masks)
                detector_set_id = _attr(set_group, "detector_set_id")

                measurements = set_group.get("measurements")
                frame_groups = (
                    [(k, measurements[k]) for k in sorted(measurements) if isinstance(measurements[k], h5py.Group)]
                    if isinstance(measurements, h5py.Group) else []
                )
                if not frame_groups:
                    sets_without_measurements += 1
                for det_key, det_group in frame_groups:
                    det_derived = [f"measurements/{det_key}/{n}" for n in _derived_names(det_group, {_NATIVE_FRAME_DATASET})]
                    all_derived = tuple(derived + det_derived)
                    for name in all_derived:
                        counters["derived_representations"][_generic(name)] += 1
                    raw = det_group.get(_NATIVE_FRAME_DATASET)
                    if not isinstance(raw, h5py.Dataset) or raw.dtype.kind not in "uiV" or raw.ndim != 1:
                        counters["notes"]["native_frame_missing"] += 1
                        continue
                    data = bytes(raw[()])
                    digest = hashlib.sha256(data).hexdigest()
                    frame_format = _frame_format(data[:16])
                    decode = ("not_attempted", None, None)
                    if decode_frames and frame_format == FRAME_FORMAT_BRUKER_GFRM:
                        decode = _decode_gfrm(data)
                        counters["decode_status"][decode[0]] += 1
                        if decode[1] is not None:
                            counters["decoded_shapes"][f"{decode[1]}|{decode[2]}"] += 1
                    del data
                    detector_id = _attr(det_group, "detector_id")
                    role = _role(category, type_name)
                    counters["measurements_by_role"][role] += 1
                    counters["measurements_by_category"][category or "UNKNOWN"] += 1
                    counters["measurements_by_detector"][_generic(det_key)] += 1
                    counters["frame_formats"][frame_format] += 1
                    records.append(
                        MeasurementRecord(
                            measurement_id=f"sha256:{digest}",
                            session_uid=uid,
                            session_category=s_category,
                            set_name=set_name,
                            set_uid=_attr(set_group, "set_uid"),
                            category=category,
                            type_name=type_name,
                            role=role,
                            detector_key=det_key,
                            detector_id=detector_id,
                            detector_set_id=detector_set_id,
                            frame=FrameReference(
                                h5_path=raw.name,
                                frame_format=frame_format,
                                n_bytes=int(raw.shape[0]),
                                sha256=digest,
                                decode_status=decode[0],
                                decoded_shape=decode[1],
                                decoded_dtype=decode[2],
                            ),
                            poni=poni,
                            detector=_detector_config(session, detector_set_id, detector_id),
                            acquisition=acquisition,
                            acquired_at=_attr(set_group, "created_at"),
                            set_approved=_bool_attr(set_group, "is_approved"),
                            container_qc=tuple(container_qc),
                            validity={
                                "mask_datasets": tuple(masks),
                                "detector_config_mask_keys": _config_mask_keys(poni),
                            },
                            derived_representations=all_derived,
                            subject_label=subject,
                            side=side,
                            position=position,
                            is_rescan=is_rescan,
                            calibration_session_uids=deps,
                            notes=tuple(notes),
                        )
                    )
                    pending_dependencies.append((len(records) - 1, deps))

        # Resolve calibration dependencies against sessions in this container.
        missing_dependency_measurements = 0
        for index, deps in pending_dependencies:
            resolved = all(d in session_uids for d in deps) if deps else None
            if resolved is False:
                missing_dependency_measurements += 1
            records[index] = _replace(records[index], calibration_dependencies_resolved=resolved)

        by_digest: dict[str, list[MeasurementRecord]] = {}
        for record in records:
            by_digest.setdefault(record.measurement_id, []).append(record)
        duplicate_groups = [g for g in by_digest.values() if len(g) > 1]
        cross_session = sum(1 for g in duplicate_groups if len({r.session_uid for r in g}) > 1)

        missing_poni_measurements = sum(1 for r in records if r.poni is None)
        tissue = [r for r in records if r.role == ROLE_TISSUE]
        units: dict[tuple[Any, Any], list[MeasurementRecord]] = {}
        for record in tissue:
            units.setdefault((record.subject_label, record.side), []).append(record)
        per_unit = Counter(len(v) for v in units.values())
        mixed_detector_units = sum(
            1 for v in units.values() if len({_generic(r.detector_key) for r in v}) > 1
        )
        report = {
            "counts": {
                "sessions": n_sessions,
                "sets": n_sets,
                "measurements": len(records),
                "distinct_subject_labels": len(subjects),
                "sets_without_measurements": sets_without_measurements,
            },
            "sessions_by_category": dict(counters["sessions_by_category"]),
            "sets_by_category": dict(counters["sets_by_category"]),
            "sets_by_type": dict(counters["sets_by_type"]),
            "measurements_by_role": dict(counters["measurements_by_role"]),
            "measurements_by_category": dict(counters["measurements_by_category"]),
            "measurements_by_detector": dict(counters["measurements_by_detector"]),
            "frame_formats": dict(counters["frame_formats"]),
            "poni": {
                "sets_with_poni": sets_with_poni,
                "sets_without_poni": sets_without_poni,
                "measurements_missing_poni": missing_poni_measurements,
                "tissue_measurements_missing_poni": sum(
                    1 for r in records if r.poni is None and r.role == ROLE_TISSUE
                ),
                "parse_errors": dict(counters["poni_parse_errors"]),
            },
            "derived_representations": {
                "present": dict(counters["derived_representations"]),
                "used_as_input": False,
            },
            "other_artifacts": dict(counters["other_artifacts"]),
            "validity": {
                "mask_datasets_found": mask_datasets,
                "note": "no mask is reconstructed; absent masks stay absent",
            },
            "calibration_dependencies": {
                "measurements_with_dependencies": sum(1 for _, d in pending_dependencies if d),
                "measurements_with_unresolved_dependencies": missing_dependency_measurements,
            },
            "sample_sessions_missing_side": sessions_missing_side,
            "tissue": {
                "measurements": len(tissue),
                "by_side": dict(Counter(r.side or "UNKNOWN" for r in tissue)),
                "by_position": dict(Counter(r.position or "UNKNOWN" for r in tissue)),
                "missing_position": sum(1 for r in tissue if r.position is None),
                "missing_subject_label": sum(1 for r in tissue if r.subject_label is None),
                "organ_units": len(units),
                "measurements_per_organ_unit": {str(k): v for k, v in sorted(per_unit.items())},
                "organ_units_with_mixed_detectors": mixed_detector_units,
            },
            "duplicates": {
                "duplicate_frame_groups": len(duplicate_groups),
                "measurements_in_duplicate_groups": sum(len(g) for g in duplicate_groups),
                "cross_session_duplicate_groups": cross_session,
            },
            "container_qc_verdicts": dict(counters["container_qc_verdicts"]),
            "frame_decode": {
                "attempted": decode_frames,
                "status": dict(counters["decode_status"]),
                "decoded_shapes": dict(counters["decoded_shapes"]),
            },
            "notes": dict(counters["notes"]),
            "rescans": sum(1 for r in records if r.is_rescan),
            "sets_not_approved": sum(1 for r in records if r.set_approved is False),
        }
        return MeasurementInventory(
            status=STATUS_OK,
            adapter_name=self.name,
            adapter_version=self.version,
            identity=identity,
            source_sha256=source_sha256,
            measurements=tuple(records),
            report=report,
            source_path=source_path,
        )


def _config_mask_keys(poni: PoniInfo | None) -> tuple[str, ...]:
    config = poni.parsed.get("Detector_config") if poni else None
    if not isinstance(config, Mapping):
        return ()
    return tuple(k for k in config if isinstance(k, str) and "mask" in k.lower())


def _replace(record: MeasurementRecord, **changes: Any) -> MeasurementRecord:
    from dataclasses import replace

    return replace(record, **changes)


def _generic(name: str) -> str:
    """Structure name with digits collapsed (``det_1_ash512x768`` -> ``det_#_ash#x#``)."""
    import re

    return re.sub(r"\d+", "#", name)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_measurement_inventory(
    path: str | Path, *, decode_frames: bool = False
) -> MeasurementInventory:
    """Open ``path`` read-only and build its research measurement inventory.

    Never raises for an unsupported or unreadable container: the result is an
    explicit ``UNSUPPORTED_SCHEMA`` inventory with reasons.
    """
    from bremen.platform.sources.legacy_layouts import detect_inventory_adapter

    path = str(path)
    try:
        source_sha256 = sha256_file(path)
    except OSError:
        return unsupported(["container_unreadable"])
    try:
        h5 = h5py.File(path, "r")
    except Exception:  # noqa: BLE001 - not an HDF5 container
        return unsupported(["container_not_hdf5"], source_sha256=source_sha256)
    with h5:
        adapter = detect_inventory_adapter(h5)
        if adapter is None:
            identity = container_identity(h5)
            reasons = identity_problems(identity) or ["no_inventory_adapter"]
            return unsupported(reasons, identity=identity, source_sha256=source_sha256)
        return adapter.inventory(
            h5, source_sha256=source_sha256, source_path=path, decode_frames=decode_frames,
        )


register_inventory_adapter(XrdSessionV03InventoryAdapter())
