"""Candidate builder. Execute only trusted reviewed source in a disposable build host.

Deliberately does NOT invent a Bremen runtime manifest or catalog entry.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from email.parser import BytesParser
from pathlib import Path

from .bundle import DESCRIPTOR, digest, fail, jsonbytes, verify

PIN = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.!+-]*)(?:\s+(?:--hash=sha256:[0-9a-f]{64}\s*)+)?\Z"
)


def normalized(s):
    return re.sub(r"[-_.]+", "-", s).lower()


def pins(path):
    """Explicit one-line pins, optional hashes; no indexes, VCS, URLs, markers."""
    result = {}
    lines = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = PIN.fullmatch(line)
        if not m:
            fail("REQUIRE_EXACT_ONE_LINE_PINS: " + path.name)
        n, v = m.groups()
        n = normalized(n)
        if n in result:
            fail("DUPLICATE_PIN: " + n)
        result[n] = v
        lines.append(line)
    if any("--hash=" in line for line in lines) and not all(
        "--hash=" in line for line in lines
    ):
        fail("MIXED_HASHED_AND_UNHASHED_REQUIREMENTS")
    return result, lines


def wheel_metadata(path):
    with zipfile.ZipFile(path) as z:
        n = [i for i in z.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", i)]
        if len(n) != 1 or z.getinfo(n[0]).file_size > 2 * 1024**2:
            fail("BAD_WHEEL_METADATA")
        meta = BytesParser().parsebytes(z.read(n[0]))
        return normalized(meta["Name"]), meta["Version"]


def clean_env():
    # Avoid inherited AWS/GitHub credentials and arbitrary Python paths.
    allow = {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "SYSTEMROOT",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
    return {
        **{k: v for k, v in os.environ.items() if k in allow},
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "PYTHONNOUSERSITE": "1",
    }


def run(*args, cwd=None):
    subprocess.run(list(map(str, args)), cwd=cwd, env=clean_env(), check=True)


def lock_dir(requirements, wheels, lock, vendor=None):
    wanted, lines = pins(requirements)
    wheels.mkdir(parents=True)
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lines:
        sanitized = lock.parent / (lock.name + ".input")
        sanitized.write_text("\n".join(lines) + "\n")
        try:
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--only-binary=:all:",
                "--no-deps",
                "--dest",
                wheels,
                "-r",
                sanitized,
            ]
            if vendor:
                cmd.extend(["--no-index", "--find-links", vendor])
            run(*cmd)
        finally:
            sanitized.unlink(missing_ok=True)
    found = {}
    for p in sorted(wheels.glob("*.whl")):
        n, v = wheel_metadata(p)
        if n in found or n not in wanted or v != wanted[n]:
            fail("UNEXPECTED_WHEEL: " + p.name)
        found[n] = (v, digest(p))
    if set(found) != set(wanted):
        fail("INCOMPLETE_WHEELHOUSE")
    lock.write_text(
        "".join(f"{n}=={v} --hash=sha256:{h}\n" for n, (v, h) in sorted(found.items()))
    )


def install(env, wheels, lock, plugin=None):
    venv.EnvBuilder(with_pip=True).create(env)
    py = env / "bin/python"
    if lock.stat().st_size:
        run(
            py,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--only-binary=:all:",
            "--require-hashes",
            "--find-links",
            wheels,
            "-r",
            lock,
        )
    if plugin:
        plugin_lock = env / "plugin.lock"
        plugin_lock.write_text(f"{plugin.as_uri()} --hash=sha256:{digest(plugin)}\n")
        run(
            py,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--only-binary=:all:",
            "--no-deps",
            "--require-hashes",
            "-r",
            plugin_lock,
        )
    run(py, "-m", "pip", "check")
    return py


def target_check():
    if (
        sys.version_info[:2] != (3, 13)
        or sys.implementation.name != "cpython"
        or platform.system() != "Linux"
        or platform.machine() not in ("x86_64", "AMD64")
    ):
        fail(
            "WRONG_BUILD_TARGET: use the matching Bremen Linux amd64 CPython 3.13 image"
        )


def build_candidate(bundle, output, sha, *, _test_host=False):
    if not _test_host:
        target_check()
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        fail("OUTPUT_EXISTS")
    with tempfile.TemporaryDirectory(prefix="bremen-build-", dir=output.parent) as td:
        root = Path(td)
        src = root / "source"
        src.mkdir()
        info = verify(bundle, src, sha)
        d = json.loads((src / DESCRIPTOR).read_bytes())
        project = src / d["project_dir"]
        out = root / "candidate"
        out.mkdir()
        plugins = out / "plugin"
        plugins.mkdir()
        # Build backend is supplied by the reviewed builder environment. No implicit backend install.
        run(
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            plugins,
            project,
        )
        plugin_wheels = list(plugins.glob("*.whl"))
        if len(plugin_wheels) != 1:
            fail("EXPECTED_ONE_PLUGIN_WHEEL")
        plugin = plugin_wheels[0]
        model_dir = out / "model"
        model_dir.mkdir()
        artifact = model_dir / Path(d["artifact"]).name
        shutil.copyfile(src / d["artifact"], artifact)
        shutil.copytree(src / d["configs_dir"], out / "configs")
        shutil.copytree(src / d["golden_dir"], out / "golden_tests")
        vendor = src / "vendor" if (src / "vendor").is_dir() else None
        envs = {}
        for name, req in d["environments"].items():
            if name == "main":
                wheels = out / "wheelhouse/main"
                lock = out / "requirements/main.lock"
            else:
                wheels = out / "wheelhouse/aux" / name
                lock = out / "requirements" / f"aux-{name}.lock"
            lock_dir(src / req, wheels, lock, vendor)
            envs[name] = install(
                root / "envs" / name, wheels, lock, plugin if name == "main" else None
            )
        # The model-owned smoke function must assert an expected outcome, not just return a value.
        smoke_code = """import importlib,json,sys
