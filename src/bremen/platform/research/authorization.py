"""Owner-issued study authorization file (local research deployments only).

Bremen never issues a study authorization.  A local research deployment may
*load* one that the data owner issued, from an operator-configured path:

``BREMEN_RESEARCH_STUDY_AUTHORIZATION_FILE``
    Path of the authorization document (JSON, schema
    :data:`AUTHORIZATION_SCHEMA`).
``BREMEN_RESEARCH_STUDY_AUTHORIZATION_SHA256``
    SHA-256 of the exact file bytes.  Required: the file is refused unless its
    bytes hash to this pinned value.

The document is refused (and the gate stays closed) when any of these holds:
the deployment is not explicitly local
(``BREMEN_RESEARCH_EXECUTION_LOCATION=local``), the pin is missing or
differs, the file is writable by group/others, it is not strictly valid
(unknown keys, unknown operations, bad digests, ...), ``execution_location``
is not ``local``, ``data_scope`` is not ``read_only``, or it has expired.
Refusals are reported as a category only; the file content, its path and the
container digests it lists are never logged.

Document (``docs/api/research-api-v1.md`` "Study authorization file")::

    {
      "schema": "bremen.research-study-authorization.v1",
      "authorization_id": "AUTH-…",            # issuer's id (opaque)
      "study_id": "STUDY-…",                   # opaque
      "issued_at": "2026-01-01T00:00:00Z",
      "expires_at": "2026-02-01T00:00:00Z",    # optional (null = no expiry)
      "execution_location": "local",
      "data_scope": "read_only",
      "operations": ["schema_inspection", "inference"],   # + "labeled_evaluation" only if granted
      "models": ["<research model id>"],      # optional: restrict to these models
      "subjects": ["<research user>"],        # optional: restrict to these users
      "sources": [
        {"sha256": "<64 hex>", "data_use_class": "REPLAY_PREVIOUSLY_USED_DATA",
         "label_source_ref": null}             # required for labeled_evaluation
      ],
      "issuer_reference": {"id": "…", "sha256": "<64 hex>"},   # optional citation
      "marking": "RESEARCH_ONLY"
    }
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from bremen.platform.models.research import (
    DATA_USE_CLASSES,
    OP_LABELED_EVALUATION,
    OPERATIONS,
    StudyAuthorization,
)

_log = logging.getLogger(__name__)

AUTHORIZATION_SCHEMA = "bremen.research-study-authorization.v1"
ENV_AUTHORIZATION_FILE = "BREMEN_RESEARCH_STUDY_AUTHORIZATION_FILE"
ENV_AUTHORIZATION_SHA256 = "BREMEN_RESEARCH_STUDY_AUTHORIZATION_SHA256"
MAX_FILE_BYTES = 64 * 1024
MAX_SOURCES = 1000

STATUS_NOT_CONFIGURED = "NOT_CONFIGURED"
STATUS_ACTIVE = "ACTIVE"
STATUS_REFUSED = "REFUSED"
STATUS_EXPIRED = "EXPIRED"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_TOP_KEYS = frozenset({
    "schema", "authorization_id", "study_id", "issued_at", "expires_at", "execution_location",
    "data_scope", "operations", "models", "subjects", "sources", "issuer_reference", "marking",
})
_REQUIRED = frozenset({"schema", "authorization_id", "study_id", "issued_at", "execution_location",
                       "data_scope", "operations", "sources"})
_SOURCE_KEYS = frozenset({"sha256", "data_use_class", "label_source_ref"})


class AuthorizationFileError(Exception):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


def _time(value: Any, key: str) -> datetime:
    if not isinstance(value, str):
        raise AuthorizationFileError(f"{key}_invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise AuthorizationFileError(f"{key}_invalid") from None
    if parsed.tzinfo is None:
        raise AuthorizationFileError(f"{key}_timezone_required")
    return parsed.astimezone(UTC)


def _ids(value: Any, key: str) -> frozenset[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and _ID.fullmatch(v) for v in value):
        raise AuthorizationFileError(f"{key}_invalid")
    return frozenset(value)


def parse_authorization(document: Any) -> StudyAuthorization:
    """Strictly validate an authorization document (no I/O)."""
    if not isinstance(document, Mapping):
        raise AuthorizationFileError("document_invalid")
    keys = set(document)
    if keys - _TOP_KEYS:
        raise AuthorizationFileError("unknown_fields")
    if _REQUIRED - keys:
        raise AuthorizationFileError("required_fields_missing")
    if document["schema"] != AUTHORIZATION_SCHEMA:
        raise AuthorizationFileError("schema_unsupported")
    for key in ("authorization_id", "study_id"):
        if not isinstance(document[key], str) or not _ID.fullmatch(document[key]):
            raise AuthorizationFileError(f"{key}_invalid")
    if document["execution_location"] != "local":
        raise AuthorizationFileError("execution_location_not_local")
    if document["data_scope"] != "read_only":
        raise AuthorizationFileError("data_scope_not_read_only")
    if "marking" in document and document["marking"] != "RESEARCH_ONLY":
        raise AuthorizationFileError("marking_invalid")
    issued = _time(document["issued_at"], "issued_at")
    expires = None if document.get("expires_at") is None else _time(document["expires_at"], "expires_at")
    if expires is not None and expires <= issued:
        raise AuthorizationFileError("expires_before_issued")
    operations = document["operations"]
    if (not isinstance(operations, list) or not operations
            or not all(isinstance(o, str) for o in operations) or set(operations) - OPERATIONS
            or len(set(operations)) != len(operations)):
        raise AuthorizationFileError("operations_invalid")
    sources = document["sources"]
    if not isinstance(sources, list) or not sources or len(sources) > MAX_SOURCES:
        raise AuthorizationFileError("sources_invalid")
    digests: set[str] = set()
    classes: list[tuple[str, str]] = []
    labels: list[tuple[str, str]] = []
    for source in sources:
        if not isinstance(source, Mapping) or set(source) - _SOURCE_KEYS or "sha256" not in source:
            raise AuthorizationFileError("source_invalid")
        digest = source["sha256"]
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest) or digest in digests:
            raise AuthorizationFileError("source_sha256_invalid")
        digests.add(digest)
        data_use = source.get("data_use_class")
        if data_use is not None:
            if data_use not in DATA_USE_CLASSES:
                raise AuthorizationFileError("data_use_class_invalid")
            classes.append((digest, data_use))
        label = source.get("label_source_ref")
        if label is not None:
            if OP_LABELED_EVALUATION not in operations:
                # A label reference without the separate grant is a scope error.
                raise AuthorizationFileError("label_source_without_labeled_evaluation")
            if not isinstance(label, str) or not _REF.fullmatch(label) or ".." in label:
                raise AuthorizationFileError("label_source_ref_invalid")
            labels.append((digest, label))
    reference: tuple[tuple[str, str], ...] = ()
    if document.get("issuer_reference") is not None:
        ref = document["issuer_reference"]
        if (not isinstance(ref, Mapping) or set(ref) - {"id", "sha256"}
                or not isinstance(ref.get("id"), str) or not _ID.fullmatch(ref["id"])
                or ("sha256" in ref and not (isinstance(ref["sha256"], str) and _HEX64.fullmatch(ref["sha256"])))):
            raise AuthorizationFileError("issuer_reference_invalid")
        reference = tuple(sorted((str(k), str(v)) for k, v in ref.items()))
    return StudyAuthorization(
        study_id=document["study_id"],
        approved_container_sha256=frozenset(digests),
        execution_location="local",
        data_scope="read_only",
        operations=frozenset(operations),
        authorization_id=document["authorization_id"],
        expires_at=expires,
        model_ids=_ids(document.get("models"), "models"),
        subjects=_ids(document.get("subjects"), "subjects"),
        data_use_classes=tuple(sorted(classes)),
        label_sources=tuple(sorted(labels)),
        reference=reference,
    )


def load_authorization_file(env: Mapping[str, str] | None = None) -> StudyAuthorization | None:
    """Load the configured authorization, or ``None`` when not configured.

    Raises :class:`AuthorizationFileError` (category only) when it is
    configured but refused.
    """
    from bremen.platform.research.sources import LOCATION_LOCAL, execution_location

    env = os.environ if env is None else env
    path = (env.get(ENV_AUTHORIZATION_FILE) or "").strip()
    if not path:
        return None
    if execution_location(env) != LOCATION_LOCAL:
        raise AuthorizationFileError("authorization_refused_on_hosted_deployment")
    pin = (env.get(ENV_AUTHORIZATION_SHA256) or "").strip().lower()
    if not _HEX64.fullmatch(pin):
        raise AuthorizationFileError("authorization_sha256_pin_missing")
    try:
        info = os.stat(path)
    except OSError:
        raise AuthorizationFileError("authorization_file_unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        raise AuthorizationFileError("authorization_file_unreadable")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise AuthorizationFileError("authorization_file_writable_by_others")
    if info.st_size > MAX_FILE_BYTES:
        raise AuthorizationFileError("authorization_file_too_large")
    try:
        with open(path, "rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise AuthorizationFileError("authorization_file_unreadable") from None
    if hashlib.sha256(data).hexdigest() != pin:
        raise AuthorizationFileError("authorization_sha256_mismatch")
    try:
        document = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AuthorizationFileError("document_invalid") from None
    return parse_authorization(document)


class FileAuthorizationProvider:
    """``authorization_provider`` hook backed by the configured file.

    Re-reads (and re-verifies) the file when its size/mtime changes; a refused
    or expired authorization admits nothing.
    """

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = env
        self._lock = threading.Lock()
        self._key: tuple[Any, ...] | None = None
        self._value: StudyAuthorization | None = None
        self._problem: str | None = None

    @property
    def env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _load(self) -> tuple[StudyAuthorization | None, str | None]:
        env = self.env
        path = (env.get(ENV_AUTHORIZATION_FILE) or "").strip()
        try:
            info = os.stat(path) if path else None
        except OSError:
            info = None
        key = (path, env.get(ENV_AUTHORIZATION_SHA256), env.get("BREMEN_RESEARCH_EXECUTION_LOCATION"),
               info.st_size if info else None, info.st_mtime_ns if info else None,
               info.st_mode if info else None)
        with self._lock:
            if key == self._key:
                return self._value, self._problem
        try:
            value, problem = load_authorization_file(env), None
        except AuthorizationFileError as exc:
            value, problem = None, exc.category
            _log.warning("bremen.research.authorization.refused\tcategory=%s", exc.category)
        with self._lock:
            self._key, self._value, self._problem = key, value, problem
        return value, problem

    def __call__(self, owner: str, source_id: str, source_sha256: str | None) -> StudyAuthorization | None:
        value, _problem = self._load()
        if value is None or value.expired():
            return None
        if source_sha256 is not None and not value.covers(source_sha256):
            return None
        return value

    def status(self) -> dict[str, Any]:
        """Aggregate status (no container digests, no path)."""
        value, problem = self._load()
        if value is None and problem is None:
            return {"status": STATUS_NOT_CONFIGURED, "reason": None, "authorization": None, "sources_count": 0}
        if value is None:
            return {"status": STATUS_REFUSED, "reason": problem, "authorization": None, "sources_count": 0}
        state = STATUS_EXPIRED if value.expired() else STATUS_ACTIVE
        return {"status": state, "reason": "authorization_expired" if state == STATUS_EXPIRED else None,
                "authorization": value.public(), "sources_count": len(value.approved_container_sha256)}
