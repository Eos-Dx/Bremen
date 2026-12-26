"""upgrade-controller.sh against a scratch host tree (BREMEN_CD_UPGRADE_PREFIX); Linux tools required."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
SCRIPT = HERE / "upgrade-controller.sh"
MANAGED = ("controller.py portal_history.py portal_worker.py notify.py golden.py prepare.py "
           "deployment_metrics.py retention.py rollback_acceptance.py bremen-deploy.sh").split()

pytestmark = pytest.mark.skipif(not (shutil.which("flock") and shutil.which("sha256sum")),
                                reason="needs util-linux flock and coreutils sha256sum")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifest_lists_exactly_the_managed_files_with_current_hashes():
    lines = (HERE / "controller-files.sha256").read_text().splitlines()
    entries = dict(reversed(line.split("  ", 1)) for line in lines)
    assert sorted(entries) == sorted(MANAGED)
    for name, digest in entries.items():
        assert _sha(HERE / name) == digest, name
    assert f'MANAGED="{" ".join(MANAGED)}"' in SCRIPT.read_text()


@pytest.fixture
def host(tmp_path):
    root, state, conf = tmp_path / "opt/bremen-cd", tmp_path / "var/lib/bremen-cd", tmp_path / "etc/bremen/cd"
    for d in (root, state, conf):
        d.mkdir(parents=True)
    for name in MANAGED:
        if name != "prepare.py":
            (root / name).write_text(f"# old {name}\n")
    (conf / "config.json").write_text('{"auto_enabled": true}')
    (state / "state.json").write_text("{}")
    return tmp_path


def run(host, *args, check=True):
    env = dict(os.environ, BREMEN_CD_UPGRADE_PREFIX=str(host), TMPDIR=str(host))
    out = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)
    if check:
        assert out.returncode == 0, out.stdout + out.stderr
    return out


def pin():
    return _sha(HERE / "controller-files.sha256")


def test_upgrade_backs_up_installs_and_is_repeatable(host):
    out = run(host, "--source", str(HERE), "--manifest-sha256", pin())
    assert "UPGRADED" in out.stdout
    root = host / "opt/bremen-cd"
    for name in MANAGED:
        assert _sha(root / name) == _sha(HERE / name)
    (backup,) = (root / "backups").iterdir()
    assert (backup / "controller.py").read_text() == "# old controller.py\n"
    assert "absent prepare.py" in (backup / "PREVIOUS").read_text()
    assert (host / "etc/bremen/cd/config.json").read_text() == '{"auto_enabled": true}'  # config untouched
    assert (host / "var/lib/bremen-cd/state.json").read_text() == "{}"
    assert "ALREADY_INSTALLED" in run(host, "--source", str(HERE), "--manifest-sha256", pin()).stdout

    out = run(host, "--rollback", str(backup))
    assert "ROLLED_BACK" in out.stdout
    assert (root / "controller.py").read_text() == "# old controller.py\n"
    assert not (root / "prepare.py").exists()


def test_refuses_wrong_pin_tampered_file_running_deployment_and_transaction(host, tmp_path_factory):
    assert "Manifest checksum mismatch" in run(host, "--source", str(HERE), "--manifest-sha256", "0" * 64, check=False).stdout

    src = tmp_path_factory.mktemp("src")
    for name in MANAGED + ["controller-files.sha256"]:
        shutil.copy(HERE / name, src / name)
    (src / "golden.py").write_text("tampered\n")
    out = run(host, "--source", str(src), "--manifest-sha256", pin(), check=False)
    assert out.returncode != 0 and "checksum mismatch: golden.py" in out.stdout + out.stderr
    assert (host / "opt/bremen-cd/controller.py").read_text() == "# old controller.py\n"

    lock = host / "var/lib/bremen-cd/lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "3"])
    try:
        import time; time.sleep(0.3)
        assert "lock busy" in run(host, "--source", str(HERE), "--manifest-sha256", pin(), check=False).stdout
    finally:
        holder.wait()

    (host / "var/lib/bremen-cd/transaction.json").write_text("{}")
    assert "transaction exists" in run(host, "--source", str(HERE), "--manifest-sha256", pin(), check=False).stdout
