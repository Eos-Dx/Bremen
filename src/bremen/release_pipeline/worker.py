"""Stage 7 — Bremen Worker validation (L6) and the shared container runner.

Builds the Worker validation image (linux/amd64, local Docker only, never
pushed) from the exact committed source, then runs
``bremen.release_pipeline.l6_driver`` inside it with ``--network none``:
ReleaseCache.install to READY (incl. the release's golden smoke), the full
GRS block through Harness -> Worker, multi-row requests and the negative
cases (wrong digest, wrong version, tampered artifact, unapproved status,
changed threshold).  The same image and driver serve the deployment smoke.
"""

from __future__ import annotations

import os
import shutil
import statistics
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import RunContext, read_json, write_json
from bremen.release_pipeline.errors import StageBlocked, StageFailed
from bremen.release_pipeline.fixtures import write_feature_vector_h5
from bremen.release_pipeline.scoring import loading_path
from bremen.release_pipeline.target import (
    DOCKERFILE_RELATIVE,
    docker,
    docker_user,
    load_target_profile,
    probe_image,
    repo_root,
    source_snapshot,
)

__all__ = ["build_worker_image", "run_driver", "worker_validate_stage"]

IMAGE_REPOSITORY = "xrd-release-worker"
IMAGE_PATHS = ("src", "tools/release_pipeline")


def normalize_context_permissions(root: Path) -> None:
    """World-readable source in the image (dirs 0755, files 0644).

    The source export may be created under a restrictive umask (the private
    runner uses 077); ``COPY`` preserves modes, and the Worker runs as a
    non-root user, so unreadable source would make the image unusable.
    The context holds committed source only (no model bytes or secrets).
    """
    for current, dirs, files in os.walk(root):
        os.chmod(current, 0o755)
        for name in files:
            os.chmod(os.path.join(current, name), 0o644)


WORKER_LOCK_RELATIVE = "tools/release_pipeline/worker-requirements.lock"


def stage_worker_wheels(snapshot: Path, mirror: Path) -> list[dict[str, str]]:
    """Copy the hash-locked Harness wheels into the build context (verified).

    Each ``name==version --hash=sha256:H`` pin must resolve to exactly one
    wheel in the private prefetched wheelhouse whose SHA-256 is ``H``;
    otherwise the stage is blocked (run ``prefetch-wheels`` first).
    """
    from bremen.release_pipeline.context import sha256_file

    target = snapshot / "worker-wheels"
    target.mkdir(parents=True, exist_ok=True)
    staged = []
    by_sha = {}
    if mirror.is_dir():
        by_sha = {sha256_file(p): p for p in mirror.glob("*.whl")}
    for line in (snapshot / WORKER_LOCK_RELATIVE).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        pin, _, digest = line.partition(" --hash=sha256:")
        wheel = by_sha.get(digest.strip())
        if wheel is None:
            raise StageBlocked("WORKER_DEPENDENCY_UNAVAILABLE",
                               f"{pin}: no wheel with the locked sha256 in the prefetched wheelhouse")
        shutil.copyfile(wheel, target / wheel.name)
        staged.append({"pin": pin, "wheel": wheel.name, "sha256": digest.strip()})
    return staged


