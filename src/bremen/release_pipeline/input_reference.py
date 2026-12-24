"""Input-reader qualification (IR-08): container -> reader -> release-bound extractor.

Model-agnostic.  A release that declares ``input_reader`` binds, by SHA-256,
one private reference fixture (a raw input container) and its frozen expected
extractor outputs.  Neither is bundled in the release or committed: both live
in the private store under ``input_references/<fixture_sha256>/``::

    fixture.h5      the reference container (synthetic frames; private)
    expected.json   ``xrd.input-reader-reference.v1`` (frozen expected outputs)

The build stage verifies the binding and writes the manifest block; the
Worker validation stage (linux/amd64 release runtime, ``--network none``)
executes the full path through Bremen's actual inventory adapter and the
release-env extractor and compares every measurement bitwise.  Only that
comparison makes the input reader qualified.
"""

from __future__ import annotations

import math
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import read_json, sha256_file
from bremen.release_pipeline.errors import StageBlocked

__all__ = [
    "EXPECTED_SCHEMA",
    "INPUT_READER_INPUT_FILENAME",
    "INPUT_READER_INPUT_SCHEMA",
    "compare_reference",
    "load_input_reader_input",
    "reference_dir",
    "run_reference",
    "stage_reference",
]

INPUT_READER_INPUT_FILENAME = "input_reader.json"
INPUT_READER_INPUT_SCHEMA = "xrd.input-reader-input.v1"
EXPECTED_SCHEMA = "xrd.input-reader-reference.v1"
_BLOCK_FIELDS = ("container_format", "schema_version", "adapter", "adapter_version",
                 "reference_fixture_sha256", "reference_expected_sha256")


def reference_dir(store: Path, fixture_sha256: str) -> Path:
    return store / "input_references" / fixture_sha256


def _blocked(reason: str) -> StageBlocked:
    return StageBlocked("INPUT_READER_INVALID", reason)


def load_input_reader_input(directory: Path, *, store: Path, feature_library: Mapping[str, Any] | None,
                            feature_set: str) -> dict[str, Any] | None:
    """Read and verify the optional ``input_reader.json`` build input.

    ``None`` when absent (release unchanged).  The bound reference must
    exist in the private store with both digests matching, and the expected
    outputs must name this release's feature contract, feature library and
    the declared reader.
    """
    declaration = directory / INPUT_READER_INPUT_FILENAME
    if not declaration.is_file():
        return None
    if feature_library is None:
        raise _blocked("input_reader requires a feature_library input")
    try:
        spec = read_json(declaration)
    except Exception:  # noqa: BLE001 - categorised refusal
        raise _blocked("declaration unreadable") from None
    if not isinstance(spec, dict) or spec.get("schema_version_input") != INPUT_READER_INPUT_SCHEMA:
        raise _blocked("schema_version_input")
    block = {k: spec.get(k) for k in _BLOCK_FIELDS}
    if set(spec) - set(_BLOCK_FIELDS) - {"schema_version_input"}:
        raise _blocked("unsupported fields")
    ref = reference_dir(store, str(block["reference_fixture_sha256"]))
    fixture, expected_path = ref / "fixture.h5", ref / "expected.json"
    if not fixture.is_file() or sha256_file(fixture) != block["reference_fixture_sha256"]:
        raise _blocked("reference fixture missing or sha256 mismatch")
    if not expected_path.is_file() or sha256_file(expected_path) != block["reference_expected_sha256"]:
        raise _blocked("reference expected outputs missing or sha256 mismatch")
    expected = read_json(expected_path)
    checks = {
        "schema": expected.get("schema") == EXPECTED_SCHEMA,
        "fixture": expected.get("fixture_sha256") == block["reference_fixture_sha256"],
        "reader": all(expected.get(k) == block[k]
                      for k in ("container_format", "schema_version", "adapter", "adapter_version")),
        "feature_set": expected.get("feature_set") == feature_set,
        "feature_library": (expected.get("feature_library") or {}).get("distribution") == feature_library["distribution"]
        and (expected.get("feature_library") or {}).get("version") == feature_library["version"]
        and (expected.get("feature_library") or {}).get("wheel_sha256") == feature_library["wheel_sha256"],
        "tolerance": (expected.get("tolerance") or {}).get("mode") == "bitwise",
        "measurements": bool(expected.get("measurements")),
    }
    failing = [k for k, ok in checks.items() if not ok]
    if failing:
        raise _blocked("reference does not match this release: " + ",".join(failing))
    return block


