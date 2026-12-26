"""Research catalog: research-only runtime releases, separate from MRI triage.

The research namespace reuses the existing platform mechanisms unchanged:

- discovery: :func:`bremen.platform.models.discovery.discover_models` against
  a *separate* catalog URI (``BREMEN_RESEARCH_CATALOG_URI``), accepting only
  the research workflow and only runtime-release-backed entries;
- releases: :class:`bremen.platform.models.release_cache.ReleaseCache`
  (digest-verified install, golden smoke before READY);
- execution: :class:`bremen.platform.runtime.subprocess_runtime.SubprocessRuntime`
  (the Model Runner: one ``bremen.worker.v1`` Worker subprocess per call) via
  :func:`bremen.platform.runtime.executor.execute_model`.

Research models never enter the production registry, the MRI triage model
list or its job workflow, and production discovery never accepts the research
workflow.  The catalog is re-discovered periodically, so a newly published
research release appears without a Bremen code change or restart.  Between
full refreshes a lightweight change check (one ``ListObjectsV2`` listing, no
object downloads) fingerprints the top-level package files discovery reads;
full re-discovery runs only when that fingerprint changes.

Execution scope of this namespace's ``/runs``: synthetic fixtures shipped
inside the verified release only (engineering checks).  Real-data research
execution (Research API v1) requires a container-scoped
:class:`StudyAuthorization`; the H5-container path
(:func:`prepare_container_features` / :func:`run_prepared_units`: measurement
inventory -> model-contract feature extractor -> Worker input) refuses
without one.  Authorizations are never issued by Bremen: the only production
source is an owner-issued, digest-pinned file on a local deployment
(:mod:`bremen.platform.research.authorization`).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bremen.platform.models.registry import ModelRegistry, RegistryModelEntry

_log = logging.getLogger(__name__)

_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
RESEARCH_WORKFLOW_ID = "xrd-research"
RESEARCH_WORKFLOW_IDS = frozenset({RESEARCH_WORKFLOW_ID})
ENV_RESEARCH_CATALOG_URI = "BREMEN_RESEARCH_CATALOG_URI"
ENV_RESEARCH_REFRESH_SECONDS = "BREMEN_RESEARCH_CATALOG_REFRESH_SECONDS"
ENV_RESEARCH_CHECK_SECONDS = "BREMEN_RESEARCH_CATALOG_CHECK_SECONDS"
ENV_PRODUCTION_CATALOG_URI = "BREMEN_MODEL_CATALOG_URI"
DEFAULT_REFRESH_SECONDS = 300
MIN_REFRESH_SECONDS = 30
DEFAULT_CHECK_SECONDS = 15
MIN_CHECK_SECONDS = 5
_FINGERPRINT_FILES = ("manifest.json", "container_requirements.json")
MAX_RUNS = 200

EXECUTION_SCOPE = "synthetic_fixtures_only"
REAL_DATA_POLICY = "requires_study_authorization"
CLINICAL_USE = "NOT_AUTHORIZED"


class ResearchCatalogError(Exception):
    """Safe, categorised research-catalog failure (never carries paths/keys)."""

    def __init__(self, category: str, status_code: int = 400) -> None:
        self.category = category
        self.status_code = status_code
        super().__init__(category)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _prefix_of(uri: str) -> tuple[str, str]:
    from bremen.platform.models.discovery import _validate_catalog_uri

    return _validate_catalog_uri(uri)


def research_catalog_uri(env: Mapping[str, str] | None = None) -> str | None:
    """The configured research catalog URI, or ``None`` when not configured.

    Raises ``ResearchCatalogError`` when it is invalid or overlaps the
    production catalog (the research catalog is never the production one,
    nor nested inside it, nor around it).
    """
    env = os.environ if env is None else env
    uri = (env.get(ENV_RESEARCH_CATALOG_URI) or "").strip()
    if not uri:
        return None
    try:
        bucket, prefix = _prefix_of(uri)
    except ValueError:
        raise ResearchCatalogError("research_catalog_invalid", 503) from None
    production = (env.get(ENV_PRODUCTION_CATALOG_URI) or "").strip()
    if production:
        try:
            p_bucket, p_prefix = _prefix_of(production)
        except ValueError:
            p_bucket, p_prefix = "", ""
        if p_bucket == bucket and (
            prefix.startswith(p_prefix) or p_prefix.startswith(prefix)
        ):
            raise ResearchCatalogError("research_catalog_overlaps_production", 503)
    return uri


def _refresh_seconds(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        value = int(str(env.get(ENV_RESEARCH_REFRESH_SECONDS, "")).strip())
    except ValueError:
        return DEFAULT_REFRESH_SECONDS
    return max(MIN_REFRESH_SECONDS, value)


def _check_seconds(env: Mapping[str, str] | None = None) -> int | None:
    """Change-check interval; ``0`` disables the check (periodic refresh only)."""
    env = os.environ if env is None else env
    raw = str(env.get(ENV_RESEARCH_CHECK_SECONDS, "")).strip()
    if not raw:
        return DEFAULT_CHECK_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CHECK_SECONDS
    if value <= 0:
        return None
    return max(MIN_CHECK_SECONDS, value)


# ---------------------------------------------------------------------------
# Catalog (periodic re-discovery, separate registry instance)
# ---------------------------------------------------------------------------


@dataclass
class ResearchCatalog:
    catalog_uri: str
    refresh_seconds: int = DEFAULT_REFRESH_SECONDS
    s3_client: Any = None
    clock: Callable[[], float] = time.monotonic
    # ``None`` disables the lightweight change check (periodic refresh only).
    check_seconds: int | None = None
    _registry: ModelRegistry | None = field(default=None, init=False)
    _loaded_at: float | None = field(default=None, init=False)
    _checked_at: float | None = field(default=None, init=False)
    _fingerprint: str | None = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _cache: Any = field(default=None, init=False)

    def registry(self, *, force: bool = False) -> ModelRegistry:
        with self._lock:
            now = self.clock()
            stale = (
                self._registry is None
                or self._loaded_at is None
                or now - self._loaded_at >= self.refresh_seconds
            )
            if not (force or stale) and self._check_due(now):
                self._checked_at = now
                current = self._listing_fingerprint()
                # A failed check keeps the current registry (no outage on a
                # transient listing error); the periodic refresh still runs.
                stale = current is not None and current != self._fingerprint
            if force or stale:
                fingerprint = self._listing_fingerprint() if self.check_seconds else None
                self._registry = self._discover()
                self._loaded_at = self._checked_at = self.clock()
                self._fingerprint = fingerprint
            return self._registry

    def _check_due(self, now: float) -> bool:
        if not self.check_seconds:
            return False
        last = self._checked_at if self._checked_at is not None else self._loaded_at
        return last is None or now - last >= self.check_seconds

    def _listing_fingerprint(self) -> str | None:
        """Hash of the top-level package files discovery reads.

        One paginated ``ListObjectsV2`` under the catalog prefix; no object
        bodies are downloaded.  Returns ``None`` when the listing fails.
        """
        import hashlib

        try:
            bucket, prefix = _prefix_of(self.catalog_uri)
            client = self.s3_client
            if client is None:
                from boto3 import client as _s3_client_builder  # noqa: PLC0415

                client = self.s3_client = _s3_client_builder("s3")
            digest = hashlib.sha256()
            pages = client.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=prefix,
            )
            for page in pages:
                for obj in page.get("Contents", []):
                    key = str(obj.get("Key", ""))
                    if not key.startswith(prefix):
                        continue
                    parts = key[len(prefix):].split("/")
                    if len(parts) != 2:
                        continue
                    name = parts[1]
                    if name not in _FINGERPRINT_FILES and not name.lower().endswith(".joblib"):
                        continue
                    digest.update("\x1f".join((
                        key,
                        str(obj.get("ETag", "")),
                        str(obj.get("Size", "")),
                        str(obj.get("LastModified", "")),
                    )).encode())
                    digest.update(b"\x1e")
            return digest.hexdigest()
        except Exception:  # noqa: BLE001 - never surfaces paths or keys
            _log.warning("research catalog change check failed; keeping current catalog")
            return None

    def _discover(self) -> ModelRegistry:
        from bremen.platform.models.discovery import discover_models

        result = discover_models(
            self.catalog_uri,
            _s3_client=self.s3_client,
            allowed_workflow_ids=RESEARCH_WORKFLOW_IDS,
            require_runtime_release=True,
        )
        entries = tuple(
            e for e in result.entries if e.workflow_id in RESEARCH_WORKFLOW_IDS
        )
        from bremen.platform.models.release_cache import record_catalog_releases

        record_catalog_releases("research", entries)
        return ModelRegistry(
            entries=entries,
            unavailable_entries=tuple(result.unavailable_entries),
            catalog_status=result.catalog_status,
            candidate_count=result.candidate_count,
            available_count=len(entries),
            rejected_count=result.rejected_count,
            unavailable_count=result.unavailable_count,
            last_discovery_at=result.last_discovery_at,
        )

    def entry(self, model_id: str) -> RegistryModelEntry:
        entry = self.registry().get_entry(model_id)
        if entry is None or entry.availability != "available":
            raise ResearchCatalogError("research_model_not_found", 404)
        return entry

    def release_cache(self):
        if self._cache is None:
            from bremen.platform.models.release_cache import ReleaseCache

            self._cache = ReleaseCache(catalog_uri=self.catalog_uri, s3_client=self.s3_client)
        return self._cache


_catalog: ResearchCatalog | None = None
_catalog_lock = threading.Lock()


def get_research_catalog() -> ResearchCatalog | None:
    """Process-wide research catalog, or ``None`` when not configured."""
    global _catalog
    uri = research_catalog_uri()
    if uri is None:
        return None
    with _catalog_lock:
        if _catalog is None or _catalog.catalog_uri != uri:
            _catalog = ResearchCatalog(
                catalog_uri=uri,
                refresh_seconds=_refresh_seconds(),
                check_seconds=_check_seconds(),
            )
        return _catalog


def set_research_catalog_for_tests(catalog: ResearchCatalog | None) -> None:
    global _catalog
    with _catalog_lock:
        _catalog = catalog
    with _runs_lock:
        _runs.clear()


# ---------------------------------------------------------------------------
# Public projections (no keys, paths, thresholds or artifact hashes)
# ---------------------------------------------------------------------------


def _model_summary(entry: RegistryModelEntry) -> dict[str, Any]:
    release = entry.get_runtime_release() or {}
    return {
        "model_id": entry.model_id,
        "display_name": entry.display_name,
        "workflow_id": entry.workflow_id,
        "model_version": entry.model_version,
        "research_stage": entry._clinical_stage or "research",
        "release_id": release.get("release_id"),
        "release_digest": release.get("manifest_sha256"),
        "research_only": True,
        "clinical_use": CLINICAL_USE,
        "scientifically_certified": False,
        "execution_scope": EXECUTION_SCOPE,
        "real_data_execution": REAL_DATA_POLICY,
    }


def list_research_models(catalog: ResearchCatalog) -> dict[str, Any]:
    registry = catalog.registry()
    models = sorted(
        (_model_summary(e) for e in registry.available_entries),
        key=lambda m: m["model_id"],
    )
    return {
        "namespace": "research",
        "status": (
            "no_valid_models"
            if registry.catalog_status == "available" and not models
            else registry.catalog_status
        ),
        "models": models,
        "candidate_count": registry.candidate_count,
        "available_count": len(models),
        "rejected_count": registry.rejected_count,
        "last_discovery_at": registry.last_discovery_at,
        "research_only": True,
        "clinical_use": CLINICAL_USE,
        "execution_scope": EXECUTION_SCOPE,
    }


_SAFE_LABEL_KEYS = ("status_label", "scientific_status", "clinical_validation")


def _fixtures(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for ref in manifest.get("golden_tests", []):
        if ref.get("role") != "golden_fixture":
            continue
        relative = str(ref.get("relative_path", ""))
        name = relative.rsplit("/", 1)[-1]
        fixture_id = name.removesuffix(".h5")
        out.append({"fixture_id": fixture_id, "sha256": ref.get("sha256"),
                    "size_bytes": ref.get("size_bytes"), "synthetic": True})
    return sorted(out, key=lambda f: f["fixture_id"])


def research_model_detail(catalog: ResearchCatalog, model_id: str) -> dict[str, Any]:
    entry = catalog.entry(model_id)
    from bremen.platform.models.release_cache import ReleaseCacheError

    try:
        manifest = catalog.release_cache().verified_manifest(entry)
    except ReleaseCacheError:
        raise ResearchCatalogError("research_release_unavailable", 503) from None
    detail = _model_summary(entry)
    detail.update({
        "release_verified": True,
        "fixtures": _fixtures(manifest),
        "compatibility": {
            k: manifest.get("compatibility", {}).get(k)
            for k in ("os", "arch", "python_version", "worker_protocol_version")
        },
    })
    return detail


# ---------------------------------------------------------------------------
# Synthetic-fixture execution (Model Runner reuse)
# ---------------------------------------------------------------------------


@dataclass
class ResearchRun:
    run_id: str
    model_id: str
    fixture_id: str
    status: str = "queued"  # queued | preparing | running | completed | failed
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    reference: dict[str, Any] | None = None
    release_digest: str | None = None  # from the Worker result envelope only
    attribution: str = "PENDING"  # WORKER_VERIFIED | NO_WORKER_EXECUTION | MISSING

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "model_id": self.model_id,
            "fixture_id": self.fixture_id, "status": self.status,
            "created_at": self.created_at, "finished_at": self.finished_at,
            "result": self.result, "error": self.error,
            "golden_reference": self.reference,
            "input_kind": "synthetic_fixture", "research_only": True,
            "clinical_use": CLINICAL_USE,
            "runtime_release": {
                "manifest_digest": self.release_digest,
                "attribution": self.attribution,
                "source": "worker_result" if self.release_digest else None,
            },
        }


_runs: OrderedDict[str, ResearchRun] = OrderedDict()
_runs_lock = threading.Lock()


def get_run(run_id: str) -> ResearchRun:
    with _runs_lock:
        run = _runs.get(run_id)
    if run is None:
        raise ResearchCatalogError("research_run_not_found", 404)
    return run


def _safe_scalar_map(value: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(value, Mapping):
        return out
    for key, item in value.items():
        if not isinstance(key, str) or len(key) > 64:
            continue
        if isinstance(item, (bool, int, float)) or item is None or isinstance(item, str) and len(item) <= 128 and "/" not in item:
            out[key] = item
    return out


def _project_research(descriptor, prediction, model_input):
    from bremen.contracts.execution import WorkflowResult

    payload = {
        "workflow_id": descriptor.workflow_id,
        "model_id": descriptor.model_id,
        "model_version": descriptor.model_version,
        "research_only": True,
        "scientifically_certified": False,
        "result": _safe_scalar_map(prediction.result),
        "release_digest": getattr(prediction, "release_digest", "") or None,
    }
    return WorkflowResult(descriptor.workflow_id, "completed", payload=payload)


def _research_failure(exc):
    from bremen.contracts.execution import WorkflowResult
    from bremen.contracts.model_runtime import ModelRuntimeError

    if isinstance(exc, ModelRuntimeError):
        return WorkflowResult(
            RESEARCH_WORKFLOW_ID, "failed",
            payload={"category": exc.category, "safe_reason": str(exc.safe_reason),
                     "release_digest": getattr(exc, "release_digest", "") or None},
            error=exc.category,
        )
    return WorkflowResult(RESEARCH_WORKFLOW_ID, "failed", error="research_execution_failed")


def _descriptor(entry: RegistryModelEntry, cache, runtime=None):
    from bremen.platform.runtime.registry import ModelDescriptor

    if runtime is None:
        from bremen.platform.runtime.subprocess_runtime import SubprocessRuntime

        runtime = SubprocessRuntime(entry=entry, release_cache=cache)
    return ModelDescriptor(
        RESEARCH_WORKFLOW_ID, runtime, _project_research, _research_failure,
        model_id=entry.model_id, model_version=entry.model_version,
        clinical_stage=entry._clinical_stage,
    )


def _golden_reference(installed, fixture_relative: str) -> dict[str, Any] | None:
    import json

    for ref in installed.manifest.get("golden_tests", []):
        if ref.get("role") != "golden_cases":
            continue
        try:
            path = os.path.join(installed.release_dir, ref["relative_path"])
            with open(path, "r", encoding="utf-8") as stream:
                cases = json.load(stream).get("cases", [])
        except (OSError, ValueError, KeyError, AttributeError):
            return None
        for case in cases:
            if case.get("fixture_release_path") == fixture_relative:
                return {"case_id": case.get("case_id"),
                        "expected": _safe_scalar_map(case.get("expected"))}
    return None


def _execute(catalog: ResearchCatalog, run: ResearchRun, runtime=None) -> None:
    from bremen.contracts.model_runtime import ModelInput
    from bremen.platform.runtime.executor import execute_model

    try:
        entry = catalog.entry(run.model_id)
        cache = catalog.release_cache()
        run.status = "preparing"
        installed = cache.install(entry)  # verified, golden-smoked READY release
        fixture_relative = None
        for ref in installed.manifest.get("golden_tests", []):
            if ref.get("role") == "golden_fixture" and str(ref.get("relative_path", "")).rsplit("/", 1)[-1] in (
                f"{run.fixture_id}.h5", run.fixture_id,
            ):
                fixture_relative = ref["relative_path"]
                break
        if fixture_relative is None:
            raise ResearchCatalogError("fixture_not_in_release", 400)
        root = os.path.realpath(installed.release_dir)
        path = os.path.realpath(os.path.join(root, fixture_relative))
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            raise ResearchCatalogError("fixture_not_in_release", 400)
        run.reference = _golden_reference(installed, fixture_relative)
        run.status = "running"
        workflow_result = execute_model(
            _descriptor(entry, cache, runtime),
            ModelInput(workflow_id=installed.manifest["model"]["workflow_id"], container_path=path),
        )
        run.result = {
            "status": workflow_result.status,
            "payload": workflow_result.payload,
            "error": workflow_result.error,
        }
        digest = (workflow_result.payload or {}).get("release_digest")
        if _DIGEST_RE.fullmatch(digest or ""):
            run.release_digest, run.attribution = digest, "WORKER_VERIFIED"
        elif workflow_result.status == "completed":
            # A result without the Worker's release identity is not reportable.
            run.attribution, run.result = "MISSING", None
            raise ResearchCatalogError("release_attribution_missing", 500)
        else:
            run.attribution = "NO_WORKER_EXECUTION"
        run.status = "completed"
    except ResearchCatalogError as exc:
        run.status, run.error = "failed", exc.category
        if run.attribution == "PENDING":
            run.attribution = "NO_WORKER_EXECUTION"
    except Exception as exc:  # noqa: BLE001 - never expose internals
        _log.warning("bremen.research.run.failed\tcategory=%s", getattr(exc, "category", type(exc).__name__))
        run.status, run.error = "failed", "research_execution_failed"
        if run.attribution == "PENDING":
            run.attribution = "NO_WORKER_EXECUTION"
    finally:
        run.finished_at = datetime.now(UTC).isoformat()


def start_fixture_run(
    catalog: ResearchCatalog, model_id: str, body: Any, *, runtime=None, background: bool = True,
) -> ResearchRun:
    """Validate a run request and start it.  Only release fixtures are accepted."""
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    extra = set(body) - {"fixture_id"}
    if extra:
        # Any other input (uploads, S3 sources, patient identifiers, raw data)
        # is real-data research execution, which needs a study authorization.
        raise ResearchCatalogError("study_authorization_required", 403)
    fixture_id = body.get("fixture_id")
    if not isinstance(fixture_id, str) or not fixture_id or len(fixture_id) > 64 or "/" in fixture_id or ".." in fixture_id:
        raise ResearchCatalogError("invalid_fixture_id", 400)
    catalog.entry(model_id)  # 404 before queuing
    run = ResearchRun(run_id=uuid.uuid4().hex, model_id=model_id, fixture_id=fixture_id)
    with _runs_lock:
        _runs[run.run_id] = run
        while len(_runs) > MAX_RUNS:
            _runs.popitem(last=False)
    if background:
        threading.Thread(target=_execute, args=(catalog, run, runtime), daemon=True,
                         name=f"bremen-research-{run.run_id[:8]}").start()
    else:
        _execute(catalog, run, runtime)
    return run


# ---------------------------------------------------------------------------
# Real-data research runs from an H5 measurement container (gated)
# ---------------------------------------------------------------------------
#
# Every entry point below refuses with ``study_authorization_required``
# unless it is handed a StudyAuthorization that covers the exact container
# digest and local execution.  Bremen never issues one itself: the only
# production source is an owner-issued, digest-pinned authorization file on a
# local deployment (:mod:`bremen.platform.research.authorization`); without
# it the gate stays closed.


OP_SCHEMA_INSPECTION = "schema_inspection"
OP_INFERENCE = "inference"
OP_LABELED_EVALUATION = "labeled_evaluation"
OPERATIONS = frozenset({OP_SCHEMA_INSPECTION, OP_INFERENCE, OP_LABELED_EVALUATION})

#: Data-use classes an authorization may declare for a container.  Bremen
#: never infers them: an undeclared container is ``UNDECLARED``.
DATA_USE_REPLAY = "REPLAY_PREVIOUSLY_USED_DATA"
DATA_USE_INDEPENDENT = "INDEPENDENT"
DATA_USE_UNDECLARED = "UNDECLARED"
DATA_USE_CLASSES = frozenset({DATA_USE_REPLAY, DATA_USE_INDEPENDENT})


@dataclass(frozen=True)
class StudyAuthorization:
    """Explicit, container-scoped research study authorization.

    ``operations`` lists what the authorization admits (``schema_inspection``,
    ``inference``, ``labeled_evaluation``); ``labeled_evaluation`` is never
    implied by the others.  ``data_use_classes`` / ``label_sources`` are
    ``(container sha256, value)`` pairs declared by the issuer.
    """

    study_id: str
    approved_container_sha256: frozenset[str]
    execution_location: str = "local"
    data_scope: str = "read_only"
    operations: frozenset[str] = frozenset({OP_SCHEMA_INSPECTION, OP_INFERENCE})
    authorization_id: str | None = None
    expires_at: datetime | None = None
    model_ids: frozenset[str] | None = None  # None: any research model
    subjects: frozenset[str] | None = None  # None: any research user
    data_use_classes: tuple[tuple[str, str], ...] = ()
    label_sources: tuple[tuple[str, str], ...] = ()
    reference: tuple[tuple[str, str], ...] = ()

    def expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or datetime.now(UTC)) >= self.expires_at

    def covers(self, container_sha256: str | None) -> bool:
        return (
            bool(self.study_id)
            and self.execution_location == "local"
            and self.data_scope == "read_only"
            and container_sha256 is not None
            and container_sha256 in self.approved_container_sha256
            and not self.expired()
        )

    def permits(self, operation: str, container_sha256: str | None, *, model_id: str | None = None,
                subject: str | None = None) -> bool:
        """Whether ``operation`` on this exact container is admitted."""
        if operation not in OPERATIONS or operation not in self.operations:
            return False
        if self.model_ids is not None and model_id is not None and model_id not in self.model_ids:
            return False
        if self.subjects is not None and subject not in self.subjects:
            return False
        if operation == OP_LABELED_EVALUATION and self.label_source(container_sha256) is None:
            return False
        return self.covers(container_sha256)

    def data_use_class(self, container_sha256: str | None) -> str:
        return dict(self.data_use_classes).get(container_sha256 or "", DATA_USE_UNDECLARED)

    def label_source(self, container_sha256: str | None) -> str | None:
        return dict(self.label_sources).get(container_sha256 or "")

    def public(self) -> dict[str, Any]:
        """Identity projection safe for API documents (no container digests)."""
        return {
            "authorization_id": self.authorization_id,
            "study_id": self.study_id,
            "operations": sorted(self.operations),
            "execution_location": self.execution_location,
            "data_scope": self.data_scope,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


def _require_authorization(authorization: Any, container_sha256: str | None) -> None:
    if not isinstance(authorization, StudyAuthorization) or not authorization.covers(container_sha256):
        raise ResearchCatalogError("study_authorization_required", 403)


def _release_feature_vector(installed) -> dict[str, Any]:
    import json

    try:
        path = os.path.join(installed.release_dir, "configs", "runtime.json")
        with open(path, "r", encoding="utf-8") as stream:
            block = json.load(stream).get("feature_vector")
    except (OSError, ValueError, AttributeError):
        block = None
    if not isinstance(block, Mapping) or not block.get("feature_set"):
        raise ResearchCatalogError("release_feature_contract_missing", 400)
    return dict(block)


def prepare_container_features(
    catalog: ResearchCatalog, model_id: str, container_path: str, *,
    authorization: Any = None, extractor_records=None, feature_vector: Mapping[str, Any] | None = None,
    progress=None,
):
    """Authorized only: inventory a container and prepare the model's features.

    ``feature_vector`` is the release's verified ``configs/runtime.json``
    ``feature_vector`` block; when given, preparation does not install the
    release (preflight never needs the model environment).  Returns
    ``(preparation, feature_vector, installed_release_or_None)``.
    """
    if not isinstance(authorization, StudyAuthorization):
        raise ResearchCatalogError("study_authorization_required", 403)
    from bremen.platform.research.feature_preparation import prepare_research_features
    from bremen.platform.sources.xrd_session_inventory import (
        build_measurement_inventory,
        sha256_file,
    )

    try:
        digest = sha256_file(container_path)
    except OSError:
        raise ResearchCatalogError("container_unreadable", 400) from None
    _require_authorization(authorization, digest)
    installed = None
    if feature_vector is None:
        entry = catalog.entry(model_id)
        installed = catalog.release_cache().install(entry)
        feature_vector = _release_feature_vector(installed)
    feature_vector = dict(feature_vector)
    inventory = build_measurement_inventory(container_path)
    if inventory.source_sha256 != digest:
        raise ResearchCatalogError("container_changed_during_preparation", 409)
    preparation = prepare_research_features(
        inventory, feature_vector, extractor_records=extractor_records, progress=progress,
    )
    return preparation, feature_vector, installed


def run_prepared_units(
    catalog: ResearchCatalog, model_id: str, preparation, feature_vector: Mapping[str, Any],
    installed=None, *, authorization: Any = None, runtime=None, progress=None,
) -> dict[str, Any]:
    """Authorized only: execute every evaluable unit through the Model Runner.

    Installs the release (verified, golden-smoked READY) when ``installed`` is
    not given.  Not-evaluable units are reported as ``NOT_EVALUABLE`` with
    their reasons; they never produce a result value.
    """
    import tempfile

    from bremen.contracts.model_runtime import ModelInput
    from bremen.platform.research.feature_preparation import (
        STATUS_OK,
        write_worker_input,
    )
    from bremen.platform.runtime.executor import execute_model

    _require_authorization(authorization, preparation.provenance.get("input_source_sha256"))
    entry = catalog.entry(model_id)
    if installed is None:
        installed = catalog.release_cache().install(entry)
    descriptor = _descriptor(entry, catalog.release_cache(), runtime)
    units: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="bremen-research-units-") as tmp:
        for index, unit in enumerate(preparation.units):
            record: dict[str, Any] = {
                "analysis_unit_id": unit.analysis_unit_id,
                "measurement_ids": list(unit.row_measurement_ids or unit.measurement_ids),
            }
            if unit.status != STATUS_OK:
                record.update(status="NOT_EVALUABLE", reasons=list(unit.reasons))
                units.append(record)
            else:
                path = os.path.join(tmp, f"{unit.analysis_unit_id}.h5")
                record["worker_input_sha256"] = write_worker_input(unit, path, feature_vector=feature_vector)
                result = execute_model(
                    descriptor,
                    ModelInput(workflow_id=installed.manifest["model"]["workflow_id"], container_path=path),
                )
                record.update(status=result.status, payload=result.payload, error=result.error)
                units.append(record)
            if progress is not None:
                progress(index + 1, len(preparation.units))
    return {
        "model_id": model_id,
        "research_only": True,
        "clinical_use": CLINICAL_USE,
        "input_kind": "authorized_h5_container",
        "provenance": dict(preparation.provenance),
        "units": units,
    }
