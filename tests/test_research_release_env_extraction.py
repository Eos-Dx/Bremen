"""Release-bound research feature extraction (portable executable release).

Synthetic only: a throwaway extractor package (synthetic contract id, values
derived from frame bytes, no scientific mathematics) is built into a wheel in
the test, bundled by the release builder, installed into a real release main
environment with the release cache's own installer, and run through feature
preparation inside that environment.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from bremen.contracts.inference_release import validate_release_manifest
from bremen.ml_plugin.entrypoint import execute_operation
from bremen.platform.models.release_cache import InstalledRelease, ReleaseCache
from bremen.platform.research import api_v1
from bremen.platform.research import feature_extractors as fx
from bremen.platform.research import release_env_extraction as rex
from bremen.platform.research.feature_preparation import (
    STATUS_OK,
    prepare_research_features,
    write_worker_input,
)
from bremen.platform.sources.xrd_session_inventory import build_measurement_inventory
from bremen.release_pipeline import build as build_mod
from bremen.release_pipeline import cli, resolve
from bremen.release_pipeline.context import read_json
from tests import test_release_pipeline as trp
from tests.synthetic_xrd_session import standard_sessions, write_container
from tests.test_release_pipeline import pipeline  # noqa: F401 - fixture

REPO = Path(__file__).resolve().parents[1]
KEY = "A"
DIST, DIST_VERSION = "syn-fx", "1.0.0"

EXTRACTOR_SOURCE = '''
import hashlib, os, sys, time
_HERE = os.path.dirname(os.path.abspath(__file__))
N = {n}


def _mode():
    try:
        with open(os.path.join(_HERE, "mode")) as f:
            return f.read().strip()
    except OSError:
        return ""


class SyntheticExtractor:
    contract_id = {contract!r}
    extractor_id = "synthetic-release-extractor"
    version = "1.0.0"

    def lineage(self):
        return {{"preprocessing": "synthetic", "rules": {{"roles": ["TISSUE_SAMPLE"]}}}}

    def requirements(self):
        return {{"requires_poni": True, "n_features": N}}

    def geometry_family_from_poni(self, text):
        return "family-a" if "Distance" in text else None

    def extract(self, m):
        mode = _mode()
        if mode == "sleep":
            time.sleep(30)
        if mode == "crash":
            os._exit(3)
        print("noise on stdout must not corrupt the protocol")
        digest = hashlib.sha256(m["frame_bytes"]).digest()
        values = [((digest[i % 32] + i) % 97) / 97.0 for i in range(N)]
        valid = [True] * N
        values[-1] = float("nan") if m["role"] == "never" else values[-1]
        return {{"status": "OK", "values": values, "valid": valid, "qc": {{"python": sys.version_info[:2]}},
                "provenance": {{"prefix": sys.prefix}}, "reasons": []}}


def extractor():
    return SyntheticExtractor()
'''


def _record_line(name: str, data: bytes) -> list[str]:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return [name, f"sha256={digest}", str(len(data))]


def build_extractor_wheel(directory: Path, *, contract: str, n: int, version: str = DIST_VERSION) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    dist_info = f"syn_fx-{version}.dist-info"
    files = {
        "syn_fx/__init__.py": EXTRACTOR_SOURCE.format(n=n, contract=contract).encode(),
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {DIST}\nVersion: {version}\n".encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist_info}/entry_points.txt": b"[xrd.feature_extractors]\nsynthetic = syn_fx:extractor\n",
    }
    rows = [_record_line(k, v) for k, v in files.items()] + [[f"{dist_info}/RECORD", "", ""]]
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    files[f"{dist_info}/RECORD"] = buffer.getvalue().encode()
    path = directory / f"syn_fx-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_extractor(pipeline):  # noqa: F811
    """Make model A's feature contract one that needs extraction."""
    m = pipeline["models"][KEY]
    toc = dict(m["toc"])
    toc["features"] = dict(toc["features"], feature_contract={
        "form": "file_bytes", "name": "feature_contract.json", "sha256": "1" * 64})
    data = json.dumps(toc, indent=1, sort_keys=True).encode()
    d = pipeline["binding_root"] / m["spec"]["name"] / m["spec"]["version"]
    (d / "training_output_contract.json").write_bytes(data)
    return m


