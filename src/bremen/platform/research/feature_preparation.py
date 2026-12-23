"""Research feature preparation: inventory -> selection -> extraction -> Worker input.

Pipeline (no feature mathematics here; the extractor owns it):

1. A :class:`~bremen.platform.sources.xrd_session_inventory.MeasurementInventory`
   (unsupported containers stop here with ``UNSUPPORTED_SCHEMA``).
2. The release runtime ``feature_vector`` block selects the extractor by its
   input feature contract id (``feature_set``); see
   :mod:`bremen.platform.research.feature_extractors`.
3. Measurements are selected by the extractor's declared ``requirements()``
   (roles, frame formats, PONI, geometry families, ...).  Nothing is
   substituted: a measurement that does not meet a requirement is
   ``NOT_EVALUABLE`` with a reason.
4. Each selected measurement is extracted by the extractor.
5. Measurements are grouped into analysis units (default: organ = opaque
   subject label + side) and turned into the Worker's feature matrix as the
   release declares:

   - ``feature_vector.aggregation`` (``"median"``/``"none"``) is the Worker's
     *score-level* aggregation (it medians per-row probabilities).  Bremen
     therefore emits one row per contributing measurement and never pre-
     aggregates features for it;
   - only when the release (or extractor) explicitly declares
     ``feature_aggregation: "median"`` does Bremen emit one per-dimension
     median row, over valid values only.

   Any dimension that cannot be made valid makes the unit ``NOT_EVALUABLE``
   — never a negative result.

Outputs carry no subject label: units are identified by a digest of their
measurement ids, and provenance records the input source digest, the
measurement ids, the extractor identity + lineage digest and QC.
"""

from __future__ import annotations

import hashlib
import math
import statistics
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Self

from bremen.platform.research.feature_extractors import (
    GEOMETRY_FAMILY_DEFERRED,
    ExtractorRecord,
    FeatureExtractorError,
    SelectedExtractor,
    contract_id_for_release,
    select_extractor,
)

PREPARATION_SCHEMA = "bremen.research.feature-preparation.v1"
#: Staged-input layout read by the contract feature-vector Worker plugin.
FEATURE_VECTOR_H5_SCHEMA = "bremen.feature-vector-h5.v1"

STATUS_OK = "OK"
STATUS_NOT_EVALUABLE = "NOT_EVALUABLE"
STATUS_UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"
STATUS_FEATURE_CONTRACT_MISMATCH = "FEATURE_CONTRACT_MISMATCH"
STATUS_NO_EVALUABLE_UNITS = "NO_EVALUABLE_UNITS"

POLICY_UNIT_NOT_EVALUABLE = "unit_not_evaluable"
POLICY_EXCLUDE = "exclude"
_POLICIES = frozenset({POLICY_UNIT_NOT_EVALUABLE, POLICY_EXCLUDE})


@dataclass(frozen=True)
class MeasurementFeatures:
    measurement_id: str
    status: str
    reasons: tuple[str, ...] = ()
    values: tuple[float, ...] = ()
    valid: tuple[bool, ...] = ()
    qc: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    geometry_family: str | None = None


@dataclass(frozen=True)
class AnalysisUnitFeatures:
    analysis_unit_id: str
    unit_kind: str
    side: str | None
    status: str
    reasons: tuple[str, ...]
    measurement_ids: tuple[str, ...]
    row_measurement_ids: tuple[str, ...]
    rows: tuple[tuple[float, ...], ...]
    excluded: Mapping[str, str]
    measurements: tuple[MeasurementFeatures, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "analysis_unit_id": self.analysis_unit_id,
            "unit_kind": self.unit_kind,
            "side": self.side,
            "status": self.status,
            "reasons": list(self.reasons),
            "measurement_ids": list(self.measurement_ids),
            "row_measurement_ids": list(self.row_measurement_ids),
            "n_rows": len(self.rows),
            "excluded": dict(self.excluded),
            "measurement_qc": [
                {"measurement_id": m.measurement_id, "status": m.status,
                 "reasons": list(m.reasons), "geometry_family": m.geometry_family,
                 "qc": dict(m.qc)}
                for m in self.measurements
            ],
        }


