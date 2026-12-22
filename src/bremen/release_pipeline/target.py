"""Target platform, source snapshot, offline dependency closure, Docker access.

Target: the Worker image base, described by the committed profile
``tools/release_pipeline/target_profile.json`` (pinned image digest,
linux/amd64, CPython 3.13, marker environment, wheel-tag set).  The
worker-validate stage re-probes the built image on every run and fails if it
differs from the profile (A15).

Dependency closure (A13/A14) — runner-safe, never networked:

- ``prefetch_wheels`` is an explicit operator command run OUTSIDE the private
  runner: it downloads public wheels (``--only-binary=:all:``) for the
  top-level pins and their transitive closure, inside the exact target
  interpreter, into ``$XRD_PRIVATE_STORE/wheelhouse/<mirror_tag>/`` and
  records every file hash in ``PREFETCH_RECORDS.jsonl``;
- ``resolve_closure`` (build stage, inside the runner) is a pure-Python
  resolver over that local mirror: it reads each wheel's ``METADATA``
  ``Requires-Dist`` and evaluates markers/specifiers for the *target* marker
  environment (``packaging``), so every transitive requirement is discovered
  automatically.  Anything missing from the mirror BLOCKS with
  ``DEPENDENCY_CLOSURE_UNRESOLVED`` naming all missing distributions.
- The offline ``--require-hashes`` install + ``pip check`` in the real target
  interpreter is performed by ReleaseCache inside the worker-validate stage.

Docker is used only by worker-validate / deploy-verify / prefetch, always via
the runner's policy-checked engine (``$XRD_RUNNER_LIB``) when present; never push or login.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import sha256_file, utc_now
from bremen.release_pipeline.errors import StageBlocked, StageFailed

__all__ = [
    "DOCKERFILE_RELATIVE",
    "PROFILE_RELATIVE",
    "TargetProfile",
    "docker",
    "load_target_profile",
    "lock_text",
    "normalize",
    "prefetch_wheels",
    "repo_root",
    "resolve_closure",
    "source_snapshot",
]

DOCKERFILE_RELATIVE = "tools/release_pipeline/Dockerfile.worker"
PROFILE_RELATIVE = "tools/release_pipeline/target_profile.json"
_FROM = re.compile(r"^FROM\s+(\S+@sha256:[0-9a-f]{64})\s*$", re.MULTILINE)
_NORMALIZE = re.compile(r"[-_.]+")


def normalize(name: str) -> str:
    return _NORMALIZE.sub("-", name).lower()


# ---------------------------------------------------------------------------
# Source
# ---------------------------------------------------------------------------


def repo_root() -> Path:
    """The committed source tree: ``$XRD_REPO_ROOT`` (runner) or the git checkout."""
    if os.environ.get("XRD_REPO_ROOT"):
        return Path(os.environ["XRD_REPO_ROOT"]).resolve()
    here = Path(__file__).resolve()
    try:
        out = subprocess.run(
            ["git", "-C", str(here.parent), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise StageBlocked("SOURCE_COMMIT_UNAVAILABLE", "not a git checkout") from None
    return Path(out)


def _is_git(root: Path) -> bool:
    return (root / ".git").exists()


def source_snapshot(root: Path, dest: Path, paths: Sequence[str]) -> dict[str, Any]:
    """Copy exactly the committed source.

    In a git checkout: ``git archive HEAD`` (a dirty tree never reaches the
    release).  In the runner's clean export (no ``.git``): the export itself,
    identified by ``$XRD_SOURCE_COMMIT``.
    """
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, mode=0o700)
    if _is_git(root):
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                  text=True, check=True, timeout=120).stdout
        try:
            commit = git("rev-parse", "HEAD").strip()
            dirty = git("status", "--porcelain", "--", *paths).strip()
        except (OSError, subprocess.SubprocessError):
            raise StageBlocked("SOURCE_COMMIT_UNAVAILABLE", "git") from None
        archive = dest.with_suffix(".tar")
        with open(archive, "wb") as stream:
            subprocess.run(["git", "-C", str(root), "archive", "--format=tar", commit, *paths],
                           stdout=stream, check=True, timeout=300)
        with tarfile.open(archive) as tar:
            tar.extractall(dest, filter="data")
        archive.unlink()
        mode = "git-archive"
    else:
        commit = os.environ.get("XRD_SOURCE_COMMIT", "")
        dirty = ""
        for path in paths:
            if (root / path).exists():
                shutil.copytree(root / path, dest / path,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        mode = "runner-clean-export"
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise StageBlocked("SOURCE_COMMIT_UNAVAILABLE", "source commit")
    return {"commit": commit, "snapshot_mode": mode,
            "worktree_clean_for_snapshot_paths": not dirty, "snapshot_paths": list(paths)}


# ---------------------------------------------------------------------------
# Target profile
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetProfile:
    base_image: str
    platform: str
    mirror_tag: str
    compatibility: dict[str, str]
    markers: dict[str, str]
    wheel_tags: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""

    def supported_tags(self) -> list[Any]:
        from packaging import tags

        arch = self.wheel_tags["arch"]
        major, minor_max = self.wheel_tags["glibc_max"]
        platforms = [f"manylinux_{major}_{m}_{arch}" for m in range(minor_max, 4, -1)]
        platforms += [f"manylinux2014_{arch}", f"manylinux2010_{arch}", f"manylinux1_{arch}",
                      f"linux_{arch}"]
        version = (3, int(self.markers["python_version"].split(".")[1]))
        out = list(tags.cpython_tags(python_version=version, abis=[self.wheel_tags["abi"]],
                                     platforms=platforms))
        out += list(tags.compatible_tags(python_version=version,
                                         interpreter=self.wheel_tags["interpreter"],
                                         platforms=platforms))
        return out


def load_target_profile(root: Path) -> TargetProfile:
    path = root / PROFILE_RELATIVE
    dockerfile = root / DOCKERFILE_RELATIVE
    if not path.is_file() or not dockerfile.is_file():
        raise StageBlocked("TARGET_PROBE_FAILED", "target profile or worker Dockerfile missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    match = _FROM.search(dockerfile.read_text(encoding="utf-8"))
    if match is None or match.group(1) != data.get("base_image"):
        raise StageBlocked("TARGET_PROBE_FAILED", "profile base image != Dockerfile FROM digest")
    return TargetProfile(base_image=data["base_image"], platform=data["platform"],
                         mirror_tag=data["mirror_tag"], compatibility=dict(data["compatibility"]),
                         markers=dict(data["markers"]), wheel_tags=dict(data["wheel_tags"]),
                         sha256=sha256_file(path))


# ---------------------------------------------------------------------------
# Docker (worker-validate / deploy-verify / prefetch only)
# ---------------------------------------------------------------------------


def docker(args: Sequence[str], *, timeout: int = 3600,
           networked_operator_action: bool = False) -> subprocess.CompletedProcess[str]:
    """Run one local container-engine command.

    Inside the private runner (``$XRD_RUNNER_LIB`` set) every call goes through
    the runner's policy-checked ``xrd_runner.worker_engine.run_engine`` (scoped
    socket, no pull/push/login, ``--network none``).  On the host CLI path the
    engine CLI is called directly with the same flags.
    """
    argv = list(args)
    if argv[:1] == ["run"] and not networked_operator_action:
        argv[1:1] = ["--pull", "never"]
    if argv[:1] == ["build"] and "--network" not in argv:
        argv[1:1] = ["--network", "none"]
    runner_lib = os.environ.get("XRD_RUNNER_LIB")
    if runner_lib:
        if networked_operator_action:
            raise StageBlocked("TOOL_UNAVAILABLE",
                               "networked operator action is not allowed inside the private runner")
        import sys

        if runner_lib not in sys.path:
            sys.path.insert(0, runner_lib)
        try:
            from xrd_runner.worker_engine import run_engine
        except ImportError:
            raise StageBlocked("TOOL_UNAVAILABLE", "runner worker engine") from None
        try:
            return run_engine(argv, check=False, timeout=timeout, capture=True)
        except PermissionError as exc:
            raise StageBlocked("TOOL_UNAVAILABLE", f"runner engine policy: {str(exc)[:200]}") from None
        except subprocess.TimeoutExpired:
            raise StageFailed("TOOL_UNAVAILABLE", "engine timeout") from None
    if shutil.which("docker") is None:
        raise StageBlocked("TOOL_UNAVAILABLE", "docker")
    try:
        return subprocess.run(["docker", *argv], capture_output=True, text=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise StageFailed("TOOL_UNAVAILABLE", "docker timeout") from None


def docker_user() -> list[str]:
    return ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]


_PROBE = (
    "import json,platform,sysconfig;"
    "print(json.dumps({'python_implementation':platform.python_implementation(),"
    "'python_version':platform.python_version(),"
    "'abi':str(sysconfig.get_config_var('SOABI') or 'unknown'),"
    "'os':platform.system().lower(),'arch':platform.machine()}))"
)


def probe_image(image: str, platform: str) -> dict[str, Any]:
    done = docker(["run", "--rm", "--network", "none", "--platform", platform, *docker_user(),
                   "--entrypoint", "python", image, "-c", _PROBE], timeout=900)
    if done.returncode != 0:
        raise StageFailed("TARGET_PROBE_FAILED", "image probe failed")
    return json.loads(done.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Prefetch (operator, outside the runner, networked) and offline resolution
# ---------------------------------------------------------------------------


def prefetch_wheels(profile: TargetProfile, requirements: Sequence[str], mirror: Path) -> dict[str, Any]:
    mirror.mkdir(parents=True, exist_ok=True, mode=0o700)
    before = {p.name for p in mirror.glob("*.whl")}
    with tempfile.TemporaryDirectory(dir=mirror.parent) as tmp:
        (Path(tmp) / "requirements.in").write_text("\n".join(requirements) + "\n")
        done = docker([
            "run", "--rm", "--platform", profile.platform, *docker_user(),
            "-v", f"{mirror}:/mirror", "-v", f"{tmp}:/in:ro",
            "--entrypoint", "python", profile.base_image,
            "-m", "pip", "download", "--only-binary=:all:", "--no-cache-dir",
            "--disable-pip-version-check", "--dest", "/mirror", "-r", "/in/requirements.in",
        ], networked_operator_action=True)
    if done.returncode != 0:
        lines = [x for x in done.stderr.splitlines() if x.startswith("ERROR")]
        raise StageFailed("DEPENDENCY_CLOSURE_UNRESOLVED", (lines[-1] if lines else "pip download")[:300])
    added = sorted({p.name for p in mirror.glob("*.whl")} - before)
    records = [{"file": name, "sha256": sha256_file(mirror / name), "source": "public PyPI (pip download)",
                "requirements": list(requirements), "utc": utc_now()} for name in added]
    with open(mirror / "PREFETCH_RECORDS.jsonl", "a", encoding="utf-8") as stream:
        stream.writelines(json.dumps(record, sort_keys=True) + "\n" for record in records)
    return {"added": added, "mirror_wheels": len(before) + len(added)}


def _wheel_metadata(path: Path) -> tuple[str, str, list[str]]:
    from email.parser import Parser

    with zipfile.ZipFile(path) as archive:
        name = next(n for n in archive.namelist()
                    if n.endswith(".dist-info/METADATA") and n.count("/") == 1)
        meta = Parser().parsestr(archive.read(name).decode("utf-8"))
    return meta["Name"], meta["Version"], meta.get_all("Requires-Dist") or []


def resolve_closure(profile: TargetProfile, requirements: Sequence[str], mirror: Path,
                    work: Path) -> list[dict[str, Any]]:
    """Offline transitive closure over the local mirror for the target marker env."""
    from packaging.requirements import Requirement
    from packaging.utils import parse_wheel_filename
    from packaging.version import Version

    if not mirror.is_dir() or not any(mirror.glob("*.whl")):
        raise StageBlocked("DEPENDENCY_CLOSURE_UNRESOLVED",
                           "private wheel mirror is empty; run prefetch-wheels outside the runner")
    supported = set(profile.supported_tags())
    index: dict[str, list[tuple[Version, Path]]] = {}
    for wheel in sorted(mirror.glob("*.whl")):
        try:
            name, version, _build, wtags = parse_wheel_filename(wheel.name)
        except ValueError:
            continue
        if wtags & supported:
            index.setdefault(str(name), []).append((version, wheel))
    chosen: dict[str, dict[str, Any]] = {}
    constraints: dict[str, list[Any]] = {}
    missing: set[str] = set()
    queue = [(Requirement(r), "top-level") for r in requirements]
    while queue:
        req, origin = queue.pop(0)
        if req.marker is not None and not req.marker.evaluate(dict(profile.markers, extra="")):
            continue
        key = normalize(req.name)
        constraints.setdefault(key, []).append(req.specifier)
        if key in chosen:
            if Version(chosen[key]["version"]) not in req.specifier:
                raise StageBlocked("DEPENDENCY_CLOSURE_UNRESOLVED",
                                   f"conflict on {key}: {req.specifier} (from {origin})")
            continue
        candidates = [
            (v, p) for v, p in index.get(key, [])
            if all(v in spec for spec in constraints[key])
        ]
        if not candidates:
            missing.add(f"{key}{req.specifier}")
            continue
        version, path = max(candidates, key=lambda item: item[0])
        dist_name, dist_version, requires = _wheel_metadata(path)
        chosen[key] = {"name": dist_name, "normalized_name": key, "version": str(dist_version),
                       "filename": path.name, "sha256": sha256_file(path),
                       "requested": origin == "top-level", "required_by": origin}
        for line in requires:
            queue.append((Requirement(line), key))
    if missing:
        raise StageBlocked("DEPENDENCY_CLOSURE_UNRESOLVED",
                           "missing from private wheel mirror: " + ", ".join(sorted(missing)))
    for requirement in requirements:
        name, _, version = requirement.partition("==")
        if chosen[normalize(name)]["version"] != version:
            raise StageBlocked("DEPENDENCY_CLOSURE_UNRESOLVED", f"{name} not resolved at =={version}")
    work.mkdir(parents=True, exist_ok=True)
    closure = sorted(chosen.values(), key=lambda c: c["normalized_name"])
    (work / "closure.json").write_text(json.dumps(closure, indent=2, sort_keys=True) + "\n")
    return closure


def lock_text(closure: Sequence[dict[str, Any]]) -> str:
    return "".join(f"{c['name']}=={c['version']} --hash=sha256:{c['sha256']}\n" for c in closure)
