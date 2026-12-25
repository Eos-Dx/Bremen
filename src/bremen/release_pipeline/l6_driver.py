"""In-container Bremen Worker driver (L6 validation and deployment smoke).

Runs INSIDE the linux/amd64 Worker validation image with ``--network none``.
Model-agnostic generalisation of the earlier per-model L6 qualification driver:
everything model-specific is read from the release itself
(``configs/runtime.json`` ``feature_vector`` pins, golden fixtures) and from
the GRS block passed in ``/in/grs``.

Harness side (this process): ``ReleaseCache`` + ``SubprocessRuntime`` from
the image's Bremen source.  The Worker is the release's own plugin wheel,
installed by ``ReleaseCache`` into a digest-qualified venv from the release's
hash-locked offline wheelhouse.  Release objects are served by a read-only
local object-store adapter injected as ``s3_client``; nothing is fetched from
or sent to any remote service.

Container layout::

  /in/params.json        mode + identity (+ tolerance) — no model bytes
  /in/store/<release_id>/ release under test (read-only)
  /in/grs/grs.json        Golden Reference Standard (read-only)
  /in/extra/              synthetic multi-row fixtures + EXPECTED.json
  /in/catalog/            research-staging catalog pointer (deploy-smoke)
  /releasecache/          ReleaseCache root (read-write)
  /work/                  variants and job dirs (read-write)
  /out/RESULT.json        raw results (no model bytes, no paths)

Modes: ``validate`` (full GRS + negatives) and ``deploy-smoke`` (catalog
discovery -> install -> authorized golden-fixture inference -> attribution).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path
from typing import Any

from bremen.contracts.model_runtime import ModelInput, ModelRuntimeError
from bremen.contracts.worker_protocol import PROTOCOL_ID, validate_worker_result
from bremen.platform.models.release_cache import (
    ReleaseCache,
    ReleaseCacheError,
    _restricted_environment,
)
from bremen.platform.runtime.subprocess_runtime import SubprocessRuntime

BUCKET = "bremen-local-release-store"
# Object-key prefix of the release under test, read from its own manifest by ``release_layout``:
# "" for the legacy bucket-root ``releases/<release_id>/`` layout, or the research-catalog prefix
# (``<prefix>releases/<release_id>/``). Set once in ``main`` before any cache is made.
KEY_PREFIX = ""
IN = Path("/in")
STORE = IN / "store"
CACHE_ROOT = Path("/releasecache")
WORK = Path("/work")
OUT = Path("/out/RESULT.json")


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


class _Body:
    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        return self._stream.read(size)


class ReleaseLayoutError(ValueError):
    pass


def release_layout(manifest: dict[str, Any], release_id: str) -> str:
    """The key prefix every manifest-bound object of ``release_id`` uses (fail closed).

    Each file's ``s3_key`` must equal exactly ``<prefix>releases/<release_id>/<relative_path>``
    with one prefix shared by all files; the prefix is "" (legacy) or a safe ``a/b/`` path.
    """
    prefixes = set()
    for ref in manifest.get("files", ()):
        key, rel = ref.get("s3_key"), ref.get("relative_path")
        tail = f"releases/{release_id}/{rel}"
        if not isinstance(key, str) or not isinstance(rel, str) or not key.endswith(tail):
            raise ReleaseLayoutError("object key does not match its manifest path")
        prefixes.add(key[: len(key) - len(tail)])
    if len(prefixes) != 1:
        raise ReleaseLayoutError("manifest objects do not share one key prefix")
    prefix = prefixes.pop()
    parts = prefix.split("/")
    if prefix and (not prefix.endswith("/") or any(p in ("", ".", "..") for p in parts[:-1])):
        raise ReleaseLayoutError("unsafe key prefix")
    return prefix


def catalog_uri() -> str:
    return f"s3://{BUCKET}/{KEY_PREFIX}releases/"


class LocalObjectStore:
    """Read-only object store: ``<KEY_PREFIX>releases/<release_id>/<path>`` -> ``<root>/<release_id>/<path>``."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        lead = f"{KEY_PREFIX}releases/"
        if Bucket != BUCKET or not Key.startswith(lead):
            raise KeyError("no such object")
        parts = Key[len(lead):].split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise KeyError("no such object")
        path = self.root.joinpath(*parts)
        if not path.is_file():
            raise KeyError("no such object")
        return {"Body": _Body(path.read_bytes())}