@dataclass(frozen=True)
class FeaturePreparation:
    status: str
    reasons: tuple[str, ...]
    units: tuple[AnalysisUnitFeatures, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def evaluable_units(self) -> tuple[AnalysisUnitFeatures, ...]:
        return tuple(u for u in self.units if u.status == STATUS_OK)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PREPARATION_SCHEMA,
            "status": self.status,
            "reasons": list(self.reasons),
            "provenance": dict(self.provenance),
            "units": [u.to_dict() for u in self.units],
            "counts": {
                "units": len(self.units),
                "evaluable_units": len(self.evaluable_units()),
                "not_evaluable_units": sum(1 for u in self.units if u.status != STATUS_OK),
            },
        }


def _failed(status: str, reasons: Iterable[str], provenance: Mapping[str, Any]) -> FeaturePreparation:
    return FeaturePreparation(status=status, reasons=tuple(reasons), provenance=dict(provenance))


# ---------------------------------------------------------------------------
# Requirements
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Selection:
    roles: frozenset[str]
    type_names: frozenset[str] | None
    frame_formats: frozenset[str]
    requires_poni: bool
    geometry_families: frozenset[str] | None
    exclude_rescans: bool
    require_approved_sets: bool
    unit_kind: str
    min_measurements: int
    invalid_policy: str
    feature_aggregation: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "roles": sorted(self.roles),
            "type_names": sorted(self.type_names) if self.type_names else None,
            "frame_formats": sorted(self.frame_formats),
            "requires_poni": self.requires_poni,
            "geometry_families": sorted(self.geometry_families) if self.geometry_families else None,
            "exclude_rescans": self.exclude_rescans,
            "require_approved_sets": self.require_approved_sets,
            "analysis_unit": self.unit_kind,
            "min_measurements_per_unit": self.min_measurements,
            "invalid_measurement_policy": self.invalid_policy,
            "feature_aggregation": self.feature_aggregation,
        }


def _string_set(value: Any) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return frozenset({value})
    return frozenset(str(v) for v in value)


def _selection(requirements: Mapping[str, Any], feature_vector: Mapping[str, Any]) -> _Selection:
    roles = _string_set(requirements.get("roles"))
    if not roles:
        raise ValueError("requirements_roles_missing")
    # The analysis unit is a property of the model (release), not of the
    # extractor: an extractor's own "analysis_unit" names its extraction
    # granularity (one measurement) and never decides the model's grouping.
    unit_kind = str(feature_vector.get("analysis_unit") or "organ")
    if unit_kind not in ("organ", "measurement"):
        raise ValueError("analysis_unit_unsupported")
    policy = str(feature_vector.get("invalid_measurement_policy")
                 or requirements.get("invalid_measurement_policy") or POLICY_UNIT_NOT_EVALUABLE)
    if policy not in _POLICIES:
        raise ValueError("invalid_measurement_policy_unsupported")
    feature_aggregation = feature_vector.get("feature_aggregation") or requirements.get("feature_aggregation")
    if feature_aggregation not in (None, "median"):
        raise ValueError("feature_aggregation_unsupported")
    return _Selection(
        roles=roles,
        type_names=_string_set(requirements.get("measurement_type_names")),
        frame_formats=_string_set(requirements.get("frame_formats")) or frozenset({"bruker_gfrm"}),
        requires_poni=bool(requirements.get("requires_poni", True)),
        geometry_families=_string_set(requirements.get("geometry_families")),
        exclude_rescans=bool(requirements.get("exclude_rescans", False)),
        require_approved_sets=bool(requirements.get("require_approved_sets", False)),
        unit_kind=unit_kind,
        min_measurements=max(1, int(requirements.get("min_measurements_per_unit", 1))),
        invalid_policy=policy,
        feature_aggregation=feature_aggregation,
    )


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _not_evaluable(measurement_id: str, *reasons: str, geometry_family: str | None = None,
                   qc: Mapping[str, Any] | None = None) -> MeasurementFeatures:
    return MeasurementFeatures(measurement_id=measurement_id, status=STATUS_NOT_EVALUABLE,
                               reasons=tuple(reasons), qc=dict(qc or {}),
                               geometry_family=geometry_family)


