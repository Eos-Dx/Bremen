"""Research API v1: model discovery, source selection, schema detection, jobs.

Business logic behind ``/demo/api/research/v1`` (see
:mod:`bremen.api.http.routers.research_v1` and ``docs/api/research-api-v1.md``).
Reuses the research catalog, release cache, Model Runner, inventory adapter
and feature preparation unchanged; it adds no model knowledge.

Invariants:

- Real H5 sources are the primary research input.  Release fixtures are
  *engineering checks* only: labelled ``ENGINEERING_CHECK_ONLY`` and
  ``ranking_eligible: false``; never a substitute for an unavailable source.
- Real-data access needs a study authorization covering the exact container
  digest and the operation (``schema_inspection``, ``inference``,
  ``labeled_evaluation``).  Bremen issues none: the default provider admits
  only an owner-issued, digest-pinned file on a local deployment
  (:mod:`bremen.platform.research.authorization`).  Without it every
  real-source request ends ``study_authorization_required`` before the
  container is read.
- ``data_use_class`` (e.g. ``REPLAY_PREVIOUSLY_USED_DATA`` vs
  ``INDEPENDENT``) comes from the authorization, never from Bremen; only
  ``INDEPENDENT`` evaluated results are ``ranking_eligible``.
- ``BREMEN_RESEARCH_SCORING_HOLD`` names models whose real-data jobs stop
  after preflight (extraction + Worker-input staging, no release install, no
  Worker call) with status ``HELD`` and ``hold.code``
  ``scientific_contract_pending``.
- Every result names the model id + version, the release digest the Worker
  actually executed, the input source id + digest, the feature schema,
  extractor identity + lineage digest, preprocessing identity, research score,
  registered predicted class, the frozen threshold read from the release,
  QC, provenance and qualification status.  A result that cannot be produced
  is ``NOT_EVALUABLE`` or ``UNAVAILABLE`` with reasons; it never carries a
  score or class, and is never reported as negative.
- Research scores are research-only and are never labelled as a clinical
  probability.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bremen.platform.models import research
from bremen.platform.models.research import (
    CLINICAL_USE,
    DATA_USE_INDEPENDENT,
    DATA_USE_UNDECLARED,
    OP_INFERENCE,
    OP_LABELED_EVALUATION,
    OP_SCHEMA_INSPECTION,
    ResearchCatalog,
    ResearchCatalogError,
    StudyAuthorization,
)
from bremen.platform.research.authorization import FileAuthorizationProvider
from bremen.platform.research.feature_extractors import (
    FeatureExtractorError,
    canonical_sha256,
    select_extractor,
)
from bremen.platform.research.sources import (
    ResearchSourceError,
    ResearchSourceRegistry,
    get_source_registry,
)

_log = logging.getLogger(__name__)

API_SCHEMA = "bremen.research-api.v1"
RESULT_SCHEMA = "bremen.research-result.v1"
BATCH_SCHEMA = "bremen.research-batch.v1"
RUNTIME_CONFIG = "configs/runtime.json"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")
MAX_JOBS = 500
MAX_BATCH_SOURCES = 100
MAX_BATCHES = 100

# Job lifecycle
QUEUED, RUNNING, COMPLETED, REFUSED, FAILED, HELD = (
    "QUEUED", "RUNNING", "COMPLETED", "REFUSED", "FAILED", "HELD")
JOB_STATUSES = (QUEUED, RUNNING, COMPLETED, REFUSED, FAILED, HELD)
TERMINAL = frozenset({COMPLETED, REFUSED, FAILED, HELD})
# Per-result status
EVALUATED, NOT_EVALUABLE, UNAVAILABLE = "EVALUATED", "NOT_EVALUABLE", "UNAVAILABLE"
PREFLIGHT_READY = "PREFLIGHT_READY"  # Worker input staged and validated; not scored
RESULT_STATUSES = (EVALUATED, NOT_EVALUABLE, UNAVAILABLE, PREFLIGHT_READY)
PREFLIGHT_COMPLETE = "PREFLIGHT_COMPLETE"
OUTCOMES = (EVALUATED, "PARTIAL", NOT_EVALUABLE, UNAVAILABLE, PREFLIGHT_COMPLETE)
# Job operations
OP_PREFLIGHT = "preflight"
JOB_OPERATIONS = (OP_INFERENCE, OP_PREFLIGHT)
OPERATIONS = (OP_INFERENCE, OP_PREFLIGHT, OP_LABELED_EVALUATION)

SOURCE_RESEARCH = "research_source"
SOURCE_ENGINEERING = "engineering_check"
ENGINEERING_LABEL = "ENGINEERING_CHECK_ONLY"
# Result.extractor.status
EXTRACTOR_SELECTED = "SELECTED"
EXTRACTOR_NOT_APPLICABLE = "NOT_APPLICABLE_RELEASE_FIXTURE"  # fixture is already Worker input
EXTRACTOR_UNAVAILABLE = "UNAVAILABLE"
EXTRACTOR_STATUSES = (EXTRACTOR_SELECTED, EXTRACTOR_NOT_APPLICABLE, EXTRACTOR_UNAVAILABLE)
STUDY_AUTHORIZATION_REQUIRED = "study_authorization_required"
LABELED_EVALUATION_AUTHORIZATION_REQUIRED = "labeled_evaluation_authorization_required"
LABEL_SOURCE_UNAVAILABLE = "label_source_unavailable"
HOLD_CODE = "scientific_contract_pending"
ENV_SCORING_HOLD = "BREMEN_RESEARCH_SCORING_HOLD"
ENV_PREFLIGHT_STAGING_DIR = "BREMEN_RESEARCH_PREFLIGHT_STAGING_DIR"
PREFLIGHT_MEASUREMENTS_SCHEMA = "bremen.research.preflight-measurements.v1"
_REFUSAL_REASONS = {
    STUDY_AUTHORIZATION_REQUIRED: "Real-data research access requires a study authorization covering this exact "
                                  "container and operation; none applies. No synthetic input is substituted.",
    LABELED_EVALUATION_AUTHORIZATION_REQUIRED: "Labeled evaluation requires a separate labeled_evaluation grant "
                                               "naming this label source for this exact container.",
    LABEL_SOURCE_UNAVAILABLE: "No label source provider resolves the authorized label source reference.",
}


# ---------------------------------------------------------------------------
# Injection points (tests only; production defaults keep the gate closed)
# ---------------------------------------------------------------------------


def _no_labels(reference: str, source_sha256: str) -> Mapping[str, int] | None:
    """Production default: no label source provider (labeled evaluation refuses)."""
    return None


@dataclass
class Hooks:
    #: Default: the owner-issued authorization file (local deployments only);
    #: admits nothing when it is not configured.
    authorization_provider: Callable[[str, str, str | None], StudyAuthorization | None] = field(
        default_factory=FileAuthorizationProvider)
    extractor_records: Iterable[Any] | None = None
    runtime: Any = None
    background: bool = True
    sources: ResearchSourceRegistry | None = None
    #: ``(label_source_ref, container_sha256) -> {analysis_unit_id: 0|1}``.
    label_provider: Callable[[str, str], Mapping[str, int] | None] = _no_labels
    env: Mapping[str, str] | None = None

    def source_registry(self) -> ResearchSourceRegistry:
        return self.sources or get_source_registry()

    def environ(self) -> Mapping[str, str]:
        return os.environ if self.env is None else self.env

    def authorization_status(self) -> dict[str, Any]:
        status = getattr(self.authorization_provider, "status", None)
        if callable(status):
            try:
                return dict(status())
            except Exception:  # noqa: BLE001 - never opens the gate
                return {"status": "REFUSED", "reason": "authorization_provider_failed",
                        "authorization": None, "sources_count": 0}
        return {"status": "PROVIDER", "reason": None, "authorization": None, "sources_count": None}


def scoring_hold(model_id: str, env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """The configured scoring hold for ``model_id`` (``None`` when not held)."""
    env = hooks().environ() if env is None else env
    held = {m.strip() for m in (env.get(ENV_SCORING_HOLD) or "").split(",") if m.strip()}
    if model_id not in held:
        return None
    return {"code": HOLD_CODE, "model_id": model_id, "stage": "after_preflight",
            "reason": "Scoring of real data is held for this model until the scientific input contract is "
                      "confirmed; preflight (extraction and Worker-input staging) ran, the Worker did not."}


_hooks = Hooks()


def hooks() -> Hooks:
    return _hooks


def set_hooks_for_tests(value: Hooks | None) -> None:
    global _hooks
    _hooks = value or Hooks()
    with _jobs_lock:
        _jobs.clear()
        _idempotency.clear()
        _batches.clear()
        _batch_idempotency.clear()
    with _contract_lock:
        _contracts.clear()


# ---------------------------------------------------------------------------
# Release contract (read from the verified release, never hard-coded)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseContract:
    status: str  # AVAILABLE | UNAVAILABLE
    reasons: tuple[str, ...]
    release_digest: str | None
    feature_vector: Mapping[str, Any] = field(default_factory=dict)
    manifest: Mapping[str, Any] = field(default_factory=dict)

    @property
    def threshold(self) -> float | None:
        value = self.feature_vector.get("threshold")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return None
        return float(value)

    def frozen_threshold(self) -> dict[str, Any]:
        value = self.threshold
        return {
            "value": value,
            "status": "AVAILABLE" if value is not None else UNAVAILABLE,
            "source": f"release {RUNTIME_CONFIG} feature_vector.threshold",
            "access": "READ_ONLY_IDENTITY",
        }

    def qualification(self) -> dict[str, Any]:
        fv = self.feature_vector
        return {
            "status_label": fv.get("status_label"),
            "scientific_status": fv.get("scientific_status"),
            "clinical_validation": fv.get("clinical_validation"),
            "research_only": True,
            "clinical_use": CLINICAL_USE,
            "scientifically_certified": False,
        }

    def feature_schema(self) -> dict[str, Any]:
        fv = self.feature_vector
        return {
            "feature_contract_id": fv.get("feature_set"),
            "n_features": fv.get("n_features"),
            "dtype": fv.get("dtype"),
            "feature_ordering_sha256": fv.get("feature_ordering_sha256"),
            "worker_aggregation": fv.get("aggregation"),
            "feature_aggregation": fv.get("feature_aggregation"),
            "analysis_unit": fv.get("analysis_unit") or "organ",
            "output_contract_id": fv.get("contract_id"),
        }

    def preprocessing(self) -> dict[str, Any]:
        meta = self.manifest.get("scientific_metadata") or {}
        return {
            "preprocessing_release": meta.get("preprocessing_release"),
            "feature_order_hash": meta.get("feature_order_hash"),
            "config_hash": meta.get("config_hash"),
        }


_contracts: dict[str, ReleaseContract] = {}
_contract_lock = threading.Lock()


def release_contract(catalog: ResearchCatalog, entry: Any) -> ReleaseContract:
    """The release's feature contract + frozen threshold (cached per digest)."""
    from bremen.platform.models.release_cache import ReleaseCacheError

    digest = (entry.get_runtime_release() or {}).get("manifest_sha256")
    with _contract_lock:
        cached = _contracts.get(digest or "")
    if cached is not None:
        return cached
    cache = catalog.release_cache()
    try:
        manifest = cache.verified_manifest(entry)
    except ReleaseCacheError:
        return ReleaseContract(UNAVAILABLE, ("research_release_unavailable",), digest)
    reader = getattr(cache, "verified_config", None)
    if not callable(reader):
        return ReleaseContract(UNAVAILABLE, ("release_config_reader_unavailable",), digest, manifest=manifest)
    try:
        runtime = reader(entry, RUNTIME_CONFIG, manifest=manifest)
    except ReleaseCacheError:
        return ReleaseContract(UNAVAILABLE, ("release_feature_contract_missing",), digest, manifest=manifest)
    block = runtime.get("feature_vector")
    if not isinstance(block, Mapping) or not block.get("feature_set"):
        contract = ReleaseContract(UNAVAILABLE, ("release_feature_contract_missing",), digest, manifest=manifest)
    else:
        contract = ReleaseContract("AVAILABLE", (), digest, dict(block), manifest)
    if digest:
        with _contract_lock:
            _contracts[digest] = contract
    return contract