class CatalogEntry:
    """Catalog entry carrying the trusted ``runtime_release`` reference."""

    def __init__(self, *, release_id: str, model_id: str, model_version: str,
                 manifest_sha256: str) -> None:
        self.model_id = model_id
        self.model_version = model_version
        self._reference = {
            "schema_version": "bremen.inference-release.v1",
            "release_id": release_id,
            "manifest_key": f"{KEY_PREFIX}releases/{release_id}/manifest.json",
            "manifest_sha256": manifest_sha256,
        }

    def get_runtime_release(self) -> dict[str, str]:
        return dict(self._reference)


def make_cache(store_root: Path, cache_root: Path) -> ReleaseCache:
    return ReleaseCache(root=str(cache_root), catalog_uri=catalog_uri(),
                        s3_client=LocalObjectStore(store_root),
                        python_executable=sys.executable)


def try_install(cache: ReleaseCache, entry: CatalogEntry) -> dict[str, Any]:
    try:
        installed = cache.install(entry)
    except ReleaseCacheError as exc:
        return {"installed": False, "category": exc.category, "detail": exc.detail}
    return {"installed": True, "digest": installed.digest}


def invoke_worker(python: str, release_dir: Path, *, digest: str, model_id: str,
                  workflow_id: str, fixture: Path | None, operation: str = "predict") -> dict[str, Any]:
    """Spawn the Worker exactly as the Harness does (restricted env, file protocol)."""
    (WORK / "jobs").mkdir(parents=True, exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix="job-", dir=str(WORK / "jobs")))
    payload: dict[str, Any] = {}
    if operation != "requirements":
        payload = {"workflow_id": workflow_id, "container_path": "input.h5", "parameters": {}}
        shutil.copyfile(fixture, job / "input.h5")
    request = {"protocol": PROTOCOL_ID, "request_id": f"l6-{job.name}", "operation": operation,
               "model_id": model_id, "release_digest": digest, "payload": payload}
    (job / "request.json").write_text(json.dumps(request))
    done = subprocess.run(
        [python, "-m", "bremen.ml_plugin.entrypoint", "--release-dir", str(release_dir),
         "--job-dir", str(job)],
        cwd=str(job), env=_restricted_environment(), capture_output=True, text=True,
        timeout=300, check=False,
    )
    out: dict[str, Any] = {"returncode": done.returncode,
                           "result_json_written": (job / "result.json").is_file()}
    if out["result_json_written"]:
        raw = json.loads((job / "result.json").read_text())
        validate_worker_result(raw)
        out["status"] = raw["status"]
        out["has_payload"] = "payload" in raw
        if raw["status"] == "error":
            out["error_code"] = raw["error"]["code"]
            out["safe_reason"] = raw["error"]["safe_reason"]
            out["details"] = raw["error"].get("details")
        else:
            out["result"] = (raw.get("payload") or {}).get("result")
    shutil.rmtree(job, ignore_errors=True)
    return out


def runtime_case(runtime: SubprocessRuntime, fixture: Path, workflow_id: str) -> dict[str, Any]:
    try:
        prediction = runtime.predict_model(
            ModelInput(workflow_id=workflow_id, container_path=str(fixture)))
    except ModelRuntimeError as exc:
        details = getattr(exc, "details", None) or {}
        return {"status": "error", "exception": type(exc).__name__,
                "safe_reason": exc.safe_reason,
                "rejection_code": details.get("rejection_code"),
                "contract_id": details.get("contract_id"), "partial_output": None}
    return {"status": "ok", "result": dict(prediction.result),
            "model_version": prediction.model_version}


