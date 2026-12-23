"""Research input sources: authorized, opaque references to local H5 containers.

Policy (M-REAL-DATA-RESEARCH-POLICY-01 and the hosted-data boundary):

- Real H5 containers are the default research input.  A source is only ever
  referenced by an opaque, server-generated ``source_id``; paths, file names
  and object keys never leave the server (file names of research containers
  may carry identifiers).
- Sources exist only on a deployment that explicitly declares local research
  execution (``BREMEN_RESEARCH_EXECUTION_LOCATION=local``) *and* configures an
  operator-approved source directory (``BREMEN_RESEARCH_SOURCE_DIR``).  Any
  other deployment (the default, including the hosted instance) lists no
  sources and reports the actual blocker; it never substitutes synthetic data.
- Upload of protected H5 is a prepared capability only: refused unless
  ``BREMEN_RESEARCH_H5_UPLOAD_ENABLED=true`` on a local deployment.  It stays
  refused by policy on hosted deployments, whatever the flag says.
- Listing a source does not authorize running a model on it: execution still
  requires a container-scoped study authorization
  (:class:`bremen.platform.models.research.StudyAuthorization`).

Same opaque-handle convention as the demo source registry
(:mod:`bremen.platform.sources.registry`), with the integrity check (content
SHA-256) shared with the research inventory adapter.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

ENV_EXECUTION_LOCATION = "BREMEN_RESEARCH_EXECUTION_LOCATION"
ENV_SOURCE_DIR = "BREMEN_RESEARCH_SOURCE_DIR"
ENV_UPLOAD_ENABLED = "BREMEN_RESEARCH_H5_UPLOAD_ENABLED"

LOCATION_LOCAL = "local"
LOCATION_HOSTED = "hosted"
SUPPORTED_SUFFIXES = (".h5", ".hdf5")
MAX_SOURCES = 1000
MAX_DEPTH = 4
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024

BLOCKER_HOSTED = "research_sources_refused_on_hosted_deployment"
BLOCKER_NOT_CONFIGURED = "research_sources_not_configured"
BLOCKER_UNREADABLE = "research_source_dir_unavailable"
UPLOAD_REFUSED_HOSTED = "research_upload_refused_on_hosted_deployment"
UPLOAD_DISABLED = "research_upload_disabled_by_policy"


class ResearchSourceError(Exception):
    def __init__(self, category: str, status_code: int = 400) -> None:
        self.category = category
        self.status_code = status_code
        super().__init__(category)


def execution_location(env: Mapping[str, str] | None = None) -> str:
    """``local`` only when explicitly declared; everything else is hosted."""
    env = os.environ if env is None else env
    value = (env.get(ENV_EXECUTION_LOCATION) or "").strip().lower()
    return LOCATION_LOCAL if value == LOCATION_LOCAL else LOCATION_HOSTED


def upload_policy(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    flag = (env.get(ENV_UPLOAD_ENABLED) or "").strip().lower() in ("1", "true", "yes")
    if execution_location(env) != LOCATION_LOCAL:
        return {"enabled": False, "reason": UPLOAD_REFUSED_HOSTED}
    if not flag:
        return {"enabled": False, "reason": UPLOAD_DISABLED}
    if not (env.get(ENV_SOURCE_DIR) or "").strip():
        return {"enabled": False, "reason": BLOCKER_NOT_CONFIGURED}
    return {"enabled": True, "reason": None}


@dataclass(frozen=True)
class ResearchSource:
    source_id: str
    path: str  # server-side only
    size_bytes: int
    modified_at: str
    mtime_ns: int

    def public(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "kind": "local_h5_container",
            "label": f"H5 source {self.source_id[3:11]}",
            "size_bytes": self.size_bytes,
            "modified_at": self.modified_at,
        }


class ResearchSourceRegistry:
    """Opaque ids for the H5 containers of the configured source directory."""

    def __init__(self, env: Mapping[str, str] | None = None, *, key: bytes | None = None) -> None:
        self._env = env
        self._key = key or secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._digests: dict[tuple[str, int, int], str] = {}

    @property
    def env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _root(self) -> str:
        if execution_location(self.env) != LOCATION_LOCAL:
            raise ResearchSourceError(BLOCKER_HOSTED, 403)
        root = (self.env.get(ENV_SOURCE_DIR) or "").strip()
        if not root:
            raise ResearchSourceError(BLOCKER_NOT_CONFIGURED, 404)
        root = os.path.realpath(root)
        if not os.path.isdir(root):
            raise ResearchSourceError(BLOCKER_UNREADABLE, 503)
        return root

    def _source_id(self, root: str, path: str) -> str:
        relative = os.path.relpath(path, root)
        mac = hmac.new(self._key, relative.encode("utf-8"), hashlib.sha256).hexdigest()
        return "rs-" + mac[:32]

    def _scan(self) -> list[ResearchSource]:
        root = self._root()
        found: list[ResearchSource] = []
        for current, dirs, files in os.walk(root, followlinks=False):
            depth = os.path.relpath(current, root).count(os.sep)
            if depth >= MAX_DEPTH:
                dirs[:] = []
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if name.startswith(".") or not name.lower().endswith(SUPPORTED_SUFFIXES):
                    continue
                path = os.path.join(current, name)
                if os.path.islink(path):
                    continue
                real = os.path.realpath(path)
                if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
                    continue
                stat = os.stat(real)
                found.append(ResearchSource(
                    source_id=self._source_id(root, real), path=real, size_bytes=stat.st_size,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                    mtime_ns=stat.st_mtime_ns,
                ))
                if len(found) >= MAX_SOURCES:
                    return found
        return found

    def listing(self) -> dict[str, Any]:
        """Public listing: ``AVAILABLE`` sources or the actual blocker."""
        upload = upload_policy(self.env)
        location = execution_location(self.env)
        try:
            sources = self._scan()
        except ResearchSourceError as exc:
            return {"status": "UNAVAILABLE", "blocker": exc.category, "sources": [],
                    "execution_location": location, "upload": upload}
        return {
            "status": "AVAILABLE" if sources else "NO_SOURCES",
            "blocker": None if sources else "no_h5_containers_in_source_dir",
            "sources": sorted((s.public() for s in sources), key=lambda s: s["source_id"]),
            "execution_location": location,
            "upload": upload,
        }

    def resolve(self, source_id: Any) -> ResearchSource:
        if not isinstance(source_id, str) or not source_id.startswith("rs-") or len(source_id) != 35:
            raise ResearchSourceError("research_source_not_found", 404)
        for source in self._scan():
            if hmac.compare_digest(source.source_id, source_id):
                return source
        raise ResearchSourceError("research_source_not_found", 404)

    def sha256(self, source: ResearchSource) -> str:
        """Content SHA-256, cached per (path, size, mtime)."""
        from bremen.platform.sources.xrd_session_inventory import sha256_file

        key = (source.path, source.size_bytes, source.mtime_ns)
        with self._lock:
            cached = self._digests.get(key)
        if cached:
            return cached
        try:
            digest = sha256_file(source.path)
        except OSError:
            raise ResearchSourceError("research_source_unreadable", 409) from None
        with self._lock:
            self._digests[key] = digest
        return digest

    def store_upload(self, data: bytes, *, suffix: str = ".h5") -> ResearchSource:
        """Prepared capability: only with an enabled upload policy (never hosted)."""
        policy = upload_policy(self.env)
        if not policy["enabled"]:
            raise ResearchSourceError(policy["reason"], 403)
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise ResearchSourceError("research_upload_invalid_size", 413 if data else 400)
        if not data.startswith(b"\x89HDF\r\n\x1a\n"):
            raise ResearchSourceError("research_upload_not_hdf5", 400)
        root = self._root()
        target_dir = os.path.join(root, "uploads")
        os.makedirs(target_dir, mode=0o700, exist_ok=True)
        name = f"upload-{hashlib.sha256(data).hexdigest()[:24]}{suffix}"
        target = os.path.join(target_dir, name)
        if not os.path.exists(target):
            tmp = target + ".partial"
            with open(tmp, "wb") as stream:
                stream.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        real = os.path.realpath(target)
        return self.resolve(self._source_id(root, real))


_registry: ResearchSourceRegistry | None = None
_registry_lock = threading.Lock()


def get_source_registry() -> ResearchSourceRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = ResearchSourceRegistry()
        return _registry


def set_source_registry_for_tests(registry: ResearchSourceRegistry | None) -> None:
    global _registry
    with _registry_lock:
        _registry = registry