def extractor_records_for(catalog: Any, entry: Any, contract: ReleaseContract, *,
                          install: bool = True) -> Iterable[Any]:
    """The ``extractor_records`` that serve ``contract``'s release.

    Portable-release rule: research extraction runs the verified
    release-bound extractor only.  A release whose verified manifest declares
    a ``feature_library`` discovers and runs its extractor inside its own
    installed main environment
    (:mod:`bremen.platform.research.release_env_extraction`).  A release that
    declares none gets no extractor (``FEATURE_EXTRACTOR_UNAVAILABLE``):
    image-installed ``xrd.feature_extractors`` entry points are never
    substituted.  An explicitly injected :attr:`Hooks.extractor_records`
    (tests / embedding callers) is used as given.  With ``install=False``
    (status views) a release that is not READY in the local cache is reported
    unavailable instead of being installed.
    """
    from bremen.platform.research.feature_extractors import ExtractorRecord
    from bremen.platform.research.release_env_extraction import (
        PROBLEM_UNAVAILABLE,
        release_env_extractors,
        release_feature_library,
    )

    records = hooks().extractor_records
    if records is not None:
        return records
    if release_feature_library(contract.manifest) is None or catalog is None or entry is None:
        return (ExtractorRecord(entry_point="release:*", problem="release_feature_library_missing"),)
    unavailable = (ExtractorRecord(entry_point="release:*", problem=PROBLEM_UNAVAILABLE),)
    try:
        cache = catalog.release_cache()
        if install:
            installed = cache.install(entry)
        else:
            reference = cache.resolve(entry)
            marker = cache.read_ready(reference.digest)
            if marker is None:
                return (ExtractorRecord(entry_point="release:*", problem="release_environment_not_ready"),)
            installed = cache._installed(reference, marker)
    except Exception:  # noqa: BLE001 - reported as an unavailable extractor
        _log.warning("bremen.research.extractor.release_env_unavailable")
        return unavailable
    if contract.release_digest and installed.manifest_sha256 != contract.release_digest:
        return unavailable
    return release_env_extractors(installed) or unavailable


def close_extractor_records(records: Any) -> None:
    close = getattr(records, "close", None)
    if callable(close):
        close()


def _required_extractor(contract: ReleaseContract, catalog: Any = None, entry: Any = None) -> dict[str, Any]:
    fv = contract.feature_vector
    pin = fv.get("feature_extractor") if isinstance(fv.get("feature_extractor"), Mapping) else None
    out: dict[str, Any] = {"contract_id": fv.get("feature_set"), "pin": dict(pin) if pin else None}
    if contract.status != "AVAILABLE":
        out.update(status=UNAVAILABLE, reasons=list(contract.reasons), installed=None)
        return out
    try:
        records = extractor_records_for(catalog, entry, contract, install=False)
        selected = select_extractor(str(fv["feature_set"]), pin=pin, records=records)
    except FeatureExtractorError as exc:
        out.update(status=exc.category, reasons=[exc.reason], installed=None)
        return out
    out.update(status="INSTALLED", reasons=[], installed=selected.identity(),
               measurement_requirements=dict(selected.requirements))
    return out