from pathlib import Path
def resolve(x):
    mod,name=x.split(':',1)
    item=getattr(importlib.import_module(mod),name)
    if not callable(item): raise TypeError('entrypoint not callable')
    return item
resolve(sys.argv[1])
smoke=resolve(sys.argv[2])
aux={k:Path(v) for k,v in json.loads(sys.argv[6]).items()}
result=smoke(Path(sys.argv[3]),Path(sys.argv[4]),Path(sys.argv[5]),aux)
if result is not True: raise RuntimeError('model-owned smoke did not return True')
"""
        aux = {k: str(v) for k, v in envs.items() if k != "main"}
        run(
            envs["main"],
            "-I",
            "-c",
            smoke_code,
            d["entrypoint"],
            d["smoke_entrypoint"],
            artifact,
            out / "configs",
            out / "golden_tests",
            json.dumps(aux),
            cwd=root,
        )
        refs = [
            {
                "path": p.relative_to(out).as_posix(),
                "size_bytes": p.stat().st_size,
                "sha256": digest(p),
            }
            for p in sorted(out.rglob("*"))
            if p.is_file()
        ]
        candidate = {
            "schema": "bremen.builder-candidate.v1",
            "status": "BUILD_CANDIDATE_SMOKE_PASSED",
            "release_id": d["release_id"],
            "model_id": d["model_id"],
            "model_version": d["model_version"],
            "entrypoint": d["entrypoint"],
            "source_sha256": info["sha256"],
            "files": refs,
            "build_python": sys.version,
            "platform": platform.platform(),
            "production_activation": False,
            "target_verified": not _test_host,
            "note": "Requires real Bremen manifest assembly and ReleaseCache qualification.",
        }
        (out / "candidate.json").write_bytes(jsonbytes(candidate))
        out.rename(output)
    return {k: v for k, v in candidate.items() if k != "files"} | {
        "directory": str(output),
        "file_count": len(refs),
    }
