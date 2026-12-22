"""Generic golden fixtures (A11) and release golden cases from a GRS block.

Every ``accept`` / ``reject`` case becomes one synthetic ``input.h5`` in the
model-agnostic ``bremen.feature-vector-h5.v1`` layout.  Each fixture is read
back through the *plugin's own* reader (the exact Worker code path) and its
GRS ``input_sha256`` recomputed with the GRS builder's rule (accept: float64
bytes; reject: compact canonical JSON); any mismatch blocks the build.
``reject_identity`` cases have no input: they are exercised as release-level
identity rejections by the Worker validation stage.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bremen.release_pipeline.errors import StageBlocked

__all__ = ["build_fixtures", "golden_cases", "write_feature_vector_h5"]


def write_feature_vector_h5(
    path: Path, case_input: Any, *, row_list: bool, pins: Any,
) -> None:
    import h5py
    import numpy as np

    data = [case_input] if row_list else case_input

    def has_text(item: Any) -> bool:
        if isinstance(item, list):
            return any(has_text(child) for child in item)
        return isinstance(item, str)

    path.parent.mkdir(parents=True, exist_ok=True)
    with h5py.File(path, "w") as handle:
        handle.attrs["schema"] = pins.h5_schema
        handle.attrs["feature_set"] = pins.feature_set
        handle.attrs["feature_ordering_sha256"] = pins.feature_ordering_sha256
        handle.attrs["synthetic_only"] = True
        if has_text(data):
            encoded = np.asarray(data, dtype=object)
            as_text = np.vectorize(
                lambda item: "nan" if item is None else str(item), otypes=[object],
            )(encoded)
            handle.create_dataset(
                "features", data=as_text.astype(object), dtype=h5py.string_dtype("utf-8"),
            )
        else:
            numeric = np.asarray(
                [[np.nan if v is None else v for v in row] for row in data]
                if row_list else [np.nan if v is None else v for v in data],
                dtype=np.float64,
            )
            if row_list and numeric.ndim == 1:
                numeric = numeric.reshape(1, 0)
            handle.create_dataset("features", data=numeric)


def _decode(raw: Any, row_list: bool) -> Any:
    data = raw.tolist()
    rows = data if row_list else [data]
    out = []
    for row in rows:
        decoded = []
        for item in row:
            if isinstance(item, str):
                try:
                    number = float(item)
                except ValueError:
                    decoded.append(item)
                    continue
                if math.isnan(number):
                    decoded.append(None)
                elif math.isinf(number) or repr(number) != item:
                    decoded.append(item)
                else:
                    decoded.append(number)
            elif isinstance(item, float) and math.isnan(item):
                decoded.append(None)
            else:
                decoded.append(item)
        out.append(decoded)
    return out[0] if out else []


def _fidelity_sha(category: str, decoded: Any) -> str:
    import numpy as np

    if category == "accept":
        return hashlib.sha256(np.asarray(decoded, dtype=np.float64).tobytes()).hexdigest()
    return hashlib.sha256(
        json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def build_fixtures(block: Mapping[str, Any], pins: Any, out_dir: Path) -> list[dict[str, Any]]:
    from bremen.ml_plugin.feature_vector import read_feature_input

    index: list[dict[str, Any]] = []
    for case in block["cases"]:
        if case["category"] == "reject_identity":
            continue
        row_list = case.get("input_is_row_list", True)
        target = out_dir / f"{case['case_id']}.h5"
        write_feature_vector_h5(target, case["input"], row_list=row_list, pins=pins)
        raw = read_feature_input(str(target), pins=pins)
        check = _fidelity_sha(case["category"], _decode(raw, row_list))
        if check != case["input_sha256"]:
            raise StageBlocked("FIXTURE_FIDELITY_FAILED", case["case_id"])
        index.append({
            "case_id": case["case_id"],
            "category": case["category"],
            "fixture": target.name,
            "fidelity": True,
        })
    return index


def golden_cases(
    block: Mapping[str, Any], pins: Any, worker_codes: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Release golden cases (``bremen.golden-cases.v1``) for ReleaseCache smoke."""
    cases: list[dict[str, Any]] = []
    for case in block["cases"]:
        category = case["category"]
        if category == "reject_identity":
            continue
        entry: dict[str, Any] = {
            "case_id": case["case_id"].lower(),
            "grs_case_id": case["case_id"],
            "grs_category": category,
            "fixture": f"{case['case_id']}.h5",
            "input_sha256": case["input_sha256"],
        }
        if category == "accept":
            expected = case["expected"]
            entry["expected"] = {
                "status": "ok",
                "probability": expected["measurement_score"],
                "threshold_applied": pins.threshold,
                "prediction": 1 if expected["decision_at_threshold"] else 0,
            }
        else:
            code = case["expected"]["rejection_code"]
            entry["expected"] = {
                "status": "error", "error_code": worker_codes[code], "safe_reason": code,
            }
        cases.append(entry)
    return cases