def _input_requirements(contract: ReleaseContract, catalog: Any = None, entry: Any = None) -> dict[str, Any]:
    from bremen.platform.sources.xrd_session_inventory import (
        SUPPORTED_FORMATS,
        SUPPORTED_SCHEMA_VERSIONS,
    )

    return {
        "status": contract.status,
        "reasons": list(contract.reasons),
        "primary_input": "real_h5_container",
        "input_kind": "xrd_session_h5",
        "supported_container_formats": sorted(SUPPORTED_FORMATS),
        "supported_schema_versions": sorted(SUPPORTED_SCHEMA_VERSIONS),
        **contract.feature_schema(),
        "required_extractor": _required_extractor(contract, catalog, entry),
        "real_data_execution": research.REAL_DATA_POLICY,
        "study_authorization": ("LOCAL_AUTHORIZATION_ACTIVE"
                                if hooks().authorization_status().get("status") == "ACTIVE" else "NOT_ISSUED"),
    }


def _engineering_checks(contract: ReleaseContract) -> dict[str, Any]:
    fixtures = research._fixtures(contract.manifest) if contract.manifest else []
    return {
        "label": ENGINEERING_LABEL,
        "ranking_eligible": False,
        "description": "Synthetic release fixtures; engineering compatibility checks only.",
        "fixtures": fixtures,
    }


def model_v1(catalog: ResearchCatalog, entry: Any) -> dict[str, Any]:
    contract = release_contract(catalog, entry)
    summary = research._model_summary(entry)
    summary.pop("execution_scope", None)
    summary.update({
        "release_digest": summary.get("release_digest"),
        "input_requirements": _input_requirements(contract, catalog, entry),
        "frozen_threshold": contract.frozen_threshold(),
        "qualification": contract.qualification(),
        "preprocessing": contract.preprocessing(),
        "engineering_checks": _engineering_checks(contract),
        "scoring": _scoring_view(summary["model_id"]),
    })
    return summary


def _scoring_view(model_id: str) -> dict[str, Any]:
    hold = scoring_hold(model_id)
    return {"status": HELD if hold else "AVAILABLE", "hold": hold}


def list_models_v1(catalog: ResearchCatalog) -> dict[str, Any]:
    base = research.list_research_models(catalog)
    registry = catalog.registry()
    models = sorted((model_v1(catalog, e) for e in registry.available_entries),
                    key=lambda m: m["model_id"])
    return {
        "schema": API_SCHEMA,
        "namespace": "research",
        "status": base["status"],
        "models": models,
        "available_count": len(models),
        "last_discovery_at": base["last_discovery_at"],
        "research_only": True,
        "clinical_use": CLINICAL_USE,
    }


def get_model_v1(catalog: ResearchCatalog, model_id: str) -> dict[str, Any]:
    out = model_v1(catalog, catalog.entry(model_id))
    out["schema"] = API_SCHEMA
    return out


# ---------------------------------------------------------------------------
# Sources and schema detection
# ---------------------------------------------------------------------------


def list_sources_v1() -> dict[str, Any]:
    out = hooks().source_registry().listing()
    out["schema"] = API_SCHEMA
    out["synthetic_substitution"] = False
    return out


def authorization_v1() -> dict[str, Any]:
    """Aggregate state of the configured study authorization (no digests, no path)."""
    out = hooks().authorization_status()
    out.update(schema=API_SCHEMA, issued_by_bremen=False, research_only=True)
    return out


def _source_authorization(owner: str, source: Any, digest: str, operation: str,
                          model_id: str | None = None) -> StudyAuthorization:
    h = hooks()
    try:
        value = h.authorization_provider(owner, source.source_id, digest)
    except Exception:  # noqa: BLE001 - a broken provider never opens the gate
        value = None
    if not isinstance(value, StudyAuthorization) or not value.permits(
            operation, digest, model_id=model_id, subject=owner):
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    return value


def detect_schema_v1(catalog: ResearchCatalog | None, source_id: str, model_id: str | None = None,
                     owner: str | None = None) -> dict[str, Any]:
    """Aggregate compatibility report of one authorized source (no patient-level fields).

    Requires a study authorization granting ``schema_inspection`` on this exact
    container; the container is only hashed (to check the scope) before that.
    """
    from bremen.platform.sources.xrd_session_inventory import (
        build_measurement_inventory,
    )

    registry = hooks().source_registry()
    source = registry.resolve(source_id)
    digest = registry.sha256(source)
    authorization = _source_authorization(owner or "", source, digest, OP_SCHEMA_INSPECTION, model_id)
    inventory = build_measurement_inventory(source.path)
    if inventory.source_sha256 != digest:
        raise ResearchCatalogError("container_changed_during_inspection", 409)
    summary = inventory.summary()
    out: dict[str, Any] = {
        "schema": API_SCHEMA,
        "source_id": source.source_id,
        "source_sha256": inventory.source_sha256,
        "authorization": authorization.public(),
        "data_use_class": authorization.data_use_class(digest),
        "compatibility": {
            "status": summary["status"],
            "reasons": summary["reasons"],
            "adapter": summary["adapter"],
            "identity": summary["identity"],
            "report": summary["report"],
        },
    }
    if model_id and catalog is not None:
        model_entry = catalog.entry(model_id)
        contract = release_contract(catalog, model_entry)
        extractor = _required_extractor(contract, catalog, model_entry)
        reasons = []
        if not inventory.supported:
            reasons.append("container_schema_unsupported")
        if extractor["status"] != "INSTALLED":
            reasons.append(str(extractor["status"]))
        inference = authorization.permits(OP_INFERENCE, digest, model_id=model_id, subject=owner)
        out["model_compatibility"] = {
            "model_id": model_id,
            "status": "COMPATIBLE" if not reasons else "NOT_COMPATIBLE",
            "reasons": reasons,
            "feature_contract_id": contract.feature_vector.get("feature_set"),
            "required_extractor": extractor,
            "execution": "AUTHORIZED" if inference else STUDY_AUTHORIZATION_REQUIRED,
            "scoring": _scoring_view(model_id),
        }
    return out


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def _progress() -> dict[str, Any]:
    return {"phase": "queued", "measurements_total": None, "measurements_processed": 0,
            "units_total": None, "units_processed": 0}


@dataclass
class ResearchJob:
    job_id: str
    owner: str
    request_id: str
    payload_sha256: str
    model_id: str
    source: dict[str, Any]
    operation: str = OP_INFERENCE
    model: dict[str, Any] = field(default_factory=dict)
    status: str = QUEUED
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: str | None = None
    finished_at: str | None = None
    refusal: dict[str, Any] | None = None
    hold: dict[str, Any] | None = None
    error: str | None = None
    outcome: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    progress: dict[str, Any] = field(default_factory=_progress)
    data_use_class: str | None = None
    authorization: dict[str, Any] | None = None
    batch_id: str | None = None
    label_source_ref: str | None = None
    evaluation: dict[str, Any] | None = None

    def to_dict(self, *, results_withheld: str | None = None) -> dict[str, Any]:
        engineering = self.source.get("kind") == SOURCE_ENGINEERING
        return {
            "schema": RESULT_SCHEMA,
            "job_id": self.job_id,
            "request_id": self.request_id,
            "payload_sha256": self.payload_sha256,
            "operation": self.operation,
            "status": self.status,
            "outcome": self.outcome,
            "refusal": self.refusal,
            "hold": self.hold,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "model_id": self.model_id,
            "model": dict(self.model),
            "input": dict(self.source),
            "input_label": ENGINEERING_LABEL if engineering else "REAL_H5_SOURCE",
            "data_use_class": None if engineering else (self.data_use_class or DATA_USE_UNDECLARED),
            "authorization": self.authorization,
            "ranking_eligible": (not engineering) and self.outcome in (EVALUATED, "PARTIAL")
            and self.data_use_class == DATA_USE_INDEPENDENT,
            "batch_id": self.batch_id,
            "progress": dict(self.progress),
            "context": self.context,
            "results": [] if results_withheld else self.results,
            "results_withheld": results_withheld,
            "evaluation": self.evaluation,
            "provenance": self.provenance,
            "research_only": True,
            "clinical_use": CLINICAL_USE,
        }