def rewrite_json(path: Path, update) -> None:
    data = json.loads(path.read_text())
    update(data)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def rehash_manifest(release: Path, relative: str) -> None:
    def update(manifest: dict[str, Any]) -> None:
        for ref in manifest["files"]:
            if ref["relative_path"] == relative:
                ref["sha256"] = sha_file(release / relative)
                ref["size_bytes"] = (release / relative).stat().st_size
    rewrite_json(release / "manifest.json", update)


def make_variant(release_id: str, name: str, mutate) -> tuple[Path, str]:
    root = WORK / "variants" / name
    shutil.rmtree(root, ignore_errors=True)
    target = root / release_id
    shutil.copytree(STORE / release_id, target)
    for path in target.rglob("*"):
        if path.is_file():
            path.chmod(0o644)
    mutate(target)
    return root, sha_file(target / "manifest.json")


def venv_report(python: str) -> dict[str, Any]:
    code = ("import json,platform,sysconfig;print(json.dumps({'python':platform.python_version(),"
            "'soabi':sysconfig.get_config_var('SOABI'),'machine':platform.machine(),"
            "'system':platform.system(),'libc':list(platform.libc_ver())}))")
    env = _restricted_environment()
    info = json.loads(subprocess.run([python, "-c", code], env=env, capture_output=True,
                                     text=True, check=True, cwd="/tmp").stdout)
    pip = subprocess.run([python, "-m", "pip", "list", "--format", "json"], env=env,
                         capture_output=True, text=True, check=True, cwd="/tmp")
    info["pip_list"] = sorted((d["name"].lower(), d["version"]) for d in json.loads(pip.stdout))
    check = subprocess.run([python, "-m", "pip", "check"], env=env, capture_output=True,
                           text=True, check=False, cwd="/tmp")
    info["pip_check_returncode"] = check.returncode
    return info


def _harness() -> dict[str, Any]:
    info = {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "soabi": sysconfig.get_config_var("SOABI"), "machine": platform.machine(),
            "system": platform.system(), "libc": list(platform.libc_ver()), "uid": os.getuid()}
    try:
        import socket
        socket.create_connection(("1.1.1.1", 443), timeout=3).close()
        info["network_probe"] = "REACHABLE"
    except OSError:
        info["network_probe"] = "UNREACHABLE"
    return info


def _accept_row(case: dict[str, Any], outcome: dict[str, Any], tol: float, thr: float) -> dict[str, Any]:
    exp = case["expected"]
    result = outcome.get("result") or {}
    scores = result.get("measurement_scores") or [None]
    score = scores[0]
    row: dict[str, Any] = {"status": outcome["status"], "score": score,
                           "expected_score": exp["measurement_score"]}
    row["abs_diff"] = abs(score - exp["measurement_score"]) if score is not None else None
    row["bitwise_equal"] = score == exp["measurement_score"]
    row["decision"] = (result.get("decisions_at_threshold") or [None])[0]
    row["decision_recomputed"] = (score >= thr) if score is not None else None
    row["threshold_applied"] = result.get("threshold_applied")
    for key in ("status_label", "scientific_status", "clinical_validation",
                "registered_model", "model_version", "estimator_sha256", "contract_id"):
        row[key] = result.get(key)
    row["PASS"] = (outcome["status"] == "ok" and row["abs_diff"] is not None
                   and row["abs_diff"] <= tol
                   and row["decision"] == exp["decision_at_threshold"]
                   and row["decision_recomputed"] == exp["decision_at_threshold"]
                   and row["threshold_applied"] == thr)
    return row


def changed_threshold(value: float) -> float:
    """A valid threshold guaranteed to differ from ``value`` (negative case)."""
    return 0.25 if value >= 0.5 else 0.75


