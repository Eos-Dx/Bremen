"""Stage 3 — resolve one explicit, immutable MLflow model version.

Input: ``models:/<name>/<int>`` only (aliases, stages, ``latest`` and
non-integer versions are rejected).  Resolution order for the Training Output
Contract (TOC):

1. MLflow: the registering run's ``xrd_contract/training_output_contract.json``
   plus the version tag ``xrd.toc_sha256`` (file_bytes) — both required;
2. else the Git binding ``<binding_root>/<name>/<version>/
   training_output_contract.json`` (pre-v1 models, BINDING_OF_FROZEN_RECORDS);
3. else BLOCK (``TOC_MISSING``).

The TOC then pins, by hash, the model artifact bytes, the output contract and
the Golden Reference Standard file/block; each is located among the MLflow
``xrd_contract/`` files and the binding root and accepted only on an exact
hash match.  Nothing is defaulted: any absent or inconsistent mandatory input
blocks with a reason code.  MLflow is used read-only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import (
    RunContext,
    read_json,
    sha256_bytes,
    sha256_file,
    write_json,
)
from bremen.release_pipeline.errors import StageBlocked
from bremen.release_pipeline.mlflow_credentials import mlflow_client_env
from bremen.release_pipeline.toc import (
    TocValidationError,
    grs_canonical_sha256,
    hash_forms,
    schema_sha256,
    validate_toc,
)

__all__ = [
    "MODEL_URI_PATTERN",
    "REQUIRED_REJECTION_CODES",
    "parse_model_uri",
    "resolve_stage",
    "validate_grs_block",
    "validate_output_contract",
]

MODEL_URI_PATTERN = re.compile(r"^models:/([a-z0-9][a-z0-9._-]{0,127})/([1-9][0-9]*)$")
TOC_FILENAME = "training_output_contract.json"
TOC_TAG = "xrd.toc_sha256"
OUTPUT_CONTRACT_SCHEMA = "xrd.output-contract.v1"
GRS_SCHEMA = "xrd.golden-reference-standard.v1"
REQUIRED_REJECTION_CODES = frozenset({
    "REJ_DTYPE", "REJ_EMPTY", "REJ_IDENTITY", "REJ_NONFINITE", "REJ_SHAPE", "REJ_STATUS",
})
#: Caveat propagated when the TOC cannot attest the source checkout state.
SOURCE_CAVEAT_LABEL = "SOURCE_NOT_ATTESTED_PRE_CONTRACT"

#: Loaders whose artifact is one frozen (joblib or pickle) file that the
#: Bremen feature-vector runtime deserialises from its verified bytes with the
#: existing ``load_staged_artifact`` (joblib.load reads plain pickles too).
#: ``mlflow.pyfunc`` (arbitrary python model directories) is not supported.
SUPPORTED_RELEASE_LOADERS = frozenset({"joblib", "mlflow.sklearn"})
_MAX_CANDIDATE_BYTES = 64 * 1024 * 1024
#: Run tag that, when present, must agree with the TOC data origin.
PROVENANCE_RUN_TAG = "xrd.provenance_class"
#: The only labels a TOC with synthetic training data may carry.
SYNTHETIC_LABELS = ("ENGINEERING_TEST_ONLY", "NOT_A_SCIENTIFIC_EXPERIMENT")
#: Registry tags that, when present, must agree with the TOC.
_TAG_CROSSCHECKS = {
    "xrd.model_sha256": ("model", "artifact", "sha256"),
    "xrd.status": ("qualification", "status_label"),
    "xrd.scientific_decision": ("qualification", "scientific_status"),
}


def parse_model_uri(uri: str) -> tuple[str, str]:
    if not isinstance(uri, str):
        raise StageBlocked("INPUT_URI_INVALID", "model_uri must be a string")
    match = MODEL_URI_PATTERN.match(uri.strip())
    if match is None or uri.strip() != uri:
        raise StageBlocked(
            "INPUT_URI_INVALID",
            "expected models:/<name>/<integer version>; aliases, stages and latest are rejected",
        )
    return match.group(1), match.group(2)


def _dig(doc: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    node: Any = doc
    for key in path:
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node


# ---------------------------------------------------------------------------
# MLflow (read-only, through the pinned MLflow client environment)
# ---------------------------------------------------------------------------


def _mlflow_read(ctx: RunContext, name: str, version: str, dest: Path) -> dict[str, Any]:
    ctx.env.require("XRD_MLFLOW_URI", "XRD_MLFLOW_PYTHON")
    script = Path(__file__).with_name("standalone") / "mlflow_read.py"
    tmp = dest / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp)),
        "TMPDIR": str(tmp),
        "MLFLOW_DISABLE_AGENT_HINT": "1",
        "MLFLOW_TRACKING_URI": ctx.env.get("XRD_MLFLOW_URI"),
        "NO_PROXY": "127.0.0.1,localhost",
        **mlflow_client_env(ctx.env.get("XRD_MLFLOW_CREDENTIALS_FILE")),
    }
    try:
        completed = subprocess.run(
            [ctx.env.get("XRD_MLFLOW_PYTHON"), "-I", str(script),
             ctx.env.get("XRD_MLFLOW_URI"), name, version, str(dest)],
            capture_output=True, text=True, timeout=1800, env=env, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise StageBlocked("MLFLOW_UNREACHABLE", "mlflow client environment failed") from None
    shutil.rmtree(tmp, ignore_errors=True)
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise StageBlocked("MLFLOW_UNREACHABLE", "no response from mlflow client environment")
    data = json.loads(lines[-1])
    if data.get("error"):
        raise StageBlocked(data["error"], f"{name}/{version}")
    return data


# ---------------------------------------------------------------------------
# Output contract and GRS validation (generic)
# ---------------------------------------------------------------------------


def validate_output_contract(oc: Any, toc: Mapping[str, Any]) -> dict[str, Any]:
    """Cross-check an output contract against the TOC; return derived facts."""
    if not isinstance(oc, Mapping) or oc.get("schema") != OUTPUT_CONTRACT_SCHEMA:
        raise StageBlocked("OUTPUT_CONTRACT_INVALID", "schema")
    if oc.get("contract_id") != toc["output_contract"]["contract_id"]:
        raise StageBlocked("OUTPUT_CONTRACT_INVALID", "contract_id")
    model = oc.get("model") or {}
    artifact = toc["model"]["artifact"]
    if (
        model.get("registered_model") != toc["model"]["registered_name"]
        or str(model.get("version")) != toc["model"]["version"]
        or model.get("estimator_sha256") != artifact["sha256"]
        or model.get("model_uri", toc["model"]["model_uri"]) != toc["model"]["model_uri"]
    ):
        raise StageBlocked("OUTPUT_CONTRACT_INVALID", "model identity")
    threshold = (oc.get("threshold") or {}).get("value")
    if (
        not isinstance(threshold, (int, float)) or isinstance(threshold, bool)
        or not math.isfinite(float(threshold))
    ):
        raise StageBlocked("OUTPUT_CONTRACT_INVALID", "threshold.value")
    if not any(
        t["value"] == threshold and type(t["value"]) is type(threshold)
        for t in toc["thresholds"]
    ):
        raise StageBlocked("THRESHOLD_MISMATCH", "output contract threshold not in TOC.thresholds")
    spec = oc.get("input") or {}
    shape = spec.get("shape")
    features = toc["features"]
    if (
        not isinstance(shape, list) or len(shape) != 2 or shape[1] != features["n"]
        or spec.get("dtype") != features["dtype"]
        or spec.get("feature_set") != features["feature_set"]
        or spec.get("feature_ordering_sha256") != features["ordering"]["sha256"]
    ):
        raise StageBlocked("FEATURE_CONTRACT_MISMATCH", "output contract input vs TOC.features")
    signature = toc["signatures"]["input"]
    if signature["shape"] != shape or signature["dtype"] != spec.get("dtype"):
        raise StageBlocked("SIGNATURE_MISMATCH", "TOC.signatures.input vs output contract input")
    qualification = toc["qualification"]
    if (
        oc.get("status_label") != qualification["status_label"]
        or oc.get("scientific_status") != qualification["scientific_status"]
    ):
        raise StageBlocked("LABELS_INVALID", "output contract labels differ from TOC")
    codes = (oc.get("rejection") or {}).get("codes")
    if not isinstance(codes, Mapping) or set(codes) != REQUIRED_REJECTION_CODES:
        raise StageBlocked("OUTPUT_CONTRACT_INVALID", "rejection.codes must be exactly the REJ_* set")
    tolerance = (oc.get("tolerance") or {}).get("score_abs")
    toc_tol = toc["golden"]["tolerance"]["score_abs"]
    effective = min(toc_tol, tolerance) if isinstance(tolerance, (int, float)) else toc_tol
    return {
        "contract_id": oc["contract_id"],
        "grs_canonical_sha256": grs_canonical_sha256(oc),
        "threshold": threshold,
        "n_features": shape[1],
        "dtype": spec["dtype"],
        "feature_set": spec["feature_set"],
        "feature_ordering_sha256": spec["feature_ordering_sha256"],
        "tolerance_toc": toc_tol,
        "tolerance_output_contract": tolerance,
        "tolerance_effective": effective,
        "aggregation": "median" if "median" in json.dumps(oc.get("output", {})).lower() else "none",
    }


def _case_input_sha256(case: Mapping[str, Any]) -> str:
    import numpy as np

    if case["category"] == "accept":
        return sha256_bytes(np.asarray(case["input"], dtype=np.float64).tobytes())
    return sha256_bytes(
        json.dumps(case["input"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def validate_grs_block(
    grs: Any, toc: Mapping[str, Any], oc_facts: Mapping[str, Any],
) -> Mapping[str, Any]:
    golden = toc["golden"]
    if not isinstance(grs, Mapping) or grs.get("schema") != GRS_SCHEMA:
        raise StageBlocked("GRS_INVALID", "schema")
    blocks = [b for b in grs.get("blocks", []) if b.get("block_id") == golden["block_id"]]
    if len(blocks) != 1:
        raise StageBlocked("GRS_UNRESOLVED", "block_id not present exactly once")
    block = blocks[0]
    body = {k: v for k, v in block.items() if k != "block_sha256"}
    if not (grs_canonical_sha256(body) == block.get("block_sha256") == golden["block_sha256"]):
        raise StageBlocked("GRS_BLOCK_HASH_MISMATCH", golden["block_id"])
    if block.get("synthetic_only") is not True:
        raise StageBlocked("GRS_INVALID", "block is not synthetic_only")
    if block.get("output_contract_sha256") != oc_facts["grs_canonical_sha256"]:
        raise StageBlocked("GRS_BINDING_MISMATCH", "block is not bound to this output contract")
    identity = block.get("model_identity") or {}
    if (
        identity.get("estimator_sha256") != toc["model"]["artifact"]["sha256"]
        or identity.get("registered_model") != toc["model"]["registered_name"]
        or str(identity.get("version")) != toc["model"]["version"]
    ):
        raise StageBlocked("GRS_BINDING_MISMATCH", "block model identity")
    cases = block.get("cases")
    if not isinstance(cases, list) or not cases:
        raise StageBlocked("GRS_INVALID", "no cases")
    counts = {"accept": 0, "reject": 0, "reject_identity": 0}
    seen: set[str] = set()
    for case in cases:
        category = case.get("category")
        if category not in counts or not case.get("case_id") or case["case_id"] in seen:
            raise StageBlocked("GRS_INVALID", "case category/id")
        seen.add(case["case_id"])
        counts[category] += 1
        expected = case.get("expected") or {}
        if category == "accept":
            if not isinstance(expected.get("measurement_score"), float) or not isinstance(
                expected.get("decision_at_threshold"), bool
            ):
                raise StageBlocked("GRS_INVALID", f"{case['case_id']}: expected")
            if (expected["measurement_score"] >= oc_facts["threshold"]) != expected[
                "decision_at_threshold"
            ]:
                raise StageBlocked("GRS_INVALID", f"{case['case_id']}: decision vs threshold")
        elif expected.get("rejection_code") not in REQUIRED_REJECTION_CODES:
            raise StageBlocked("GRS_INVALID", f"{case['case_id']}: rejection_code")
        if category != "reject_identity" and case.get("input_sha256") != _case_input_sha256(case):
            raise StageBlocked("GRS_INPUT_HASH_MISMATCH", case["case_id"])
    declared = golden["cases"]
    if any(counts[k] != declared[k] for k in counts):
        raise StageBlocked("GRS_CASE_COUNT_MISMATCH", json.dumps(counts, sort_keys=True))
    return block


# ---------------------------------------------------------------------------
# Locating hash-pinned files
# ---------------------------------------------------------------------------


def _candidates(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.json")):
            if path.is_file() and path.stat().st_size <= _MAX_CANDIDATE_BYTES:
                found.append(path)
    return found


def _find_by_hash(candidates: list[Path], ref: Mapping[str, Any]) -> Path | None:
    form, digest = ref["form"], ref["sha256"]
    if form == "declared_in_pinned_record":
        return None
    for path in candidates:
        if hash_forms(path.read_bytes()).get(form) == digest:
            return path
    return None


def _binding_dir(binding_root: str | None, name: str, version: str) -> Path | None:
    if not binding_root:
        return None
    root = Path(binding_root).resolve()
    for candidate in (root / name / version, root / "bindings" / name / version, root):
        if (candidate / TOC_FILENAME).is_file():
            try:
                doc = read_json(candidate / TOC_FILENAME)
            except ValueError:
                continue
            model = doc.get("model", {}) if isinstance(doc, Mapping) else {}
            if model.get("registered_name") == name and model.get("version") == version:
                return candidate
    return None


# ---------------------------------------------------------------------------
# Stage
# ---------------------------------------------------------------------------


def _store_model(ctx: RunContext, staging: Path, name: str, version: str, sha: str) -> Path:
    final = ctx.env.store / "models" / name / version / sha
    if final.is_dir():
        shutil.rmtree(staging, ignore_errors=True)
        return final
    final.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.replace(staging, final)
    return final


_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")


def running_source_commit() -> tuple[str | None, bool]:
    """(commit, clean) of the code executing this stage.

    Runner: the clean export identified by ``$XRD_SOURCE_COMMIT``.  Host CLI:
    the git checkout's HEAD; *clean* is False when tracked pipeline sources
    differ from HEAD (then the running code is not that commit).
    """
    import os
    import subprocess

    from bremen.release_pipeline.target import repo_root

    if os.environ.get("XRD_SOURCE_COMMIT"):
        return os.environ["XRD_SOURCE_COMMIT"], True
    try:
        root = repo_root()
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  text=True, check=True, timeout=60).stdout.strip()
        commit = git("rev-parse", "HEAD")
        dirty = git("status", "--porcelain", "--untracked-files=no", "--", "src", "tools")
    except (OSError, subprocess.SubprocessError, StageBlocked):
        return None, False
    return commit, not dirty


def _request(expect_artifact_sha256: str | None, expect_toc_sha256: str | None,
             expect_pipeline_commit: str | None, request_id: str | None) -> dict[str, Any]:
    for value, pattern, label in ((expect_artifact_sha256, _HEX64, "expect_artifact_sha256"),
                                  (expect_toc_sha256, _HEX64, "expect_toc_sha256"),
                                  (expect_pipeline_commit, _HEX40, "expect_pipeline_commit")):
        if value is not None and not pattern.fullmatch(value):
            raise StageBlocked("INPUT_REQUEST_INVALID", f"{label} malformed")
    if request_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", request_id):
        raise StageBlocked("INPUT_REQUEST_INVALID", "request_id malformed")
    return {"request_id": request_id, "expect_artifact_sha256": expect_artifact_sha256,
            "expect_toc_sha256": expect_toc_sha256, "expect_pipeline_commit": expect_pipeline_commit}


def resolve_stage(
    ctx: RunContext, *, model_uri: str, binding_root: str | None = None,
    expect_artifact_sha256: str | None = None, expect_toc_sha256: str | None = None,
    expect_pipeline_commit: str | None = None, request_id: str | None = None,
) -> dict[str, Any]:
    name, version = parse_model_uri(model_uri)
    ctx.model_uri = model_uri
    request = _request(expect_artifact_sha256, expect_toc_sha256, expect_pipeline_commit, request_id)
    commit, clean = running_source_commit()
    request["running_pipeline_commit"] = commit
    request["running_tree_clean"] = clean
    if expect_pipeline_commit is not None and (commit != expect_pipeline_commit or not clean):
        raise StageBlocked("REQUEST_PIPELINE_COMMIT_MISMATCH",
                           "running code is not the requested pipeline commit",
                           payload={"request": request})
    work = ctx.stage_dir("resolve")
    staging = ctx.env.store / "models" / name / version / f".staging-{ctx.run_id}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, mode=0o700)
    data = _mlflow_read(ctx, name, version, staging)
    mv = data["version"]
    if mv["name"] != name or mv["version"] != version:
        raise StageBlocked("MLFLOW_VERSION_NOT_FOUND", "identity")
    if mv["status"] != "READY":
        raise StageBlocked("MLFLOW_VERSION_NOT_READY", mv["status"])

    # --- A03 TOC -------------------------------------------------------
    run_toc = staging / "run_artifacts" / "xrd_contract" / TOC_FILENAME
    binding = _binding_dir(binding_root, name, version)
    if run_toc.is_file():
        tag = mv["tags"].get(TOC_TAG)
        if not tag:
            raise StageBlocked("TOC_TAG_MISSING", TOC_TAG)
        if sha256_file(run_toc) != tag:
            raise StageBlocked("TOC_TAG_MISMATCH", TOC_TAG)
        toc_path, toc_source = run_toc, "MLFLOW_RUN_ARTIFACT"
    elif binding is not None:
        toc_path, toc_source = binding / TOC_FILENAME, "GIT_BINDING"
    else:
        raise StageBlocked("TOC_MISSING", "no MLflow xrd_contract artifact and no binding")
    toc_bytes = toc_path.read_bytes()
    request["resolved_toc_sha256"] = hashlib.sha256(toc_bytes).hexdigest()
    if expect_toc_sha256 is not None and request["resolved_toc_sha256"] != expect_toc_sha256:
        raise StageBlocked("REQUEST_TOC_MISMATCH", "resolved TOC differs from the request",
                           payload={"request": request})
    try:
        toc = json.loads(toc_bytes)
        validate_toc(toc)
    except ValueError as exc:
        errors = getattr(exc, "errors", [str(exc)])
        raise StageBlocked("TOC_INVALID", "; ".join(errors[:5])) from None
    except TocValidationError as exc:  # pragma: no cover - subclass of ValueError
        raise StageBlocked("TOC_INVALID", "; ".join(exc.errors[:5])) from None
    if toc_source == "GIT_BINDING" and toc["generated"]["mode"] != "BINDING_OF_FROZEN_RECORDS":
        raise StageBlocked("TOC_INVALID", "Git binding must be BINDING_OF_FROZEN_RECORDS")
    model = toc["model"]
    if (model["registered_name"], model["version"], model["model_uri"]) != (name, version, model_uri):
        raise StageBlocked("TOC_IDENTITY_MISMATCH", "registered_name/version/model_uri")
    if model["artifact"]["loader"] not in SUPPORTED_RELEASE_LOADERS:
        raise StageBlocked("MODEL_FAMILY_UNSUPPORTED", f"loader {model['artifact']['loader']}")
    if "predict_proba" not in toc["signatures"]["output"]["score_source"]:
        raise StageBlocked("MODEL_FAMILY_UNSUPPORTED", "score_source is not predict_proba")
    qualification = toc["qualification"]
    ctx.labels = [
        qualification["status_label"],
        qualification["scientific_status"],
        qualification["clinical_validation"],
    ]
    # Caveat labels (schema 1.0.1): never block, always propagate.
    if toc["source"]["worktree_clean"] == "NOT_ATTESTED_PRE_CONTRACT":
        ctx.labels.append(SOURCE_CAVEAT_LABEL)
    elif toc["source"]["worktree_clean"] is not True:
        raise StageBlocked("TOC_INVALID", "source.worktree_clean is not attested clean")
    # Data origin comes only from the TOC (dataset.synthetic); the run tag is a copy that must agree.
    origin = "SYNTHETIC" if toc["dataset"]["synthetic"] is True else "EMPIRICAL"
    run_origin = (data.get("run_tags") or {}).get(PROVENANCE_RUN_TAG)
    if run_origin is not None and run_origin != origin:
        raise StageBlocked("PROVENANCE_MISMATCH", f"run tag {PROVENANCE_RUN_TAG} differs from TOC dataset.synthetic")
    # Synthetic training data is engineering-only.
    if origin == "SYNTHETIC" and (qualification["status_label"], qualification["scientific_status"]) != SYNTHETIC_LABELS:
        raise StageBlocked("PROVENANCE_LABEL_INVALID",
                           "synthetic training data must be ENGINEERING_TEST_ONLY / NOT_A_SCIENTIFIC_EXPERIMENT")
    for tag, path in _TAG_CROSSCHECKS.items():
        if tag in mv["tags"] and mv["tags"][tag] != _dig(toc, path):
            raise StageBlocked(
                "MODEL_ARTIFACT_DIGEST_MISMATCH" if tag == "xrd.model_sha256" else "LABELS_INVALID",
                f"registry tag {tag} differs from TOC",
            )

    # --- A02 artifact --------------------------------------------------
    files = {f["path"]: f for f in data.get("model_files", [])}
    entry = files.get(model["artifact"]["path_in_model"])
    if entry is None:
        raise StageBlocked("MODEL_ARTIFACT_MISSING", "path_in_model")
    artifact_file = staging / "model" / model["artifact"]["path_in_model"]
    measured = sha256_file(artifact_file)
    request["resolved_artifact_sha256"] = measured
    if expect_artifact_sha256 is not None and measured != expect_artifact_sha256:
        raise StageBlocked("REQUEST_ARTIFACT_MISMATCH", "resolved artifact differs from the request",
                           payload={"request": request})
    if (
        measured != model["artifact"]["sha256"] or entry["sha256"] != measured
        or artifact_file.stat().st_size != model["artifact"]["bytes"]
    ):
        raise StageBlocked("MODEL_ARTIFACT_DIGEST_MISMATCH", "REJ_IDENTITY")

    # --- A09 signature -------------------------------------------------
    mlmodel = data.get("mlmodel") or {}
    inputs = mlmodel.get("signature_inputs")
    if not inputs:
        raise StageBlocked("SIGNATURE_MISSING", "MLmodel signature inputs")
    signature = toc["signatures"]["input"]
    spec = inputs[0].get("tensor-spec", {}) if len(inputs) == 1 else {}
    if (
        inputs[0].get("type") != signature["type"] or spec.get("dtype") != signature["dtype"]
        or spec.get("shape") != signature["shape"]
        or signature["shape"][1] != toc["features"]["n"]
    ):
        raise StageBlocked("SIGNATURE_MISMATCH", "MLflow signature vs TOC.signatures.input")
    outputs = mlmodel.get("signature_outputs") or []
    if not outputs:
        raise StageBlocked("SIGNATURE_MISSING", "MLmodel signature outputs")

    # --- A04 output contract / A10 GRS ---------------------------------
    roots = [staging / "run_artifacts" / "xrd_contract"]
    if binding_root:
        roots.append(Path(binding_root).resolve())
    candidates = _candidates(roots)
    oc_path = _find_by_hash(candidates, toc["output_contract"]["hash"])
    if oc_path is None:
        raise StageBlocked("OUTPUT_CONTRACT_UNRESOLVED", toc["output_contract"]["contract_id"])
    oc_bytes = oc_path.read_bytes()
    oc = json.loads(oc_bytes)
    oc_facts = validate_output_contract(oc, toc)
    grs_path = _find_by_hash(candidates, toc["golden"]["grs_file"])
    if grs_path is None:
        raise StageBlocked("GRS_UNRESOLVED", toc["golden"]["block_id"])
    grs_bytes = grs_path.read_bytes()
    grs = json.loads(grs_bytes)
    block = validate_grs_block(grs, toc, oc_facts)

    # --- derived_from re-verification (binding records present on disk) --
    derived = toc["generated"].get("derived_from") or []
    verified, declared = 0, 0
    for ref in derived:
        if ref["form"] == "declared_in_pinned_record":
            declared += 1
            continue
        hit = _find_by_hash(candidates, ref)
        named = [p for p in candidates if ref.get("name") and p.name == ref.get("name")]
        if hit is not None:
            verified += 1
        elif named:
            raise StageBlocked("TOC_DERIVED_FROM_MISMATCH", str(ref.get("name")))
        else:
            declared += 1

    # --- persist (content-addressed model; run-scoped resolved records) --
    model_dir = _store_model(ctx, staging, name, version, measured)
    (work / "toc.json").write_bytes(toc_bytes)
    (work / "output_contract.json").write_bytes(oc_bytes)
    (work / "grs.json").write_bytes(grs_bytes)
    resolved = {
        "schema": "xrd.release-pipeline.resolved.v1",
        "model_uri": model_uri,
        "registered_name": name,
        "version": version,
        "mlflow": {
            "status": mv["status"],
            "training_run_id": mv["run_id"],
            "source_scheme": mv["source_scheme"],
            "client_mlflow_version": data.get("mlflow_version"),
            "mlmodel_flavors": mlmodel.get("flavors"),
            "mlmodel_sklearn_version": mlmodel.get("sklearn_version"),
            "signature_inputs": inputs,
            "signature_outputs": outputs,
        },
        "toc": {
            "source": toc_source,
            "data_origin": origin,
            "sha256_file_bytes": sha256_bytes(toc_bytes),
            "schema_sha256": schema_sha256(),
            "generated_mode": toc["generated"]["mode"],
            "derived_from": {"total": len(derived), "verified": verified, "declared": declared},
        },
        "artifact": {
            "path_in_model": model["artifact"]["path_in_model"],
            "sha256": measured,
            "bytes": model["artifact"]["bytes"],
            "loader": model["artifact"]["loader"],
            "model_family": model["model_family"],
            "store_key": ctx.store_key(model_dir / "model" / model["artifact"]["path_in_model"]),
            "mlflow_model_dir_key": ctx.store_key(model_dir / "model"),
        },
        "output_contract": dict(oc_facts, file_sha256=sha256_bytes(oc_bytes)),
        "grs": {
            "file_sha256": sha256_bytes(grs_bytes),
            "block_id": block["block_id"],
            "block_sha256": block["block_sha256"],
            "cases": toc["golden"]["cases"],
            "synthetic_only": True,
        },
        "labels": list(ctx.labels),
        "records": {
            "toc": ctx.store_key(work / "toc.json"),
            "output_contract": ctx.store_key(work / "output_contract.json"),
            "grs": ctx.store_key(work / "grs.json"),
        },
    }
    resolved_sha = write_json(work / "RESOLVED.json", resolved)
    return {
        "outputs": {"resolved": ctx.store_key(work / "RESOLVED.json"), "resolved_sha256": resolved_sha},
        "request": request,
        "results": {
            "toc_source": toc_source,
            "toc_sha256": resolved["toc"]["sha256_file_bytes"],
            "artifact_sha256": measured,
            "output_contract_id": oc_facts["contract_id"],
            "grs_block_id": block["block_id"],
            "grs_cases": toc["golden"]["cases"],
            "derived_from": resolved["toc"]["derived_from"],
        },
        "counts": {"grs_cases": sum(toc["golden"]["cases"].values())},
    }
