"""XRD automated release pipeline (bremen.release_pipeline) — offline tests.

Synthetic models only (tiny sklearn pipelines trained here on random numbers;
engineering fixtures, not scientific experiments).  MLflow and Docker are
replaced by fakes at the stage boundary; every Bremen code path in between
(TOC validation, resolution, closure, release build, fixtures, the plugin
Worker execution, publication, deployment journal, rollback) is the real one.

The genericity test drives two models with different feature counts (32 and
16), contracts, thresholds, status labels, loaders and TOC sources through the
same functions and asserts identical code paths.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import zipfile
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bremen.contracts.worker_protocol import PROTOCOL_ID, validate_worker_request
from bremen.ml_plugin import feature_vector as fv
from bremen.ml_plugin.inference import execute_operation
from bremen.release_pipeline import build as build_mod
from bremen.release_pipeline import cli, deploy, resolve, target
from bremen.release_pipeline.context import PipelineEnv, RunContext, read_json
from bremen.release_pipeline.errors import StageBlocked
from bremen.release_pipeline.toc import (
    TocValidationError,
    grs_canonical_sha256,
    validate_toc,
)

REPO = Path(__file__).resolve().parents[1]
TOC_FIXTURES = Path(__file__).with_name("fixtures") / "xrd_toc"
PKG = REPO / "src" / "bremen" / "release_pipeline"


def _c(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# TOC consumer validator: shared conformance fixtures (XRD-ENG, vendored)
# ---------------------------------------------------------------------------


def _manifest_cases():
    manifest = json.loads((TOC_FIXTURES / "MANIFEST.json").read_text())
    return [(f["file"], f["expect"]) for f in manifest["fixtures"]]


#: Contract schema revision 1.1.0 (master copy owned by ML-OPS).
TOC_SCHEMA_SHA256 = "041de0e187d14208c264b20c13aed669eb349d03986da536ab553ee5b3847a61"


def test_vendored_schema_is_pinned_revision():
    schema = PKG / "schemas" / "xrd.training-output-contract.v1.schema.json"
    assert _sha(schema.read_bytes()) == TOC_SCHEMA_SHA256


@pytest.mark.parametrize("name,expect", _manifest_cases())
def test_toc_conformance_fixture(name, expect):
    doc = json.loads((TOC_FIXTURES / name).read_text())
    if expect == "valid":
        validate_toc(doc)
    else:
        with pytest.raises(TocValidationError):
            validate_toc(doc)


@pytest.mark.parametrize("scope,ok", [
    ("loopback-private", True), ("authenticated-remote-private", True),
    ("remote", False), ("public", False), ("", False),
])
def test_toc_tracking_scope_revision_1_1_0(scope, ok):
    """Additive enum: existing loopback-private TOCs stay valid; only the two declared scopes are accepted."""
    doc = json.loads((TOC_FIXTURES / "valid" / "v01_automatic_synthetic.json").read_text())
    doc["training_run"]["tracking_scope"] = scope
    if ok:
        validate_toc(doc)
    else:
        with pytest.raises(TocValidationError):
            validate_toc(doc)


@pytest.mark.parametrize("uri", [
    "models:/xrd-a/latest", "models:/xrd-a@champion", "models:/xrd-a/Production",
    "models:/xrd-a/0", "models:/xrd-a/1.0", "models:/XRD-A/1", " models:/xrd-a/1",
    "runs:/abc/model", "models:/xrd-a/1/extra",
])
def test_model_uri_rejects_non_immutable(uri):
    with pytest.raises(StageBlocked) as exc:
        resolve.parse_model_uri(uri)
    assert exc.value.reason_code == "INPUT_URI_INVALID"


def test_model_uri_accepts_explicit_version():
    assert resolve.parse_model_uri("models:/xrd-a.b_c-d/12") == ("xrd-a.b_c-d", "12")


# ---------------------------------------------------------------------------
# Offline dependency closure (automatic transitive detection)
# ---------------------------------------------------------------------------


def _fake_wheel(mirror: Path, name: str, version: str, requires: list[str],
                tag: str = "py3-none-any") -> None:
    dist = name.replace("-", "_")
    path = mirror / f"{dist}-{version}-{tag}.whl"
    with zipfile.ZipFile(path, "w") as zf:
        meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
        meta += [f"Requires-Dist: {r}" for r in requires]
        zf.writestr(f"{dist}-{version}.dist-info/METADATA", "\n".join(meta) + "\n")


def _profile() -> target.TargetProfile:
    return target.load_target_profile(REPO)


def _seed_mirror(mirror: Path, *, with_transitive: bool = True) -> None:
    mirror.mkdir(parents=True, exist_ok=True)
    plat = "cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64"
    _fake_wheel(mirror, "scikit-learn", "1.9.1",
                ["numpy>=1.22", "scipy>=1.8", "joblib>=1.2", "threadpoolctl>=3.1",
                 "narwhals>=2", "pytest>=7; extra == 'tests'"], plat)
    _fake_wheel(mirror, "numpy", "2.5.4", [], plat)
    _fake_wheel(mirror, "scipy", "1.18.1", ["numpy>=1.25"], plat)
    _fake_wheel(mirror, "joblib", "1.6.0", ["cloudpickle", "pywin32; sys_platform == 'win32'"])
    _fake_wheel(mirror, "threadpoolctl", "3.8.0", [])
    _fake_wheel(mirror, "h5py", "3.16.0", ["numpy>=1.21"], plat)
    _fake_wheel(mirror, "numpy", "2.5.4", [], "cp313-cp313-macosx_14_0_arm64")  # wrong platform
    if with_transitive:
        _fake_wheel(mirror, "narwhals", "2.31.0", [])
        _fake_wheel(mirror, "cloudpickle", "3.1.3", [])


REQS = ["h5py==3.16.0", "numpy==2.5.4", "scikit-learn==1.9.1"]


def test_closure_detects_transitive_dependencies(tmp_path):
    _seed_mirror(tmp_path / "mirror")
    closure = target.resolve_closure(_profile(), REQS, tmp_path / "mirror", tmp_path / "w")
    names = {c["normalized_name"] for c in closure}
    assert names == {"h5py", "numpy", "scikit-learn", "scipy", "joblib", "threadpoolctl",
                     "narwhals", "cloudpickle"}
    assert "pywin32" not in names and "pytest" not in names  # target markers / extras
    assert all("manylinux" in c["filename"] or "none-any" in c["filename"] for c in closure)
    assert {c["normalized_name"] for c in closure if not c["requested"]} >= {"narwhals", "cloudpickle"}


def test_closure_blocks_naming_every_missing_distribution(tmp_path):
    _seed_mirror(tmp_path / "mirror", with_transitive=False)
    with pytest.raises(StageBlocked) as exc:
        target.resolve_closure(_profile(), REQS, tmp_path / "mirror", tmp_path / "w")
    assert exc.value.reason_code == "DEPENDENCY_CLOSURE_UNRESOLVED"
    assert "narwhals" in exc.value.detail and "cloudpickle" in exc.value.detail


def test_closure_blocks_on_empty_mirror(tmp_path):
    with pytest.raises(StageBlocked) as exc:
        target.resolve_closure(_profile(), REQS, tmp_path / "none", tmp_path / "w")
    assert exc.value.reason_code == "DEPENDENCY_CLOSURE_UNRESOLVED"


# ---------------------------------------------------------------------------
# Synthetic conforming models (engineering fixtures)
# ---------------------------------------------------------------------------

SPEC = {
    "A": {"name": "xrd-synthetic-generic-a", "version": "3", "n": 32, "seed": 11, "threshold": 0.45,
          "status": "RESEARCH_REFERENCE_ONLY", "sci": "SCIENTIFIC_HYPOTHESIS_NOT_SUPPORTED",
          "loader": "joblib", "path": "frozen/model.joblib", "source": "binding",
          "synthetic": False},  # research labels require empirical data origin
    "B": {"name": "xrd-synthetic-generic-b", "version": "1", "n": 16, "seed": 23, "threshold": 0.52,
          "status": "ENGINEERING_TEST_ONLY", "sci": "NOT_A_SCIENTIFIC_EXPERIMENT",
          "loader": "mlflow.sklearn", "path": "model.pkl", "source": "mlflow"},
}


def _make_model(spec: dict[str, Any], root: Path) -> dict[str, Any]:
    import joblib
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    rng = np.random.default_rng(spec["seed"])
    n = spec["n"]
    X = rng.normal(size=(200, n))
    y = (X[:, 0] + 0.5 * X[:, 1] + rng.normal(scale=0.5, size=200) > 0).astype(int)
    model = Pipeline([("scaler", StandardScaler()), ("lr", LogisticRegression())]).fit(X, y)
    model_dir = root / "mlflow_model"
    artifact = model_dir / spec["path"]
    artifact.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, artifact)
    art_bytes = artifact.read_bytes()
    oc = {
        "contract_id": f"{spec['name'].upper()}-OC-1",
        "schema": "xrd.output-contract.v1",
        "model": {"estimator_sha256": _sha(art_bytes), "registered_model": spec["name"],
                  "version": spec["version"],
                  "model_uri": f"models:/{spec['name']}/{spec['version']}"},
        "input": {"dtype": "float64", "feature_set": f"SYN.F{n}@1",
                  "feature_ordering_sha256": _sha(_c([f"f{i}" for i in range(n)])),
                  "shape": [-1, n], "type": "tensor"},
        "output": {"measurement_score": {"source": "predict_proba[:, 1]"},
                   "breast_score": "median of measurement scores"},
        "rejection": {"codes": {c: c for c in resolve.REQUIRED_REJECTION_CODES}},
        "status_label": spec["status"], "scientific_status": spec["sci"],
        "threshold": {"value": spec["threshold"], "access": "READ_ONLY_IDENTITY"},
        "tolerance": {"score_abs": 1e-12, "decision": "exact"},
    }
    thr = spec["threshold"]
    Xg = rng.normal(size=(6, n))
    scores = model.predict_proba(Xg)[:, 1]
    cases = []
    for i, (x, s) in enumerate(zip(Xg.tolist(), scores)):
        cases.append({"case_id": f"G-{i:02d}", "category": "accept", "input": x,
                      "input_sha256": _sha(np.asarray(x, dtype=np.float64).tobytes()),
                      "expected": {"measurement_score": float(s),
                                   "decision_at_threshold": bool(s >= thr)}})
    base = Xg[0].tolist()
    negs = [(base[:-1], "REJ_SHAPE"), (base + [0.0], "REJ_SHAPE"),
            (base[:2] + [None] + base[3:], "REJ_NONFINITE"),
            (base[:2] + ["inf"] + base[3:], "REJ_NONFINITE"), ([], "REJ_EMPTY"),
            (base[:1] + ["abc"] + base[2:], "REJ_DTYPE")]
    for i, (x, code) in enumerate(negs):
        cases.append({"case_id": f"R-{i:02d}", "category": "reject", "input": x,
                      "input_is_row_list": True, "input_sha256": _sha(_c(x)),
                      "expected": {"rejection_code": code}})
    cases.append({"case_id": "R-1D", "category": "reject", "input": base,
                  "input_is_row_list": False, "input_sha256": _sha(_c(base)),
                  "expected": {"rejection_code": "REJ_SHAPE"}})
    cases.append({"case_id": "R-ID", "category": "reject_identity", "input": None,
                  "input_sha256": None, "expected": {"rejection_code": "REJ_IDENTITY"}})
    block = {"block_id": f"{spec['name']}-v1", "synthetic_only": True,
             "output_contract_sha256": grs_canonical_sha256(oc), "model_identity": oc["model"],
             "cases": cases}
    block["block_sha256"] = grs_canonical_sha256(block)
    grs = {"schema": "xrd.golden-reference-standard.v1", "blocks": [block]}
    oc_bytes = json.dumps(oc, indent=1, sort_keys=True).encode()
    grs_bytes = json.dumps(grs, indent=1, sort_keys=True).encode()

    toc = json.loads((TOC_FIXTURES / "valid" / "v01_automatic_synthetic.json").read_text())
    toc["model"].update(registered_name=spec["name"], version=spec["version"],
                        model_uri=f"models:/{spec['name']}/{spec['version']}")
    toc["model"]["artifact"].update(path_in_model=spec["path"], sha256=_sha(art_bytes),
                                    bytes=len(art_bytes), loader=spec["loader"],
                                    format="sklearn Pipeline(StandardScaler, LogisticRegression)")
    toc["features"].update(n=n, feature_set=f"SYN.F{n}@1")
    toc["features"]["ordering"] = {"form": "canonical_json_sorted_v1", "name": "feature names",
                                   "sha256": oc["input"]["feature_ordering_sha256"]}
    toc["signatures"]["input"]["shape"] = [-1, n]
    toc["output_contract"] = {"contract_id": oc["contract_id"], "schema": "xrd.output-contract.v1",
                              "hash": {"form": "file_bytes", "name": "output_contract.json",
                                       "sha256": _sha(oc_bytes)}}
    toc["golden"].update(block_id=block["block_id"], block_sha256=block["block_sha256"],
                         cases={"accept": 6, "reject": 7, "reject_identity": 1})
    toc["golden"]["grs_file"] = {"form": "file_bytes", "name": "grs.json", "sha256": _sha(grs_bytes)}
    toc["golden"]["tolerance"] = {"score_abs": 1e-10, "decision": "exact"}
    toc["thresholds"][0]["value"] = thr
    toc["qualification"].update(status_label=spec["status"], scientific_status=spec["sci"])
    toc["dataset"]["synthetic"] = spec.get("synthetic", True)
    toc["runtime"]["requirements"] = ["mlflow==3.16.0", "numpy==2.5.4", "scikit-learn==1.9.1"]
    if spec["source"] == "binding":
        toc["generated"]["mode"] = "BINDING_OF_FROZEN_RECORDS"
    validate_toc(toc)
    toc_bytes = json.dumps(toc, indent=1, sort_keys=True).encode()
    files = {"output_contract.json": oc_bytes, "grs.json": grs_bytes,
             "training_output_contract.json": toc_bytes}
    return {"spec": spec, "model_dir": model_dir, "files": files, "toc": toc, "oc": oc,
            "block": block}


def _fake_mlflow(models: dict[str, dict[str, Any]]):
    def fake(ctx, name, version, dest):
        m = next(m for m in models.values() if m["spec"]["name"] == name)
        shutil.copytree(m["model_dir"], dest / "model")
        tags = {"xrd.status": m["spec"]["status"]}
        if m["spec"]["source"] == "mlflow":
            contract = dest / "run_artifacts" / "xrd_contract"
            contract.mkdir(parents=True)
            for fname, data in m["files"].items():
                (contract / fname).write_bytes(data)
            tags["xrd.toc_sha256"] = _sha(m["files"]["training_output_contract.json"])
        inv = [{"path": p.relative_to(dest / "model").as_posix(), "sha256": _sha(p.read_bytes()),
                "bytes": p.stat().st_size} for p in (dest / "model").rglob("*") if p.is_file()]
        n = m["spec"]["n"]
        return {"version": {"name": name, "version": version, "status": "READY",
                            "run_id": "0" * 32, "tags": tags, "aliases": [],
                            "source_scheme": "models:"},
                "model_files": inv,
                "mlmodel": {"flavors": ["python_function", "sklearn"],
                            "signature_inputs": [{"type": "tensor", "tensor-spec":
                                                  {"dtype": "float64", "shape": [-1, n]}}],
                            "signature_outputs": [{"type": "tensor", "tensor-spec":
                                                   {"dtype": "float64", "shape": [-1, 2]}}]},
                "xrd_contract_files": []}
    return fake


@pytest.fixture()
def pipeline(tmp_path, monkeypatch):
    models = {k: _make_model(v, tmp_path / f"src-{k}") for k, v in SPEC.items()}
    binding_root = tmp_path / "bindings"
    for m in models.values():
        if m["spec"]["source"] == "binding":
            d = binding_root / m["spec"]["name"] / m["spec"]["version"]
            d.mkdir(parents=True)
            for fname, data in m["files"].items():
                (d / fname).write_bytes(data)
    env = {"XRD_PRIVATE_STORE": str(tmp_path / "store"), "XRD_EVIDENCE_ROOT": str(tmp_path / "ev"),
           "XRD_DEPLOY_ROOT": str(tmp_path / "deploy"), "XRD_RUNNER_ID": "test-runner",
           "XRD_MLFLOW_URI": "http://127.0.0.1:1", "XRD_MLFLOW_PYTHON": "unused",
           "XRD_ONNX_PYTHON": "unused", "XRD_WORKFLOW_RUN_ID": "wf-1"}
    keys = _signing_keys(tmp_path / "keys")
    env["XRD_DEPLOY_ALLOWED_SIGNERS"] = str(keys["allowed_signers"])
    env["XRD_TEST_OWNER_KEY"] = str(keys["owner"])  # read only by the test helper _authz
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    # tmp files are not root-owned; the ownership rule has its own tests below.
    monkeypatch.setattr(deploy, "_owner_controlled", lambda path: True)
    _seed_mirror(tmp_path / "store" / "wheelhouse" / "linux_x86_64-cp313")
    monkeypatch.setattr(resolve, "_mlflow_read", _fake_mlflow(models))

    def snapshot(root, dest, paths):
        if dest.exists():
            shutil.rmtree(dest)
        for p in paths:
            shutil.copytree(REPO / p, dest / p, ignore=shutil.ignore_patterns("__pycache__"))
        return {"commit": "a" * 40, "snapshot_mode": "test-copy",
                "worktree_clean_for_snapshot_paths": True, "snapshot_paths": list(paths)}

    monkeypatch.setattr(build_mod, "source_snapshot", snapshot)
    return {"models": models, "binding_root": binding_root, "tmp": tmp_path, "keys": keys}


def _ctx(run_id: str, uri: str = "") -> RunContext:
    ctx = RunContext(run_id=run_id, env=PipelineEnv.from_environ())
    ctx.model_uri = uri
    return ctx


def _worker_request(release: Path, model_id: str, operation: str = "predict") -> Any:
    digest = _sha((release / "manifest.json").read_bytes())
    payload = {} if operation == "requirements" else {
        "workflow_id": "xrd-research", "container_path": "input.h5", "parameters": {}}
    return validate_worker_request({"protocol": PROTOCOL_ID, "request_id": "t", "operation": operation,
                                    "model_id": model_id, "release_digest": digest,
                                    "payload": payload})


def _run_model(pipeline, key: str, trace: list[str]) -> dict[str, Any]:
    m = pipeline["models"][key]
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    run_id = f"run-{key}"
    ctx = _ctx(run_id, uri)
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(
        ctx, model_uri=uri, binding_root=str(pipeline["binding_root"]))) == 0
    assert cli.run_stage(ctx, "build", lambda: build_mod.build_stage(ctx)) == 0
    build = ctx.load_stage_report("build")
    release = ctx.from_store_key(build["outputs"]["release_dir"])
    # Execute every golden case through the plugin Worker entry (in-process).
    results = {}
    for case in m["block"]["cases"]:
        if case["category"] == "reject_identity":
            continue
        job = pipeline["tmp"] / f"job-{key}-{case['case_id']}"
        job.mkdir()
        shutil.copyfile(release / "golden_tests" / "fixtures" / f"{case['case_id']}.h5", job / "input.h5")
        res = execute_operation(_worker_request(release, m["spec"]["name"]),
                                release_dir=str(release), job_dir=str(job))
        results[case["case_id"]] = (case, res)
    trace.append(key)
    return {"ctx": ctx, "release": release, "results": results, "build": build}


def test_generic_pipeline_two_models_identical_code_paths(pipeline, monkeypatch):
    calls: dict[str, list[str]] = {}
    current = {"key": ""}

    def spy(module, name):
        original = getattr(module, name)

        def wrapper(*a, **k):
            calls.setdefault(current["key"], []).append(f"{module.__name__}.{name}")
            return original(*a, **k)
        monkeypatch.setattr(module, name, wrapper)

    for module, name in [(fv, "pins_from_runtime_block"), (fv, "validate_feature_matrix"),
                         (fv, "read_feature_input"), (build_mod, "resolve_closure"),
                         (build_mod, "build_fixtures"), (build_mod, "build_plugin_wheel"),
                         (resolve, "validate_output_contract"), (resolve, "validate_grs_block")]:
        spy(module, name)
    out = {}
    for key in ("A", "B"):
        current["key"] = key
        out[key] = _run_model(pipeline, key, [])
    # identical code paths: the same functions in the same order of first use
    first = lambda seq: list(dict.fromkeys(seq))
    assert first(calls["A"]) == first(calls["B"])
    for key, n in (("A", 32), ("B", 16)):
        runtime = read_json(out[key]["release"] / "configs" / "runtime.json")
        assert runtime["variant"] == "contract-feature-vector"
        assert runtime["feature_vector"]["n_features"] == n
        spec = SPEC[key]
        for cid, (case, res) in out[key]["results"].items():
            if case["category"] == "accept":
                assert res.status == "ok", cid
                result = res.payload["result"]
                assert abs(result["measurement_scores"][0] - case["expected"]["measurement_score"]) <= 1e-12
                assert result["decisions_at_threshold"][0] == case["expected"]["decision_at_threshold"]
                assert result["threshold_applied"] == spec["threshold"]
                assert result["registered_model"] == spec["name"]
                assert result["model_version"] == spec["version"]
                assert result["status_label"] == spec["status"]
                assert result["clinical_validation"] == "NOT_CLINICALLY_VALIDATED"
            else:
                assert res.status == "error" and res.payload is None, cid
                assert res.error.details["rejection_code"] == case["expected"]["rejection_code"], cid
    a, b = (out[k]["build"]["results"] for k in ("A", "B"))
    assert a["transitive_added_automatically"] == b["transitive_added_automatically"]
    assert {"narwhals", "cloudpickle", "scipy", "joblib", "threadpoolctl"} <= set(
        a["transitive_added_automatically"])
    assert a["excluded_tracking_requirements"] == ["mlflow==3.16.0"]
    assert out["A"]["ctx"].load_stage_report("resolve")["results"]["toc_source"] == "GIT_BINDING"
    assert out["B"]["ctx"].load_stage_report("resolve")["results"]["toc_source"] == "MLFLOW_RUN_ARTIFACT"


def test_release_manifest_and_requirements(pipeline):
    run = _run_model(pipeline, "A", [])
    release = run["release"]
    from bremen.contracts.inference_release import validate_release_manifest

    manifest = read_json(release / "manifest.json")
    validate_release_manifest(manifest)
    deploy.verify_release_files(release)
    req = execute_operation(_worker_request(release, SPEC["A"]["name"], "requirements"),
                            release_dir=str(release), job_dir=str(pipeline["tmp"]))
    assert req.status == "ok" and req.payload["model_version"] == "3"
    lock = (release / "requirements" / "main.lock").read_text()
    assert "narwhals==2.31.0 --hash=sha256:" in lock and "mlflow" not in lock
    golden = read_json(release / "golden_tests" / "cases.json")
    assert len(golden["cases"]) == 13 and golden["synthetic_only"] is True


def test_worker_rejects_tampered_runtime_pins(pipeline):
    run = _run_model(pipeline, "B", [])
    release = run["release"]
    runtime = read_json(release / "configs" / "runtime.json")
    runtime["feature_vector"]["threshold"] = 0.1  # manifest not updated
    (release / "configs" / "runtime.json").write_text(json.dumps(runtime))
    job = pipeline["tmp"] / "job-tamper"
    job.mkdir()
    shutil.copyfile(release / "golden_tests" / "fixtures" / "G-00.h5", job / "input.h5")
    res = execute_operation(_worker_request(release, SPEC["B"]["name"]), release_dir=str(release),
                            job_dir=str(job))
    assert res.status == "error" and res.error.safe_reason == "release_file_digest_mismatch"


def test_worker_rejects_clinical_status(tmp_path):
    block = {
        "schema": fv.CONTRACT_FEATURE_VECTOR_SCHEMA, "contract_id": "X", "registered_model": "m",
        "model_version": "1", "status_label": "CLINICAL_ACTIVE", "scientific_status": "S",
        "clinical_validation": "NOT_CLINICALLY_VALIDATED", "feature_set": "F", "dtype": "float64",
        "aggregation": "median", "model_method": "sklearn-pipeline",
        "contract_canonical_sha256": "a" * 64, "estimator_sha256": "b" * 64,
        "feature_ordering_sha256": "c" * 64, "n_features": 4, "threshold": 0.5,
        "rejection_codes": dict(fv.WORKER_CODE_BY_REJECTION),
    }
    pins = fv.pins_from_runtime_block(block)
    assert not pins.status_approved("CLINICAL_ACTIVE")
    for bad in ({"n_features": True}, {"dtype": "int8"}, {"rejection_codes": {}},
                {"rejection_codes": {**fv.WORKER_CODE_BY_REJECTION, "REJ_SHAPE": "QC_FAILED"}}):
        from bremen.ml_plugin.errors import PluginReleaseError

        with pytest.raises(PluginReleaseError):
            fv.pins_from_runtime_block({**block, **bad})


def test_resolve_blocks_on_missing_and_inconsistent_inputs(pipeline, monkeypatch):
    m = pipeline["models"]["A"]
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    ctx = _ctx("run-noblind", uri)
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(ctx, model_uri=uri)) == 2
    assert ctx.load_stage_report("resolve", require_success=False)["reason_code"] == "TOC_MISSING"
    # tamper the binding's output contract -> unresolvable by hash
    oc = pipeline["binding_root"] / m["spec"]["name"] / m["spec"]["version"] / "output_contract.json"
    oc.write_bytes(oc.read_bytes() + b" ")
    ctx2 = _ctx("run-oc", uri)
    assert cli.run_stage(ctx2, "resolve", lambda: resolve.resolve_stage(
        ctx2, model_uri=uri, binding_root=str(pipeline["binding_root"]))) == 2
    assert ctx2.load_stage_report("resolve", require_success=False)["reason_code"] == "OUTPUT_CONTRACT_UNRESOLVED"


def _with_run_tags(fake, run_tags):
    def wrapped(ctx, name, version, dest):
        return dict(fake(ctx, name, version, dest), run_tags=run_tags)
    return wrapped


@pytest.mark.parametrize("run_tags,code", [
    ({"xrd.provenance_class": "SYNTHETIC"}, None),  # copy agrees with the TOC
    ({}, None),  # tag absent: the TOC alone decides
    ({"xrd.provenance_class": "EMPIRICAL"}, "PROVENANCE_MISMATCH"),
])
def test_resolve_run_provenance_tag_must_agree_with_toc(pipeline, monkeypatch, run_tags, code):
    m = pipeline["models"]["B"]  # synthetic TOC from the MLflow run
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    monkeypatch.setattr(resolve, "_mlflow_read", _with_run_tags(_fake_mlflow(pipeline["models"]), run_tags))
    ctx = _ctx(f"run-prov-{code}-{len(run_tags)}", uri)
    rc = cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(ctx, model_uri=uri))
    report = ctx.load_stage_report("resolve", require_success=False)
    assert (rc, report.get("reason_code")) == ((0, None) if code is None else (2, code))
    if code is None:
        resolved = json.loads(ctx.from_store_key(report["outputs"]["resolved"]).read_text())
        assert resolved["toc"]["data_origin"] == "SYNTHETIC"


def test_resolve_blocks_synthetic_toc_with_research_labels(pipeline, monkeypatch):
    m = pipeline["models"]["B"]
    toc = json.loads(m["files"]["training_output_contract.json"])
    toc["qualification"].update(status_label="RESEARCH_REFERENCE_ONLY",
                                scientific_status="SCIENTIFIC_HYPOTHESIS_NOT_SUPPORTED")
    validate_toc(toc)  # schema-valid: the rule is enforced by the release pipeline
    m["files"]["training_output_contract.json"] = json.dumps(toc).encode()
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    monkeypatch.setattr(resolve, "_mlflow_read", _fake_mlflow(pipeline["models"]))
    ctx = _ctx("run-syn-labels", uri)
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(ctx, model_uri=uri)) == 2
    assert ctx.load_stage_report("resolve", require_success=False)["reason_code"] == "PROVENANCE_LABEL_INVALID"


def test_build_blocks_when_mirror_lacks_transitive(pipeline):
    store_mirror = pipeline["tmp"] / "store" / "wheelhouse" / "linux_x86_64-cp313"
    for wheel in store_mirror.glob("narwhals*"):
        wheel.unlink()
    m = pipeline["models"]["B"]
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    ctx = _ctx("run-closure", uri)
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(ctx, model_uri=uri)) == 0
    assert cli.run_stage(ctx, "build", lambda: build_mod.build_stage(ctx)) == 2
    report = ctx.load_stage_report("build", require_success=False)
    assert report["reason_code"] == "DEPENDENCY_CLOSURE_UNRESOLVED" and "narwhals" in report["detail"]


SIGNING_NAMESPACE = "xrd-deployment-authorization"
_REAL_OWNER_CONTROLLED = deploy._owner_controlled  # captured before any fixture patch
needs_ssh_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None,
                                      reason="ssh-keygen (OpenSSH >= 8.1) required")


def _signing_keys(root: Path) -> dict[str, Path]:
    """Throwaway TEST-ONLY keys: an 'owner' key listed in the allowed-signers
    file, and a 'controller' key that is not."""
    root.mkdir(parents=True, exist_ok=True)
    keys = {}
    for name in ("owner", "controller"):
        key = root / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"test-{name}",
                        "-f", str(key)], check=True, capture_output=True)
        keys[name] = key
    pub = (root / "owner.pub").read_text().split()
    signers = root / "allowed_signers"
    signers.write_text(f'pytest namespaces="{SIGNING_NAMESPACE}" {pub[0]} {pub[1]}\n')
    keys["allowed_signers"] = signers
    return keys


def _sign(record_path: Path, key: Path) -> None:
    sig = record_path.with_name(record_path.name + ".sig")
    sig.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", SIGNING_NAMESPACE,
                    str(record_path)], check=True, capture_output=True)


def _authz(ctx: RunContext, *, signer: str | None = "owner", **override: Any) -> str:
    """A TEST-ONLY authorization record in the test's tmp dir (never a real one),
    signed by the test owner key unless ``signer`` says otherwise."""
    publish = ctx.load_stage_report("publish")
    statement = "test fixture authorization (synthetic engineering test only)"
    record = {"schema": "xrd.deployment-authorization.v1", "model_uri": ctx.model_uri,
              "manifest_sha256": publish["manifest_sha256"], "environment": "research-staging",
              "issuer": "pytest", "statement": statement,
              "statement_sha256": _sha(statement.encode())}
    record.update(override)
    path = ctx.run_dir / f"authz-{_sha(_c(record))[:12]}.json"
    path.write_text(json.dumps(record))
    if signer == "owner":
        _sign(path, Path(os.environ["XRD_TEST_OWNER_KEY"]))
    elif signer is not None:
        _sign(path, Path(signer))
    return str(path)


def _fake_downstream(ctx: RunContext) -> None:
    for stage, extra in (("onnx", {"status": "skipped", "reason_code": "ONNX_NOT_COMPATIBLE"}),
                         ("qualify", {"status": "succeeded", "counts": {"golden": {"passed": 1, "total": 1}}}),
                         ("worker-validate", {"status": "succeeded", "results": {"image": {
                             "image_id": "sha256:" + "e" * 64, "platform": "linux/amd64"}}})):
        ctx.write_stage_report(stage, {"model_uri": ctx.model_uri, **extra})


def test_publish_deploy_rollback_restore(pipeline, monkeypatch):
    runs = {k: _run_model(pipeline, k, []) for k in ("A", "B")}
    receipts = {}
    published, deployed = [], []
    real_publish, real_deploy = deploy.publish_stage, deploy.deploy_stage

    def spy_publish(ctx):
        published.append(ctx.model_uri)
        return real_publish(ctx)

    def spy_deploy(ctx, **kwargs):
        deployed.append((ctx.model_uri, kwargs.get("authorization")))
        return real_deploy(ctx, **kwargs)

    monkeypatch.setattr(deploy, "publish_stage", spy_publish)
    monkeypatch.setattr(deploy, "deploy_stage", spy_deploy)
    expected_deploys = []
    for key, run in runs.items():
        ctx = run["ctx"]
        _fake_downstream(ctx)
        # Stage callables bind this iteration's values explicitly (no late-
        # binding closure over the loop variable).
        assert cli.run_stage(ctx, "publish", partial(deploy.publish_stage, ctx)) == 0
        assert cli.run_stage(ctx, "publish", partial(deploy.publish_stage, ctx)) == 0  # idempotent skip
        authorization = _authz(ctx)
        expected_deploys.append((ctx.model_uri, authorization))
        assert cli.run_stage(
            ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=authorization),
        ) == 0
        receipts[key] = ctx.load_stage_report("deploy")["results"]["receipt_sha256"]
    # Regression guard: each model's stages received that model's own context
    # and authorization (publish runs once per model; the repeat is skipped).
    assert published == [runs[k]["ctx"].model_uri for k in ("A", "B")]
    assert deployed == expected_deploys
    deployed.clear()
    assert receipts["A"] != receipts["B"]
    root = pipeline["tmp"] / "deploy" / "research-staging"
    catalog = read_json(root / "catalog.json")
    assert sorted(m["model_id"] for m in catalog["models"]) == sorted(s["name"] for s in SPEC.values())
    assert all(m["deployment_state"] == "DEPLOYED_RESEARCH_STAGING" and m["lifecycle_state"] == "READY"
               for m in catalog["models"])
    receipt = read_json(root / "receipts" / f"{receipts['A']}.json")
    assert receipt["labels"] == ["RESEARCH_REFERENCE_ONLY", "SCIENTIFIC_HYPOTHESIS_NOT_SUPPORTED",
                                 "NOT_CLINICALLY_VALIDATED"]
    # forbidden namespace
    ctx = runs["A"]["ctx"]
    with pytest.raises(StageBlocked):
        deploy.deploy_stage(ctx, namespace="production")
    # rollback A to none, then restore
    name_a = SPEC["A"]["name"]
    rb = _ctx("rb-1")
    assert cli.run_stage(rb, "rollback", lambda: deploy.rollback_stage(rb, model_id=name_a, to="previous")) == 0
    assert name_a not in [m["model_id"] for m in read_json(root / "catalog.json")["models"]]
    rs = _ctx("rb-2")
    assert cli.run_stage(rs, "rollback", lambda: deploy.rollback_stage(
        rs, model_id=name_a, restore=receipts["A"])) == 0
    assert name_a in [m["model_id"] for m in read_json(root / "catalog.json")["models"]]
    journal = [json.loads(x) for x in (root / f"{name_a}.jsonl").read_text().splitlines()]
    assert [e["action"] for e in journal] == ["ATTRIBUTE", "ROLLBACK", "RESTORE"]
    assert all(e["schema_version"] == "bremen.release-attribution.v1" for e in journal)
    # tampering the journal is detected
    lines = (root / f"{name_a}.jsonl").read_text().splitlines()
    lines[0] = lines[0].replace("READY", "ACTIVE")
    (root / f"{name_a}.jsonl").write_text("\n".join(lines) + "\n")
    rb3 = _ctx("rb-3")
    assert cli.run_stage(rb3, "rollback", lambda: deploy.rollback_stage(rb3, model_id=name_a)) == 1


def test_events_and_run_summary_contract(pipeline):
    run = _run_model(pipeline, "A", [])
    ctx = run["ctx"]
    ev_dir = pipeline["tmp"] / "ev" / ctx.run_id
    events = [json.loads(x) for x in (ev_dir / "events.jsonl").read_text().splitlines()]
    assert [(e["stage"], e["event"]) for e in events] == [
        ("resolve", "started"), ("resolve", "succeeded"), ("build", "started"), ("build", "succeeded")]
    for e in events:
        assert e["schema"] == "xrd.release-pipeline.event.v1"
        assert {"pipeline_run_id", "stage", "event", "utc", "model_uri", "labels"} <= set(e)
        assert str(pipeline["tmp"]) not in json.dumps(e)
    end = events[-1]
    assert end["manifest_sha256"] and end["release_id"] == "xrd-synthetic-generic-a-v3" and "duration_s" in end
    summary = read_json(ev_dir / "PIPELINE_RUN.json")
    assert summary["outcome"] == "SUCCEEDED"
    for stage in ("resolve", "build"):
        assert summary["stages"][stage]["report_sha256"] == _sha((ev_dir / f"{stage}.json").read_bytes())
        assert str(pipeline["tmp"]) not in (ev_dir / f"{stage}.json").read_text()


def test_no_model_specific_orchestration():
    """The pipeline package carries no per-model identifiers or values."""
    # No registered-model names, estimator hashes or model-specific
    # thresholds: everything model-specific comes from the TOC.
    forbidden = re.compile(
        r"registered_model\s*=\s*[\"']|research-reference|compat-synthetic"
        r"|\b0\.\d{6,}\b",
        re.IGNORECASE,
    )
    offenders = []
    for path in PKG.rglob("*.py"):
        for no, line in enumerate(path.read_text().splitlines(), 1):
            if forbidden.search(line):
                offenders.append(f"{path.name}:{no}")
    assert offenders == []


def test_workflows_call_cli_only():
    wf = REPO / ".github" / "workflows"
    files = sorted(wf.glob("xrd-*.yml"))
    assert {f.name for f in files} >= {
        "xrd-model-release.yml", "xrd-release-resolve.yml", "xrd-release-build.yml",
        "xrd-release-onnx.yml", "xrd-release-qualify.yml", "xrd-release-worker-validate.yml",
        "xrd-release-publish.yml", "xrd-release-deploy.yml", "xrd-release-rollback.yml"}
    for f in files:
        text = f.read_text()
        assert "upload-artifact" not in text and "secrets." not in text
        assert "runs-on: [self-hosted, xrd-private]" in text or "uses: ./.github/workflows/" in text


def test_source_not_attested_caveat_propagates(pipeline):
    """worktree_clean = NOT_ATTESTED_PRE_CONTRACT (binding mode) never blocks; it propagates."""
    m = pipeline["models"]["A"]
    d = pipeline["binding_root"] / m["spec"]["name"] / m["spec"]["version"]
    toc = json.loads((d / "training_output_contract.json").read_text())
    toc["source"]["worktree_clean"] = "NOT_ATTESTED_PRE_CONTRACT"
    validate_toc(toc)
    (d / "training_output_contract.json").write_text(json.dumps(toc, indent=1, sort_keys=True))
    run = _run_model(pipeline, "A", [])
    ctx = run["ctx"]
    labels = ["RESEARCH_REFERENCE_ONLY", "SCIENTIFIC_HYPOTHESIS_NOT_SUPPORTED",
              "NOT_CLINICALLY_VALIDATED", "SOURCE_NOT_ATTESTED_PRE_CONTRACT"]
    attribution = read_json(run["release"] / "provenance" / "attribution.json")
    assert attribution["caveats"] == ["SOURCE_NOT_ATTESTED_PRE_CONTRACT"]
    events = [json.loads(x) for x in (pipeline["tmp"] / "ev" / ctx.run_id / "events.jsonl").read_text().splitlines()]
    assert events[-1]["labels"] == labels
    _fake_downstream(ctx)
    assert cli.run_stage(ctx, "publish", lambda: deploy.publish_stage(ctx)) == 0
    assert cli.run_stage(ctx, "deploy", lambda: deploy.deploy_stage(ctx, authorization=_authz(ctx))) == 0
    receipt_sha = ctx.load_stage_report("deploy")["results"]["receipt_sha256"]
    root = pipeline["tmp"] / "deploy" / "research-staging"
    assert read_json(root / "receipts" / f"{receipt_sha}.json")["labels"] == labels
    # the same caveat in automatic mode is a schema violation -> TOC_INVALID block
    toc["generated"]["mode"] = "AUTOMATIC_AT_REGISTRATION"
    with pytest.raises(TocValidationError):
        validate_toc(toc)


def test_deploy_requires_matching_owner_authorization(pipeline, monkeypatch):
    run = _run_model(pipeline, "B", [])
    ctx = run["ctx"]
    _fake_downstream(ctx)
    assert cli.run_stage(ctx, "publish", partial(deploy.publish_stage, ctx)) == 0
    deploy_root = pipeline["tmp"] / "deploy"
    bad = [None, _authz(ctx, manifest_sha256="0" * 64), _authz(ctx, environment="production"),
           _authz(ctx, model_uri="models:/other/1"), _authz(ctx, issuer=""),
           _authz(ctx, statement_sha256="1" * 64), _authz(ctx, schema="x")]
    seen = []
    real_deploy = deploy.deploy_stage

    def spy_deploy(ctx, **kwargs):
        seen.append(kwargs.get("authorization"))
        return real_deploy(ctx, **kwargs)

    monkeypatch.setattr(deploy, "deploy_stage", spy_deploy)
    for record in bad:
        stage = partial(deploy.deploy_stage, ctx, authorization=record)
        assert cli.run_stage(ctx, "deploy", stage) == 2
        report = ctx.load_stage_report("deploy", require_success=False)
        assert report["reason_code"] == "DEPLOYMENT_NOT_AUTHORIZED"
        assert not deploy_root.exists()  # nothing written under deploy/
    # Regression guard: every bad record was the one actually evaluated.
    assert seen == bad
    events = [json.loads(x) for x in (pipeline["tmp"] / "ev" / ctx.run_id / "events.jsonl").read_text().splitlines()]
    assert events[-1]["event"] == "blocked" and events[-1]["reason_code"] == "DEPLOYMENT_NOT_AUTHORIZED"
    assert read_json(pipeline["tmp"] / "ev" / ctx.run_id / "PIPELINE_RUN.json")["outcome"] == "BLOCKED"
    good = _authz(ctx)
    assert cli.run_stage(ctx, "deploy", lambda: deploy.deploy_stage(ctx, authorization=good)) == 0
    receipt_sha = ctx.load_stage_report("deploy")["results"]["receipt_sha256"]
    receipt = read_json(deploy_root / "research-staging" / "receipts" / f"{receipt_sha}.json")
    assert receipt["authorization"]["issuer"] == "pytest"


@pytest.mark.parametrize("key", ["A", "B"])
def test_runner_requirements_report_release_identity(pipeline, monkeypatch, key):
    """The Model Runner's requirements view carries the release's model_id/version (32 and 16 features)."""
    from bremen.contracts.worker_protocol import (
        encode_worker_result,
        validate_worker_result,
    )
    from bremen.platform.runtime import subprocess_runtime as sr

    run = _run_model(pipeline, key, [])
    release, spec = run["release"], SPEC[key]
    request = _worker_request(release, spec["name"], "requirements")
    worker = execute_operation(request, release_dir=str(release), job_dir=str(pipeline["tmp"]))
    # what the Runner receives over the file protocol: encoded and re-validated
    wire = validate_worker_result(json.loads(encode_worker_result(worker)))
    runtime = sr.SubprocessRuntime.__new__(sr.SubprocessRuntime)
    monkeypatch.setattr(runtime, "_invoke", lambda **_: wire, raising=False)
    requirements = sr.SubprocessRuntime.model_requirements.__wrapped__(runtime) if hasattr(
        sr.SubprocessRuntime.model_requirements, "__wrapped__") else runtime.model_requirements()
    assert requirements.model_id == spec["name"] != ""
    assert requirements.model_version == spec["version"]
    assert requirements.feature_schema_version == f"SYN.F{spec['n']}@1"
    # a mismatching envelope never reaches the requirements view
    import dataclasses

    from bremen.contracts.worker_protocol import (
        WorkerProtocolError,
        validate_result_matches_request,
    )
    with pytest.raises(WorkerProtocolError):
        validate_result_matches_request(request, dataclasses.replace(wire, model_id="other-model"))


def test_resolve_request_pinning(pipeline, monkeypatch):
    m = pipeline["models"]["B"]
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    art = _sha((m["model_dir"] / m["spec"]["path"]).read_bytes())
    toc = _sha(m["files"]["training_output_contract.json"])
    monkeypatch.setenv("XRD_SOURCE_COMMIT", "a" * 40)
    cases = [
        ({"expect_artifact_sha256": "0" * 64}, "REQUEST_ARTIFACT_MISMATCH"),
        ({"expect_toc_sha256": "0" * 64}, "REQUEST_TOC_MISMATCH"),
        ({"expect_pipeline_commit": "b" * 40}, "REQUEST_PIPELINE_COMMIT_MISMATCH"),
        ({"expect_toc_sha256": "XYZ"}, "INPUT_REQUEST_INVALID"),
    ]
    seen = []
    real_resolve = resolve.resolve_stage

    def spy_resolve(ctx, **kwargs):
        seen.append((ctx.run_id, kwargs))
        return real_resolve(ctx, **kwargs)

    monkeypatch.setattr(resolve, "resolve_stage", spy_resolve)
    for i, (kwargs, code) in enumerate(cases):
        ctx = _ctx(f"run-pin-{i}", uri)
        stage = partial(resolve.resolve_stage, ctx, model_uri=uri, **kwargs)
        assert cli.run_stage(ctx, "resolve", stage) == 2
        assert ctx.load_stage_report("resolve", require_success=False)["reason_code"] == code
    # Regression guard: each pinning case reached resolve with its own run
    # context and its own expectation (no late binding across iterations).
    assert seen == [
        (f"run-pin-{i}", {"model_uri": uri, **kwargs}) for i, (kwargs, _) in enumerate(cases)
    ]
    ctx = _ctx("run-pin-ok", uri)
    ctx.request_id = "req-0001"
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(
        ctx, model_uri=uri, request_id="req-0001", expect_artifact_sha256=art,
        expect_toc_sha256=toc, expect_pipeline_commit="a" * 40)) == 0
    report = ctx.load_stage_report("resolve")
    assert report["request"] == {
        "request_id": "req-0001", "expect_artifact_sha256": art, "expect_toc_sha256": toc,
        "expect_pipeline_commit": "a" * 40, "running_pipeline_commit": "a" * 40,
        "running_tree_clean": True, "resolved_toc_sha256": toc, "resolved_artifact_sha256": art}
    assert report["request_id"] == "req-0001"
    ev_dir = pipeline["tmp"] / "ev" / ctx.run_id
    assert all(json.loads(x)["request_id"] == "req-0001" for x in (ev_dir / "events.jsonl").read_text().splitlines())
    summary = read_json(ev_dir / "PIPELINE_RUN.json")
    assert summary["request_id"] == "req-0001" and summary["request"]["expect_toc_sha256"] == toc


def test_release_request_workflow_stops_at_publish():
    wf = REPO / ".github" / "workflows"
    request = (wf / "xrd-model-release.yml").read_text()
    assert "xrd-release-publish.yml" in request
    code = "\n".join(line for line in request.splitlines() if not line.lstrip().startswith("#"))
    assert "deploy" not in code.lower()
    for name in ("request_id", "expect_artifact_sha256", "expect_toc_sha256", "expect_pipeline_commit"):
        assert f"      {name}:" in request
    deploy_wf = (wf / "xrd-release-deploy.yml").read_text()
    assert "workflow_dispatch" in deploy_wf and "--authorization" in deploy_wf
    assert "workflow_call" not in deploy_wf
    # deploy-verify needs the local Worker: the capability is declared at workflow level only
    assert "env:\n  XRD_RUNNER_CAPABILITIES: worker-docker-local\n" in deploy_wf


def test_engine_calls_use_runner_engine_when_present(tmp_path, monkeypatch):
    lib = tmp_path / "lib" / "xrd_runner"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("")
    (lib / "worker_engine.py").write_text(
        "import json, subprocess\n"
        "CALLS = []\n"
        "def run_engine(argv, *, cwd=None, check=True, timeout=1800, capture=True):\n"
        "    CALLS.append(list(argv))\n"
        "    return subprocess.CompletedProcess(argv, 0, json.dumps(argv), '')\n")
    monkeypatch.setenv("XRD_RUNNER_LIB", str(tmp_path / "lib"))
    run = target.docker(["run", "--rm", "--network", "none", "--platform", "linux/amd64", "img"])
    build = target.docker(["build", "--platform", "linux/amd64", "--pull=false", "-f", "D", "-t", "t", "."])
    assert json.loads(run.stdout)[:3] == ["run", "--pull", "never"]
    assert json.loads(build.stdout)[:3] == ["build", "--network", "none"]
    with pytest.raises(StageBlocked):
        target.docker(["run", "img"], networked_operator_action=True)


def test_worker_image_context_is_world_readable(tmp_path):
    from bremen.release_pipeline.worker import normalize_context_permissions

    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "m.py").write_text("x = 1\n")
    for p in (tmp_path / "src" / "pkg" / "m.py", tmp_path / "src" / "pkg", tmp_path / "src"):
        p.chmod(0o700 if p.is_dir() else 0o600)
    normalize_context_permissions(tmp_path)
    assert (tmp_path / "src" / "pkg").stat().st_mode & 0o777 == 0o755
    assert (tmp_path / "src" / "pkg" / "m.py").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("value", [0.0, 0.25, 0.41, 0.5, 0.52, 0.75, 1.0])
def test_threshold_negative_always_changes_threshold(value):
    from bremen.release_pipeline.l6_driver import changed_threshold

    assert changed_threshold(value) != value and 0.0 <= changed_threshold(value) <= 1.0


@pytest.mark.parametrize("aggregation", ["median", "none"])
def test_multi_row_expectation_follows_contract_aggregation(pipeline, aggregation):
    from dataclasses import replace

    from bremen.release_pipeline.worker import _multi_row_fixtures

    m = pipeline["models"]["A"]
    run = _run_model(pipeline, "A", [])
    pins = fv.pins_from_runtime_block(read_json(run["release"] / "configs" / "runtime.json")["feature_vector"])
    pins = replace(pins, aggregation=aggregation)
    out = pipeline["tmp"] / f"multi-{aggregation}"
    _multi_row_fixtures(m["block"], pins, out)
    expected = read_json(out / "EXPECTED.json")["MULTI-ACCEPT.h5"]
    if aggregation == "median":
        assert len(expected["measurement_scores"]) == 3 and "median" in expected
    else:
        assert expected == {"refused": "aggregation_not_declared"}


# ---------------------------------------------------------------------------
# Owner deployment authorization: only an owner-signed record is accepted
# ---------------------------------------------------------------------------


def _published(pipeline, key="B"):
    run = _run_model(pipeline, key, [])
    ctx = run["ctx"]
    _fake_downstream(ctx)
    assert cli.run_stage(ctx, "publish", partial(deploy.publish_stage, ctx)) == 0
    return ctx


def _deploy_reason(ctx, record) -> tuple[int, str | None, str]:
    code = cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx, authorization=record))
    report = ctx.load_stage_report("deploy", require_success=False)
    return code, report.get("reason_code"), report.get("detail") or ""


@needs_ssh_keygen
def test_controller_cannot_self_approve_with_unsigned_record(pipeline):
    """A well-formed record a controller writes itself (all fields correct) is refused."""
    ctx = _published(pipeline)
    code, reason, detail = _deploy_reason(ctx, _authz(ctx, signer=None))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "not signed" in detail
    assert not (pipeline["tmp"] / "deploy").exists()


@needs_ssh_keygen
def test_controller_cannot_self_approve_with_its_own_key(pipeline):
    ctx = _published(pipeline)
    record = _authz(ctx, signer=str(pipeline["keys"]["controller"]))
    code, reason, detail = _deploy_reason(ctx, record)
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "signature invalid" in detail
    assert not (pipeline["tmp"] / "deploy").exists()


@needs_ssh_keygen
def test_controller_cannot_claim_another_issuer(pipeline):
    """Owner key, but the record names a principal the key is not listed for."""
    ctx = _published(pipeline)
    code, reason, _ = _deploy_reason(ctx, _authz(ctx, issuer="release-controller"))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED")


@needs_ssh_keygen
def test_owner_signature_is_bound_to_the_record_bytes(pipeline):
    ctx = _published(pipeline)
    record = Path(_authz(ctx))
    data = json.loads(record.read_text())
    data["statement"] = "edited after signing"
    data["statement_sha256"] = _sha(data["statement"].encode())
    record.write_text(json.dumps(data))  # the owner's .sig now covers other bytes
    code, reason, detail = _deploy_reason(ctx, str(record))
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "signature invalid" in detail


@needs_ssh_keygen
def test_trust_anchor_must_come_from_the_runner_and_be_owner_controlled(pipeline, monkeypatch):
    ctx = _published(pipeline)
    record = _authz(ctx)
    # 1. no trust anchor configured -> refused
    monkeypatch.setenv("XRD_DEPLOY_ALLOWED_SIGNERS", "")
    code, reason, detail = _deploy_reason(_ctx(ctx.run_id, ctx.model_uri), record)
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "trust anchor" in detail
    # 2. a controller writes its own allowed-signers file (user-owned) listing
    #    its own key, and signs with it -> refused: the anchor is not root-owned
    monkeypatch.setattr(deploy, "_owner_controlled", _REAL_OWNER_CONTROLLED)
    pub = (pipeline["keys"]["controller"].with_suffix(".pub")).read_text().split()
    forged = pipeline["tmp"] / "forged_allowed_signers"
    forged.write_text(f'pytest namespaces="{SIGNING_NAMESPACE}" {pub[0]} {pub[1]}\n')
    monkeypatch.setenv("XRD_DEPLOY_ALLOWED_SIGNERS", str(forged))
    forged_record = _authz(ctx, signer=str(pipeline["keys"]["controller"]))
    code, reason, detail = _deploy_reason(_ctx(ctx.run_id, ctx.model_uri), forged_record)
    assert (code, reason) == (2, "DEPLOYMENT_NOT_AUTHORIZED") and "owner-controlled" in detail
    assert not (pipeline["tmp"] / "deploy").exists()


def test_owner_controlled_requires_root_owned_unwritable_path(tmp_path):
    user_file = tmp_path / "allowed_signers"
    user_file.write_text("x\n")
    assert deploy._owner_controlled(user_file) is False
    assert deploy._owner_controlled(tmp_path / "missing") is False
    root_file = Path("/etc/hosts")
    if root_file.exists() and root_file.resolve().stat().st_uid == 0:
        assert deploy._owner_controlled(root_file) is True


@needs_ssh_keygen
def test_owner_signed_record_deploys_and_receipt_names_the_signer(pipeline):
    ctx = _published(pipeline)
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx,
                                                authorization=_authz(ctx))) == 0
    authz = ctx.load_stage_report("deploy")
    receipt = read_json(pipeline["tmp"] / "deploy" / "research-staging" / "receipts"
                        / f"{authz['results']['receipt_sha256']}.json")
    assert receipt["authorization"]["signer_key_fingerprint"].startswith("SHA256:")
    assert receipt["authorization"]["signature_namespace"] == SIGNING_NAMESPACE


def test_pipeline_never_signs_authorizations():
    signing_call = re.compile(r"""["']-Y["']\s*,\s*["']sign["']""")
    for path in PKG.rglob("*.py"):
        assert not signing_call.search(path.read_text()), path.name