def main() -> int:
    params = json.loads((IN / "params.json").read_text())
    mode = params["mode"]
    release_id, model_id = params["release_id"], params["model_id"]
    version, workflow_id = params["model_version"], params["workflow_id"]
    raw: dict[str, Any] = {"mode": mode, "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                           "harness": _harness()}
    WORK.mkdir(parents=True, exist_ok=True)

    if mode == "deploy-smoke":
        # Discovery: the research-staging catalog pointer is the only input.
        catalog = json.loads((IN / "catalog" / "catalog.json").read_text())
        entry_doc = next(m for m in catalog["models"] if m["model_id"] == model_id)
        reference = entry_doc["runtime_release"]
        raw["discovery"] = {"namespace": catalog["namespace"], "model_id": entry_doc["model_id"],
                            "model_version": entry_doc["model_version"],
                            "deployment_state": entry_doc["deployment_state"],
                            "release_id": reference["release_id"],
                            "manifest_sha256": reference["manifest_sha256"]}
        release_id = reference["release_id"]
        digest = reference["manifest_sha256"]
        version = entry_doc["model_version"]
    else:
        digest = sha_file(STORE / release_id / "manifest.json")
    raw["release_manifest_sha256"] = digest
    global KEY_PREFIX
    try:
        KEY_PREFIX = release_layout(json.loads((STORE / release_id / "manifest.json").read_text()), release_id)
    except (ReleaseLayoutError, ValueError, OSError) as exc:
        raw["install"] = {"installed": False, "category": "release_layout_invalid", "detail": str(exc)[:200]}
        OUT.write_text(json.dumps(raw, indent=2, sort_keys=True))
        return 0
    if mode == "deploy-smoke" and reference.get("manifest_key") not in (
            None, f"{KEY_PREFIX}releases/{release_id}/manifest.json"):
        raw["install"] = {"installed": False, "category": "release_layout_invalid",
                          "detail": "catalog manifest_key does not match the release layout"}
        OUT.write_text(json.dumps(raw, indent=2, sort_keys=True))
        return 0
    raw["release_key_layout"] = "research-catalog-prefix" if KEY_PREFIX else "legacy-root"
    runtime_cfg = json.loads((STORE / release_id / "configs" / "runtime.json").read_text())
    pins = runtime_cfg["feature_vector"]
    thr = pins["threshold"]
    tol = float(params["tolerance"])
    grs = json.loads((IN / "grs" / "grs.json").read_text())
    block = next(b for b in grs["blocks"] if b["block_id"] == params["grs_block_id"])

    cache = make_cache(STORE, CACHE_ROOT)
    entry = CatalogEntry(release_id=release_id, model_id=model_id, model_version=version,
                         manifest_sha256=digest)
    t0 = time.monotonic()
    install = try_install(cache, entry)
    install["seconds"] = round(time.monotonic() - t0, 1)
    raw["install"] = install
    if not install["installed"]:
        OUT.write_text(json.dumps(raw, indent=2, sort_keys=True))
        return 1
    ready = cache.read_ready(digest)
    raw["ready_marker"] = {k: ready.get(k) for k in ("schema_version", "release_id", "model_id",
                                                     "model_version", "manifest_sha256",
                                                     "plugin_wheel_sha256")}
    installed_release = CACHE_ROOT / digest / "release"
    python = str(CACHE_ROOT / digest / "env" / "bin" / "python")
    raw["installed_artifact_sha256"] = sha_file(installed_release / runtime_cfg["artifact"]["relative_path"])
    raw["worker_env"] = venv_report(python)
    raw["warm_reinstall"] = try_install(cache, entry)
    manifest_doc = json.loads((STORE / release_id / "manifest.json").read_text())
    if mode == "validate" and params.get("input_reader") and "input_reader" in manifest_doc:
        # IR-08: full container -> reader -> release-env extractor path on this runtime.
        from bremen.release_pipeline.input_reference import run_reference

        try:
            raw["input_reader"] = run_reference(cache.install(entry), IN / "extra" / "input_reference",
                                                runtime_cfg["feature_vector"], manifest_doc["input_reader"])
        except Exception as exc:  # noqa: BLE001 - recorded; the stage fails closed
            raw["input_reader"] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    fixtures = installed_release / "golden_tests" / "fixtures"

    runtime = SubprocessRuntime(entry=entry, release_cache=cache, timeout_seconds=300)
    requirements = runtime.model_requirements()
    raw["requirements"] = {"model_id": requirements.model_id,
                           "model_version": requirements.model_version,
                           "feature_schema_version": requirements.feature_schema_version,
                           "notes": list(requirements.notes),
                           "scientifically_certified": requirements.scientifically_certified}

    cases = []
    for case in block["cases"]:
        cid, category = case["case_id"], case["category"]
        row: dict[str, Any] = {"case_id": cid, "category": category}
        if category == "reject_identity":
            if mode == "deploy-smoke":
                continue

            def present_zero(rel: Path) -> None:
                rewrite_json(rel / "configs" / "runtime.json",
                             lambda d: d["artifact"].__setitem__("sha256", "0" * 64))
                rehash_manifest(rel, "configs/runtime.json")
                rewrite_json(rel / "manifest.json", lambda d: d["scientific_metadata"]
                             .__setitem__("artifact_checksum", "0" * 64))
            vroot, vdigest = make_variant(release_id, "identity-presented-zero", present_zero)
            first_accept = next(c for c in block["cases"] if c["category"] == "accept")
            worker = invoke_worker(python, vroot / release_id, digest=vdigest, model_id=model_id,
                                   workflow_id=workflow_id,
                                   fixture=fixtures / f"{first_accept['case_id']}.h5")
            row["got"] = (worker.get("details") or {}).get("rejection_code")
            row["no_partial_output"] = not worker.get("has_payload", True)
            row["release_cache_admission"] = try_install(
                make_cache(vroot, WORK / "variant-cache-identity"),
                CatalogEntry(release_id=release_id, model_id=model_id, model_version=version,
                             manifest_sha256=vdigest))
            row["PASS"] = (row["got"] == case["expected"]["rejection_code"]
                           and row["no_partial_output"]
                           and not row["release_cache_admission"]["installed"])
        else:
            outcome = runtime_case(runtime, fixtures / f"{cid}.h5", workflow_id)
            if category == "accept":
                row.update(_accept_row(case, outcome, tol, thr))
            else:
                row["status"] = outcome["status"]
                row["got"] = outcome.get("rejection_code")
                row["safe_reason"] = outcome.get("safe_reason")
                row["partial_output"] = outcome.get("partial_output")
                direct = invoke_worker(python, installed_release, digest=digest, model_id=model_id,
                                       workflow_id=workflow_id, fixture=fixtures / f"{cid}.h5")
                row["result_json_has_payload"] = direct.get("has_payload")
                row["PASS"] = (outcome["status"] == "error"
                               and row["got"] == case["expected"]["rejection_code"]
                               and row["partial_output"] is None
                               and direct.get("has_payload") is False)
        row["expected"] = case["expected"]
        cases.append(row)
    raw["grs_cases"] = cases

    if mode == "deploy-smoke":
        raw["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        OUT.write_text(json.dumps(raw, indent=2, sort_keys=True))
        return 0

    extra = IN / "extra"
    expected = json.loads((extra / "EXPECTED.json").read_text())
    multi: dict[str, Any] = {}
    for name, exp in sorted(expected.items()):
        outcome = runtime_case(runtime, extra / name, workflow_id)
        entry_out: dict[str, Any] = {"status": outcome["status"], "expected": exp}
        if "measurement_scores" in exp:
            result = outcome.get("result") or {}
            scores = result.get("measurement_scores") or []
            diffs = [abs(a - b) for a, b in zip(scores, exp["measurement_scores"])]
            entry_out.update(n_rows=result.get("n_rows"), max_abs_diff=max(diffs, default=None),
                             probability=result.get("probability"),
                             expected_median=exp["median"],
                             PASS=(outcome["status"] == "ok"
                                   and len(scores) == len(exp["measurement_scores"])
                                   and max(diffs) <= tol
                                   and abs(result.get("probability") - exp["median"]) <= tol))
        elif "refused" in exp:
            direct = invoke_worker(python, installed_release, digest=digest, model_id=model_id,
                                   workflow_id=workflow_id, fixture=extra / name)
            entry_out.update(got=outcome.get("safe_reason"), worker_safe_reason=direct.get("safe_reason"),
                             result_json_has_payload=direct.get("has_payload"),
                             PASS=(outcome["status"] == "error"
                                   and outcome.get("safe_reason") == exp["refused"]
                                   and direct.get("safe_reason") == exp["refused"]
                                   and direct.get("has_payload") is False))
        else:
            direct = invoke_worker(python, installed_release, digest=digest, model_id=model_id,
                                   workflow_id=workflow_id, fixture=extra / name)
            entry_out.update(got=outcome.get("rejection_code"),
                             result_json_has_payload=direct.get("has_payload"),
                             PASS=(outcome.get("rejection_code") == exp["rejection_code"]
                                   and direct.get("has_payload") is False))
        multi[name] = entry_out
    raw["multi_row"] = multi

    first = fixtures / f"{next(c for c in block['cases'] if c['category'] == 'accept')['case_id']}.h5"
    neg: dict[str, Any] = {}
    neg["wrong_digest"] = {
        "worker_request": invoke_worker(python, installed_release, digest="f" * 64,
                                        model_id=model_id, workflow_id=workflow_id, fixture=first),
        "release_cache": try_install(make_cache(STORE, WORK / "neg-cache-digest"),
                                     CatalogEntry(release_id=release_id, model_id=model_id,
                                                  model_version=version, manifest_sha256="f" * 64)),
    }
    neg["wrong_version"] = {
        "release_cache_catalog_version": try_install(
            make_cache(STORE, WORK / "neg-cache-version"),
            CatalogEntry(release_id=release_id, model_id=model_id,
                         model_version=str(int(version) + 1), manifest_sha256=digest)),
        "worker_request_wrong_model_id": invoke_worker(
            python, installed_release, digest=digest, model_id=f"{model_id}-v0",
            workflow_id=workflow_id, fixture=first),
    }
    artifact_rel = runtime_cfg["artifact"]["relative_path"]

    def flip_byte(rel: Path) -> None:
        path = rel / artifact_rel
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0x01
        path.write_bytes(bytes(data))
    troot, tdigest = make_variant(release_id, "tampered-artifact", flip_byte)
    neg["tampered_artifact"] = {
        "tampered_copy_differs": sha_file(troot / release_id / artifact_rel) != pins["estimator_sha256"],
        "manifest_unchanged": tdigest == digest,
        "release_cache": try_install(make_cache(troot, WORK / "neg-cache-tampered"),
                                     CatalogEntry(release_id=release_id, model_id=model_id,
                                                  model_version=version, manifest_sha256=tdigest)),
        "worker": invoke_worker(python, troot / release_id, digest=tdigest, model_id=model_id,
                                workflow_id=workflow_id, fixture=first),
    }

    def unapproved_status(rel: Path) -> None:
        rewrite_json(rel / "configs" / "runtime.json",
                     lambda d: d.__setitem__("status_label", "CLINICAL_ACTIVE"))
        rehash_manifest(rel, "configs/runtime.json")
    sroot, sdigest = make_variant(release_id, "unapproved-status", unapproved_status)
    neg["unapproved_status"] = {
        "worker": invoke_worker(python, sroot / release_id, digest=sdigest, model_id=model_id,
                                workflow_id=workflow_id, fixture=first),
        "release_cache": try_install(make_cache(sroot, WORK / "neg-cache-status"),
                                     CatalogEntry(release_id=release_id, model_id=model_id,
                                                  model_version=version, manifest_sha256=sdigest)),
    }

    def threshold_changed(rel: Path) -> None:
        rewrite_json(rel / "configs" / "output_contract.json",
                     lambda d: d["threshold"].__setitem__("value", changed_threshold(d["threshold"]["value"])))
        rehash_manifest(rel, "configs/output_contract.json")
    hroot, hdigest = make_variant(release_id, "threshold-changed", threshold_changed)
    neg["threshold_changed_contract"] = {
        "worker": invoke_worker(python, hroot / release_id, digest=hdigest, model_id=model_id,
                                workflow_id=workflow_id, fixture=first),
    }
    raw["negatives"] = neg
    raw["installed_artifact_sha256_end"] = sha_file(installed_release / artifact_rel)
    raw["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    OUT.write_text(json.dumps(raw, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