@dataclass
class ResearchBatch:
    batch_id: str
    owner: str
    request_id: str
    payload_sha256: str
    model_id: str
    operation: str
    job_ids: list[str]
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        with _jobs_lock:
            jobs = [_jobs.get(j) for j in self.job_ids]
        counts = dict.fromkeys(JOB_STATUSES, 0)
        entries = []
        for job_id, job in zip(self.job_ids, jobs):
            status = job.status if job is not None else "EXPIRED"
            counts[status] = counts.get(status, 0) + 1
            entries.append({"job_id": job_id, "source_id": (job.source.get("source_id") if job else None),
                            "status": status, "outcome": job.outcome if job else None})
        finished = sum(1 for j in jobs if j is None or j.status in TERMINAL)
        total = len(self.job_ids)
        if finished == total:
            status, done_at = COMPLETED, max((j.finished_at or "" for j in jobs if j is not None), default=None)
        else:
            status = QUEUED if counts[QUEUED] == total else RUNNING
            done_at = None
        return {
            "schema": BATCH_SCHEMA, "batch_id": self.batch_id, "request_id": self.request_id,
            "payload_sha256": self.payload_sha256, "model_id": self.model_id, "operation": self.operation,
            "status": status, "created_at": self.created_at, "finished_at": done_at or None,
            "progress": {"total": total, "finished": finished,
                         "by_status": {k: v for k, v in counts.items() if v}},
            "jobs": entries, "research_only": True, "clinical_use": CLINICAL_USE,
        }


_jobs: OrderedDict[str, ResearchJob] = OrderedDict()
_idempotency: dict[tuple[str, str], str] = {}
_batches: OrderedDict[str, ResearchBatch] = OrderedDict()
_batch_idempotency: dict[tuple[str, str], str] = {}
_jobs_lock = threading.Lock()


def get_job(owner: str, job_id: str) -> ResearchJob:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None or job.owner != owner:
        raise ResearchCatalogError("research_job_not_found", 404)
    return job


def job_document(owner: str, job_id: str) -> dict[str, Any]:
    """The job as returned to its owner.

    Per-unit results of a real source are returned only while a study
    authorization still admits this requester, container and operation;
    otherwise they are withheld (aggregate context stays).
    """
    job = get_job(owner, job_id)
    withheld = None
    if job.source.get("kind") == SOURCE_RESEARCH and job.results:
        digest = job.provenance.get("input_source_sha256")
        operation = OP_LABELED_EVALUATION if job.operation == OP_LABELED_EVALUATION else OP_INFERENCE
        authorization = _authorization(job, hooks(), digest)
        if authorization is None or not authorization.permits(
                operation, digest, model_id=job.model_id, subject=owner):
            withheld = "study_authorization_no_longer_valid"
    return job.to_dict(results_withheld=withheld)


def get_batch(owner: str, batch_id: str) -> ResearchBatch:
    with _jobs_lock:
        batch = _batches.get(batch_id)
    if batch is None or batch.owner != owner:
        raise ResearchCatalogError("research_batch_not_found", 404)
    return batch


def _check_request_id(value: Any) -> str:
    if not isinstance(value, str) or not _REQUEST_ID_RE.fullmatch(value):
        raise ResearchCatalogError("invalid_request_id", 400)
    return value


def _check_model_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ResearchCatalogError("invalid_model_id", 400)
    return value


def _check_source(source: Any, *, research_only: bool = False) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        raise ResearchCatalogError("invalid_source", 400)
    kind = source.get("kind")
    if kind == SOURCE_RESEARCH:
        allowed, key = {"kind", "source_id"}, "source_id"
    elif kind == SOURCE_ENGINEERING and research_only:
        # Synthetic fixtures are engineering checks only: never part of a
        # batch or a labeled evaluation.
        raise ResearchCatalogError("engineering_check_not_allowed_here", 400)
    elif kind == SOURCE_ENGINEERING:
        allowed, key = {"kind", "fixture_id"}, "fixture_id"
    else:
        raise ResearchCatalogError("invalid_source", 400)
    if set(source) - allowed:
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    value = source.get(key)
    if not isinstance(value, str) or not value or len(value) > 64 or "/" in value or ".." in value:
        raise ResearchCatalogError(f"invalid_{key}", 400)
    return {"kind": kind, key: value}


MAX_SELECTED_UNITS = 10
_UNIT_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")


def _check_units(value: Any, source: Mapping[str, Any]) -> list[str] | None:
    """Optional authorized unit selector: analysis-unit ids reported by this API.

    Absent = every prepared unit (default behaviour). It narrows scoring only:
    the authorization, source resolution and preparation are unchanged.
    """
    if value is None:
        return None
    if source["kind"] != SOURCE_RESEARCH:
        raise ResearchCatalogError("invalid_units", 400)
    if (not isinstance(value, list) or not 1 <= len(value) <= MAX_SELECTED_UNITS
            or any(not isinstance(u, str) or not 1 <= len(u) <= 80 or set(u) - _UNIT_ID_CHARS for u in value)
            or len(set(value)) != len(value)):
        raise ResearchCatalogError("invalid_units", 400)
    return sorted(value)


def _validate_body(body: Any) -> tuple[str, str, dict[str, Any], str]:
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    if set(body) - {"request_id", "model_id", "source", "operation", "units"}:
        # Paths, URIs, patient identifiers or raw data are real-data input
        # that only a study authorization could admit.
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    request_id = _check_request_id(body.get("request_id"))
    model_id = _check_model_id(body.get("model_id"))
    operation = body.get("operation", OP_INFERENCE)
    if operation not in JOB_OPERATIONS:
        raise ResearchCatalogError("invalid_operation", 400)
    source = _check_source(body.get("source"))
    if source["kind"] == SOURCE_ENGINEERING and operation != OP_INFERENCE:
        raise ResearchCatalogError("invalid_operation", 400)
    return request_id, model_id, source, operation


def _resolve_source(h: Hooks, source: Mapping[str, Any]) -> None:
    if source["kind"] == SOURCE_RESEARCH:
        try:
            h.source_registry().resolve(source["source_id"])
        except ResearchSourceError as exc:
            raise ResearchCatalogError(exc.category, exc.status_code) from None


def _store_job(job: ResearchJob, key: tuple[str, str]) -> ResearchJob:
    """Register ``job`` under idempotency ``key``; returns the winner of a race."""
    with _jobs_lock:
        raced = _idempotency.get(key)
        if raced is not None and raced in _jobs:
            other = _jobs[raced]
            if other.payload_sha256 != job.payload_sha256:
                raise ResearchCatalogError("idempotency_conflict", 409)
            return other
        _jobs[job.job_id] = job
        _idempotency[key] = job.job_id
        while len(_jobs) > MAX_JOBS:
            _old_id, old = _jobs.popitem(last=False)
            _idempotency.pop((old.owner, old.request_id), None)
    return job


def _existing(owner: str, request_id: str, payload_sha256: str) -> ResearchJob | None:
    with _jobs_lock:
        existing_id = _idempotency.get((owner, request_id))
        existing = _jobs.get(existing_id) if existing_id else None
    if existing is not None and existing.payload_sha256 != payload_sha256:
        raise ResearchCatalogError("idempotency_conflict", 409)
    return existing