def stage_reference(store: Path, block: Mapping[str, Any], target: Path) -> None:
    """Copy the bound reference into the Worker's read-only input (verified)."""
    ref = reference_dir(store, str(block["reference_fixture_sha256"]))
    target.mkdir(parents=True, exist_ok=True)
    for name, key in (("fixture.h5", "reference_fixture_sha256"), ("expected.json", "reference_expected_sha256")):
        shutil.copyfile(ref / name, target / name)
        if sha256_file(target / name) != block[key]:
            raise StageBlocked("INPUT_READER_INVALID", f"{name} changed while staging")


def _hex(values) -> list[str]:
    return [float(v).hex() for v in values]


def run_reference(installed: Any, reference: Path, feature_vector: Mapping[str, Any],
                  block: Mapping[str, Any]) -> dict[str, Any]:
    """Inside the Worker image: execute the full path and return raw outputs."""
    from bremen.platform.research.feature_preparation import prepare_research_features
    from bremen.platform.research.release_env_extraction import ReleaseEnvExtractors
    from bremen.platform.sources.xrd_session_inventory import (
        build_measurement_inventory,
    )

    fixture = reference / "fixture.h5"
    raw: dict[str, Any] = {"fixture_sha256": sha256_file(fixture),
                           "expected_sha256": sha256_file(reference / "expected.json")}
    inventory = build_measurement_inventory(str(fixture))
    summary = inventory.summary()
    raw["inventory"] = {"status": summary.get("status"), "adapter": summary.get("adapter"),
                        "reasons": summary.get("reasons"),
                        "source_sha256": getattr(inventory, "source_sha256", None)}
    records = ReleaseEnvExtractors(installed)
    try:
        prep = prepare_research_features(inventory, dict(feature_vector), extractor_records=records)
    finally:
        records.close()
    doc = prep.to_dict()
    raw["preparation"] = {"status": doc.get("status"), "counts": doc.get("counts"), "reasons": doc.get("reasons"),
                          "extractor": (doc.get("provenance") or {}).get("extractor")}
    raw["measurements"] = sorted(
        ({"measurement_id": m.measurement_id, "status": m.status, "reasons": list(m.reasons),
          "geometry_family": m.geometry_family, "values_float64_hex": _hex(m.values), "valid": list(m.valid)}
         for unit in prep.units for m in unit.measurements),
        key=lambda m: m["measurement_id"])
    raw["declared"] = dict(block)
    return raw


def compare_reference(raw: Mapping[str, Any] | None, expected: Mapping[str, Any],
                      block: Mapping[str, Any]) -> dict[str, Any]:
    """Bitwise comparison of the Worker outputs with the frozen reference."""
    if not raw:
        return {"PASS": False, "checks": {"executed": False}}
    inv = raw.get("inventory") or {}
    adapter = inv.get("adapter") or {}
    got = {m["measurement_id"]: m for m in raw.get("measurements") or []}
    want = {m["measurement_id"]: m for m in expected.get("measurements") or []}
    per = {}
    for mid, w in want.items():
        g = got.get(mid)
        per[mid] = bool(g) and g["status"] == w["status"] and g["valid"] == w["valid"] and all(
            (not ok and math.isnan(float.fromhex(gh)) and math.isnan(float.fromhex(wh))) or gh == wh
            for gh, wh, ok in zip(g["values_float64_hex"], w["values_float64_hex"], w["valid"])
        ) and len(g["values_float64_hex"]) == len(w["values_float64_hex"])
    checks = {
        "fixture_sha256": raw.get("fixture_sha256") == block["reference_fixture_sha256"],
        "expected_sha256": raw.get("expected_sha256") == block["reference_expected_sha256"],
        "inventory_ok": inv.get("status") == "OK",
        "adapter_matches_declaration": adapter.get("name") == block["adapter"]
        and adapter.get("version") == block["adapter_version"],
        "preparation_ok": (raw.get("preparation") or {}).get("status") == "OK",
        "measurement_set_equal": set(got) == set(want),
        "measurements_bitwise_equal": bool(per) and all(per.values()),
    }
    return {"PASS": all(checks.values()), "checks": checks, "measurements": len(want),
            "measurements_equal": sum(per.values()), "tolerance": "bitwise"}