def build_worker_image(ctx: RunContext, *, expected_commit: str) -> dict[str, Any]:
    work = ctx.stage_dir("worker-validate")
    snapshot = work / "image-context"
    source = source_snapshot(repo_root(), snapshot, IMAGE_PATHS)
    if source["commit"] != expected_commit:
        raise StageBlocked("SOURCE_COMMIT_UNAVAILABLE", "commit drift between build and worker image")
    profile = load_target_profile(snapshot)
    stage_worker_wheels(snapshot, ctx.env.store / "wheelhouse" / profile.mirror_tag)
    normalize_context_permissions(snapshot)
    tag = f"{IMAGE_REPOSITORY}:{source['commit'][:12]}"
    done = docker([
        "build", "--platform", profile.platform, "--pull=false",
        "-f", str(snapshot / DOCKERFILE_RELATIVE), "-t", tag, str(snapshot),
    ])
    shutil.rmtree(snapshot, ignore_errors=True)
    if done.returncode != 0:
        raise StageFailed("WORKER_IMAGE_BUILD_FAILED", done.stderr.strip().splitlines()[-1:][0][:300]
                          if done.stderr.strip() else "docker build")
    inspect = docker(["image", "inspect", tag, "--format",
                      "{{.Id}} {{.Os}} {{.Architecture}} {{.Created}}"])
    image_id, os_, arch, created = inspect.stdout.split()
    probe = probe_image(image_id, profile.platform)
    return {"probe": probe, "profile_compatibility": profile.compatibility,
            "probe_matches_profile": all(probe[k] == v for k, v in profile.compatibility.items()),
            "tag": tag, "image_id": image_id, "os": os_, "architecture": arch,
            "created": created, "base_image": profile.base_image, "platform": profile.platform,
            "source_commit": source["commit"], "pushed": False,
            "registry": "none (local Docker only)"}


def run_driver(
    ctx: RunContext, *, image: str, platform: str, store_root: Path, grs: Path,
    params: dict[str, Any], workdir: Path, extra: Path | None = None,
    catalog: Path | None = None, cache_root: Path | None = None,
) -> dict[str, Any]:
    """Run the in-container driver with ``--network none`` and read RESULT.json."""
    if workdir.exists():
        shutil.rmtree(workdir)
    for sub in ("in-grs", "work", "out", "cache"):
        (workdir / sub).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(grs, workdir / "in-grs" / "grs.json")
    write_json(workdir / "params.json", params)
    mounts = [
        "-v", f"{store_root}:/in/store:ro",
        "-v", f"{workdir / 'in-grs'}:/in/grs:ro",
        "-v", f"{workdir / 'params.json'}:/in/params.json:ro",
        "-v", f"{cache_root or workdir / 'cache'}:/releasecache",
        "-v", f"{workdir / 'work'}:/work",
        "-v", f"{workdir / 'out'}:/out",
    ]
    if extra is not None:
        mounts += ["-v", f"{extra}:/in/extra:ro"]
    if catalog is not None:
        mounts += ["-v", f"{catalog}:/in/catalog:ro"]
    done = docker(["run", "--rm", "--network", "none", "--platform", platform, *docker_user(),
                    *mounts, image], timeout=5400)
    result_path = workdir / "out" / "RESULT.json"
    if not result_path.is_file():
        tail = (done.stdout + done.stderr).strip().splitlines()[-3:]
        raise StageFailed("WORKER_VALIDATION_FAILED", " | ".join(tail)[:400])
    result = read_json(result_path)
    result["container_returncode"] = done.returncode
    shutil.rmtree(workdir / "work", ignore_errors=True)
    return result