def _new_job(entry: Any, owner: str, request_id: str, payload_sha256: str, model_id: str,
             source: dict[str, Any], operation: str, **extra: Any) -> ResearchJob:
    job = ResearchJob(job_id="rj-" + uuid.uuid4().hex, owner=owner, request_id=request_id,
                      payload_sha256=payload_sha256, model_id=model_id, source=source,
                      operation=operation, model=_model_identity(entry), **extra)
    job.context = {"model": dict(job.model)}
    return job


def _gate_or_start(catalog: ResearchCatalog, job: ResearchJob, h: Hooks) -> None:
    if job.source["kind"] == SOURCE_RESEARCH and not _authorization(job, h, None):
        # Gate closed: refuse before the container is read.
        _refuse(job, STUDY_AUTHORIZATION_REQUIRED)
        return
    if h.background:
        threading.Thread(target=_run_job, args=(catalog, job), daemon=True,
                         name=f"bremen-research-job-{job.job_id[3:11]}").start()
    else:
        _run_job(catalog, job)


def submit_job(catalog: ResearchCatalog, owner: str, body: Any) -> tuple[ResearchJob, bool]:
    """Create (or idempotently return) a research job.

    Returns ``(job, created)``.  Same ``request_id`` + same payload returns
    the existing job; a different payload raises ``idempotency_conflict``.
    """
    request_id, model_id, source, operation = _validate_body(body)
    units = _check_units(body.get("units"), source)
    payload = {"model_id": model_id, "source": source}
    if operation != OP_INFERENCE:
        payload["operation"] = operation
    if units is not None:
        payload["units"] = units
    payload_sha256 = canonical_sha256(payload)
    existing = _existing(owner, request_id, payload_sha256)
    if existing is not None:
        return existing, False
    entry = catalog.entry(model_id)  # 404 before queuing
    h = hooks()
    _resolve_source(h, source)
    job = _new_job(entry, owner, request_id, payload_sha256, model_id, source, operation)
    if units is not None:
        job.context["unit_selection"] = list(units)
    stored = _store_job(job, (owner, request_id))
    if stored is not job:
        return stored, False
    _gate_or_start(catalog, job, h)
    return job, True


def submit_evaluation(catalog: ResearchCatalog, owner: str, body: Any) -> tuple[ResearchJob, bool]:
    """Labeled evaluation: a separate operation and a separate grant.

    Requires ``labeled_evaluation`` in the study authorization, a
    ``label_source_ref`` declared for this exact container that equals the
    requested reference, and a label provider that resolves it.  Only
    aggregate evaluation counts are returned; labels never are.
    """
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    if set(body) - {"request_id", "model_id", "source", "label_source"}:
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    request_id = _check_request_id(body.get("request_id"))
    model_id = _check_model_id(body.get("model_id"))
    source = _check_source(body.get("source"), research_only=True)
    label = body.get("label_source")
    if (not isinstance(label, Mapping) or set(label) != {"reference"} or not isinstance(label["reference"], str)
            or not label["reference"] or len(label["reference"]) > 256 or ".." in label["reference"]):
        raise ResearchCatalogError("invalid_label_source", 400)
    reference = label["reference"]
    payload_sha256 = canonical_sha256({"model_id": model_id, "source": source, "operation": OP_LABELED_EVALUATION,
                                       "label_source": reference})
    existing = _existing(owner, request_id, payload_sha256)
    if existing is not None:
        return existing, False
    entry = catalog.entry(model_id)
    h = hooks()
    _resolve_source(h, source)
    job = _new_job(entry, owner, request_id, payload_sha256, model_id, source, OP_LABELED_EVALUATION,
                   label_source_ref=reference)
    stored = _store_job(job, (owner, request_id))
    if stored is not job:
        return stored, False
    _gate_or_start(catalog, job, h)
    return job, True


def submit_batch(catalog: ResearchCatalog, owner: str, body: Any) -> tuple[ResearchBatch, bool]:
    """Batch: one job per registered source, run sequentially, idempotent.

    Same ``request_id`` + same payload returns the existing batch; a
    different payload is ``idempotency_conflict``.  Each source gets its own
    job (own authorization check, own result); ``progress`` counts jobs.
    """
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    if set(body) - {"request_id", "model_id", "sources", "operation"}:
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    request_id = _check_request_id(body.get("request_id"))
    model_id = _check_model_id(body.get("model_id"))
    operation = body.get("operation", OP_INFERENCE)
    if operation not in JOB_OPERATIONS:
        raise ResearchCatalogError("invalid_operation", 400)
    raw = body.get("sources")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_BATCH_SOURCES:
        raise ResearchCatalogError("invalid_sources", 400)
    sources = [_check_source(s, research_only=True) for s in raw]
    if len({s["source_id"] for s in sources}) != len(sources):
        raise ResearchCatalogError("duplicate_sources", 400)
    payload_sha256 = canonical_sha256({"model_id": model_id, "sources": sources, "operation": operation})
    key = (owner, request_id)
    with _jobs_lock:
        existing_id = _batch_idempotency.get(key)
        existing = _batches.get(existing_id) if existing_id else None
    if existing is not None:
        if existing.payload_sha256 != payload_sha256:
            raise ResearchCatalogError("idempotency_conflict", 409)
        return existing, False
    entry = catalog.entry(model_id)
    h = hooks()
    for source in sources:
        _resolve_source(h, source)
    batch_id = "rb-" + uuid.uuid4().hex
    jobs = []
    for index, source in enumerate(sources):
        child_request = f"{batch_id}:{index:03d}"
        child_payload = canonical_sha256({"batch_id": batch_id, "model_id": model_id, "source": source,
                                          "operation": operation})
        jobs.append(_new_job(entry, owner, child_request, child_payload, model_id, source, operation,
                             batch_id=batch_id))
    batch = ResearchBatch(batch_id=batch_id, owner=owner, request_id=request_id, payload_sha256=payload_sha256,
                          model_id=model_id, operation=operation, job_ids=[j.job_id for j in jobs])
    with _jobs_lock:
        raced = _batch_idempotency.get(key)
        if raced is not None and raced in _batches:
            other = _batches[raced]
            if other.payload_sha256 != payload_sha256:
                raise ResearchCatalogError("idempotency_conflict", 409)
            return other, False
        _batches[batch_id] = batch
        _batch_idempotency[key] = batch_id
        while len(_batches) > MAX_BATCHES:
            _old_id, old = _batches.popitem(last=False)
            _batch_idempotency.pop((old.owner, old.request_id), None)
    for job in jobs:
        _store_job(job, (owner, job.request_id))
    runnable = []
    for job in jobs:
        if not _authorization(job, h, None):
            _refuse(job, STUDY_AUTHORIZATION_REQUIRED)
        else:
            runnable.append(job)

    def run_all() -> None:
        for job in runnable:  # sequential: one container read at a time
            _run_job(catalog, job)

    if h.background:
        threading.Thread(target=run_all, daemon=True, name=f"bremen-research-batch-{batch_id[3:11]}").start()
    else:
        run_all()
    return batch, True


def _authorization(job: ResearchJob, h: Hooks, digest: str | None) -> StudyAuthorization | None:
    try:
        value = h.authorization_provider(job.owner, job.source["source_id"], digest)
    except Exception:  # noqa: BLE001 - a broken provider never opens the gate
        return None
    return value if isinstance(value, StudyAuthorization) else None