def _declare_input(pipeline, *, version: str = DIST_VERSION, tamper: bool = False,  # noqa: F811
                   requirements=("numpy==2.5.4",)) -> Path:
    m = pipeline["models"][KEY]
    rid = build_mod.release_id_for(m["spec"]["name"], m["spec"]["version"])
    directory = pipeline["tmp"] / "store" / "feature_libraries" / rid
    feature_set = m["toc"]["features"]["feature_set"]
    wheel = build_extractor_wheel(directory, contract=feature_set, n=m["spec"]["n"], version=version)
    (directory / build_mod.FEATURE_LIBRARY_INPUT_FILENAME).write_text(json.dumps({
        "schema_version": build_mod.FEATURE_LIBRARY_INPUT_SCHEMA,
        "distribution": DIST, "version": version, "contract": feature_set,
        "wheel_filename": wheel.name, "wheel_sha256": "0" * 64 if tamper else _sha(wheel),
        "requirements": list(requirements),
    }))
    return wheel


def _build(pipeline, run_id: str) -> tuple[int, object]:  # noqa: F811
    m = pipeline["models"][KEY]
    uri = f"models:/{m['spec']['name']}/{m['spec']['version']}"
    ctx = trp._ctx(run_id, uri)
    assert cli.run_stage(ctx, "resolve", lambda: resolve.resolve_stage(
        ctx, model_uri=uri, binding_root=str(pipeline["binding_root"]))) == 0
    return cli.run_stage(ctx, "build", lambda: build_mod.build_stage(ctx)), ctx


def _release(ctx) -> Path:
    return ctx.from_store_key(ctx.load_stage_report("build")["outputs"]["release_dir"])


def _blocked_code(ctx) -> str:
    report = ctx.load_stage_report("build", require_success=False)
    return json.dumps(report)


# --- builder ----------------------------------------------------------------


def test_release_without_extractor_need_has_no_feature_library(pipeline):  # noqa: F811
    code, ctx = _build(pipeline, "run-plain")
    assert code == 0
    release = _release(ctx)
    manifest = read_json(release / "manifest.json")
    assert "feature_library" not in manifest
    assert not any(f["role"] == "feature_library_wheel" for f in manifest["files"])
    assert not (release / "feature_library").exists()
    assert "feature_library" not in read_json(release / "provenance" / "build.json")
    assert read_json(release / "configs" / "runtime.json")["feature_library_backend"] == ""


def test_extractor_contract_without_bundled_extractor_is_refused(pipeline):  # noqa: F811
    _require_extractor(pipeline)
    code, ctx = _build(pipeline, "run-missing")
    assert code == 2
    assert "FEATURE_LIBRARY_REQUIRED" in _blocked_code(ctx)


@pytest.mark.parametrize("kwargs", [{"tamper": True}, {"version": "0.2.0rc1"},
                                    {"requirements": ["numpy>=2"]}])
def test_invalid_feature_library_input_is_refused(pipeline, kwargs):  # noqa: F811
    _require_extractor(pipeline)
    _declare_input(pipeline, **kwargs)
    code, ctx = _build(pipeline, "run-invalid")
    assert code == 2
    assert "FEATURE_LIBRARY_INVALID" in _blocked_code(ctx)


def test_builder_bundles_and_declares_the_extractor(pipeline):  # noqa: F811
    _require_extractor(pipeline)
    wheel = _declare_input(pipeline)
    code, ctx = _build(pipeline, "run-fl")
    assert code == 0
    release = _release(ctx)
    manifest = read_json(release / "manifest.json")
    validated = validate_release_manifest(manifest).feature_library
    assert validated is not None
    assert manifest["feature_library"] == {
        "distribution": DIST, "version": DIST_VERSION, "contract": "syn.f32-1",
        "wheel_filename": wheel.name, "wheel_sha256": _sha(wheel)}
    ref = next(f for f in manifest["files"] if f["role"] == "feature_library_wheel")
    assert ref["relative_path"] == f"feature_library/{wheel.name}" and ref["sha256"] == _sha(wheel)
    assert _sha(release / ref["relative_path"]) == _sha(wheel)
    # the extractor's pins join the hash-locked main closure, not the plugin's Requires-Dist
    build = read_json(release / "provenance" / "build.json")
    assert build["feature_library"]["requirements"] == ["numpy==2.5.4"]
    assert "numpy==2.5.4 --hash=sha256:" in (release / "requirements" / "main.lock").read_text()
    runtime = read_json(release / "configs" / "runtime.json")
    assert runtime["variant"] == "contract-feature-vector"
    assert runtime["feature_library_backend"] == ""


