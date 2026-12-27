"""MLflow basic-auth credentials file: only MLflow client subprocesses receive it."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from bremen.release_pipeline import resolve, scoring
from bremen.release_pipeline.errors import REASON_CODES, StageBlocked
from bremen.release_pipeline.mlflow_credentials import mlflow_client_env

GOOD = "[mlflow]\nmlflow_tracking_username = svc\nmlflow_tracking_password = s3cr3t-value\n"


def _cred(tmp_path: Path, text: str = GOOD, mode: int = 0o600) -> Path:
    p = tmp_path / "svc.credentials"
    p.write_text(text)
    p.chmod(mode)
    return p


class _Env:
    def __init__(self, values):
        self.values = values

    def get(self, name):
        return self.values.get(name, "")

    def require(self, *names):
        assert all(self.values.get(n) for n in names)


def _ctx(tmp_path, cred: Path | None):
    values = {"XRD_MLFLOW_URI": "http://127.0.0.1:5051", "XRD_MLFLOW_PYTHON": "/py-mlflow",
              "XRD_ONNX_PYTHON": "/py-onnx"}
    if cred:
        values["XRD_MLFLOW_CREDENTIALS_FILE"] = str(cred)
    stage = tmp_path / "stage"
    stage.mkdir(exist_ok=True)
    return SimpleNamespace(env=_Env(values), stage_dir=lambda _n: stage)


def _capture(monkeypatch, module):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw["env"]
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    return seen


def test_reason_code_registered():
    assert "MLFLOW_CREDENTIALS_INVALID" in REASON_CODES


def test_unset_means_unauthenticated():
    assert mlflow_client_env("") == {}


def test_valid_file(tmp_path):
    assert mlflow_client_env(str(_cred(tmp_path))) == {
        "MLFLOW_TRACKING_USERNAME": "svc", "MLFLOW_TRACKING_PASSWORD": "s3cr3t-value"}


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_group_or_world_access_refused(tmp_path, mode):
    with pytest.raises(StageBlocked) as e:
        mlflow_client_env(str(_cred(tmp_path, mode=mode)))
    assert e.value.reason_code == "MLFLOW_CREDENTIALS_INVALID"


def test_symlink_relative_missing_malformed_refused(tmp_path):
    real = _cred(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    for bad in (str(link), "relative/file", str(tmp_path / "missing")):
        with pytest.raises(StageBlocked):
            mlflow_client_env(bad)
    with pytest.raises(StageBlocked):
        mlflow_client_env(str(_cred(tmp_path, text="[mlflow]\nmlflow_tracking_username = svc\n")))


def test_error_never_contains_secret(tmp_path):
    p = _cred(tmp_path, text="[mlflow]\nmlflow_tracking_username = svc\nmlflow_tracking_password =\n")
    with pytest.raises(StageBlocked) as e:
        mlflow_client_env(str(p))
    assert "s3cr3t" not in str(e.value)


def test_scoring_mlflow_harness_gets_credentials_onnx_does_not(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, _cred(tmp_path))
    seen = _capture(monkeypatch, scoring)
    scoring.run_standalone(ctx, "XRD_MLFLOW_PYTHON", "grs_runner.py", [])
    assert seen["env"]["MLFLOW_TRACKING_USERNAME"] == "svc"
    scoring.run_standalone(ctx, "XRD_ONNX_PYTHON", "onnx_export.py", [])
    assert "MLFLOW_TRACKING_PASSWORD" not in seen["env"]
    assert "MLFLOW_TRACKING_USERNAME" not in seen["env"]
    assert all("XRD_MLFLOW_CREDENTIALS_FILE" not in k for k in seen["env"])


def test_scoring_without_file_unchanged(tmp_path, monkeypatch):
    seen = _capture(monkeypatch, scoring)
    scoring.run_standalone(_ctx(tmp_path, None), "XRD_MLFLOW_PYTHON", "grs_runner.py", [])
    assert "MLFLOW_TRACKING_PASSWORD" not in seen["env"]


def test_resolve_mlflow_read_gets_credentials(tmp_path, monkeypatch):
    seen = _capture(monkeypatch, resolve)
    dest = tmp_path / "dest"
    dest.mkdir()
    resolve._mlflow_read(_ctx(tmp_path, _cred(tmp_path)), "m", "1", dest)
    assert seen["env"]["MLFLOW_TRACKING_PASSWORD"] == "s3cr3t-value"
    assert "s3cr3t-value" not in " ".join(map(str, seen["argv"]))


def test_mlflow_read_reports_only_the_provenance_run_tag(tmp_path, monkeypatch, capsys):
    """The standalone reader passes the run's xrd.provenance_class to resolve, and nothing else from the run."""
    import importlib.util
    import json
    import sys
    import types

    class Exc(Exception):
        pass

    mv = types.SimpleNamespace(name="m", version="1", status="READY", run_id="r" * 32, tags={},
                               aliases=[], source="models:/m-1")
    run = types.SimpleNamespace(data=types.SimpleNamespace(
        tags={"xrd.provenance_class": "SYNTHETIC", "mlflow.user": "someone"}))

    class Client:
        def __init__(self, tracking_uri=None):
            pass

        def get_model_version(self, name, version):
            return mv

        def get_run(self, run_id):
            assert run_id == mv.run_id
            return run

        def list_artifacts(self, run_id, path):
            return []

    mlflow = types.ModuleType("mlflow")
    mlflow.__version__ = "stub"
    mlflow.set_tracking_uri = lambda uri: None
    mlflow.artifacts = types.SimpleNamespace(download_artifacts=lambda **kw: kw["dst_path"])
    exceptions = types.ModuleType("mlflow.exceptions")
    exceptions.MlflowException = Exc
    tracking = types.ModuleType("mlflow.tracking")
    tracking.MlflowClient = Client
    for name, mod in (("mlflow", mlflow), ("mlflow.exceptions", exceptions), ("mlflow.tracking", tracking)):
        monkeypatch.setitem(sys.modules, name, mod)
    path = Path(resolve.__file__).with_name("standalone") / "mlflow_read.py"
    spec = importlib.util.spec_from_file_location("xrd_mlflow_read_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main("http://127.0.0.1:1", "m", "1", str(tmp_path)) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["run_tags"] == {"xrd.provenance_class": "SYNTHETIC"}