# ---------------------------------------------------------------------------
# Deployment is reported VERIFIED only after deploy-verify succeeds
# ---------------------------------------------------------------------------


def _fake_smoke(ok: bool):
    def smoke(ctx, root, receipt, *, image, platform, workdir):
        return {"raw": {"synthetic": True}, "checks": {"golden_inference": ok},
                "attribution": {}, "discovery": {}, "install_seconds": 0.0,
                "golden": {"passed": int(ok), "total": 1}}
    return smoke


def _cli_stages(ctx, record):
    return {"deploy": partial(deploy.deploy_stage, ctx, authorization=record),
            "deploy-verify": partial(deploy.deploy_verify_stage, ctx)}


@needs_ssh_keygen
def test_deploy_and_verify_reports_verified_only_after_verification(pipeline, monkeypatch):
    ctx = _published(pipeline)
    monkeypatch.setattr(deploy, "_smoke", _fake_smoke(True))
    assert cli.deploy_and_verify(ctx, _cli_stages(ctx, _authz(ctx))) == 0
    summary = ctx.read_run_summary()
    assert summary["deployment_status"] == "VERIFIED" and summary["outcome"] == "SUCCEEDED"


@needs_ssh_keygen
def test_failed_verification_is_never_reported_as_verified(pipeline, monkeypatch):
    ctx = _published(pipeline)
    monkeypatch.setattr(deploy, "_smoke", _fake_smoke(False))
    assert cli.deploy_and_verify(ctx, _cli_stages(ctx, _authz(ctx))) == 1
    summary = ctx.read_run_summary()
    assert summary["deployment_status"] == "VERIFICATION_FAILED"
    assert summary["outcome"] == "FAILED"
    assert ctx.load_stage_report("deploy-verify", require_success=False)["reason_code"] == \
        "DEPLOY_VERIFY_FAILED"


