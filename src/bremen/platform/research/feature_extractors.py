"""Feature-extractor registry keyed by the model's input feature contract id.

Feature mathematics belongs to the scientific feature library, which is
packaged and distributed separately.  Bremen only *selects* an installed
extractor and runs it.  Extractors are discovered from the Python entry-point
group :data:`ENTRY_POINT_GROUP` (``xrd.feature_extractors``).

Selection key: the release's input feature contract id — the runtime
``feature_vector.feature_set`` of the release (``configs/runtime.json``) —
matched against each extractor's ``contract_id`` attribute (the entry-point
*name* is advisory only).  A release may additionally pin
``feature_vector.feature_extractor = {"extractor_id": ..., "version": ...}``;
then only that exact extractor is accepted.

Extractor interface (shared with the scientific library)::

    contract_id: str
    extractor_id: str
    version: str
    lineage() -> Mapping            # preprocessing lineage, hashed by Bremen
    requirements() -> Mapping       # measurement selection requirements
    extract(m) -> Mapping           # one measurement -> values/valid/qc/...
    geometry_family_from_poni(text[, image_shape]) -> str   # optional
    lineage_sha256() -> str         # optional; must equal Bremen's digest

Declared scope is read from structured keys only (never from prose):
``requirements.roles`` (else ``lineage.rules.roles``), ``requirements.n_features``
(else ``requirements.output.dims``), ``requirements.geometry_families``,
``requirements.frame_formats``.  When the geometry-family helper needs the
decoded frame shape, Bremen does not pre-filter by family and the extractor's
own scope guard decides (its ``NOT_EVALUABLE`` reasons are reported).

The entry point may resolve to the extractor object itself, a class, or a
zero-argument factory.  Loading errors are reported, never raised into the
caller, and never carry exception text.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

_log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "xrd.feature_extractors"

FEATURE_EXTRACTOR_UNAVAILABLE = "FEATURE_EXTRACTOR_UNAVAILABLE"
FEATURE_EXTRACTOR_AMBIGUOUS = "FEATURE_EXTRACTOR_AMBIGUOUS"
FEATURE_EXTRACTOR_INVALID = "FEATURE_EXTRACTOR_INVALID"

#: ``SelectedExtractor.geometry_family`` result when the helper needs data
#: Bremen does not have before reading the frame (family check delegated).
GEOMETRY_FAMILY_DEFERRED = "__deferred__"

_REQUIRED_ATTRS = ("contract_id", "extractor_id", "version")
_REQUIRED_METHODS = ("lineage", "requirements", "extract")


class FeatureExtractorError(Exception):
    """Safe, categorised extractor-selection failure."""

    def __init__(self, category: str, reason: str) -> None:
        self.category = category
        self.reason = reason
        super().__init__(f"{category}:{reason}")


def canonical_sha256(value: Any) -> str:
    """SHA-256 over sorted-key compact JSON."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ExtractorRecord:
    """One discovered extractor, or a discovery problem."""

    entry_point: str
    extractor: Any = None
    problem: str | None = None

    @property
    def usable(self) -> bool:
        return self.extractor is not None and self.problem is None


@dataclass(frozen=True)
class SelectedExtractor:
    extractor: Any
    contract_id: str
    extractor_id: str
    version: str
    lineage: Mapping[str, Any]
    lineage_sha256: str
    requirements: Mapping[str, Any]
    entry_point: str

    def identity(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "extractor_id": self.extractor_id,
            "version": self.version,
            "lineage_sha256": self.lineage_sha256,
            "entry_point": self.entry_point,
        }

    def geometry_family(self, poni_text: str | None, image_shape: Any = None) -> str | None:
        """Geometry family from the PONI text, ``None`` when unknown, or
        :data:`GEOMETRY_FAMILY_DEFERRED` when the helper needs the frame shape
        and none is known."""
        fn = getattr(self.extractor, "geometry_family_from_poni", None)
        if poni_text is None or not callable(fn):
            return None
        arity = _positional_arity(fn)
        try:
            if arity == 1:
                value = fn(poni_text)
            elif arity == 2:
                if image_shape is None:
                    return GEOMETRY_FAMILY_DEFERRED
                value = fn(poni_text, tuple(image_shape))
            else:
                return GEOMETRY_FAMILY_DEFERRED
        except Exception:  # noqa: BLE001 - not evaluable, reported by caller
            return None
        return str(value) if value is not None else None