def _validate_extract(measurement_id: str, result: Any, n_features: int,
                      geometry_family: str | None) -> MeasurementFeatures:
    if not isinstance(result, Mapping):
        return _not_evaluable(measurement_id, "extractor_output_invalid", geometry_family=geometry_family)
    status = result.get("status")
    qc = result.get("qc") if isinstance(result.get("qc"), Mapping) else {}
    provenance = result.get("provenance") if isinstance(result.get("provenance"), Mapping) else {}
    reasons = tuple(str(r) for r in (result.get("reasons") or ()))
    if status == STATUS_NOT_EVALUABLE:
        return MeasurementFeatures(measurement_id, STATUS_NOT_EVALUABLE,
                                   reasons or ("extractor_not_evaluable",), qc=qc,
                                   provenance=provenance, geometry_family=geometry_family)
    if status != STATUS_OK:
        return _not_evaluable(measurement_id, "extractor_status_invalid", geometry_family=geometry_family, qc=qc)
    try:
        values = tuple(float(v) for v in result.get("values"))
        valid = tuple(bool(v) for v in result.get("valid"))
    except (TypeError, ValueError):
        return _not_evaluable(measurement_id, "extractor_output_invalid", geometry_family=geometry_family, qc=qc)
    if len(values) != n_features or len(valid) != n_features:
        return _not_evaluable(measurement_id, "extractor_feature_count_mismatch",
                              geometry_family=geometry_family, qc=qc)
    # A dimension is only valid when the extractor says so AND it is finite.
    valid = tuple(ok and math.isfinite(v) for ok, v in zip(valid, values))
    return MeasurementFeatures(measurement_id, STATUS_OK, reasons, values, valid, qc,
                               provenance, geometry_family)


class _FrameReader:
    """Read-only frame access with digest verification (one open per run)."""

    def __init__(self, inventory: Any) -> None:
        self._inventory = inventory
        self._h5 = None

    def __enter__(self) -> Self:
        import h5py

        if self._inventory.source_path is not None:
            self._h5 = h5py.File(self._inventory.source_path, "r")
        return self

    def __exit__(self, *exc: object) -> None:
        if self._h5 is not None:
            self._h5.close()

    def read(self, record: Any) -> bytes:
        if self._h5 is None:
            raise ValueError("inventory_has_no_source")
        data = bytes(self._h5[record.frame.h5_path][()])
        if "sha256:" + hashlib.sha256(data).hexdigest() != record.measurement_id:
            raise ValueError("frame_digest_mismatch")
        return data


def _extract_one(record: Any, selected: SelectedExtractor, selection: _Selection,
                 n_features: int, read_frame: Callable[[Any], bytes]) -> MeasurementFeatures:
    mid = record.measurement_id
    if record.frame.frame_format not in selection.frame_formats:
        return _not_evaluable(mid, "frame_format_unsupported")
    if selection.requires_poni and record.poni is None:
        return _not_evaluable(mid, "poni_missing")
    poni_text = record.poni.text if record.poni is not None else None
    family = selected.geometry_family(poni_text, record.frame.decoded_shape)
    deferred = family == GEOMETRY_FAMILY_DEFERRED
    if deferred:
        family = None  # the extractor derives and guards the family itself
    elif selection.geometry_families is not None and family not in selection.geometry_families:
        return _not_evaluable(mid, "geometry_family_unsupported", geometry_family=family)
    try:
        frame = read_frame(record)
    except ValueError as exc:
        return _not_evaluable(mid, str(exc) if str(exc) == "frame_digest_mismatch" else "frame_unreadable",
                              geometry_family=family)
    m = {
        "measurement_id": mid,
        "frame_format": record.frame.frame_format,
        "frame_bytes": frame,
        "poni_text": poni_text,
        "geometry_family": family,
        "role": record.role,
    }
    try:
        result = selected.extractor.extract(m)
    except Exception as exc:  # noqa: BLE001 - extractor failure is not a negative
        return _not_evaluable(mid, "extractor_error", geometry_family=family,
                              qc={"exception_class": type(exc).__name__})
    if deferred and isinstance(result, Mapping) and isinstance(result.get("provenance"), Mapping):
        reported = result["provenance"].get("geometry_family")
        family = reported if isinstance(reported, str) and len(reported) <= 64 else None
    return _validate_extract(mid, result, n_features, family)