# --- release environment ------------------------------------------------------


@pytest.fixture()
def built(pipeline, tmp_path):  # noqa: F811
    _require_extractor(pipeline)
    _declare_input(pipeline)
    code, ctx = _build(pipeline, "run-env")
    assert code == 0
    release = _release(ctx)
    manifest = read_json(release / "manifest.json")
    # Real release main environment, created and populated by the release
    # cache's own installer (venv + offline ``pip install --no-deps`` of the
    # bundled wheel), exactly as ``_install_environments`` does.
    cache = ReleaseCache(str(tmp_path / "cache"), catalog_uri="s3://bucket/catalog")
    python = cache._create_environment(str(tmp_path / "cache" / "env"))
    ref = next(f for f in manifest["files"] if f["role"] == "feature_library_wheel")
    cache._pip_install_wheel(python, str(release / ref["relative_path"]))
    installed = InstalledRelease(
        release_id=manifest["release_id"], model_id=manifest["model"]["model_id"],
        manifest_sha256=_sha(release / "manifest.json"), release_dir=str(release),
        main_python=python, manifest=manifest)
    site = next(Path(tmp_path / "cache" / "env").glob("lib/python*/site-packages"))
    yield {"installed": installed, "release": release, "site": site, "pipeline": pipeline,
           "runtime": read_json(release / "configs" / "runtime.json")}
    rex.reset_for_tests()


@pytest.fixture()
def inventory(tmp_path):
    return build_measurement_inventory(write_container(tmp_path / "c.h5", standard_sessions()))


def test_extraction_runs_in_the_release_environment(built, inventory):
    fv = built["runtime"]["feature_vector"]
    with rex.ReleaseEnvExtractors(built["installed"]) as records:
        prep = prepare_research_features(inventory, fv, extractor_records=records)
    assert prep.status == STATUS_OK, prep.reasons
    identity = prep.provenance["extractor"]
    assert identity["contract_id"] == fv["feature_set"]
    assert identity["extractor_id"] == "synthetic-release-extractor" and identity["version"] == "1.0.0"
    assert identity["entry_point"] == f"release:{DIST}=={DIST_VERSION}:synthetic"
    lineage = {"preprocessing": "synthetic", "rules": {"roles": ["TISSUE_SAMPLE"]}}
    assert identity["lineage_sha256"] == fx.canonical_sha256(lineage)
    ok = [u for u in prep.units if u.status == STATUS_OK]
    assert ok and all(len(row) == fv["n_features"] for u in ok for row in u.rows)
    prefix = Path(ok[0].measurements[0].provenance["prefix"]).resolve()
    assert prefix == Path(built["installed"].main_python).parent.parent.resolve()
    assert prefix != Path(sys.prefix).resolve()

    # The unchanged contract-feature-vector Worker path scores the rows.
    job = built["release"].parent / "job"
    job.mkdir()
    write_worker_input(ok[0], str(job / "input.h5"), feature_vector=fv)
    m = built["pipeline"]["models"][KEY]
    result = execute_operation(trp._worker_request(built["release"], m["spec"]["name"]),
                               release_dir=str(built["release"]), job_dir=str(job))
    assert result.status == "ok", result.error
    assert len(result.payload["result"]["measurement_scores"]) == len(ok[0].rows)


def test_image_installed_extractor_is_never_used_for_a_release(built):
    class ImageExtractor:
        contract_id = built["runtime"]["feature_vector"]["feature_set"]
        extractor_id, version = "image", "9.9.9"

    records = list(rex.ReleaseEnvExtractors(built["installed"]))
    assert [r.entry_point for r in records] == [f"release:{DIST}=={DIST_VERSION}:synthetic"]
    assert ImageExtractor.extractor_id not in {getattr(r.extractor, "extractor_id", None) for r in records}


