"""Research feature extraction inside a release's installed environment.

A verified release whose manifest declares an IR-07 ``feature_library`` block
binds its research feature extractor to the release: the reviewed extractor
wheel is bundled (role ``feature_library_wheel``) and installed into the
release's main environment by :class:`~bremen.platform.models.release_cache.ReleaseCache`.
For such a release, discovery and extraction run in that environment, never
in the API process and never from packages installed in the Bremen image.

The API process keeps reading the H5 container through the existing inventory
adapter and frame reader.  :class:`ReleaseEnvExtractors` yields ordinary
:class:`~bremen.platform.research.feature_extractors.ExtractorRecord` objects
whose extractor is a proxy: each ``extract(m)`` call sends the same per-
measurement mapping the extractor interface takes (``frame_bytes`` base64
encoded) to one supervised host subprocess and returns the extractor's
mapping.  ``select_extractor`` and feature preparation are unchanged.

Subprocess conventions follow the Worker runtime: the release env's own
interpreter with ``-I``, an argv list (no shell), the restricted child
environment (no credentials), its own process group, a per-request deadline
with SIGTERM/SIGKILL of the group, a bounded response size, and an address-
space limit applied by the host.

Binding (lineage): only entry points of the manifest's exact
``feature_library`` distribution and version are loaded; the bundled wheel's
SHA-256 is re-checked against ``feature_library.wheel_sha256`` before any
subprocess starts; the extractor's ``contract_id`` must be the manifest's
``feature_library.contract`` (IR-07 identity form).  The selected extractor's
``entry_point`` records ``release:<distribution>==<version>:<name>``.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import selectors
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from typing import Any, Self

from bremen.platform.research.feature_extractors import ExtractorRecord

__all__ = [
    "ENV_EXTRACTOR_MAX_MEMORY",
    "ENV_EXTRACTOR_TIMEOUT",
    "ReleaseEnvExtractionError",
    "ReleaseEnvExtractors",
    "contract_identity",
    "release_env_extractors",
    "release_feature_library",
]

ENV_EXTRACTOR_TIMEOUT = "BREMEN_RESEARCH_EXTRACTOR_TIMEOUT_SECONDS"
ENV_EXTRACTOR_MAX_MEMORY = "BREMEN_RESEARCH_EXTRACTOR_MAX_MEMORY_BYTES"
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_MAX_MEMORY_BYTES = 4 << 30
TERMINATION_GRACE_SECONDS = 5
MAX_RESPONSE_BYTES = 16 << 20
_HOST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_release_env_extractor_host.py")

PROBLEM_UNAVAILABLE = "release_environment_unavailable"
PROBLEM_BINDING = "feature_library_binding_mismatch"
PROBLEM_NOT_INSTALLED = "feature_library_not_installed"


class ReleaseEnvExtractionError(Exception):
    """A release-environment extractor call failed (category only)."""


class ReleaseEnvExtractorTimeout(ReleaseEnvExtractionError):
    pass


class ReleaseEnvExtractorCrashed(ReleaseEnvExtractionError):
    pass


def contract_identity(contract_id: str) -> str:
    """IR-07 ``feature_library.contract`` form of a feature contract id.

    The manifest identity grammar is ``[a-z0-9][a-z0-9._-]{0,127}``; feature
    contract ids may carry upper case or ``@``.  The mapping is deterministic
    (lower case, other characters -> ``-``); the exact id stays bound through
    the checksummed ``configs/runtime.json`` ``feature_vector.feature_set``,
    which extractor selection matches exactly.
    """
    import re

    return re.sub(r"[^a-z0-9._-]", "-", str(contract_id).lower())[:128]


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return value if value > 0 else default


def release_feature_library(manifest: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The manifest's ``feature_library`` block, or ``None`` (no binding)."""
    block = manifest.get("feature_library") if isinstance(manifest, Mapping) else None
    return block if isinstance(block, Mapping) else None


def _verify_binding(installed: Any, block: Mapping[str, Any]) -> bool:
    """The bundled wheel on disk is the one the verified manifest declares."""
    from bremen.contracts.inference_release import (
        InferenceReleaseContractError,
        validate_release_manifest,
    )

    try:
        validated = validate_release_manifest(installed.manifest).feature_library
    except InferenceReleaseContractError:
        return False
    if validated is None or dict(block) != dict(installed.manifest.get("feature_library") or {}):
        return False
    ref = next((f for f in installed.manifest["files"] if f.get("role") == "feature_library_wheel"), None)
    if ref is None:
        return False
    root = os.path.realpath(installed.release_dir)
    path = os.path.realpath(os.path.join(root, ref["relative_path"]))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == validated.wheel_sha256 == ref.get("sha256")


