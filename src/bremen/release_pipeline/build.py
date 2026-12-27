"""Stage 4 — automatic release construction (``bremen.inference-release.v1``).

Builds one self-contained release directory from the resolved inputs only:

- plugin wheel from the exact committed Bremen source (``git archive``),
  ``Requires-Dist`` = the release's top-level runtime pins;
- model artifact (frozen bytes, digest-verified, never modified);
- ``configs/runtime.json`` (variant ``contract-feature-vector``; every pin
  derived from the TOC and output contract) and ``configs/output_contract.json``;
- automatically resolved dependency closure for the target (linux/amd64,
  cp313) — ``requirements/main.lock`` (``--require-hashes``) and
  ``wheelhouse/main`` — verified by an offline install + ``pip check``;
- golden cases + synthetic fixtures generated from the GRS block;
- provenance (build record, attribution, the TOC itself);
- manifest validated by ``validate_release_manifest``;
- optionally (IR-07) the reviewed research feature-extractor wheel, when the
  private store carries a build input for this exact model version
  (:data:`FEATURE_LIBRARY_INPUT_SCHEMA`): bundled with role
  ``feature_library_wheel``, declared in the manifest ``feature_library``
  block, its pinned dependencies resolved into the main lock + wheelhouse.
  Without that input the release is byte-identical to a build without this
  feature.

Reuses ``bremen.release_build`` (wheel builder, file references, manifest
contract).  No model-specific code: the same function builds any conforming
model version.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bremen.contracts.inference_release import (
    SCHEMA_ID,
    InferenceReleaseContractError,
    validate_release_manifest,
)
from bremen.ml_plugin.feature_vector import (
    CONTRACT_FEATURE_VECTOR_SCHEMA,
    WORKER_CODE_BY_REJECTION,
    pins_from_runtime_block,
)
from bremen.ml_plugin.variants import CONTRACT_FEATURE_VECTOR_VARIANT
from bremen.release_build.assemble import _file_ref
from bremen.release_build.wheel import build_plugin_wheel
from bremen.release_pipeline.context import (
    RunContext,
    read_json,
    sha256_file,
    write_json,
)
from bremen.release_pipeline.errors import StageBlocked
from bremen.release_pipeline.fixtures import build_fixtures, golden_cases
from bremen.release_pipeline.target import (
    TargetProfile,
    load_target_profile,
    lock_text,
    normalize,
    repo_root,
    resolve_closure,
    source_snapshot,
)

__all__ = [
    "FEATURE_LIBRARY_INPUT_FILENAME",
    "FEATURE_LIBRARY_INPUT_SCHEMA",
    "PLUGIN_INPUT_REQUIREMENTS",
    "RELEASE_WORKFLOW_ID",
    "TRACKING_ONLY_DISTRIBUTIONS",
    "build_stage",
    "feature_library_input_dir",
    "load_feature_library_input",
    "release_id_for",
    "release_requirements",
    "requires_feature_extractor",
]

RELEASE_WORKFLOW_ID = "xrd-research"
#: Bremen-owned input-layer dependency of the contract-feature-vector plugin
#: (staged ``input.h5`` reader).  Not a model value.
PLUGIN_INPUT_REQUIREMENTS: tuple[str, ...] = ("h5py==3.16.0",)
#: Experiment-tracking clients listed in a TOC are not part of an inference
#: runtime that loads one frozen artifact file; they are excluded and the
#: exclusion is recorded in the build record.
TRACKING_ONLY_DISTRIBUTIONS = frozenset({"mlflow", "mlflow-skinny", "mlflow-tracing"})
SNAPSHOT_PATHS = ("src", "tools/release_pipeline")

#: Optional per-model-version build input declaring the reviewed research
#: feature extractor (``<store>/feature_libraries/<release_id>/``).
FEATURE_LIBRARY_INPUT_SCHEMA = "bremen.release-feature-library-input.v1"
FEATURE_LIBRARY_INPUT_FILENAME = "feature_library.json"
_PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9.+!_-]*$")

Resolver = Callable[[TargetProfile, list[str], Path, Path], list[dict[str, Any]]]


def release_key_prefix(ctx: RunContext) -> str:
    """Object-key prefix for a NEW research release.

    When the runner configures the research catalog (``XRD_RESEARCH_CATALOG_URI``,
    ``s3://bucket/<prefix>/``) new releases are laid out under ``<prefix>releases/<release_id>/``,
    i.e. inside the catalog's own storage scope. Unset -> ``""``: the historical bucket-root
    ``releases/<release_id>/`` layout (unchanged for MRI and for every existing release)."""
    uri = ctx.env.get("XRD_RESEARCH_CATALOG_URI")
    if not uri:
        return ""
    from bremen.release_pipeline.research_catalog import _bucket_prefix

    try:
        return _bucket_prefix(uri)[1]
    except StageBlocked:  # an invalid catalog URI is refused by the sync, not by the build
        return ""


def release_id_for(name: str, version: str) -> str:
    return f"{name}-v{version}"


def release_requirements(toc: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Top-level runtime pins for the release env and the excluded ones."""
    pins: dict[str, str] = {}
    excluded: list[str] = []
    for requirement in toc["runtime"]["requirements"]:
        name = normalize(requirement.split("==", 1)[0])
        if name in TRACKING_ONLY_DISTRIBUTIONS and toc["model"]["artifact"]["loader"] in ("joblib", "mlflow.sklearn"):
            excluded.append(requirement)
            continue
        if name in pins and pins[name] != requirement:
            raise StageBlocked("RUNTIME_REQUIREMENTS_INVALID", f"duplicate pin {name}")
        pins[name] = requirement
    for requirement in PLUGIN_INPUT_REQUIREMENTS:
        name = normalize(requirement.split("==", 1)[0])
        if name in pins and pins[name].split("==", 1)[1] != requirement.split("==", 1)[1]:
            raise StageBlocked("RUNTIME_REQUIREMENTS_INVALID", f"{name} pin conflicts with plugin")
        pins.setdefault(name, requirement)
    return [pins[k] for k in sorted(pins)], excluded


def feature_library_input_dir(ctx: RunContext, release_id: str) -> Path:
    return ctx.env.store / "feature_libraries" / release_id


def load_feature_library_input(
    directory: Path, *, feature_set: str, plugin_requirements: list[str],
) -> dict[str, Any] | None:
    """Read and verify the optional feature-library build input.

    Returns ``None`` when the directory carries no input (release unchanged).
    The wheel must sit next to the declaration, match its SHA-256, and its
    filename must name the declared distribution and version.  The declared
    ``contract`` is the release's input feature contract (``feature_set``);
    the manifest carries it in the IR-07 identity form (``contract_identity``).
    """
    from packaging.utils import canonicalize_name, parse_wheel_filename

    from bremen.contracts.inference_release import (
        _IDENTITY_PATTERN,
        _VERSION_PATTERN,
        _WHEEL_FILENAME_PATTERN,
    )

    declaration = directory / FEATURE_LIBRARY_INPUT_FILENAME
    if not declaration.is_file():
        return None

    def blocked(reason: str) -> StageBlocked:
        return StageBlocked("FEATURE_LIBRARY_INVALID", reason)

    try:
        spec = read_json(declaration)
    except Exception:  # noqa: BLE001 - categorised refusal
        raise blocked("declaration unreadable") from None
    allowed = {"schema_version", "distribution", "version", "contract", "wheel_filename",
               "wheel_sha256", "requirements"}
    if not isinstance(spec, dict) or spec.get("schema_version") != FEATURE_LIBRARY_INPUT_SCHEMA:
        raise blocked("schema_version")
    if set(spec) - allowed:
        raise blocked("unsupported fields")
    wheel_filename = spec.get("wheel_filename")
    if not isinstance(wheel_filename, str) or not _WHEEL_FILENAME_PATTERN.match(wheel_filename) \
            or "/" in wheel_filename or ".." in wheel_filename:
        raise blocked("wheel_filename")
    wheel = directory / wheel_filename
    if not wheel.is_file() or sha256_file(wheel) != spec.get("wheel_sha256"):
        raise blocked("wheel missing or sha256 mismatch")
    try:
        wheel_name, wheel_version, _build, _tags = parse_wheel_filename(wheel_filename)
    except Exception:  # noqa: BLE001 - categorised refusal
        raise blocked("wheel_filename unparsable") from None
    distribution = canonicalize_name(str(spec.get("distribution") or ""))
    version = spec.get("version")
    if str(wheel_name) != distribution or str(wheel_version) != version:
        raise blocked("wheel does not name the declared distribution/version")
    if not _IDENTITY_PATTERN.match(distribution):
        raise blocked("distribution")
    if not isinstance(version, str) or not _VERSION_PATTERN.match(version):
        raise blocked("version must be MAJOR.MINOR.PATCH (release contract)")
    if spec.get("contract") != feature_set:
        raise blocked("contract differs from the release feature contract")
    from bremen.platform.research.release_env_extraction import contract_identity

    contract = contract_identity(feature_set)
    if not _IDENTITY_PATTERN.match(contract):
        raise blocked("contract is not an identity")
    requirements = spec.get("requirements", [])
    if not isinstance(requirements, list) or not all(
        isinstance(r, str) and _PIN.match(r) for r in requirements
    ):
        raise blocked("requirements must be exact '==' pins")
    pins = {normalize(r.split("==", 1)[0]): r for r in plugin_requirements}
    for requirement in requirements:
        key = normalize(requirement.split("==", 1)[0])
        if key == distribution:
            raise blocked("requirements pin the feature library itself")
        if key in pins and pins[key].split("==", 1)[1] != requirement.split("==", 1)[1]:
            raise blocked(f"{key} pin conflicts with the release runtime")
    return {
        "wheel": wheel,
        "requirements": sorted(set(requirements), key=lambda r: normalize(r.split("==", 1)[0])),
        "block": {
            "distribution": distribution,
            "version": version,
            "contract": contract,
            "wheel_filename": wheel_filename,
            "wheel_sha256": spec["wheel_sha256"],
        },
    }


def requires_feature_extractor(toc: dict[str, Any]) -> bool:
    """Whether the TOC's feature contract needs a feature extractor.

    ``features.feature_contract`` is either a hash reference to the feature
    contract the model consumes (extraction required) or the schema's
    ``{"NOT_APPLICABLE": <justification>}`` (raw/fixture features; none).
    """
    contract = toc["features"]["feature_contract"]
    return not (isinstance(contract, dict) and "NOT_APPLICABLE" in contract)


def _runtime_block(
    toc: dict[str, Any], resolved: dict[str, Any], artifact_type: str,
) -> dict[str, Any]:
    oc = resolved["output_contract"]
    q = toc["qualification"]
    return {
        "schema": CONTRACT_FEATURE_VECTOR_SCHEMA,
        "workflow_id": RELEASE_WORKFLOW_ID,
        "artifact_type": artifact_type,
        "contract_id": oc["contract_id"],
        "contract_canonical_sha256": oc["grs_canonical_sha256"],
        "registered_model": toc["model"]["registered_name"],
        "model_version": toc["model"]["version"],
        "estimator_sha256": toc["model"]["artifact"]["sha256"],
        "threshold": oc["threshold"],
        "status_label": q["status_label"],
        "scientific_status": q["scientific_status"],
        "clinical_validation": q["clinical_validation"],
        "n_features": oc["n_features"],
        "dtype": oc["dtype"],
        "feature_set": oc["feature_set"],
        "feature_ordering_sha256": oc["feature_ordering_sha256"],
        "rejection_codes": dict(WORKER_CODE_BY_REJECTION),
        "aggregation": oc["aggregation"],
        "model_method": toc["model"]["model_family"],
        "notes": [
            f"{q['status_label']}; {q['scientific_status']}; {q['clinical_validation']}",
            f"output contract {oc['contract_id']} validated before inference",
            "threshold is a read-only identity (never tuned)",
            "research/staging only; not clinical decision support; not activated",
        ],
    }


def build_stage(
    ctx: RunContext,
    *,
    resolver: Resolver = resolve_closure,
    source_root: Path | None = None,
) -> dict[str, Any]:
    resolve_report = ctx.load_stage_report("resolve")
    resolved = read_json(ctx.from_store_key(resolve_report["outputs"]["resolved"]))
    work = ctx.stage_dir("build")
    toc = read_json(ctx.from_store_key(resolved["records"]["toc"]))
    oc_path = ctx.from_store_key(resolved["records"]["output_contract"])
    grs = read_json(ctx.from_store_key(resolved["records"]["grs"]))
    block = next(b for b in grs["blocks"] if b["block_id"] == resolved["grs"]["block_id"])
    ctx.labels = list(resolved["labels"])
    name, version = resolved["registered_name"], resolved["version"]
    release_id = release_id_for(name, version)
    ctx.release_id = release_id

    # --- source snapshot + target ------------------------------------
    root = source_root or repo_root()
    snapshot = work / "source"
    source = source_snapshot(root, snapshot, SNAPSHOT_PATHS)
    profile = load_target_profile(snapshot)
    compatibility = dict(profile.compatibility)
    compatibility_block = {
        k: compatibility[k] for k in ("python_implementation", "python_version", "abi", "os", "arch")
    }
    from bremen.contracts.worker_protocol import PROTOCOL_ID

    compatibility_block["worker_protocol_version"] = PROTOCOL_ID
    compatibility_block["native_libraries"] = []

    # --- dependency closure ------------------------------------------
    requirements, excluded = release_requirements(toc)
    # Release inputs beyond the TOC are resolved automatically from the private
    # extractor registry by the TOC's feature contract (explicit per-release
    # inputs still take precedence); the loaders below verify every byte.
    from bremen.release_pipeline.release_inputs import resolve_release_inputs

    release_inputs = resolve_release_inputs(
        ctx.env.store, feature_library_input_dir(ctx, release_id),
        resolved["output_contract"]["feature_set"],
    )
    feature_library = load_feature_library_input(
        feature_library_input_dir(ctx, release_id),
        feature_set=resolved["output_contract"]["feature_set"],
        plugin_requirements=requirements,
    )
    # Portable executable release: a feature contract that needs extraction
    # is never published without its bundled, checksummed extractor.
    if feature_library is None and requires_feature_extractor(toc):
        raise StageBlocked(
            "FEATURE_LIBRARY_REQUIRED",
            "the feature contract requires a release-bound feature extractor; "
            "no feature-library build input is declared for this model version",
        )
    # IR-08 (optional): the raw input container reader and its private
    # reference, bound by SHA-256 and executed by Worker validation.
    from bremen.release_pipeline.input_reference import load_input_reader_input

    input_reader = load_input_reader_input(
        feature_library_input_dir(ctx, release_id), store=ctx.env.store,
        feature_library=feature_library["block"] if feature_library is not None else None,
        feature_set=resolved["output_contract"]["feature_set"],
    )
    # The plugin wheel's Requires-Dist stays the release's runtime pins; the
    # extractor's own pins only join the resolved main-environment closure.
    env_requirements = list(requirements)
    if feature_library is not None:
        env_requirements = sorted(
            {*requirements, *feature_library["requirements"]},
            key=lambda r: normalize(r.split("==", 1)[0]),
        )
    mirror = ctx.env.store / "wheelhouse" / profile.mirror_tag
    closure = resolver(profile, env_requirements, mirror, work / "closure")
    transitive = sorted(
        c["normalized_name"] for c in closure
        if c["normalized_name"] not in {normalize(r.split("==", 1)[0]) for r in env_requirements}
    )

    # --- release directory -------------------------------------------
    release = work / "release" / release_id
    if release.exists():
        shutil.rmtree(release)
    release.mkdir(parents=True)
    wheel = build_plugin_wheel(
        release / "plugin", source_root=snapshot / "src", requires_dist=tuple(requirements),
    )
    if feature_library is not None:
        feature_wheel = release / "feature_library" / feature_library["block"]["wheel_filename"]
        feature_wheel.parent.mkdir()
        shutil.copyfile(feature_library["wheel"], feature_wheel)
        if sha256_file(feature_wheel) != feature_library["block"]["wheel_sha256"]:
            raise StageBlocked("FEATURE_LIBRARY_INVALID", "copied wheel")
    artifact_src = ctx.from_store_key(resolved["artifact"]["store_key"])
    artifact_name = Path(resolved["artifact"]["path_in_model"]).name
    model_file = release / "model" / artifact_name
    model_file.parent.mkdir(parents=True)
    shutil.copyfile(artifact_src, model_file)
    if sha256_file(model_file) != resolved["artifact"]["sha256"]:
        raise StageBlocked("MODEL_ARTIFACT_DIGEST_MISMATCH", "copied artifact")
    configs = release / "configs"
    configs.mkdir()
    shutil.copyfile(oc_path, configs / "output_contract.json")
    artifact_type = f"{toc['model']['model_family']}.{toc['model']['artifact']['format']}"
    block_cfg = _runtime_block(toc, resolved, artifact_type)
    pins = pins_from_runtime_block(block_cfg)  # the Worker's own validation
    runtime = {
        "schema_version": "bremen.ml-plugin.runtime.v1",
        "release_id": release_id,
        "variant": CONTRACT_FEATURE_VECTOR_VARIANT,
        "workflow_id": RELEASE_WORKFLOW_ID,
        "artifact": {
            "relative_path": f"model/{artifact_name}",
            "sha256": resolved["artifact"]["sha256"],
            "model_id": name,
            "model_version": version,
        },
        "preprocessing_environment": {},
        "feature_library_backend": "",
        "status_label": toc["qualification"]["status_label"],
        "output_contract": {
            "relative_path": "configs/output_contract.json",
            "contract_id": block_cfg["contract_id"],
            "canonical_sha256": block_cfg["contract_canonical_sha256"],
        },
        "feature_vector": block_cfg,
    }
    write_json(configs / "runtime.json", runtime)
    lock = release / "requirements" / "main.lock"
    lock.parent.mkdir()
    lock.write_text(lock_text(closure), encoding="utf-8")
    wheelhouse = release / "wheelhouse" / "main"
    wheelhouse.mkdir(parents=True)
    for item in closure:
        target = wheelhouse / item["filename"]
        shutil.copyfile(mirror / item["filename"], target)
        if sha256_file(target) != item["sha256"]:
            raise StageBlocked("DEPENDENCY_CLOSURE_UNRESOLVED", f"copy hash {item['filename']}")

    # --- golden fixtures + cases -------------------------------------
    fixtures = build_fixtures(block, pins, release / "golden_tests" / "fixtures")
    cases = golden_cases(block, pins, WORKER_CODE_BY_REJECTION)
    for case in cases:
        relative = f"golden_tests/fixtures/{case['fixture']}"
        case["fixture_release_path"] = relative
        case["fixture_sha256"] = sha256_file(release / relative)
    write_json(release / "golden_tests" / "cases.json", {
        "schema_version": "bremen.golden-cases.v1",
        "release_id": release_id,
        "grs_block_id": block["block_id"],
        "grs_block_sha256": block["block_sha256"],
        "probability_abs_tolerance": resolved["output_contract"]["tolerance_effective"],
        "synthetic_only": True,
        "cases": cases,
    })

    # --- provenance --------------------------------------------------
    prov = release / "provenance"
    prov.mkdir()
    (prov / "training_output_contract.json").write_bytes(
        ctx.from_store_key(resolved["records"]["toc"]).read_bytes()
    )
    q = toc["qualification"]
    write_json(prov / "attribution.json", {
        "schema_version": "bremen.release-attribution-record.v1",
        "release_id": release_id,
        "status_label": q["status_label"],
        "scientific_status": q["scientific_status"],
        "clinical_validation": q["clinical_validation"],
        "labels": list(resolved["labels"]),
        "caveats": list(resolved["labels"][3:]),
        "permitted_contexts": q["permitted_contexts"],
        "forbidden_contexts": q["forbidden_contexts"],
        "authorizations": q["authorizations"],
        "mlflow": {
            "registered_model": name, "version": version, "model_uri": resolved["model_uri"],
            "training_run_id": toc["training_run"]["run_id"],
            "tracking": f"{toc['training_run']['tracking_scope']} (not reachable from this release)",
        },
        "estimator_sha256": resolved["artifact"]["sha256"],
        "contract_id": block_cfg["contract_id"],
        "contract_canonical_sha256": block_cfg["contract_canonical_sha256"],
        "threshold": {"value": block_cfg["threshold"], "access": "READ_ONLY_IDENTITY"},
        "grs": {"block_id": block["block_id"], "block_sha256": block["block_sha256"]},
        "training_output_contract": {
            "source": resolved["toc"]["source"], "sha256": resolved["toc"]["sha256_file_bytes"],
            "generated_mode": resolved["toc"]["generated_mode"],
        },
        "clinical_use": "NOT_AUTHORIZED",
        "activation": "NOT_ACTIVATED",
    })
    build_record = {
        "schema_version": "bremen.release-build.v1",
        "release_id": release_id,
        "variant": CONTRACT_FEATURE_VECTOR_VARIANT,
        "built_by": "bremen.release_pipeline.build",
        "pipeline_run_id": ctx.run_id,
        "runner_id": ctx.env.get("XRD_RUNNER_ID"),
        "workflow_run_id": ctx.env.get("XRD_WORKFLOW_RUN_ID"),
        "input_model_uri": resolved["model_uri"],
        "source": source,
        "target": {"base_image": profile.base_image, "platform": profile.platform,
                   "profile_sha256": profile.sha256, "compatibility": compatibility},
        "plugin_wheel_sha256": wheel.sha256,
        "plugin_requires_dist": requirements,
        "excluded_tracking_requirements": excluded,
        "toc_runtime": toc["runtime"],
        "dependency_closure": [
            {k: c[k] for k in ("name", "version", "filename", "sha256", "requested")}
            for c in closure
        ],
        "transitive_added_automatically": transitive,
        "artifact_sha256": resolved["artifact"]["sha256"],
        "artifact_filename": artifact_name,
        "main_lock_sha256": sha256_file(lock),
        "hash_locked_main": True,
        "toc_sha256": resolved["toc"]["sha256_file_bytes"],
    }
    if feature_library is not None:
        build_record["feature_library"] = {
            **feature_library["block"],
            "requirements": feature_library["requirements"],
        }
    if input_reader is not None:
        build_record["input_reader"] = dict(input_reader)
    build_record["release_inputs"] = release_inputs
    write_json(prov / "build.json", build_record)

    # --- manifest ----------------------------------------------------
    rid = release_id
    key_prefix = release_key_prefix(ctx)
    files = [
        _file_ref(role="plugin_wheel", relative_path=f"plugin/{wheel.path.name}",
                  release_id=rid, key_prefix=key_prefix, path=wheel.path),
        *([_file_ref(role="feature_library_wheel",
                     relative_path=f"feature_library/{feature_wheel.name}",
                     release_id=rid, key_prefix=key_prefix, path=feature_wheel)] if feature_library is not None else []),
        _file_ref(role="model_artifact", relative_path=f"model/{artifact_name}",
                  release_id=rid, key_prefix=key_prefix, path=model_file),
        _file_ref(role="config", relative_path="configs/runtime.json",
                  release_id=rid, key_prefix=key_prefix, path=configs / "runtime.json"),
        _file_ref(role="config", relative_path="configs/output_contract.json",
                  release_id=rid, key_prefix=key_prefix, path=configs / "output_contract.json"),
        _file_ref(role="requirements_lock", relative_path="requirements/main.lock",
                  release_id=rid, key_prefix=key_prefix, path=lock),
    ]
    for record in ("build.json", "attribution.json", "training_output_contract.json"):
        files.append(_file_ref(role="provenance", relative_path=f"provenance/{record}",
                               release_id=rid, key_prefix=key_prefix, path=prov / record))
    for item in closure:
        files.append(_file_ref(role="dependency_wheel",
                               relative_path=f"wheelhouse/main/{item['filename']}",
                               release_id=rid, key_prefix=key_prefix, path=wheelhouse / item["filename"]))
    golden_refs = [_file_ref(role="golden_cases", relative_path="golden_tests/cases.json",
                             release_id=rid, key_prefix=key_prefix, path=release / "golden_tests" / "cases.json")]
    for item in fixtures:
        relative = f"golden_tests/fixtures/{item['fixture']}"
        golden_refs.append(_file_ref(role="golden_fixture", relative_path=relative,
                                     release_id=rid, key_prefix=key_prefix, path=release / relative))
    manifest = {
        "schema_version": SCHEMA_ID,
        "release_id": rid,
        "model": {
            "model_id": name,
            "model_version": version,
            "workflow_id": RELEASE_WORKFLOW_ID,
            "artifact_identity": f"sha256:{resolved['artifact']['sha256']}",
        },
        "compatibility": compatibility_block,
        "entrypoint": {"module": "bremen.ml_plugin.entrypoint", "callable": "main"},
        "files": files,
        "environments": {"main": {
            "requirements_lock_sha256": sha256_file(lock),
            "python_version": compatibility_block["python_version"],
        }},
        "scientific_metadata": {
            "preprocessing_release": toc["preprocessing"]["release"],
            "artifact_checksum": resolved["artifact"]["sha256"],
            "threshold_source": f"{block_cfg['contract_id']}:threshold.value (READ_ONLY_IDENTITY)",
            "feature_order_hash": toc["features"]["ordering"]["sha256"],
            "config_hash": block_cfg["contract_canonical_sha256"],
        },
        "golden_tests": golden_refs,
        "build": {
            "source_repository": "bremen (local private runner checkout)",
            "commit": source["commit"],
            "build_id": f"{ctx.run_id}-{source['commit'][:12]}"[:128],
            "provenance_reference": "provenance/build.json",
        },
    }
    if feature_library is not None:
        manifest["feature_library"] = dict(feature_library["block"])
    if input_reader is not None:
        manifest["input_reader"] = dict(input_reader)
    try:
        validate_release_manifest(manifest)
    except InferenceReleaseContractError as exc:
        raise StageBlocked("MANIFEST_INVALID", str(exc)) from None
    manifest_sha = write_json(release / "manifest.json", manifest)
    ctx.manifest_sha256 = manifest_sha
    if sha256_file(release / "manifest.json") != manifest_sha:  # pragma: no cover
        raise StageBlocked("MANIFEST_INVALID", "manifest bytes")

    shutil.rmtree(snapshot, ignore_errors=True)
    summary = {
        "release_id": rid,
        "manifest_sha256": manifest_sha,
        "plugin_wheel_sha256": wheel.sha256,
        "artifact_sha256": resolved["artifact"]["sha256"],
        "compatibility": compatibility_block,
        "requirements": requirements,
        "excluded_tracking_requirements": excluded,
        "closure_size": len(closure),
        "transitive_added_automatically": transitive,
        "closure_verification": "offline --require-hashes install + pip check in the target "
                                "interpreter: worker-validate stage (ReleaseCache)",
        "golden_cases": len(cases),
        "golden_fixtures_fidelity": f"{sum(f['fidelity'] for f in fixtures)}/{len(fixtures)}",
        "file_count": len(files) + len(golden_refs) + 1,
        "source_commit": source["commit"],
        "worktree_clean_for_snapshot_paths": source["worktree_clean_for_snapshot_paths"],
        "base_image": profile.base_image,
        "target_profile_sha256": profile.sha256,
    }
    if feature_library is not None:
        summary["feature_library"] = dict(feature_library["block"])
    if input_reader is not None:
        summary["input_reader"] = dict(input_reader)
    summary["release_inputs"] = {k: v for k, v in release_inputs.items() if k != "files"}
    write_json(work / "BUILD_SUMMARY.json", summary)
    return {
        "release_id": rid,
        "manifest_sha256": manifest_sha,
        "outputs": {
            "release_dir": ctx.store_key(release),
            "build_summary": ctx.store_key(work / "BUILD_SUMMARY.json"),
        },
        "results": summary,
        "counts": {"golden_cases": len(cases), "closure_wheels": len(closure)},
    }