def _multi_row_fixtures(block: dict[str, Any], pins: Any, out: Path) -> None:
    accepts = [c for c in block["cases"] if c["category"] == "accept"][:3]
    rows = [c["input"] for c in accepts]
    scores = [c["expected"]["measurement_score"] for c in accepts]
    out.mkdir(parents=True, exist_ok=True)
    write_feature_vector_h5(out / "MULTI-ACCEPT.h5", rows, row_list=False, pins=pins)
    bad = [list(r) for r in rows]
    bad[-1][len(bad[-1]) // 2] = None
    write_feature_vector_h5(out / "MULTI-REJECT-NAN.h5", bad, row_list=False, pins=pins)
    # A contract without a declared aggregation must refuse multi-row
    # requests (the plugin never invents an aggregation); with "median" the
    # Worker must return every row score and their median.
    accept = ({"measurement_scores": scores, "median": statistics.median(scores)}
              if pins.aggregation == "median" else {"refused": "aggregation_not_declared"})
    write_json(out / "EXPECTED.json", {
        "MULTI-ACCEPT.h5": accept,
        "MULTI-REJECT-NAN.h5": {"rejection_code": "REJ_NONFINITE"},
    })


def _error(entry: dict[str, Any]) -> tuple[Any, Any, Any]:
    return entry.get("error_code"), entry.get("safe_reason"), (entry.get("details") or {}).get(
        "rejection_code")


def evaluate_validation(raw: dict[str, Any], *, expected_sha: str, compat: dict[str, Any]) -> dict[str, Any]:
    cases = raw.get("grs_cases", [])
    neg = raw.get("negatives", {})
    checks = {
        "network_none": raw["harness"].get("network_probe") == "UNREACHABLE",
        "install_ready": bool(raw.get("install", {}).get("installed")),
        "warm_reinstall": bool(raw.get("warm_reinstall", {}).get("installed")),
        "artifact_unmodified": raw.get("installed_artifact_sha256") == expected_sha
        == raw.get("installed_artifact_sha256_end"),
        "worker_env_pip_check": raw.get("worker_env", {}).get("pip_check_returncode") == 0,
        "worker_env_python_matches_compatibility":
            raw.get("worker_env", {}).get("python") == compat.get("python_version"),
        "grs_all_cases": bool(cases) and all(c.get("PASS") for c in cases),
        "multi_row": bool(raw.get("multi_row")) and all(m.get("PASS") for m in raw["multi_row"].values()),
        "neg_wrong_digest_worker": _error(neg.get("wrong_digest", {}).get("worker_request", {}))[:2]
        == ("PROTOCOL_ERROR", "release_digest_mismatch"),
        "neg_wrong_digest_cache": neg.get("wrong_digest", {}).get("release_cache", {}).get("installed") is False,
        "neg_wrong_version_cache": neg.get("wrong_version", {}).get(
            "release_cache_catalog_version", {}).get("category") == "release_identity_mismatch",
        "neg_wrong_model_worker": _error(neg.get("wrong_version", {}).get(
            "worker_request_wrong_model_id", {}))[1] == "model_identity_mismatch",
        "neg_tampered_cache": neg.get("tampered_artifact", {}).get("tampered_copy_differs") is True
        and neg["tampered_artifact"].get("release_cache", {}).get("installed") is False,
        "neg_tampered_worker": _error(neg.get("tampered_artifact", {}).get("worker", {}))[2] == "REJ_IDENTITY",
        "neg_unapproved_status_worker": _error(neg.get("unapproved_status", {}).get("worker", {}))[2]
        == "REJ_STATUS",
        "neg_unapproved_status_cache": neg.get("unapproved_status", {}).get(
            "release_cache", {}).get("installed") is False,
        "neg_threshold_changed_worker": _error(neg.get("threshold_changed_contract", {}).get(
            "worker", {}))[2] == "REJ_IDENTITY",
    }
    return checks


def worker_validate_stage(ctx: RunContext) -> dict[str, Any]:
    from bremen.ml_plugin.feature_vector import pins_from_runtime_block

    resolve = ctx.load_stage_report("resolve")
    resolved = read_json(ctx.from_store_key(resolve["outputs"]["resolved"]))
    ctx.labels = list(resolved["labels"])
    build = ctx.load_stage_report("build")
    ctx.release_id, ctx.manifest_sha256 = build["release_id"], build["manifest_sha256"]
    release = ctx.from_store_key(build["outputs"]["release_dir"])
    runtime = read_json(release / "configs" / "runtime.json")
    pins = pins_from_runtime_block(runtime["feature_vector"])
    grs_path = ctx.from_store_key(resolved["records"]["grs"])
    block = next(b for b in read_json(grs_path)["blocks"] if b["block_id"] == resolved["grs"]["block_id"])
    image = build_worker_image(ctx, expected_commit=build["results"]["source_commit"])
    work = ctx.stage_dir("worker-validate")
    extra = work / "extra"
    shutil.rmtree(extra, ignore_errors=True)
    _multi_row_fixtures(block, pins, extra)
    manifest = read_json(release / "manifest.json")
    input_reader = manifest.get("input_reader")
    if input_reader is not None:
        from bremen.release_pipeline.input_reference import stage_reference

        stage_reference(ctx.env.store, input_reader, extra / "input_reference")
    raw = run_driver(
        ctx, image=image["image_id"], platform=image["platform"], store_root=release.parent,
        grs=grs_path, extra=extra, workdir=work / "run",
        params={"mode": "validate", "release_id": build["release_id"],
                "model_id": resolved["registered_name"], "model_version": resolved["version"],
                "workflow_id": runtime["feature_vector"]["workflow_id"],
                "grs_block_id": resolved["grs"]["block_id"],
                "tolerance": resolved["output_contract"]["tolerance_effective"],
                "input_reader": input_reader is not None},
    )
    write_json(work / "L6_RAW.json", raw)
    if raw.get("release_manifest_sha256") != build["manifest_sha256"]:
        raise StageFailed("WORKER_VALIDATION_FAILED", "manifest digest differs from build")
    checks = evaluate_validation(raw, expected_sha=resolved["artifact"]["sha256"],
                                 compat=build["results"]["compatibility"])
    checks["image_probe_matches_manifest_compatibility"] = image["probe_matches_profile"] and all(
        image["probe"][k] == v for k, v in build["results"]["compatibility"].items()
        if k in image["probe"])
    input_reader_result = None
    if input_reader is not None:
        from bremen.release_pipeline.input_reference import compare_reference

        input_reader_result = compare_reference(
            raw.get("input_reader"), read_json(extra / "input_reference" / "expected.json"), input_reader)
        input_reader_result["declared"] = dict(input_reader)
        input_reader_result["error"] = (raw.get("input_reader") or {}).get("error")
        checks["input_reader_reference"] = input_reader_result["PASS"]
    cases = raw.get("grs_cases", [])
    l6 = loading_path("L6", {"cases": len(cases), "passed": sum(bool(c.get("PASS")) for c in cases),
                             "PASS": checks["grs_all_cases"]})
    l6["by_category"] = {
        cat: {"total": sum(c["category"] == cat for c in cases),
              "passed": sum(c["category"] == cat and bool(c.get("PASS")) for c in cases)}
        for cat in ("accept", "reject", "reject_identity")
    }
    diffs = [c["abs_diff"] for c in cases if c.get("abs_diff") is not None]
    l6["accept_max_abs_diff"] = max(diffs, default=None)
    l6["bitwise_equal_accept"] = sum(bool(c.get("bitwise_equal")) for c in cases if c["category"] == "accept")
    payload = {
        "loading_paths": {"L6": l6},
        "counts": {"golden": {"passed": l6["passed"], "total": l6["cases"]},
                   "checks": {"passed": sum(checks.values()), "total": len(checks)}},
        "outputs": {"l6_raw": ctx.store_key(work / "L6_RAW.json")},
        "results": {
            "image": image,
            "checks": checks,
            "install_seconds": raw.get("install", {}).get("seconds"),
            "ready_marker": raw.get("ready_marker"),
            "requirements": raw.get("requirements"),
            "worker_env": {k: v for k, v in raw.get("worker_env", {}).items() if k != "pip_list"},
            "worker_env_packages": raw.get("worker_env", {}).get("pip_list"),
            "network_probe": raw["harness"].get("network_probe"),
            "harness": raw["harness"],
            # IR-08: present only when the release declares input_reader;
            # PASS means the full H5 path matched the bound reference bitwise.
            **({"input_reader": input_reader_result} if input_reader_result is not None else {}),
        },
    }
    if not all(checks.values()):
        failing = ",".join(k for k, v in checks.items() if not v)
        raise StageFailed("WORKER_VALIDATION_FAILED", failing, payload=payload)
    return payload
