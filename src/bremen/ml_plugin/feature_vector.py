"""Release-bound output-contract runtime for precomputed feature-vector models.

Scope: contract-driven releases built by ``bremen.release_pipeline`` from the
XRD Training Output Contract.  Every model-specific value (identity, feature
count, dtype, threshold, aggregation, rejection codes, status labels) comes
from the release's manifest-pinned ``configs/runtime.json`` ``feature_vector``
block and the release's own ``configs/output_contract.json``; nothing
model-specific is pinned in this module.  The runtime validates the contract
identity, the release status label and the staged input *before* inference,
and rejects the whole request with exactly one contract rejection code
(``REJ_*``) — never a partial output.

Only non-clinical research/engineering status labels are executable.  The
decision threshold is a read-only identity from the contract; it is compared,
never tuned or overridden by request data.

Staged input layout (``bremen.feature-vector-h5.v1``)::

    /features            dataset, (n_rows, n_features), float64/float32
                         (other layouts are rejected with the contract code
                         they violate)
    attrs: schema, feature_set, feature_ordering_sha256
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from bremen.ml_plugin.errors import (
    PluginContractRejection,
    PluginInputError,
    PluginReleaseError,
)

__all__ = [
    "CONTRACT_FEATURE_VECTOR_SCHEMA",
    "FEATURE_VECTOR_H5_SCHEMA",
    "GENERIC_FEATURE_VECTOR_H5_SCHEMA",
    "NON_CLINICAL_STATUS_LABELS",
    "REJECTION_CODES",
    "ContractPins",
    "FeatureVectorRuntime",
    "canonical_json_sha256",
    "load_contract",
    "pins_from_runtime_block",
    "read_feature_input",
    "validate_feature_matrix",
]

#: Staged-input layout for contract-driven feature-vector releases.
GENERIC_FEATURE_VECTOR_H5_SCHEMA = "bremen.feature-vector-h5.v1"
FEATURE_VECTOR_H5_SCHEMA = GENERIC_FEATURE_VECTOR_H5_SCHEMA
#: ``configs/runtime.json`` ``feature_vector`` block schema (contract-driven
#: releases built by ``bremen.release_pipeline``).
CONTRACT_FEATURE_VECTOR_SCHEMA = "bremen.contract-feature-vector.v1"
FEATURE_DATASET = "features"

#: Release status labels a contract-driven release may execute under.  All are
#: non-clinical research/engineering labels; anything else (e.g. a clinical or
#: "ACTIVE" label) is a whole-request ``REJ_STATUS`` rejection.
NON_CLINICAL_STATUS_LABELS = frozenset({
    "RESEARCH_REFERENCE_ONLY", "RESEARCH_CANDIDATE", "ENGINEERING_TEST_ONLY",
})
_CLINICAL_VALIDATION_LABEL = "NOT_CLINICALLY_VALIDATED"

REJ_DTYPE = "REJ_DTYPE"
REJ_EMPTY = "REJ_EMPTY"
REJ_IDENTITY = "REJ_IDENTITY"
REJ_NONFINITE = "REJ_NONFINITE"
REJ_SHAPE = "REJ_SHAPE"
REJ_STATUS = "REJ_STATUS"
REJECTION_CODES = frozenset(
    {REJ_DTYPE, REJ_EMPTY, REJ_IDENTITY, REJ_NONFINITE, REJ_SHAPE, REJ_STATUS}
)

# bremen.worker.v1 typed error codes (kept as literals: the plugin must not
# widen the protocol's seven codes).
_WORKER_INPUT_INVALID = "INPUT_INVALID"
_WORKER_MODEL_NOT_READY = "MODEL_NOT_READY"

#: Which worker error code each contract rejection travels under.
WORKER_CODE_BY_REJECTION = _WORKER_CODE_BY_REJECTION = {
    REJ_DTYPE: _WORKER_INPUT_INVALID,
    REJ_EMPTY: _WORKER_INPUT_INVALID,
    REJ_NONFINITE: _WORKER_INPUT_INVALID,
    REJ_SHAPE: _WORKER_INPUT_INVALID,
    REJ_IDENTITY: _WORKER_MODEL_NOT_READY,
    REJ_STATUS: _WORKER_MODEL_NOT_READY,
}

POSITIVE_DECISION = "POSITIVE_RESEARCH_OPERATING_POINT"
NEGATIVE_DECISION = "NEGATIVE_RESEARCH_OPERATING_POINT"


@dataclass(frozen=True)
class ContractPins:
    """Code-pinned identity of one release-bound output contract."""

    contract_id: str
    contract_canonical_sha256: str
    registered_model: str
    model_version: str
    estimator_sha256: str
    threshold: float
    status_label: str
    scientific_status: str
    n_features: int
    feature_set: str
    feature_ordering_sha256: str
    notes: tuple[str, ...] = field(default_factory=tuple)
    #: Populated from the runtime block by ``pins_from_runtime_block``.
    dtype: str = "float64"
    h5_schema: str = FEATURE_VECTOR_H5_SCHEMA
    approved_status_labels: frozenset[str] = frozenset()
    clinical_validation: str = ""
    worker_code_by_rejection: Mapping[str, str] = field(
        default_factory=lambda: dict(_WORKER_CODE_BY_REJECTION)
    )
    aggregation: str = "none"
    model_method: str = ""

    def status_approved(self, label: str) -> bool:
        approved = self.approved_status_labels or frozenset({self.status_label})
        return label == self.status_label and label in approved


def _reject(code: str, pins: ContractPins) -> PluginContractRejection:
    return PluginContractRejection(
        code,
        worker_error_code=pins.worker_code_by_rejection[code],
        contract_id=pins.contract_id,
    )


_SHA256_CHARS = frozenset("0123456789abcdef")


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str) and len(value) == 64
        and all(ch in _SHA256_CHARS for ch in value)
    )


def pins_from_runtime_block(block: Any) -> ContractPins:
    """Build contract pins from a release's ``feature_vector`` runtime block.

    The block lives in ``configs/runtime.json``, whose bytes are pinned by the
    release manifest (itself bound to the request's ``release_digest``), so
    the pins are exactly as trustworthy as code-pinned constants for that
    release.  Every field is mandatory and validated; nothing is defaulted.
    """
    if not isinstance(block, Mapping):
        raise PluginReleaseError("feature_vector_config_invalid")
    if block.get("schema") != CONTRACT_FEATURE_VECTOR_SCHEMA:
        raise PluginReleaseError("feature_vector_config_invalid")
    text_fields = (
        "contract_id", "registered_model", "model_version", "status_label",
        "scientific_status", "clinical_validation", "feature_set", "dtype",
        "aggregation", "model_method",
    )
    for key in text_fields:
        if not isinstance(block.get(key), str) or not block.get(key):
            raise PluginReleaseError("feature_vector_config_invalid")
    for key in ("contract_canonical_sha256", "estimator_sha256", "feature_ordering_sha256"):
        if not _is_sha256(block.get(key)):
            raise PluginReleaseError("feature_vector_config_invalid")
    n_features = block.get("n_features")
    if not isinstance(n_features, int) or isinstance(n_features, bool) or n_features < 1:
        raise PluginReleaseError("feature_vector_config_invalid")
    threshold = block.get("threshold")
    if (
        not isinstance(threshold, (int, float)) or isinstance(threshold, bool)
        or not math.isfinite(float(threshold))
    ):
        raise PluginReleaseError("feature_vector_config_invalid")
    if block["dtype"] not in ("float64", "float32"):
        raise PluginReleaseError("feature_vector_config_invalid")
    if block["aggregation"] not in ("median", "none"):
        raise PluginReleaseError("feature_vector_config_invalid")
    codes = block.get("rejection_codes")
    if not isinstance(codes, Mapping) or set(codes) != set(REJECTION_CODES):
        raise PluginReleaseError("feature_vector_config_invalid")
    for code, worker_code in codes.items():
        # The plugin never widens or remaps the protocol's typed codes.
        if worker_code != _WORKER_CODE_BY_REJECTION[code]:
            raise PluginReleaseError("feature_vector_config_invalid")
    notes = block.get("notes", [])
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise PluginReleaseError("feature_vector_config_invalid")
    return ContractPins(
        contract_id=block["contract_id"],
        contract_canonical_sha256=block["contract_canonical_sha256"],
        registered_model=block["registered_model"],
        model_version=block["model_version"],
        estimator_sha256=block["estimator_sha256"],
        threshold=float(threshold) if not isinstance(threshold, float) else threshold,
        status_label=block["status_label"],
        scientific_status=block["scientific_status"],
        n_features=n_features,
        feature_set=block["feature_set"],
        feature_ordering_sha256=block["feature_ordering_sha256"],
        notes=tuple(notes),
        dtype=block["dtype"],
        h5_schema=GENERIC_FEATURE_VECTOR_H5_SCHEMA,
        approved_status_labels=NON_CLINICAL_STATUS_LABELS,
        clinical_validation=block["clinical_validation"],
        worker_code_by_rejection=dict(codes),
        aggregation=block["aggregation"],
        model_method=block["model_method"],
    )


def canonical_json_sha256(value: Any) -> str:
    """SHA-256 over sorted-key, compact JSON (the GRS canonical form)."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Contract / release-status validation
# ---------------------------------------------------------------------------


def load_contract(
    path: str, *, pins: ContractPins, status_label: str,
) -> Mapping[str, Any]:
    """Load and verify the release-bound output contract.

    Order: release status (``REJ_STATUS``) then contract identity
    (``REJ_IDENTITY``).  Both are validated before the estimator is read.
    """
    try:
        with open(path, "r", encoding="utf-8") as stream:
            contract = json.load(stream)
    except Exception:  # noqa: BLE001 - fail closed with a fixed reason
        raise PluginReleaseError("output_contract_unreadable") from None
    if not isinstance(contract, Mapping):
        raise PluginReleaseError("output_contract_unreadable")

    if (
        not pins.status_approved(status_label)
        or contract.get("status_label") != pins.status_label
        or contract.get("scientific_status") != pins.scientific_status
        or (
            pins.clinical_validation
            and pins.clinical_validation != _CLINICAL_VALIDATION_LABEL
        )
    ):
        raise _reject(REJ_STATUS, pins)

    model = contract.get("model")
    threshold = contract.get("threshold")
    if (
        canonical_json_sha256(contract) != pins.contract_canonical_sha256
        or contract.get("contract_id") != pins.contract_id
        or not isinstance(model, Mapping)
        or model.get("estimator_sha256") != pins.estimator_sha256
        or model.get("registered_model") != pins.registered_model
        or str(model.get("version")) != pins.model_version
        or not isinstance(threshold, Mapping)
        or threshold.get("value") != pins.threshold
        or not _contract_input_matches(contract, pins)
    ):
        raise _reject(REJ_IDENTITY, pins)
    return contract


def _contract_input_matches(contract: Mapping[str, Any], pins: ContractPins) -> bool:
    """Contract-driven pins must agree with the contract's declared input."""
    spec = contract.get("input")
    if not isinstance(spec, Mapping):
        return False
    shape = spec.get("shape")
    return (
        isinstance(shape, list) and len(shape) == 2 and shape[1] == pins.n_features
        and spec.get("dtype") == pins.dtype
        and spec.get("feature_set") == pins.feature_set
        and spec.get("feature_ordering_sha256") == pins.feature_ordering_sha256
    )


# ---------------------------------------------------------------------------
# Input validation (mirrors the GRS reference runner's validation layer)
# ---------------------------------------------------------------------------


def read_feature_input(path: str, *, pins: ContractPins) -> Any:
    """Read the staged ``input.h5`` features without coercion."""
    import h5py
    import numpy as np

    try:
        with h5py.File(path, "r") as handle:
            if handle.attrs.get("schema") != pins.h5_schema:
                raise PluginInputError("input_layout_unsupported")
            if handle.attrs.get("feature_set") != pins.feature_set:
                raise PluginInputError("feature_set_mismatch")
            if handle.attrs.get("feature_ordering_sha256") != pins.feature_ordering_sha256:
                raise PluginInputError("feature_ordering_mismatch")
            if FEATURE_DATASET not in handle:
                raise PluginInputError("input_layout_unsupported")
            dataset = handle[FEATURE_DATASET]
            if not isinstance(dataset, h5py.Dataset):
                raise PluginInputError("input_layout_unsupported")
            if h5py.check_string_dtype(dataset.dtype) is not None:
                raw = dataset.asstr()[()]
                return np.asarray(raw, dtype=object)
            return dataset[()]
    except PluginInputError:
        raise
    except Exception:  # noqa: BLE001 - fail closed with a fixed reason
        raise PluginInputError("input_unreadable") from None


def validate_feature_matrix(raw: Any, *, pins: ContractPins) -> Any:
    """Return a float64 ``(n, n_features)`` matrix or reject the whole request.

    Check order matches the reference runner: shape (not 2-D) -> empty ->
    column count -> float64 coercibility -> finiteness.
    """
    import numpy as np

    array = np.asarray(raw) if not isinstance(raw, np.ndarray) else raw
    if array.ndim != 2:
        raise _reject(REJ_SHAPE, pins)
    if array.size == 0:
        raise _reject(REJ_EMPTY, pins)
    if array.shape[1] != pins.n_features:
        raise _reject(REJ_SHAPE, pins)
    target = np.float32 if pins.dtype == "float32" else np.float64
    if array.dtype.kind in "fiu":
        matrix = array.astype(target, copy=False)
    elif array.dtype.kind in "OUS":
        values = []
        for item in array.ravel().tolist():
            if item is None:
                raise _reject(REJ_NONFINITE, pins)
            if isinstance(item, bool):
                raise _reject(REJ_DTYPE, pins)
            try:
                values.append(float(item))
            except (TypeError, ValueError):
                raise _reject(REJ_DTYPE, pins) from None
        matrix = np.asarray(values, dtype=target).reshape(array.shape)
    else:
        raise _reject(REJ_DTYPE, pins)
    if not bool(np.all(np.isfinite(matrix))):
        raise _reject(REJ_NONFINITE, pins)
    return matrix


# ---------------------------------------------------------------------------
# Runtime (satisfies bremen.contracts.model_runtime.ModelRuntime structurally)
# ---------------------------------------------------------------------------


class FeatureVectorRuntime:
    """Contract-validated runtime for one feature-vector release."""

    def __init__(
        self,
        *,
        pins: ContractPins,
        workflow_id: str,
        model_id: str,
        estimator: Any = None,
        contract: Mapping[str, Any] | None = None,
    ) -> None:
        self._pins = pins
        self._workflow_id = workflow_id
        self._model_id = model_id
        self._estimator = estimator
        self._contract = contract

    @classmethod
    def from_release(
        cls,
        *,
        pins: ContractPins,
        workflow_id: str,
        model_id: str,
        artifact_path: str,
        artifact_sha256: str,
        contract_path: str,
        status_label: str,
    ) -> FeatureVectorRuntime:
        """Verify status/identity, then deserialize the checksum-verified artifact."""
        contract = load_contract(contract_path, pins=pins, status_label=status_label)
        if artifact_sha256 != pins.estimator_sha256:
            raise _reject(REJ_IDENTITY, pins)
        if not os.path.isfile(artifact_path):
            raise _reject(REJ_IDENTITY, pins)
        if _sha256_file(artifact_path) != pins.estimator_sha256:
            raise _reject(REJ_IDENTITY, pins)
        from bremen.model_packages_bridge import load_staged_artifact

        try:
            estimator = load_staged_artifact(artifact_path, pins.estimator_sha256)
        except ValueError:
            raise _reject(REJ_IDENTITY, pins) from None
        except Exception:  # noqa: BLE001 - fail closed with a fixed reason
            raise PluginReleaseError("unsupported_artifact") from None
        if not callable(getattr(estimator, "predict_proba", None)):
            raise PluginReleaseError("unsupported_artifact")
        classes = getattr(estimator, "classes_", None)
        if classes is None or len(classes) != 2:
            raise PluginReleaseError("unsupported_artifact")
        n_in = getattr(estimator, "n_features_in_", pins.n_features)
        if n_in != pins.n_features:
            raise _reject(REJ_IDENTITY, pins)
        return cls(
            pins=pins, workflow_id=workflow_id, model_id=model_id,
            estimator=estimator, contract=contract,
        )

    # -- ModelRuntime protocol -------------------------------------------

    def model_ready(self) -> bool:
        return self._estimator is not None and self._contract is not None

    def model_requirements(self) -> Any:
        from bremen.contracts.model_runtime import ModelRequirements

        return ModelRequirements(
            workflow_id=self._workflow_id,
            model_id=self._model_id,
            model_version=self._pins.model_version,
            feature_schema_version=self._pins.feature_set,
            measurement_sides=(),
            total_measurements=None,
            requires_target_side=False,
            allowed_target_sides=(),
            request_fields=(),
            optional_request_fields=(),
            notes=self._pins.notes,
            scientifically_certified=False,
        )

    def _matrix(self, model_input: Any) -> Any:
        raw = read_feature_input(model_input.container_path, pins=self._pins)
        return validate_feature_matrix(raw, pins=self._pins)

    def validate_model_input(self, model_input: Any) -> Any:
        from bremen.contracts.model_runtime import ModelValidation

        self._matrix(model_input)
        return ModelValidation(compatible=True, safe_reason=None)

    def predict_model(self, model_input: Any, *, on_features: Any = None) -> Any:
        import numpy as np

        from bremen.contracts.model_runtime import (
            ModelMetadata,
            RuntimePrediction,
        )

        if not self.model_ready():
            raise PluginReleaseError("model_not_ready")
        matrix = self._matrix(model_input)
        proba = np.asarray(self._estimator.predict_proba(matrix), dtype=np.float64)
        if proba.ndim != 2 or proba.shape != (matrix.shape[0], 2):
            raise PluginReleaseError("estimator_output_invalid")
        scores = [float(value) for value in proba[:, 1]]
        if not all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in scores):
            raise PluginReleaseError("estimator_output_invalid")
        threshold = self._pins.threshold
        if self._pins.aggregation == "median" or len(scores) == 1:
            breast_score = float(np.median(np.asarray(scores, dtype=np.float64)))
        else:  # pragma: no cover - "none" aggregation with several rows
            raise PluginReleaseError("aggregation_not_declared")
        positive = breast_score >= threshold
        result = {
            "contract_id": self._pins.contract_id,
            "status_label": self._pins.status_label,
            "scientific_status": self._pins.scientific_status,
            "registered_model": self._pins.registered_model,
            "model_version": self._pins.model_version,
            "estimator_sha256": self._pins.estimator_sha256,
            "n_rows": len(scores),
            "measurement_scores": scores,
            "decisions_at_threshold": [value >= threshold for value in scores],
            "probability": breast_score,
            "threshold_applied": threshold,
            "prediction": 1 if positive else 0,
            "decision": POSITIVE_DECISION if positive else NEGATIVE_DECISION,
            "clinical_use": "NOT_AUTHORIZED",
        }
        if self._pins.clinical_validation:
            result["clinical_validation"] = self._pins.clinical_validation
        return RuntimePrediction(
            workflow_id=self._workflow_id,
            model_id=self._model_id,
            model_version=self._pins.model_version,
            result=result,
            safe_reason=None,
            model_metadata=ModelMetadata(
                model_method=self._pins.model_method
            ),
        )