def _refuse(job: ResearchJob, code: str) -> None:
    job.status, job.outcome = REFUSED, None
    job.refusal = {"code": code, "reason": _REFUSAL_REASONS.get(code, _REFUSAL_REASONS[STUDY_AUTHORIZATION_REQUIRED])}
    job.results = []
    job.progress["phase"] = "refused"
    job.finished_at = datetime.now(UTC).isoformat()


def _finish(job: ResearchJob) -> None:
    job.finished_at = datetime.now(UTC).isoformat()
    if job.status == HELD:
        job.progress["phase"] = "held"
        return
    statuses = {r["status"] for r in job.results}
    if job.operation == OP_PREFLIGHT and PREFLIGHT_READY in statuses:
        job.outcome = PREFLIGHT_COMPLETE
    elif not job.results:
        job.outcome = job.outcome or UNAVAILABLE
    elif statuses == {EVALUATED}:
        job.outcome = EVALUATED
    elif EVALUATED in statuses:
        job.outcome = "PARTIAL"
    elif statuses == {NOT_EVALUABLE}:
        job.outcome = NOT_EVALUABLE
    else:
        job.outcome = UNAVAILABLE
    job.status = COMPLETED
    job.progress["phase"] = "done"


def _run_job(catalog: ResearchCatalog, job: ResearchJob) -> None:
    job.status, job.started_at = RUNNING, datetime.now(UTC).isoformat()
    job.progress["phase"] = "starting"
    try:
        entry = catalog.entry(job.model_id)
        contract = release_contract(catalog, entry)
        selection = job.context.get("unit_selection")
        job.context = _context(entry, contract)
        if selection is not None:
            job.context["unit_selection"] = selection
        if job.source["kind"] == SOURCE_ENGINEERING:
            _run_engineering_check(catalog, job, contract)
        else:
            _run_research_source(catalog, job, contract)
        if job.status != REFUSED:
            _finish(job)
    except ResearchCatalogError as exc:
        if exc.category in _REFUSAL_REASONS:
            _refuse(job, exc.category)
        else:
            job.status, job.error = FAILED, exc.category
            job.progress["phase"] = "failed"
            job.finished_at = datetime.now(UTC).isoformat()
    except Exception as exc:  # noqa: BLE001 - never expose internals
        _log.warning("bremen.research.job.failed\tcategory=%s", type(exc).__name__)
        job.status, job.error = FAILED, "research_job_failed"
        job.progress["phase"] = "failed"
        job.finished_at = datetime.now(UTC).isoformat()


def _model_identity(entry: Any) -> dict[str, Any]:
    """Catalog identity of the requested model (no release download, no source read)."""
    release = entry.get_runtime_release() or {}
    return {"model_id": entry.model_id, "model_version": entry.model_version,
            "release_id": release.get("release_id"),
            "catalog_release_digest": release.get("manifest_sha256")}


def _context(entry: Any, contract: ReleaseContract) -> dict[str, Any]:
    return {
        "model": _model_identity(entry),
        "feature_schema": contract.feature_schema(),
        "preprocessing": contract.preprocessing(),
        "frozen_threshold": contract.frozen_threshold(),
        "qualification": contract.qualification(),
        "release_contract": {"status": contract.status, "reasons": list(contract.reasons),
                             "verified_manifest_digest": contract.release_digest},
    }


