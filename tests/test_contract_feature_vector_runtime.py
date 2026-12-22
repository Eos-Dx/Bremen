"""Worker path of a contract-driven feature-vector release.

Synthetic only: the estimator, output contract, runtime block and inputs are
all generated inside the test.  No model bytes, patient data or real
measurements are used, and no model-specific value is pinned in code: every
identity comes from the release's own manifest-sealed configuration.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import numpy as np
import pytest

from bremen.contracts.worker_protocol import (
    PROTOCOL_ID,
    encode_worker_result,
    validate_worker_request,
    validate_worker_result,
)
from bremen.ml_plugin.errors import PluginContractRejection, PluginInputError
from bremen.ml_plugin.feature_vector import (
    CONTRACT_FEATURE_VECTOR_SCHEMA,
    GENERIC_FEATURE_VECTOR_H5_SCHEMA,
    WORKER_CODE_BY_REJECTION,
    canonical_json_sha256,
    load_contract,
    pins_from_runtime_block,
    read_feature_input,
    validate_feature_matrix,
)
from bremen.ml_plugin.inference import execute_operation
from bremen.ml_plugin.variants import CONTRACT_FEATURE_VECTOR_VARIANT, VARIANTS
from bremen.release_pipeline.fixtures import write_feature_vector_h5

N = 7
MODEL = "synthetic-fv"
CONTRACT_ID = "SYN-FV-OC-1"
ORDERING = hashlib.sha256(b"synthetic feature ordering").hexdigest()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seal(release: Path) -> str:
    """Write the manifest declaring every config file; return its digest."""
    files = [
        {"relative_path": rel, "sha256": _sha(release / rel)}
        for rel in ("configs/runtime.json", "configs/output_contract.json",
                    "model/synthetic.joblib")
    ]
    (release / "manifest.json").write_text(json.dumps({"files": files}, sort_keys=True))
    return _sha(release / "manifest.json")


def _write_contract(release: Path, contract: dict) -> None:
    (release / "configs" / "output_contract.json").write_text(json.dumps(contract))


def _write_runtime(release: Path, runtime: dict) -> None:
    (release / "configs" / "runtime.json").write_text(json.dumps(runtime))


@pytest.fixture()
def release(tmp_path):
    import joblib
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    rng = np.random.default_rng(11)
    x = rng.normal(size=(64, N))
    y = (x[:, 0] + 0.3 * rng.normal(size=64) > 0).astype(int)
    model = Pipeline([("s", StandardScaler()), ("lr", LogisticRegression())]).fit(x, y)

    root = tmp_path / "release"
    (root / "model").mkdir(parents=True)
    (root / "configs").mkdir()
    joblib.dump(model, root / "model" / "synthetic.joblib")
    artifact_sha = _sha(root / "model" / "synthetic.joblib")

    contract = {
        "contract_id": CONTRACT_ID,
        "model": {"estimator_sha256": artifact_sha, "registered_model": MODEL,
                  "version": "1", "model_uri": f"models:/{MODEL}/1"},
        "status_label": "ENGINEERING_TEST_ONLY",
        "scientific_status": "SYNTHETIC_ENGINEERING_FIXTURE",
        "threshold": {"value": 0.5},
        "input": {"shape": [None, N], "dtype": "float64",
                  "feature_set": "SYN.FEATURES@1", "feature_ordering_sha256": ORDERING},
        "tolerance": {"score_abs": 1e-12},
    }
    _write_contract(root, contract)
    block = {
        "schema": CONTRACT_FEATURE_VECTOR_SCHEMA,
        "contract_id": CONTRACT_ID,
        "contract_canonical_sha256": canonical_json_sha256(contract),
        "registered_model": MODEL,
        "model_version": "1",
        "estimator_sha256": artifact_sha,
        "threshold": 0.5,
        "status_label": "ENGINEERING_TEST_ONLY",
        "scientific_status": "SYNTHETIC_ENGINEERING_FIXTURE",
        "clinical_validation": "NOT_CLINICALLY_VALIDATED",
        "n_features": N,
        "feature_set": "SYN.FEATURES@1",
        "feature_ordering_sha256": ORDERING,
        "dtype": "float64",
        "aggregation": "median",
        "model_method": "synthetic-logistic",
        "rejection_codes": dict(WORKER_CODE_BY_REJECTION),
        "notes": ["synthetic engineering fixture"],
        "workflow_id": "synthetic-fv-workflow",
        "artifact_type": "sklearn.joblib.pipeline",
    }
    runtime = {
        "schema_version": "bremen.ml-plugin.runtime.v1",
        "release_id": "synthetic-fv-release",
        "variant": CONTRACT_FEATURE_VECTOR_VARIANT,
        "artifact": {"relative_path": "model/synthetic.joblib", "sha256": artifact_sha},
        "preprocessing_environment": {},
        "status_label": "ENGINEERING_TEST_ONLY",
        "output_contract": {"relative_path": "configs/output_contract.json"},
        "feature_vector": block,
    }
    _write_runtime(root, runtime)
    _seal(root)
    return {"root": root, "model": model, "rng": rng, "contract": contract,
            "runtime": runtime, "pins": pins_from_runtime_block(block)}


def _copy(release, tmp_path, name) -> Path:
    target = tmp_path / name
    shutil.copytree(release["root"], target)
    return target


def _run(root: Path, job: Path, *, digest: str | None = None, model_id: str = MODEL,
         operation: str = "predict"):
    digest = digest or _sha(root / "manifest.json")
    payload = {} if operation == "requirements" else {
        "workflow_id": "synthetic-fv-workflow", "container_path": "input.h5",
        "parameters": {},
    }
    request = validate_worker_request({
        "protocol": PROTOCOL_ID, "request_id": "t-1", "operation": operation,
        "model_id": model_id, "release_digest": digest, "payload": payload,
    })
    result = execute_operation(request, release_dir=str(root), job_dir=str(job))
    validate_worker_result(json.loads(encode_worker_result(result)))
    return result


def _stage(job: Path, values, pins, *, row_list: bool = True) -> None:
    job.mkdir(parents=True, exist_ok=True)
    write_feature_vector_h5(job / "input.h5", values, row_list=row_list, pins=pins)


def _rejection(fn, *args, **kwargs) -> str:
    with pytest.raises(PluginContractRejection) as info:
        fn(*args, **kwargs)
    return info.value.rejection_code


def test_no_code_pinned_feature_vector_variants():
    assert not [k for k, v in VARIANTS.items() if v.runtime_kind == "feature_vector"]


@pytest.mark.parametrize(
    ("shape", "code"),
    [((N,), "REJ_SHAPE"), ((1, N - 1), "REJ_SHAPE"), ((1, N + 1), "REJ_SHAPE"),
     ((1, 0), "REJ_EMPTY"), ((0, N), "REJ_EMPTY"), ((1, 1, N), "REJ_SHAPE")],
)
def test_matrix_shape_and_empty_rejections(release, shape, code):
    assert _rejection(validate_feature_matrix, np.zeros(shape), pins=release["pins"]) == code


def test_h5_layout_mismatch_is_input_invalid(release, tmp_path):
    import h5py

    with h5py.File(tmp_path / "x.h5", "w") as handle:
        handle.attrs["schema"] = "something-else"
        handle.create_dataset("features", data=np.zeros((1, N)))
    with pytest.raises(PluginInputError):
        read_feature_input(str(tmp_path / "x.h5"), pins=release["pins"])


def test_staged_input_uses_generic_layout(release, tmp_path):
    import h5py

    _stage(tmp_path, [0.1] * N, release["pins"])
    with h5py.File(tmp_path / "input.h5", "r") as handle:
        assert handle.attrs["schema"] == GENERIC_FEATURE_VECTOR_H5_SCHEMA


def test_predict_matches_estimator_exactly(release, tmp_path):
    rows = release["rng"].normal(size=(3, N))
    job = tmp_path / "job"
    _stage(job, rows.tolist(), release["pins"], row_list=False)
    result = _run(release["root"], job)
    assert result.status == "ok", result.error
    out = result.payload["result"]
    expected = release["model"].predict_proba(rows)[:, 1]
    assert out["measurement_scores"] == [float(v) for v in expected]
    assert out["probability"] == float(np.median(expected))
    assert out["threshold_applied"] == 0.5
    assert out["prediction"] == int(np.median(expected) >= 0.5)
    assert out["status_label"] == "ENGINEERING_TEST_ONLY"


@pytest.mark.parametrize(
    ("values", "row_list", "code"),
    [
        ([0.1] * (N - 1), True, "REJ_SHAPE"),
        ([0.1] * N, False, "REJ_SHAPE"),
        ([], True, "REJ_EMPTY"),
        ([0.1] * 2 + [None] + [0.1] * (N - 3), True, "REJ_NONFINITE"),
        ([0.1] * 2 + ["inf"] + [0.1] * (N - 3), True, "REJ_NONFINITE"),
        ([0.1] * 2 + ["abc"] + [0.1] * (N - 3), True, "REJ_DTYPE"),
    ],
)
def test_input_rejections_carry_code_and_no_payload(release, tmp_path, values, row_list,
                                                    code):
    job = tmp_path / "job"
    _stage(job, values, release["pins"], row_list=row_list)
    result = _run(release["root"], job)
    assert result.status == "error" and result.payload is None
    assert result.error.code == "INPUT_INVALID"
    assert result.error.safe_reason == code
    assert dict(result.error.details) == {"rejection_code": code, "contract_id": CONTRACT_ID}


def test_tampered_artifact_is_identity_rejection(release, tmp_path):
    root = _copy(release, tmp_path, "tampered")
    artifact = root / "model" / "synthetic.joblib"
    data = bytearray(artifact.read_bytes())
    data[len(data) // 2] ^= 0x01
    artifact.write_bytes(bytes(data))
    job = tmp_path / "job"
    _stage(job, [0.1] * N, release["pins"])
    result = _run(root, job)
    assert result.status == "error" and result.payload is None
    assert result.error.code == "MODEL_NOT_READY"
    assert result.error.details["rejection_code"] == "REJ_IDENTITY"


def test_presented_artifact_digest_mismatch_is_identity_rejection(release, tmp_path):
    root = _copy(release, tmp_path, "presented")
    runtime = json.loads(json.dumps(release["runtime"]))
    runtime["artifact"]["sha256"] = "0" * 64
    _write_runtime(root, runtime)
    _seal(root)
    job = tmp_path / "job"
    _stage(job, [0.1] * N, release["pins"])
    result = _run(root, job)
    assert result.status == "error"
    assert result.error.details["rejection_code"] == "REJ_IDENTITY"


def test_unsealed_config_change_is_refused(release, tmp_path):
    root = _copy(release, tmp_path, "unsealed")
    runtime = json.loads(json.dumps(release["runtime"]))
    runtime["feature_vector"]["threshold"] = 0.1  # manifest not updated
    _write_runtime(root, runtime)
    job = tmp_path / "job"
    _stage(job, [0.1] * N, release["pins"])
    result = _run(root, job)
    assert result.status == "error"
    assert result.error.safe_reason == "release_file_digest_mismatch"


@pytest.mark.parametrize("where", ["runtime", "contract"])
def test_unapproved_status_is_status_rejection(release, tmp_path, where):
    root = _copy(release, tmp_path, f"status-{where}")
    if where == "runtime":
        runtime = dict(release["runtime"], status_label="CLINICAL_ACTIVE")
        _write_runtime(root, runtime)
    else:
        _write_contract(root, dict(release["contract"], status_label="CLINICAL_ACTIVE"))
    _seal(root)
    job = tmp_path / "job"
    _stage(job, [0.1] * N, release["pins"])
    result = _run(root, job)
    assert result.status == "error" and result.payload is None
    assert result.error.details["rejection_code"] == "REJ_STATUS"


def test_threshold_change_in_contract_is_identity_rejection(release, tmp_path):
    contract = json.loads(json.dumps(release["contract"]))
    contract["threshold"]["value"] = 0.4
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(contract))
    assert _rejection(
        load_contract, str(path), pins=release["pins"], status_label="ENGINEERING_TEST_ONLY",
    ) == "REJ_IDENTITY"


def test_wrong_release_digest_and_model_id_are_protocol_errors(release, tmp_path):
    job = tmp_path / "job"
    _stage(job, [0.1] * N, release["pins"])
    result = _run(release["root"], job, digest="f" * 64)
    assert result.status == "error" and result.error.safe_reason == "release_digest_mismatch"
    result = _run(release["root"], job, model_id="other-model")
    assert result.status == "error" and result.error.safe_reason == "model_identity_mismatch"


def test_requirements_operation(release, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    result = _run(release["root"], job, operation="requirements")
    assert result.status == "ok"
    assert result.payload["model_version"] == "1"
    assert result.payload["feature_schema_version"] == "SYN.FEATURES@1"


def test_no_model_bytes_in_repository():
    root = Path(__file__).resolve().parents[1]
    tracked = os.popen(f"git -C {root} ls-files").read().split()
    assert not [p for p in tracked if Path(p).suffix in {".joblib", ".pkl", ".onnx"}]