@needs_ssh_keygen
def test_deploy_without_verification_is_unverified(pipeline):
    ctx = _published(pipeline)
    assert cli.run_stage(ctx, "deploy", partial(deploy.deploy_stage, ctx,
                                                authorization=_authz(ctx))) == 0
    assert ctx.read_run_summary()["deployment_status"] == "DEPLOYED_UNVERIFIED"


@pytest.mark.parametrize(("stages", "expected"), [
    ({}, None),
    ({"deploy": {"status": "blocked"}}, None),
    ({"deploy": {"status": "succeeded", "receipt_sha256": "a"}}, "DEPLOYED_UNVERIFIED"),
    ({"deploy": {"status": "succeeded", "receipt_sha256": "a"},
      "deploy-verify": {"status": "failed", "receipt_sha256": "a"}}, "VERIFICATION_FAILED"),
    ({"deploy": {"status": "succeeded", "receipt_sha256": "b"},
      "deploy-verify": {"status": "succeeded", "receipt_sha256": "a"}}, "DEPLOYED_UNVERIFIED"),
    ({"deploy": {"status": "succeeded", "receipt_sha256": "a"},
      "deploy-verify": {"status": "succeeded", "receipt_sha256": "a"}}, "VERIFIED"),
])
def test_deployment_status_rules(stages, expected):
    from bremen.release_pipeline.context import deployment_status

    assert deployment_status(stages) == expected


def test_deploy_workflow_always_verifies():
    text = (REPO / ".github" / "workflows" / "xrd-release-deploy.yml").read_text()
    assert "bremen.release_pipeline deploy-and-verify " in text
    assert "bremen.release_pipeline deploy " not in text