def test_mismatched_wheel_sha_is_refused(built):
    installed = built["installed"]
    ref = next(f for f in installed.manifest["files"] if f["role"] == "feature_library_wheel")
    path = Path(installed.release_dir) / ref["relative_path"]
    path.write_bytes(path.read_bytes() + b"\0")
    records = tuple(rex.ReleaseEnvExtractors(installed))
    assert [r.problem for r in records] == [rex.PROBLEM_BINDING]
    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor(built["runtime"]["feature_vector"]["feature_set"], records=records)
    assert exc.value.category == fx.FEATURE_EXTRACTOR_UNAVAILABLE


def test_extractor_missing_from_release_env_is_unavailable(built, inventory):
    shutil.rmtree(built["site"] / f"syn_fx-{DIST_VERSION}.dist-info")
    with rex.ReleaseEnvExtractors(built["installed"]) as records:
        prep = prepare_research_features(inventory, built["runtime"]["feature_vector"],
                                         extractor_records=records)
    assert prep.status == fx.FEATURE_EXTRACTOR_UNAVAILABLE


@pytest.mark.parametrize("mode", ["sleep", "crash"])
def test_subprocess_timeout_or_crash_is_extractor_error(built, inventory, mode):
    (built["site"] / "syn_fx" / "mode").write_text(mode)
    with rex.ReleaseEnvExtractors(built["installed"], timeout_seconds=2) as records:
        records.records()  # discovery is not affected by the extraction mode
        prep = prepare_research_features(inventory, built["runtime"]["feature_vector"],
                                         extractor_records=records)
    measurements = [m for u in prep.units for m in u.measurements]
    assert measurements and all(m.status != STATUS_OK for m in measurements)
    assert {m.reasons[0] for m in measurements if m.reasons} <= {"extractor_error", "unit_not_evaluable"}
    assert any(m.reasons == ("extractor_error",) for m in measurements)


# --- API hook wiring ----------------------------------------------------------


class _Cache:
    def __init__(self, installed):
        self.installed, self.installs = installed, 0

    def install(self, entry):
        self.installs += 1
        return self.installed


class _Catalog:
    def __init__(self, installed):
        self.cache = _Cache(installed)

    def release_cache(self):
        return self.cache


def _contract(manifest, digest):
    return api_v1.ReleaseContract("AVAILABLE", (), digest, {"feature_set": "x"}, manifest)


def test_hook_uses_release_env_when_feature_library_declared(built):
    api_v1.set_hooks_for_tests(None)
    installed = built["installed"]
    catalog = _Catalog(installed)
    records = api_v1.extractor_records_for(catalog, object(), _contract(installed.manifest,
                                                                         installed.manifest_sha256))
    assert isinstance(records, rex.ReleaseEnvExtractors) and catalog.cache.installs == 1
    # a different digest than the verified contract is refused
    other = api_v1.extractor_records_for(catalog, object(), _contract(installed.manifest, "f" * 64))
    assert [r.problem for r in other] == [rex.PROBLEM_UNAVAILABLE]


def test_release_without_feature_library_gets_no_image_extractor(monkeypatch):
    api_v1.set_hooks_for_tests(None)
    monkeypatch.setattr(fx, "_default_entry_points", lambda: pytest.fail("image entry points used"))
    records = api_v1.extractor_records_for(_Catalog(None), object(), _contract({"files": []}, "a" * 64))
    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor("x", records=records)
    assert exc.value.category == fx.FEATURE_EXTRACTOR_UNAVAILABLE


def test_explicit_hook_records_are_used_as_given():
    sentinel = (fx.ExtractorRecord(entry_point="given", problem="x"),)
    api_v1.set_hooks_for_tests(api_v1.Hooks(extractor_records=sentinel))
    try:
        assert api_v1.extractor_records_for(_Catalog(None), object(), _contract({}, None)) is sentinel
    finally:
        api_v1.set_hooks_for_tests(None)


# --- contracts unchanged ------------------------------------------------------


def test_no_new_runtime_kind_and_validator_unchanged():
    from bremen.contracts import inference_release as ir
    from bremen.ml_plugin import variants

    assert ir._VERSION_PATTERN.pattern == r"^[0-9]+\.[0-9]+\.[0-9]+$"
    assert "release_env" not in json.dumps(sorted(vars(variants)))
