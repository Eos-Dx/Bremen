"""Stages 5 (ONNX export) and 6 (golden qualification) — host side.

Both run the standalone, Bremen-free scripts in ``standalone/`` inside the
pinned environments the runner provides (``$XRD_ONNX_PYTHON``,
``$XRD_MLFLOW_PYTHON``), with ``-I`` (isolated), a minimal environment and
``TMPDIR`` inside the private run directory so any model bytes an MLflow
loader materialises stay in the private store.

Loading-path matrix (GRS; tolerance = TOC tolerance, never loosened), reported
as ``loading_paths`` keyed ``L1``..``L6`` (``cases`` / ``passed`` / ``PASS``):

- L1 numpy recomputation from coefficients — model-specific, NOT_APPLICABLE;
- L2 ``joblib`` frozen bytes from the private store (identity layer checked);
- L3 ``mlflow.sklearn`` / L4 ``mlflow.pyfunc`` via ``models:/<name>/<version>``;
- L5 ``onnxruntime`` when the ONNX stage exported a model;
- L6 Bremen Worker — the ``worker-validate`` stage.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import (
    RunContext,
    read_json,
    sha256_file,
    write_json,
)
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from bremen.release_pipeline.mlflow_credentials import mlflow_client_env

__all__ = ["loading_path", "onnx_stage", "qualify_stage", "run_standalone"]

STANDALONE = Path(__file__).with_name("standalone")
_GRAPH = re.compile(r"[^A-Za-z0-9_]+")
LOADING_PATH_NAMES = {
    "L1": "numpy_recompute_from_coefficients",
    "L2": "joblib_frozen_bytes",
    "L3": "mlflow_sklearn_models_uri",
    "L4": "mlflow_pyfunc_models_uri",
    "L5": "onnxruntime",
    "L6": "bremen_worker",
}


def loading_path(key: str, run: dict[str, Any] | None = None, *, status: str | None = None,
                 reason: str | None = None) -> dict[str, Any]:
    """One ``loading_paths`` entry (cases / passed / PASS + detail)."""
    entry: dict[str, Any] = {"name": LOADING_PATH_NAMES[key]}
    if run is None:
        entry.update(cases=0, passed=0, PASS=None, status=status or "NOT_APPLICABLE")
        if reason:
            entry["reason"] = reason
        return entry
    entry.update(
        cases=run.get("cases", 0), passed=run.get("passed", 0), PASS=bool(run.get("PASS")),
        status=status or ("PASS" if run.get("PASS") else "FAIL"),
    )
    for key_ in ("by_category", "accept_max_abs_diff", "identity_layer", "tolerance",
                 "threshold", "n_features"):
        if key_ in run:
            entry[key_] = run[key_]
    return entry


def run_standalone(
    ctx: RunContext, python_var: str, script: str, args: list[str], *, timeout: int = 1800,
) -> tuple[int, dict[str, Any] | None]:
    ctx.env.require(python_var)
    tmp = ctx.stage_dir("tmp")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp),
        "TMPDIR": str(tmp),
        "MLFLOW_DISABLE_AGENT_HINT": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    if ctx.env.get("XRD_MLFLOW_URI"):
        env["MLFLOW_TRACKING_URI"] = ctx.env.get("XRD_MLFLOW_URI")
    if python_var == "XRD_MLFLOW_PYTHON":  # MLflow client harnesses only
        env.update(mlflow_client_env(ctx.env.get("XRD_MLFLOW_CREDENTIALS_FILE")))
    try:
        done = subprocess.run(
            [ctx.env.get(python_var), "-I", str(STANDALONE / script), *args],
            capture_output=True, text=True, timeout=timeout, env=env, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise StageBlocked("TOOL_UNAVAILABLE", f"{python_var} {script}") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, (json.loads(lines[-1]) if lines else None)


def _resolved(ctx: RunContext) -> dict[str, Any]:
    report = ctx.load_stage_report("resolve")
    resolved = read_json(ctx.from_store_key(report["outputs"]["resolved"]))
    ctx.labels = list(resolved["labels"])
    return resolved


def _release_identity(ctx: RunContext) -> None:
    build = ctx.load_stage_report("build")
    ctx.release_id = build.get("release_id")
    ctx.manifest_sha256 = build.get("manifest_sha256")


def _grs_args(ctx: RunContext, resolved: dict[str, Any]) -> list[str]:
    return [
        "--grs", str(ctx.from_store_key(resolved["records"]["grs"])),
        "--block-id", resolved["grs"]["block_id"],
        "--contract", str(ctx.from_store_key(resolved["records"]["output_contract"])),
        "--tolerance", repr(resolved["output_contract"]["tolerance_effective"]),
        "--dtype", resolved["output_contract"]["dtype"],
    ]


# ---------------------------------------------------------------------------
# Stage 5 — ONNX
# ---------------------------------------------------------------------------


def _onnx_reused(ctx: RunContext, resolved: dict[str, Any], record_path: str | None,
                 run_path: str | None) -> dict[str, Any]:
    """Reference an earlier ONNX export + L5 GRS run instead of re-exporting.

    Accepted only if the export record names this exact estimator (unmodified)
    and the L5 run covered every case of this GRS block and passed.
    """
    if not record_path or not run_path:
        raise StageBlocked("ONNX_REUSE_INVALID", "both --reuse-record and --reuse-grs-run required")
    from pathlib import Path as _P
    record_file, run_file = _P(record_path), _P(run_path)
    record, run = read_json(record_file), read_json(run_file)
    total = sum(resolved["grs"]["cases"].values())
    checks = {
        "estimator_sha256_matches": record.get("estimator_sha256_before") == resolved["artifact"]["sha256"]
        and record.get("estimator_sha256_after") == resolved["artifact"]["sha256"],
        "estimator_unmodified": record.get("estimator_unmodified") is True,
        "onnx_sha256_declared": bool(re.fullmatch(r"[0-9a-f]{64}", str(record.get("model_onnx_sha256")))),
        "l5_scorer_onnxruntime": run.get("scorer") == "onnxruntime",
        "l5_all_cases": run.get("cases") == total and run.get("passed") == total,
        "l5_pass": run.get("PASS") is True,
        "l5_within_tolerance": float(run.get("accept_max_abs_diff", 1.0))
        <= resolved["output_contract"]["tolerance_effective"],
    }
    if not all(checks.values()):
        raise StageBlocked("ONNX_REUSE_INVALID", ",".join(k for k, v in checks.items() if not v))
    entry = loading_path("L5", run, status="REUSED_PRIOR_QUALIFICATION")
    return {
        "status": "skipped", "reason_code": "REUSED_PRIOR_QUALIFICATION",
        "detail": "prior ONNX export and L5 GRS run referenced by hash; not re-exported",
        "loading_paths": {"L5": entry},
        "results": {"onnx": "REUSED_PRIOR_QUALIFICATION",
                    "model_onnx_sha256": record["model_onnx_sha256"],
                    "export_record_sha256": sha256_file(record_file),
                    "l5_grs_run_sha256": sha256_file(run_file),
                    "producer": record.get("producer"), "opsets": record.get("opsets"),
                    "checks": checks},
        "counts": {"golden": {"passed": run["passed"], "total": run["cases"]}},
    }


def onnx_stage(ctx: RunContext, *, reuse_record: str | None = None,
               reuse_grs_run: str | None = None) -> dict[str, Any]:
    resolved = _resolved(ctx)
    _release_identity(ctx)
    if reuse_record or reuse_grs_run:
        return _onnx_reused(ctx, resolved, reuse_record, reuse_grs_run)
    family = resolved["artifact"]["model_family"]
    loader = resolved["artifact"]["loader"]
    if not family.startswith("sklearn") or loader not in ("joblib", "mlflow.sklearn"):
        reason = f"model_family={family} loader={loader} has no generic ONNX exporter"
        return {"status": "skipped", "reason_code": "ONNX_NOT_COMPATIBLE", "detail": reason,
                "loading_paths": {"L5": loading_path("L5", reason="ONNX_NOT_COMPATIBLE")},
                "results": {"onnx": "NOT_COMPATIBLE", "reason": reason}}
    artifact = ctx.from_store_key(resolved["artifact"]["store_key"])
    root = ctx.env.store / "onnx" / resolved["artifact"]["sha256"]
    staging = root / f".staging-{ctx.run_id}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, mode=0o700)
    graph = _GRAPH.sub("_", f"{resolved['registered_name']}_v{resolved['version']}")
    code, rec = run_standalone(ctx, "XRD_ONNX_PYTHON", "onnx_export.py", [
        "--artifact", str(artifact), "--expected-sha256", resolved["artifact"]["sha256"],
        "--n-features", str(resolved["output_contract"]["n_features"]),
        "--dtype", resolved["output_contract"]["dtype"],
        "--graph-name", graph, "--out", str(staging / "model.onnx"),
    ])
    if rec is None:
        raise StageFailed("ONNX_EXPORT_FAILED", "no export record")
    if code == 4:
        shutil.rmtree(staging, ignore_errors=True)
        return {"status": "skipped", "reason_code": "ONNX_NOT_COMPATIBLE",
                "detail": rec.get("reason", ""),
                "loading_paths": {"L5": loading_path("L5", reason="ONNX_NOT_COMPATIBLE")},
                "results": {"onnx": "NOT_COMPATIBLE", "export": rec}}
    if code == 3:
        raise StageBlocked("MODEL_ARTIFACT_DIGEST_MISMATCH", "onnx exporter identity")
    if code != 0 or rec.get("status") != "EXPORTED":
        reason = "ONNX_NONDETERMINISTIC" if rec.get("deterministic") is False else "ONNX_EXPORT_FAILED"
        raise StageFailed(reason, str(rec.get("status", "")))
    if sha256_file(artifact) != resolved["artifact"]["sha256"]:
        raise StageFailed("ESTIMATOR_MODIFIED", "artifact digest changed during export")
    onnx_sha = rec["model_onnx_sha256"]
    final = root / onnx_sha
    if final.is_dir():
        shutil.rmtree(staging)
    else:
        os.replace(staging, final)
    write_json(final / "EXPORT_RECORD.json", rec)
    pcode, parity = run_standalone(ctx, "XRD_ONNX_PYTHON", "grs_runner.py", [
        *_grs_args(ctx, resolved), "--scorer", "onnxruntime", "--model", str(final / "model.onnx"),
    ])
    write_json(final / f"GRS_L5_{ctx.run_id}.json", parity or {})
    l5 = loading_path("L5", parity) if parity else loading_path("L5", status="FAIL")
    if pcode != 0 or not parity or not parity.get("PASS"):
        raise StageFailed("ONNX_PARITY_FAILED", json.dumps(l5)[:300],
                          payload={"loading_paths": {"L5": l5}})
    return {
        "loading_paths": {"L5": l5},
        "outputs": {"onnx_model": ctx.store_key(final / "model.onnx"),
                    "export_record": ctx.store_key(final / "EXPORT_RECORD.json")},
        "results": {
            "onnx": "EXPORTED", "model_onnx_sha256": onnx_sha,
            "model_onnx_bytes": rec["model_onnx_bytes"], "deterministic": rec["deterministic"],
            "graph_name": rec["graph_name"], "opsets": rec["opsets"], "precision": rec["precision"],
            "estimator_unmodified": rec["estimator_unmodified"], "versions": rec["versions"],
        },
        "counts": {"golden": {"passed": parity["passed"], "total": parity["cases"]}},
    }


# ---------------------------------------------------------------------------
# Stage 6 — qualification
# ---------------------------------------------------------------------------


def qualify_stage(ctx: RunContext) -> dict[str, Any]:
    resolved = _resolved(ctx)
    _release_identity(ctx)
    onnx_report = ctx.load_stage_report("onnx", require_success=False)
    if onnx_report.get("status") not in ("succeeded", "skipped"):
        raise StageBlocked("PREVIOUS_STAGE_NOT_SUCCEEDED", "onnx")
    artifact = ctx.from_store_key(resolved["artifact"]["store_key"])
    before = sha256_file(artifact)
    uri = resolved["model_uri"]
    paths: dict[str, Any] = {
        "L1": loading_path("L1", reason="model-specific recomputation; not part of the generic pipeline"),
    }
    plan = [
        ("L2", "XRD_MLFLOW_PYTHON", "joblib", str(artifact)),
        ("L3", "XRD_MLFLOW_PYTHON", "mlflow-sklearn", uri),
        ("L4", "XRD_MLFLOW_PYTHON", "mlflow-pyfunc", uri),
    ]
    if onnx_report.get("status") == "succeeded":
        plan.append(("L5", "XRD_ONNX_PYTHON", "onnxruntime",
                     str(ctx.from_store_key(onnx_report["outputs"]["onnx_model"]))))
    elif onnx_report.get("reason_code") == "REUSED_PRIOR_QUALIFICATION":
        paths["L5"] = dict(onnx_report["loading_paths"]["L5"])
    else:
        paths["L5"] = loading_path("L5", reason=onnx_report.get("reason_code"))
    raw: dict[str, Any] = {}
    for key, python_var, scorer, model in plan:
        _code, run = run_standalone(ctx, python_var, "grs_runner.py", [
            *_grs_args(ctx, resolved), "--scorer", scorer, "--model", model,
        ])
        raw[key] = run
        paths[key] = loading_path(key, run) if run else loading_path(key, status="FAIL")
        if run is None:
            paths[key]["PASS"] = False
    paths["L6"] = loading_path("L6", status="SEE_STAGE_worker-validate")
    after = sha256_file(artifact)
    write_json(ctx.stage_dir("qualify") / "GRS_RUNS.json", raw)
    executed = [v for v in paths.values() if v.get("PASS") is not None]
    golden = {"passed": sum(v["passed"] for v in executed), "total": sum(v["cases"] for v in executed)}
    partial = {"loading_paths": paths, "counts": {"golden": golden}}
    if before != after or before != resolved["artifact"]["sha256"]:
        raise StageFailed("ESTIMATOR_MODIFIED", "artifact digest changed", payload=partial)
    if not all(v["PASS"] for v in executed):
        failing = ",".join(k for k, v in paths.items() if v.get("PASS") is False)
        raise StageFailed("QUALIFICATION_FAILED", failing, payload=partial)
    return {
        "loading_paths": paths,
        "outputs": {"grs_runs": ctx.store_key(ctx.stage_dir("qualify") / "GRS_RUNS.json")},
        "results": {
            "tolerance_effective": resolved["output_contract"]["tolerance_effective"],
            "tolerance_source": "TOC.golden.tolerance.score_abs (min with output contract; never loosened)",
            "estimator_sha256_before": before,
            "estimator_sha256_after": after,
            "layers_passed": f"{sum(1 for v in executed if v['PASS'])}/{len(executed)}",
        },
        "counts": {"golden": golden},
    }