def _positional_arity(fn: Callable[..., Any]) -> int | None:
    """Number of required positional parameters (``None`` if unknown)."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return None
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return sum(1 for p in params if p.kind in kinds and p.default is inspect.Parameter.empty)


def normalized_requirements(requirements: Mapping[str, Any], lineage: Mapping[str, Any]) -> dict[str, Any]:
    """Bremen selection keys from the extractor's structured declarations.

    Adds ``roles`` from ``lineage.rules.roles`` and ``n_features`` from
    ``requirements.output.dims`` when the requirements do not carry them, and
    records where each came from in ``declared_by``.  Never parses prose.
    """
    out = dict(requirements)
    declared_by: dict[str, str] = {}
    if out.get("roles"):
        declared_by["roles"] = "requirements.roles"
    else:
        rules = lineage.get("rules") if isinstance(lineage.get("rules"), Mapping) else {}
        roles = rules.get("roles")
        if isinstance(roles, (list, tuple)) and roles and all(isinstance(r, str) for r in roles):
            out["roles"] = list(roles)
            declared_by["roles"] = "lineage.rules.roles"
    if out.get("n_features") is not None:
        declared_by["n_features"] = "requirements.n_features"
    else:
        output = out.get("output") if isinstance(out.get("output"), Mapping) else {}
        dims = output.get("dims")
        if isinstance(dims, int) and not isinstance(dims, bool) and dims > 0:
            out["n_features"] = dims
            declared_by["n_features"] = "requirements.output.dims"
    out["declared_by"] = declared_by
    return out


def interface_problem(obj: Any) -> str | None:
    for name in _REQUIRED_ATTRS:
        value = getattr(obj, name, None)
        if not isinstance(value, str) or not value:
            return f"missing_attribute:{name}"
    for name in _REQUIRED_METHODS:
        if not callable(getattr(obj, name, None)):
            return f"missing_method:{name}"
    return None


def _materialize(loaded: Any) -> Any:
    if interface_problem(loaded) is None:
        return loaded
    if callable(loaded):
        return loaded()
    return loaded


def _default_entry_points() -> Iterable[Any]:
    from importlib.metadata import entry_points

    return entry_points(group=ENTRY_POINT_GROUP)


def discover_extractors(
    entry_points: Callable[[], Iterable[Any]] | None = None,
) -> tuple[ExtractorRecord, ...]:
    """Load every ``xrd.feature_extractors`` entry point (problems recorded)."""
    records: list[ExtractorRecord] = []
    for ep in (entry_points or _default_entry_points)():
        name = str(getattr(ep, "name", "?"))
        try:
            obj = _materialize(ep.load())
        except Exception as exc:  # noqa: BLE001 - never propagate plugin errors
            _log.warning("bremen.research.extractor.load_failed\tentry_point=%s\tclass=%s",
                         name, type(exc).__name__)
            records.append(ExtractorRecord(entry_point=name, problem="load_failed"))
            continue
        problem = interface_problem(obj)
        records.append(ExtractorRecord(entry_point=name, extractor=None if problem else obj,
                                       problem=problem))
    return tuple(records)


def contract_id_for_release(feature_vector: Mapping[str, Any]) -> str:
    """The input feature contract id of a release runtime ``feature_vector`` block."""
    value = feature_vector.get("feature_set") if isinstance(feature_vector, Mapping) else None
    if not isinstance(value, str) or not value:
        raise FeatureExtractorError(FEATURE_EXTRACTOR_UNAVAILABLE, "release_feature_set_missing")
    return value


def select_extractor(
    contract_id: str,
    *,
    pin: Mapping[str, Any] | None = None,
    records: Iterable[ExtractorRecord] | None = None,
) -> SelectedExtractor:
    """Select exactly one installed extractor for ``contract_id``.

    Raises :class:`FeatureExtractorError` with ``FEATURE_EXTRACTOR_UNAVAILABLE``
    (none installed / pin not installed), ``FEATURE_EXTRACTOR_AMBIGUOUS``
    (several match and the release pins none) or ``FEATURE_EXTRACTOR_INVALID``
    (lineage/requirements unreadable).
    """
    records = tuple(discover_extractors() if records is None else records)
    candidates = [
        r for r in records if r.usable and r.extractor.contract_id == contract_id
    ]
    if pin:
        candidates = [
            r for r in candidates
            if (pin.get("extractor_id") in (None, r.extractor.extractor_id))
            and (pin.get("version") in (None, r.extractor.version))
        ]
    if not candidates:
        raise FeatureExtractorError(FEATURE_EXTRACTOR_UNAVAILABLE, "no_extractor_for_contract")
    if len(candidates) > 1:
        raise FeatureExtractorError(FEATURE_EXTRACTOR_AMBIGUOUS, "several_extractors_for_contract")
    record = candidates[0]
    ext = record.extractor
    try:
        lineage = dict(ext.lineage())
        requirements = normalized_requirements(dict(ext.requirements()), lineage)
    except Exception:  # noqa: BLE001
        raise FeatureExtractorError(FEATURE_EXTRACTOR_INVALID, "lineage_or_requirements_unreadable") from None
    digest = canonical_sha256(lineage)
    own = getattr(ext, "lineage_sha256", None)
    if callable(own):
        try:
            declared = own()
        except Exception:  # noqa: BLE001
            raise FeatureExtractorError(FEATURE_EXTRACTOR_INVALID, "lineage_digest_unreadable") from None
        if declared != digest:
            raise FeatureExtractorError(FEATURE_EXTRACTOR_INVALID, "lineage_digest_mismatch")
    return SelectedExtractor(
        extractor=ext,
        contract_id=ext.contract_id,
        extractor_id=ext.extractor_id,
        version=ext.version,
        lineage=lineage,
        lineage_sha256=digest,
        requirements=requirements,
        entry_point=record.entry_point,
    )