# ---------------------------------------------------------------------------
# Grouping + aggregation
# ---------------------------------------------------------------------------


def _unit_id(kind: str, measurement_ids: Iterable[str]) -> str:
    text = kind + "\n" + "\n".join(sorted(measurement_ids))
    return "unit-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _select(records: Iterable[Any], selection: _Selection) -> tuple[list[Any], dict[str, int]]:
    skipped: dict[str, int] = {}
    chosen = []
    for r in records:
        reason = None
        if r.role not in selection.roles:
            reason = "role_not_required"
        elif selection.type_names is not None and r.type_name not in selection.type_names:
            reason = "type_name_not_required"
        elif selection.exclude_rescans and r.is_rescan:
            reason = "rescan_excluded"
        elif selection.require_approved_sets and r.set_approved is not True:
            reason = "set_not_approved"
        if reason is None:
            chosen.append(r)
        else:
            skipped[reason] = skipped.get(reason, 0) + 1
    return chosen, skipped


def _group(records: list[Any], unit_kind: str) -> list[tuple[str | None, list[Any], list[str]]]:
    """Group into units; returns (side, records, unit-level reasons)."""
    if unit_kind == "measurement":
        return [(r.side, [r], []) for r in records]
    groups: dict[tuple[str, str], list[Any]] = {}
    ungroupable: list[Any] = []
    for r in records:
        if r.subject_label is None or r.side is None:
            ungroupable.append(r)
        else:
            groups.setdefault((r.subject_label, r.side), []).append(r)
    out: list[tuple[str | None, list[Any], list[str]]] = [
        (key[1], members, []) for key, members in groups.items()
    ]
    # Never guess the organ of a measurement: each becomes its own
    # not-evaluable unit.
    out.extend((r.side, [r], ["grouping_keys_missing"]) for r in ungroupable)
    return out


def _median_row(rows: list[MeasurementFeatures], n: int) -> tuple[tuple[float, ...] | None, list[int]]:
    values: list[float] = []
    missing: list[int] = []
    for dim in range(n):
        column = [m.values[dim] for m in rows if m.valid[dim]]
        if not column:
            missing.append(dim)
            values.append(float("nan"))
        else:
            values.append(float(statistics.median(column)))
    return (None if missing else tuple(values)), missing


def _build_unit(side: str | None, members: list[MeasurementFeatures], unit_reasons: list[str],
                selection: _Selection, n_features: int, worker_aggregation: str) -> AnalysisUnitFeatures:
    reasons = list(unit_reasons)
    excluded: dict[str, str] = {}
    usable: list[MeasurementFeatures] = []
    for m in members:
        row_ok = m.status == STATUS_OK and (
            selection.feature_aggregation == "median" or all(m.valid)
        )
        if row_ok:
            usable.append(m)
            continue
        why = m.reasons[0] if m.status != STATUS_OK and m.reasons else (
            "measurement_not_evaluable" if m.status != STATUS_OK else "feature_dims_invalid"
        )
        if unit_reasons:
            continue  # unit already blocked; measurements were not extracted
        if selection.invalid_policy == POLICY_EXCLUDE:
            excluded[m.measurement_id] = why
        else:
            reasons.append(f"measurement_not_evaluable:{why}")
    rows: tuple[tuple[float, ...], ...] = ()
    row_ids: tuple[str, ...] = ()
    if not reasons:
        if len(usable) < selection.min_measurements:
            reasons.append("insufficient_measurements")
        elif selection.feature_aggregation == "median":
            row, _missing = _median_row(usable, n_features)
            if row is None:
                reasons.append("feature_dims_not_evaluable")
            else:
                rows, row_ids = (row,), tuple(m.measurement_id for m in usable)
        else:
            if worker_aggregation != "median" and len(usable) > 1:
                reasons.append("aggregation_not_declared")
            else:
                rows = tuple(m.values for m in usable)
                row_ids = tuple(m.measurement_id for m in usable)
    ids = tuple(m.measurement_id for m in members)
    return AnalysisUnitFeatures(
        analysis_unit_id=_unit_id(selection.unit_kind, ids),
        unit_kind=selection.unit_kind,
        side=side,
        status=STATUS_NOT_EVALUABLE if reasons else STATUS_OK,
        reasons=tuple(dict.fromkeys(reasons)),
        measurement_ids=ids,
        row_measurement_ids=row_ids if not reasons else (),
        rows=rows if not reasons else (),
        excluded=excluded,
        measurements=tuple(members),
    )