class _Session:
    """One supervised host process; restarted lazily after a failure."""

    def __init__(self, python: str, distribution: str, version: str, *,
                 timeout_seconds: float, max_memory_bytes: int) -> None:
        self._argv = [python, "-I", _HOST, distribution, version, str(max_memory_bytes)]
        self._timeout = timeout_seconds
        self._process: subprocess.Popen[bytes] | None = None
        self._cwd: str | None = None
        self._lock = threading.Lock()

    def _start(self) -> subprocess.Popen[bytes]:
        from bremen.platform.models.release_cache import _restricted_environment

        if os.name != "posix":
            raise ReleaseEnvExtractionError("unsupported_platform")
        self._cwd = tempfile.mkdtemp(prefix="bremen-extractor-")
        os.chmod(self._cwd, 0o700)
        self._process = subprocess.Popen(  # verified release interpreter, argv list, no shell
            self._argv, cwd=self._cwd, env=_restricted_environment(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return self._process

    def close(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        from bremen.platform.runtime.subprocess_runtime import _terminate_process_group

        process, self._process = self._process, None
        if process is not None:
            with contextlib.suppress(Exception):
                process.stdin.close()  # type: ignore[union-attr]
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                _terminate_process_group(process.pid, TERMINATION_GRACE_SECONDS)
                with contextlib.suppress(Exception):
                    process.wait(timeout=TERMINATION_GRACE_SECONDS + 2)
            with contextlib.suppress(Exception):
                process.stdout.close()  # type: ignore[union-attr]
        if self._cwd is not None:
            import shutil

            shutil.rmtree(self._cwd, ignore_errors=True)
            self._cwd = None

    def request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            process = self._process if self._process is not None and self._process.poll() is None else None
            if process is None:
                self._stop()
                process = self._start()
            try:
                return self._exchange(process, payload)
            except ReleaseEnvExtractionError:
                self._kill()
                raise

    def _kill(self) -> None:
        from bremen.platform.runtime.subprocess_runtime import _terminate_process_group

        if self._process is not None and self._process.poll() is None:
            _terminate_process_group(self._process.pid, TERMINATION_GRACE_SECONDS)
        self._stop()

    def _exchange(self, process: subprocess.Popen[bytes], payload: Mapping[str, Any]) -> dict[str, Any]:
        line = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            process.stdin.write(line)  # type: ignore[union-attr]
            process.stdin.flush()  # type: ignore[union-attr]
        except (BrokenPipeError, OSError):
            raise ReleaseEnvExtractorCrashed("extractor_process_exited") from None
        deadline = time.monotonic() + self._timeout
        fd = process.stdout.fileno()  # type: ignore[union-attr]
        buffer = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while b"\n" not in buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ReleaseEnvExtractorTimeout("extractor_timeout")
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    raise ReleaseEnvExtractorCrashed("extractor_process_exited")
                buffer.extend(chunk)
                if len(buffer) > MAX_RESPONSE_BYTES:
                    raise ReleaseEnvExtractionError("extractor_response_oversized")
        head, _, rest = bytes(buffer).partition(b"\n")
        if rest:
            raise ReleaseEnvExtractionError("extractor_protocol_error")
        try:
            answer = json.loads(head)
        except ValueError:
            raise ReleaseEnvExtractionError("extractor_protocol_error") from None
        if not isinstance(answer, dict):
            raise ReleaseEnvExtractionError("extractor_protocol_error")
        return answer


class _ReleaseEnvExtractor:
    """Proxy implementing the extractor interface over the host session."""

    def __init__(self, session: _Session, item: Mapping[str, Any]) -> None:
        self._session = session
        self._name = str(item["entry_point"])
        self.contract_id = str(item["contract_id"])
        self.extractor_id = str(item["extractor_id"])
        self.version = str(item["version"])
        self._lineage = dict(item.get("lineage") or {})
        self._requirements = dict(item.get("requirements") or {})
        if item.get("declares_lineage_sha256"):
            declared = item.get("lineage_sha256")

            def lineage_sha256() -> str:
                if declared is None:
                    raise ReleaseEnvExtractionError("lineage_digest_unreadable")
                return str(declared)

            self.lineage_sha256 = lineage_sha256
        arity = item.get("geometry_arity")
        if arity == 1:
            self.geometry_family_from_poni = lambda poni_text: self._geometry(poni_text, None)
        elif arity == 2:
            self.geometry_family_from_poni = lambda poni_text, image_shape: self._geometry(poni_text, image_shape)

    def lineage(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._lineage))

    def requirements(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._requirements))

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        answer = self._session.request(payload)
        if answer.get("ok") is not True:
            raise ReleaseEnvExtractionError(str(answer.get("error_class") or "extractor_error")[:64])
        return answer

    def _geometry(self, poni_text: str, image_shape: Any) -> str | None:
        shape = None if image_shape is None else [int(v) for v in image_shape]
        value = self._call({"op": "geometry", "entry_point": self._name,
                            "poni_text": poni_text, "image_shape": shape}).get("value")
        return None if value is None else str(value)

    def extract(self, m: Mapping[str, Any]) -> Mapping[str, Any]:
        body = {k: v for k, v in m.items() if k != "frame_bytes"}
        body["frame_bytes_b64"] = base64.b64encode(bytes(m["frame_bytes"])).decode("ascii")
        result = self._call({"op": "extract", "entry_point": self._name, "m": body}).get("result")
        if not isinstance(result, Mapping):
            raise ReleaseEnvExtractionError("extractor_output_invalid")
        return result


class ReleaseEnvExtractors:
    """Extractor records discovered in one installed release's main env.

    Iterable of :class:`ExtractorRecord` (the ``extractor_records`` hook
    shape).  Discovery happens once; the host process is closed by
    :meth:`close` (or the context manager) and restarted on the next call.
    """

    def __init__(self, installed: Any, *, timeout_seconds: float | None = None,
                 max_memory_bytes: int | None = None) -> None:
        block = release_feature_library(getattr(installed, "manifest", None))
        if block is None:
            raise ValueError("release declares no feature_library")
        self.release_digest = getattr(installed, "manifest_sha256", None)
        self._installed = installed
        self._block = dict(block)
        self._session = _Session(
            installed.main_python, str(block["distribution"]), str(block["version"]),
            timeout_seconds=timeout_seconds or _env_int(ENV_EXTRACTOR_TIMEOUT, DEFAULT_TIMEOUT_SECONDS),
            max_memory_bytes=max_memory_bytes or _env_int(ENV_EXTRACTOR_MAX_MEMORY, DEFAULT_MAX_MEMORY_BYTES),
        )
        self._records: tuple[ExtractorRecord, ...] | None = None
        self._lock = threading.Lock()

    @property
    def feature_library(self) -> dict[str, Any]:
        return dict(self._block)

    def _label(self, name: str) -> str:
        return f"release:{self._block['distribution']}=={self._block['version']}:{name}"

    def _discover(self) -> tuple[ExtractorRecord, ...]:
        if not _verify_binding(self._installed, self._block):
            return (ExtractorRecord(entry_point=self._label("*"), problem=PROBLEM_BINDING),)
        try:
            answer = self._session.request({"op": "describe"})
        except ReleaseEnvExtractionError:
            return (ExtractorRecord(entry_point=self._label("*"), problem=PROBLEM_UNAVAILABLE),)
        if answer.get("ok") is not True or not isinstance(answer.get("extractors"), list):
            return (ExtractorRecord(entry_point=self._label("*"), problem=PROBLEM_UNAVAILABLE),)
        if not answer.get("distribution_found"):
            return (ExtractorRecord(entry_point=self._label("*"), problem=PROBLEM_NOT_INSTALLED),)
        records = []
        for item in answer["extractors"]:
            if not isinstance(item, Mapping):
                continue
            label = self._label(str(item.get("entry_point", "?")))
            if item.get("problem"):
                records.append(ExtractorRecord(entry_point=label, problem=str(item["problem"])[:64]))
            elif contract_identity(str(item.get("contract_id", ""))) != self._block["contract"]:
                records.append(ExtractorRecord(entry_point=label, problem=PROBLEM_BINDING))
            else:
                records.append(ExtractorRecord(entry_point=label,
                                               extractor=_ReleaseEnvExtractor(self._session, item)))
        return tuple(records)

    def records(self) -> tuple[ExtractorRecord, ...]:
        with self._lock:
            if self._records is None:
                self._records = self._discover()
            return self._records

    def __iter__(self) -> Iterator[ExtractorRecord]:
        return iter(self.records())

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


_by_digest: dict[str, ReleaseEnvExtractors] = {}
_by_digest_lock = threading.Lock()


def release_env_extractors(installed: Any) -> ReleaseEnvExtractors | None:
    """Release-env records for ``installed`` (``None`` without ``feature_library``).

    Cached per release digest so status checks do not respawn discovery.
    """
    if release_feature_library(getattr(installed, "manifest", None)) is None:
        return None
    digest = str(getattr(installed, "manifest_sha256", "") or "")
    with _by_digest_lock:
        cached = _by_digest.get(digest)
        if cached is None or cached._installed.release_dir != installed.release_dir:
            cached = ReleaseEnvExtractors(installed)
            if digest:
                _by_digest[digest] = cached
        return cached


def reset_for_tests() -> None:
    with _by_digest_lock:
        for value in _by_digest.values():
            value.close()
        _by_digest.clear()