def _executed_release(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    digest = (payload or {}).get("release_digest")
    if isinstance(digest, str) and _DIGEST_RE.fullmatch(digest):
        return {"manifest_digest": digest, "attribution": "WORKER_VERIFIED", "source": "worker_result"}
    return {"manifest_digest": None, "attribution": "NO_WORKER_EXECUTION", "source": None}


def _score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def extractor_view(identity: Mapping[str, Any] | None, *, status: str | None = None,
                   contract_id: Any = None) -> dict[str, Any]:
    """Declared ``Result.extractor`` object (every key always present)."""
    identity = identity if isinstance(identity, Mapping) else {}
    if status is None:
        status = EXTRACTOR_SELECTED if identity.get("extractor_id") else EXTRACTOR_UNAVAILABLE
    return {
        "status": status,
        "contract_id": identity.get("contract_id", contract_id),
        "extractor_id": identity.get("extractor_id"),
        "version": identity.get("version"),
        "lineage_digest": identity.get("lineage_sha256"),
        "entry_point": identity.get("entry_point"),
    }


def _result(job: ResearchJob, contract: ReleaseContract, *, unit_id: str, workflow: Mapping[str, Any] | None,
            input_source: Mapping[str, Any], extractor: Mapping[str, Any], qc: Mapping[str, Any],
            provenance: Mapping[str, Any], not_evaluable: Iterable[str] = (),
            preflight: Iterable[str] | None = None) -> dict[str, Any]:
    """One structured result; unavailable values stay ``None`` with reasons."""
    ctx = job.context
    payload = (workflow or {}).get("payload") or {}
    executed = _executed_release(payload)
    out: dict[str, Any] = {
        "analysis_unit_id": unit_id,
        "status": UNAVAILABLE,
        "reasons": [],
        "model": {k: ctx["model"][k] for k in ("model_id", "model_version", "release_id")},
        "executed_release": executed,
        "input_source": dict(input_source),
        "feature_schema": ctx["feature_schema"],
        "extractor": dict(extractor),
        "lineage_sha256": extractor.get("lineage_digest"),
        "preprocessing": ctx["preprocessing"],
        "research_score": None,
        "research_score_kind": "research_score_not_clinical_probability",
        "predicted_class": None,
        "registered_class_label": None,
        "frozen_threshold": ctx["frozen_threshold"],
        "threshold_applied": None,
        "qc": dict(qc),
        "provenance": dict(provenance),
        "qualification": ctx["qualification"],
    }
    not_evaluable = list(not_evaluable)
    if not_evaluable:
        out.update(status=NOT_EVALUABLE, reasons=not_evaluable)
        return out
    if preflight is not None:
        out.update(status=PREFLIGHT_READY, reasons=list(preflight))
        return out
    if workflow is None or workflow.get("status") != "completed":
        reasons = [str(x) for x in (payload.get("category"), payload.get("safe_reason"),
                                    (workflow or {}).get("error")) if x]
        out["reasons"] = list(dict.fromkeys(reasons)) or ["model_execution_unavailable"]
        return out
    result = payload.get("result") or {}
    reasons = []
    if executed["attribution"] != "WORKER_VERIFIED":
        reasons.append("release_attribution_missing")
    score = _score(result.get("probability"))
    if score is None:
        reasons.append("research_score_missing")
    predicted = result.get("prediction")
    if isinstance(predicted, bool) or predicted not in (0, 1):
        reasons.append("predicted_class_missing")
    frozen = contract.threshold
    applied = result.get("threshold_applied")
    if frozen is None:
        reasons.append("frozen_threshold_unavailable")
    elif isinstance(applied, bool) or not isinstance(applied, (int, float)) or float(applied) != frozen:
        reasons.append("threshold_mismatch")
    if reasons:
        out["reasons"] = reasons
        return out
    label = result.get("decision")
    out.update(status=EVALUATED, research_score=score, predicted_class=int(predicted),
               registered_class_label=label if isinstance(label, str) and len(label) <= 64 else None,
               threshold_applied=float(applied))
    return out


def _run_engineering_check(catalog: ResearchCatalog, job: ResearchJob, contract: ReleaseContract) -> None:
    fixture_id = job.source["fixture_id"]
    fixtures = {f["fixture_id"]: f for f in _engineering_checks(contract)["fixtures"]}
    job.progress["phase"] = "scoring"
    run = research.start_fixture_run(catalog, job.model_id, {"fixture_id": fixture_id},
                                     runtime=hooks().runtime, background=False).to_dict()
    input_source = {"kind": SOURCE_ENGINEERING, "source_id": fixture_id,
                    "source_sha256": (fixtures.get(fixture_id) or {}).get("sha256"),
                    "synthetic": True, "label": ENGINEERING_LABEL}
    job.provenance = {"engineering_run_id": run["run_id"], "golden_reference": run.get("golden_reference"),
                      "runtime_release": run.get("runtime_release")}
    extractor = extractor_view(None, status=EXTRACTOR_NOT_APPLICABLE,
                               contract_id=contract.feature_vector.get("feature_set"))
    if run["status"] != "completed":
        job.results = [_result(job, contract, unit_id=fixture_id, workflow={"status": "failed", "error": run["error"]},
                               input_source=input_source, extractor=extractor, qc={}, provenance=job.provenance)]
        return
    job.results = [_result(job, contract, unit_id=fixture_id, workflow=run["result"], input_source=input_source,
                           extractor=extractor,
                           qc={}, provenance=job.provenance)]


def _set_progress(job: ResearchJob, phase: str, processed_key: str, total_key: str) -> Callable[[int, int], None]:
    def update(done: int, total: int) -> None:
        job.progress.update({"phase": phase, processed_key: done, total_key: total})
    return update


def _run_research_source(catalog: ResearchCatalog, job: ResearchJob, contract: ReleaseContract) -> None:
    from bremen.platform.research.feature_preparation import STATUS_OK

    h = hooks()
    registry = h.source_registry()
    try:
        source = registry.resolve(job.source["source_id"])
        job.progress["phase"] = "verifying_source"
        digest = registry.sha256(source)
    except ResearchSourceError as exc:
        raise ResearchCatalogError(exc.category, exc.status_code) from None
    authorization = _authorization(job, h, digest)
    if authorization is None or not authorization.permits(OP_INFERENCE, digest, model_id=job.model_id,
                                                          subject=job.owner):
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    if job.operation == OP_LABELED_EVALUATION and (
            not authorization.permits(OP_LABELED_EVALUATION, digest, model_id=job.model_id, subject=job.owner)
            or authorization.label_source(digest) != job.label_source_ref):
        raise ResearchCatalogError(LABELED_EVALUATION_AUTHORIZATION_REQUIRED, 403)
    job.data_use_class = authorization.data_use_class(digest)
    job.authorization = authorization.public()
    labels = None
    if job.operation == OP_LABELED_EVALUATION:
        try:
            labels = h.label_provider(job.label_source_ref, digest)
        except Exception:  # noqa: BLE001
            labels = None
        if not isinstance(labels, Mapping):
            raise ResearchCatalogError(LABEL_SOURCE_UNAVAILABLE, 403)
    input_source = {"kind": SOURCE_RESEARCH, "source_id": source.source_id, "source_sha256": digest,
                    "synthetic": False, "data_use_class": job.data_use_class}
    job.provenance = {"input_source_sha256": digest, "study_id": authorization.study_id,
                      "authorization_id": authorization.authorization_id}
    if contract.status != "AVAILABLE":
        job.outcome = UNAVAILABLE
        job.context["preparation"] = {"status": UNAVAILABLE, "reasons": list(contract.reasons)}
        return
    started = time.monotonic()
    job.progress["phase"] = "inventory"
    records = extractor_records_for(catalog, catalog.entry(job.model_id), contract)
    try:
        prep, feature_vector, _installed = research.prepare_container_features(
            catalog, job.model_id, source.path, authorization=authorization,
            extractor_records=records, feature_vector=contract.feature_vector,
            progress=_set_progress(job, "extraction", "measurements_processed", "measurements_total"),
        )
    finally:
        close_extractor_records(records)
    timings = {"preparation_seconds": round(time.monotonic() - started, 3)}
    provenance = dict(prep.provenance)
    provenance["study_id"] = authorization.study_id
    provenance["authorization_id"] = authorization.authorization_id
    job.provenance = provenance
    extractor = extractor_view(provenance.get("extractor"))
    job.context["preparation"] = {"status": prep.status, "reasons": list(prep.reasons)}
    selection = job.context.get("unit_selection")
    if selection is not None:
        known = {u.analysis_unit_id for u in prep.units}
        if set(selection) - known:
            _refuse(job, "unit_selection_unknown")
            return
        prep = dataclasses.replace(prep, units=tuple(u for u in prep.units if u.analysis_unit_id in set(selection)))
    job.progress["units_total"] = len(prep.units)
    if prep.status != STATUS_OK and not prep.units:
        job.outcome = UNAVAILABLE
        job.results = []
        job.context["timings"] = timings
        return
    # A hold only stops scoring: an explicit preflight request completes normally.
    hold = None if job.operation == OP_PREFLIGHT else scoring_hold(job.model_id, h.environ())
    if hold is not None or job.operation == OP_PREFLIGHT:
        _preflight(job, contract, prep, feature_vector, input_source, extractor, hold, timings)
        return
    started = time.monotonic()
    executed = research.run_prepared_units(
        catalog, job.model_id, prep, feature_vector, None, authorization=authorization, runtime=h.runtime,
        progress=_set_progress(job, "scoring", "units_processed", "units_total"),
    )
    timings["scoring_seconds"] = round(time.monotonic() - started, 3)
    job.context["timings"] = timings
    by_unit = {u.analysis_unit_id: u.to_dict() for u in prep.units}
    results = []
    for unit in executed["units"]:
        uid = unit["analysis_unit_id"]
        prepared = by_unit.get(uid, {})
        qc = {k: prepared.get(k) for k in ("reasons", "n_rows", "excluded", "measurement_qc")}
        unit_provenance = {"measurement_ids": unit.get("measurement_ids", []),
                           "worker_input_sha256": unit.get("worker_input_sha256"),
                           "input_source_sha256": digest}
        if unit["status"] == "NOT_EVALUABLE":
            results.append(_result(job, contract, unit_id=uid, workflow=None, input_source=input_source,
                                   extractor=extractor, qc=qc, provenance=unit_provenance,
                                   not_evaluable=unit.get("reasons") or ["unit_not_evaluable"]))
        else:
            results.append(_result(job, contract, unit_id=uid, workflow=unit, input_source=input_source,
                                   extractor=extractor, qc=qc, provenance=unit_provenance))
    job.results = results
    if labels is not None:
        job.evaluation = _evaluation(job, labels)


# ---------------------------------------------------------------------------
# Preflight (extraction + Worker-input staging; no install, no Worker call)
# ---------------------------------------------------------------------------


def _staging_dir(env: Mapping[str, str], job_id: str) -> tuple[str | None, str | None]:
    """Private directory retaining preflight artifacts, or ``(None, reason)``."""
    from bremen.platform.research.sources import LOCATION_LOCAL, execution_location

    root = (env.get(ENV_PREFLIGHT_STAGING_DIR) or "").strip()
    if not root:
        return None, "not_configured"
    if execution_location(env) != LOCATION_LOCAL:
        return None, "refused_on_hosted_deployment"
    try:
        info = os.stat(root)
    except OSError:
        return None, "unavailable"
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        return None, "not_private"  # must be an owner-only (0700) directory
    path = os.path.join(root, job_id)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path, None


def _write_measurements(unit: Any, path: str, feature_vector: Mapping[str, Any], n: int) -> None:
    """All extracted measurements of one unit (values, validity, status) for review."""
    import h5py
    import numpy as np

    ids = [m.measurement_id for m in unit.measurements]
    values = np.full((len(ids), n), np.nan, dtype=np.float64)
    valid = np.zeros((len(ids), n), dtype=bool)
    for i, m in enumerate(unit.measurements):
        if len(m.values) == n:
            values[i] = m.values
            valid[i] = m.valid
    with h5py.File(path, "w") as handle:
        handle.attrs["schema"] = PREFLIGHT_MEASUREMENTS_SCHEMA
        handle.attrs["analysis_unit_id"] = unit.analysis_unit_id
        handle.attrs["feature_set"] = str(feature_vector.get("feature_set"))
        handle.attrs["feature_ordering_sha256"] = str(feature_vector.get("feature_ordering_sha256"))
        handle.create_dataset("measurement_ids", data=np.array(ids, dtype=object), dtype=h5py.string_dtype())
        handle.create_dataset("status", data=np.array([m.status for m in unit.measurements], dtype=object),
                              dtype=h5py.string_dtype())
        handle.create_dataset("values", data=values)
        handle.create_dataset("valid", data=valid)
    os.chmod(path, 0o600)


def _check_worker_input(path: str, unit: Any, n: int) -> list[str]:
    """Structural check of a staged Worker input against the release contract."""
    import h5py
    import numpy as np

    with h5py.File(path, "r") as handle:
        matrix = handle["features"][()]
    problems = []
    if matrix.ndim != 2 or matrix.shape[1] != n:
        problems.append("worker_input_shape_mismatch")
    elif matrix.shape[0] != len(unit.row_measurement_ids) or matrix.shape[0] == 0:
        problems.append("worker_input_rows_mismatch")
    if matrix.dtype != np.float64:
        problems.append("worker_input_dtype_mismatch")
    if not bool(np.all(np.isfinite(matrix))):
        problems.append("worker_input_nonfinite")
    return problems


def _count(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _reason_code(reason: str) -> str:
    """Aggregate key of a reason: its code without free-text detail."""
    head, _, rest = reason.partition(":")
    if head == "measurement_not_evaluable" and rest:
        return f"{head}:{rest.partition(':')[0].strip()}"
    return head.strip()


def _preflight(job: ResearchJob, contract: ReleaseContract, prep: Any, feature_vector: Mapping[str, Any],
               input_source: Mapping[str, Any], extractor: Mapping[str, Any], hold: Mapping[str, Any] | None,
               timings: dict[str, Any]) -> None:
    from bremen.platform.research.feature_preparation import (
        STATUS_OK,
        write_worker_input,
    )

    n = int(feature_vector["n_features"])
    staging, staging_problem = _staging_dir(hooks().environ(), job.job_id)
    unit_reasons: dict[str, int] = {}
    measurement_status: dict[str, int] = {}
    measurement_reasons: dict[str, int] = {}
    partial_valid = 0
    rows_total = 0
    staged = 0
    results = []
    started = time.monotonic()
    job.progress["phase"] = "staging"
    with tempfile.TemporaryDirectory(prefix="bremen-research-preflight-") as tmp:
        for index, unit in enumerate(prep.units):
            for m in unit.measurements:
                _count(measurement_status, m.status)
                for reason in m.reasons:
                    _count(measurement_reasons, _reason_code(reason))
                if m.status == STATUS_OK and m.valid and not all(m.valid):
                    partial_valid += 1
            qc = {"reasons": list(unit.reasons), "n_rows": len(unit.rows), "excluded": dict(unit.excluded),
                  "measurement_qc": unit.to_dict()["measurement_qc"]}
            provenance = {"measurement_ids": list(unit.row_measurement_ids or unit.measurement_ids),
                          "worker_input_sha256": None, "worker_input_rows": 0,
                          "input_source_sha256": input_source["source_sha256"]}
            if staging is not None:
                _write_measurements(unit, os.path.join(staging, f"{unit.analysis_unit_id}.measurements.h5"),
                                    feature_vector, n)
            if unit.status != STATUS_OK:
                for reason in unit.reasons:
                    _count(unit_reasons, _reason_code(reason))
                results.append(_result(job, contract, unit_id=unit.analysis_unit_id, workflow=None,
                                       input_source=input_source, extractor=extractor, qc=qc,
                                       provenance=provenance, not_evaluable=list(unit.reasons)))
            else:
                directory = staging or tmp
                path = os.path.join(directory, f"{unit.analysis_unit_id}.worker-input.h5")
                provenance["worker_input_sha256"] = write_worker_input(unit, path, feature_vector=feature_vector)
                os.chmod(path, 0o600)
                problems = _check_worker_input(path, unit, n)
                provenance["worker_input_rows"] = len(unit.rows)
                rows_total += len(unit.rows)
                if problems:
                    for reason in problems:
                        _count(unit_reasons, reason)
                    results.append(_result(job, contract, unit_id=unit.analysis_unit_id, workflow=None,
                                           input_source=input_source, extractor=extractor, qc=qc,
                                           provenance=provenance, not_evaluable=problems))
                else:
                    staged += 1
                    results.append(_result(job, contract, unit_id=unit.analysis_unit_id, workflow=None,
                                           input_source=input_source, extractor=extractor, qc=qc,
                                           provenance=provenance, preflight=[HOLD_CODE] if hold else []))
            job.progress.update(units_processed=index + 1)
    timings["staging_seconds"] = round(time.monotonic() - started, 3)
    job.context["timings"] = timings
    job.context["preflight"] = {
        "units_total": len(prep.units),
        "units_ready": staged,
        "units_not_evaluable": len(prep.units) - staged,
        "not_evaluable_units_by_reason": dict(sorted(unit_reasons.items())),
        "measurements_selected": sum(len(u.measurements) for u in prep.units),
        "measurements_by_status": dict(sorted(measurement_status.items())),
        "measurement_reasons": dict(sorted(measurement_reasons.items())),
        "measurements_partially_valid": partial_valid,
        "selection_skipped": dict(prep.provenance.get("selection_skipped") or {}),
        "worker_input_rows_total": rows_total,
        "worker_input_contract": {"schema": "bremen.feature-vector-h5.v1",
                                  "feature_set": feature_vector.get("feature_set"),
                                  "feature_ordering_sha256": feature_vector.get("feature_ordering_sha256"),
                                  "n_features": n, "dtype": "float64"},
        "aggregation_contract": dict(prep.provenance.get("aggregation_contract") or {}),
        "release_installed": False,
        "worker_invoked": False,
        "staging": {"retained": staging is not None, "reason": staging_problem},
    }
    job.results = results
    if hold is not None:
        job.status, job.hold = HELD, dict(hold)


# ---------------------------------------------------------------------------
# Labeled evaluation (aggregate counts only)
# ---------------------------------------------------------------------------


def _evaluation(job: ResearchJob, labels: Mapping[str, int]) -> dict[str, Any]:
    counts = {"tp": 0, "fp": 0, "tn": 0, "fn": 0}
    labeled = evaluated = unscored = 0
    for result in job.results:
        label = labels.get(result["analysis_unit_id"])
        if label not in (0, 1) or isinstance(label, bool):
            continue
        labeled += 1
        if result["status"] != EVALUATED:
            unscored += 1
            continue
        evaluated += 1
        predicted = result["predicted_class"]
        key = ("tp" if predicted == 1 else "fn") if label == 1 else ("fp" if predicted == 1 else "tn")
        counts[key] += 1
    return {
        "schema": "bremen.research-evaluation.v1",
        "label_source_ref": job.label_source_ref,
        "data_use_class": job.data_use_class,
        "performance_claim": ("ELIGIBLE_INDEPENDENT_EVALUATION" if job.data_use_class == DATA_USE_INDEPENDENT
                              else "NOT_SUPPORTED_" + str(job.data_use_class)),
        "units_total": len(job.results),
        "units_labeled": labeled,
        "units_labeled_evaluated": evaluated,
        "units_labeled_not_scored": unscored,
        "confusion_at_frozen_threshold": counts,
        "threshold": job.context.get("frozen_threshold", {}).get("value"),
    }