# ---------------------------------------------------------------------------
# Public service
# ---------------------------------------------------------------------------


def prepare_research_features(
    inventory: Any,
    feature_vector: Mapping[str, Any],
    *,
    extractor_records: Iterable[ExtractorRecord] | None = None,
    read_frame: Callable[[Any], bytes] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    progress: Callable[[int, int], None] | None = None,
) -> FeaturePreparation:
    """Prepare per-analysis-unit Worker feature input for one research run.

    ``feature_vector`` is the release ``configs/runtime.json`` ``feature_vector``
    block (``feature_set``, ``n_features``, ``feature_ordering_sha256``,
    ``aggregation`` and optionally ``feature_aggregation``,
    ``analysis_unit``, ``invalid_measurement_policy``, ``feature_extractor``
    pin).  ``progress(processed, total)`` is called after each extracted
    measurement (counts only).
    """
    provenance: dict[str, Any] = {
        "schema": PREPARATION_SCHEMA,
        "prepared_at": clock().isoformat(),
        "input_source_sha256": getattr(inventory, "source_sha256", None),
        "inventory_adapter": {
            "name": getattr(inventory, "adapter_name", None),
            "version": getattr(inventory, "adapter_version", None),
        },
        "feature_set": feature_vector.get("feature_set") if isinstance(feature_vector, Mapping) else None,
        "feature_ordering_sha256": feature_vector.get("feature_ordering_sha256") if isinstance(feature_vector, Mapping) else None,
        "worker_aggregation": feature_vector.get("aggregation") if isinstance(feature_vector, Mapping) else None,
    }
    if not getattr(inventory, "supported", False):
        return _failed(STATUS_UNSUPPORTED_SCHEMA, getattr(inventory, "reasons", ()) or ("inventory_unsupported",), provenance)
    try:
        contract_id = contract_id_for_release(feature_vector)
        selected = select_extractor(
            contract_id,
            pin=feature_vector.get("feature_extractor") if isinstance(feature_vector.get("feature_extractor"), Mapping) else None,
            records=extractor_records,
        )
    except FeatureExtractorError as exc:
        return _failed(exc.category, (exc.reason,), provenance)
    provenance["extractor"] = selected.identity()
    try:
        n_features = int(feature_vector["n_features"])
    except (KeyError, TypeError, ValueError):
        return _failed(STATUS_FEATURE_CONTRACT_MISMATCH, ("release_n_features_missing",), provenance)
    mismatches = []
    lineage_order = selected.lineage.get("feature_ordering_sha256")
    if lineage_order and provenance["feature_ordering_sha256"] and lineage_order != provenance["feature_ordering_sha256"]:
        mismatches.append("feature_ordering_mismatch")
    declared_n = selected.requirements.get("n_features")
    if declared_n is not None and int(declared_n) != n_features:
        mismatches.append("n_features_mismatch")
    if mismatches:
        return _failed(STATUS_FEATURE_CONTRACT_MISMATCH, mismatches, provenance)
    worker_aggregation = str(feature_vector.get("aggregation") or "none")
    try:
        selection = _selection(selected.requirements, feature_vector)
    except ValueError as exc:
        return _failed("FEATURE_EXTRACTOR_INVALID", (str(exc),), provenance)
    provenance["selection"] = selection.to_dict()
    provenance["requirements_declared_by"] = dict(selected.requirements.get("declared_by") or {})
    provenance["aggregation_contract"] = {
        "analysis_unit": selection.unit_kind,
        "analysis_unit_source": "release" if feature_vector.get("analysis_unit") else "default",
        "worker_aggregation": worker_aggregation,
        "feature_aggregation": selection.feature_aggregation,
        "worker_rows": ("one_feature_median_row" if selection.feature_aggregation == "median"
                        else "one_row_per_valid_measurement"),
        "invalid_measurement_policy": selection.invalid_policy,
        "invalid_measurement_policy_source": (
            "release" if feature_vector.get("invalid_measurement_policy")
            else "extractor" if selected.requirements.get("invalid_measurement_policy") else "default"),
    }

    chosen, skipped = _select(inventory.measurements, selection)
    provenance["selection_skipped"] = skipped

    # Duplicate frames: kept once inside a unit; a frame shared by several
    # units makes each of them not evaluable (identity cannot be trusted).
    groups = _group(chosen, selection.unit_kind)
    owners: dict[str, set[int]] = {}
    for index, (_, members, _) in enumerate(groups):
        for r in members:
            owners.setdefault(r.measurement_id, set()).add(index)
    shared = {mid for mid, idx in owners.items() if len(idx) > 1}

    units: list[AnalysisUnitFeatures] = []
    total = sum(len({r.measurement_id for r in members}) for _, members, _ in groups)
    done = 0
    reader_ctx = _FrameReader(inventory) if read_frame is None else None
    if reader_ctx is not None:
        reader_ctx.__enter__()
    try:
        reader = read_frame or reader_ctx.read  # type: ignore[union-attr]
        for side, members, unit_reasons in groups:
            reasons = list(unit_reasons)
            unique: dict[str, Any] = {}
            for r in members:
                if r.measurement_id in unique:
                    reasons.append("duplicate_frame_within_unit_ignored")
                    continue
                unique[r.measurement_id] = r
            if shared & set(unique):
                reasons.append("duplicate_frame_across_units")
            blocking = [x for x in reasons if x != "duplicate_frame_within_unit_ignored"]
            if blocking:
                extracted = [_not_evaluable(mid, "unit_not_evaluable") for mid in unique]
                done += len(unique)
            else:
                extracted = []
                for r in unique.values():
                    extracted.append(_extract_one(r, selected, selection, n_features, reader))
                    done += 1
                    if progress is not None:
                        progress(done, total)
            if blocking and progress is not None:
                progress(done, total)
            unit = _build_unit(side, extracted, blocking, selection, n_features, worker_aggregation)
            if "duplicate_frame_within_unit_ignored" in reasons:
                unit = replace(unit, reasons=unit.reasons + ("duplicate_frame_within_unit_ignored",))
            units.append(unit)
    finally:
        if reader_ctx is not None:
            reader_ctx.__exit__(None, None, None)

    units.sort(key=lambda u: u.analysis_unit_id)
    provenance["measurement_ids"] = sorted({mid for u in units for mid in u.measurement_ids})
    status = STATUS_OK if any(u.status == STATUS_OK for u in units) else STATUS_NO_EVALUABLE_UNITS
    return FeaturePreparation(status=status, reasons=(), units=tuple(units), provenance=provenance)


def write_worker_input(unit: AnalysisUnitFeatures, path: str, *, feature_vector: Mapping[str, Any]) -> str:
    """Stage one evaluable unit as ``bremen.feature-vector-h5.v1`` Worker input.

    Returns the SHA-256 of the written file.  Refuses not-evaluable units.
    """
    if unit.status != STATUS_OK or not unit.rows:
        raise ValueError("unit_not_evaluable")
    import h5py
    import numpy as np

    matrix = np.asarray(unit.rows, dtype=np.float64)
    with h5py.File(path, "w") as handle:
        handle.attrs["schema"] = FEATURE_VECTOR_H5_SCHEMA
        handle.attrs["feature_set"] = str(feature_vector["feature_set"])
        handle.attrs["feature_ordering_sha256"] = str(feature_vector["feature_ordering_sha256"])
        handle.attrs["analysis_unit_id"] = unit.analysis_unit_id
        handle.create_dataset("features", data=matrix)
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
