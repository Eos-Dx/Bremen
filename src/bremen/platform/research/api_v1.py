"""Research API v1: model discovery, source selection, schema detection, jobs.

Business logic behind ``/demo/api/research/v1`` (see
:mod:`bremen.api.http.routers.research_v1` and ``docs/api/research-api-v1.md``).
Reuses the research catalog, release cache, Model Runner, inventory adapter
and feature preparation unchanged; it adds no model knowledge.

Invariants:

- Real H5 sources are the primary research input.  Release fixtures are
  *engineering checks* only: labelled ``ENGINEERING_CHECK_ONLY`` and
  ``ranking_eligible: false``; never a substitute for an unavailable source.
- The study-authorization gate stays closed: the default authorization
  provider issues nothing, so every real-source job ends
  ``REFUSED: study_authorization_required`` before the container is read.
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

import logging
import math
import re
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bremen.platform.models import research
from bremen.platform.models.research import (
    CLINICAL_USE,
    ResearchCatalog,
    ResearchCatalogError,
    StudyAuthorization,
)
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
RUNTIME_CONFIG = "configs/runtime.json"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")
MAX_JOBS = 500

# Job lifecycle
QUEUED, RUNNING, COMPLETED, REFUSED, FAILED = "QUEUED", "RUNNING", "COMPLETED", "REFUSED", "FAILED"
TERMINAL = frozenset({COMPLETED, REFUSED, FAILED})
# Per-result status
EVALUATED, NOT_EVALUABLE, UNAVAILABLE = "EVALUATED", "NOT_EVALUABLE", "UNAVAILABLE"

SOURCE_RESEARCH = "research_source"
SOURCE_ENGINEERING = "engineering_check"
ENGINEERING_LABEL = "ENGINEERING_CHECK_ONLY"
# Result.extractor.status
EXTRACTOR_SELECTED = "SELECTED"
EXTRACTOR_NOT_APPLICABLE = "NOT_APPLICABLE_RELEASE_FIXTURE"  # fixture is already Worker input
EXTRACTOR_UNAVAILABLE = "UNAVAILABLE"
EXTRACTOR_STATUSES = (EXTRACTOR_SELECTED, EXTRACTOR_NOT_APPLICABLE, EXTRACTOR_UNAVAILABLE)
STUDY_AUTHORIZATION_REQUIRED = "study_authorization_required"


# ---------------------------------------------------------------------------
# Injection points (tests only; production defaults keep the gate closed)
# ---------------------------------------------------------------------------


def _no_authorization(owner: str, source_id: str, source_sha256: str | None) -> StudyAuthorization | None:
    """Production default: Bremen issues no study authorization."""
    return None


@dataclass
class Hooks:
    authorization_provider: Callable[[str, str, str | None], StudyAuthorization | None] = _no_authorization
    extractor_records: Iterable[Any] | None = None
    runtime: Any = None
    background: bool = True
    sources: ResearchSourceRegistry | None = None

    def source_registry(self) -> ResearchSourceRegistry:
        return self.sources or get_source_registry()


_hooks = Hooks()


def hooks() -> Hooks:
    return _hooks


def set_hooks_for_tests(value: Hooks | None) -> None:
    global _hooks
    _hooks = value or Hooks()
    with _jobs_lock:
        _jobs.clear()
        _idempotency.clear()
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


def _required_extractor(contract: ReleaseContract) -> dict[str, Any]:
    fv = contract.feature_vector
    pin = fv.get("feature_extractor") if isinstance(fv.get("feature_extractor"), Mapping) else None
    out: dict[str, Any] = {"contract_id": fv.get("feature_set"), "pin": dict(pin) if pin else None}
    if contract.status != "AVAILABLE":
        out.update(status=UNAVAILABLE, reasons=list(contract.reasons), installed=None)
        return out
    try:
        selected = select_extractor(str(fv["feature_set"]), pin=pin, records=hooks().extractor_records)
    except FeatureExtractorError as exc:
        out.update(status=exc.category, reasons=[exc.reason], installed=None)
        return out
    out.update(status="INSTALLED", reasons=[], installed=selected.identity(),
               measurement_requirements=dict(selected.requirements))
    return out


def _input_requirements(contract: ReleaseContract) -> dict[str, Any]:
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
        "required_extractor": _required_extractor(contract),
        "real_data_execution": research.REAL_DATA_POLICY,
        "study_authorization": "NOT_ISSUED",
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
        "input_requirements": _input_requirements(contract),
        "frozen_threshold": contract.frozen_threshold(),
        "qualification": contract.qualification(),
        "preprocessing": contract.preprocessing(),
        "engineering_checks": _engineering_checks(contract),
    })
    return summary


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


def detect_schema_v1(catalog: ResearchCatalog | None, source_id: str, model_id: str | None = None) -> dict[str, Any]:
    """Aggregate compatibility report of one authorized source (no patient-level fields)."""
    from bremen.platform.sources.xrd_session_inventory import build_measurement_inventory

    registry = hooks().source_registry()
    source = registry.resolve(source_id)
    inventory = build_measurement_inventory(source.path)
    summary = inventory.summary()
    out: dict[str, Any] = {
        "schema": API_SCHEMA,
        "source_id": source.source_id,
        "source_sha256": inventory.source_sha256,
        "compatibility": {
            "status": summary["status"],
            "reasons": summary["reasons"],
            "adapter": summary["adapter"],
            "identity": summary["identity"],
            "report": summary["report"],
        },
    }
    if model_id and catalog is not None:
        contract = release_contract(catalog, catalog.entry(model_id))
        extractor = _required_extractor(contract)
        reasons = []
        if not inventory.supported:
            reasons.append("container_schema_unsupported")
        if extractor["status"] != "INSTALLED":
            reasons.append(str(extractor["status"]))
        out["model_compatibility"] = {
            "model_id": model_id,
            "status": "COMPATIBLE" if not reasons else "NOT_COMPATIBLE",
            "reasons": reasons,
            "feature_contract_id": contract.feature_vector.get("feature_set"),
            "required_extractor": extractor,
            "execution": STUDY_AUTHORIZATION_REQUIRED,
        }
    return out


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


@dataclass
class ResearchJob:
    job_id: str
    owner: str
    request_id: str
    payload_sha256: str
    model_id: str
    source: dict[str, Any]
    model: dict[str, Any] = field(default_factory=dict)
    status: str = QUEUED
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started_at: str | None = None
    finished_at: str | None = None
    refusal: dict[str, Any] | None = None
    error: str | None = None
    outcome: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        engineering = self.source.get("kind") == SOURCE_ENGINEERING
        return {
            "schema": RESULT_SCHEMA,
            "job_id": self.job_id,
            "request_id": self.request_id,
            "payload_sha256": self.payload_sha256,
            "status": self.status,
            "outcome": self.outcome,
            "refusal": self.refusal,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "model_id": self.model_id,
            "model": dict(self.model),
            "input": dict(self.source),
            "input_label": ENGINEERING_LABEL if engineering else "REAL_H5_SOURCE",
            "ranking_eligible": (not engineering) and self.outcome in (EVALUATED, "PARTIAL"),
            "context": self.context,
            "results": self.results,
            "provenance": self.provenance,
            "research_only": True,
            "clinical_use": CLINICAL_USE,
        }


_jobs: OrderedDict[str, ResearchJob] = OrderedDict()
_idempotency: dict[tuple[str, str], str] = {}
_jobs_lock = threading.Lock()


def get_job(owner: str, job_id: str) -> ResearchJob:
    with _jobs_lock:
        job = _jobs.get(job_id)
    if job is None or job.owner != owner:
        raise ResearchCatalogError("research_job_not_found", 404)
    return job


def _validate_body(body: Any) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    if set(body) - {"request_id", "model_id", "source"}:
        # Paths, URIs, patient identifiers or raw data are real-data input
        # that only a study authorization could admit.
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    request_id, model_id, source = body.get("request_id"), body.get("model_id"), body.get("source")
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise ResearchCatalogError("invalid_request_id", 400)
    if not isinstance(model_id, str) or not model_id or len(model_id) > 128:
        raise ResearchCatalogError("invalid_model_id", 400)
    if not isinstance(source, Mapping):
        raise ResearchCatalogError("invalid_source", 400)
    kind = source.get("kind")
    if kind == SOURCE_RESEARCH:
        allowed, key = {"kind", "source_id"}, "source_id"
    elif kind == SOURCE_ENGINEERING:
        allowed, key = {"kind", "fixture_id"}, "fixture_id"
    else:
        raise ResearchCatalogError("invalid_source", 400)
    if set(source) - allowed:
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    value = source.get(key)
    if not isinstance(value, str) or not value or len(value) > 64 or "/" in value or ".." in value:
        raise ResearchCatalogError(f"invalid_{key}", 400)
    return request_id, model_id, {"kind": kind, key: value}


def submit_job(catalog: ResearchCatalog, owner: str, body: Any) -> tuple[ResearchJob, bool]:
    """Create (or idempotently return) a research job.

    Returns ``(job, created)``.  Same ``request_id`` + same payload returns
    the existing job; a different payload raises ``idempotency_conflict``.
    """
    request_id, model_id, source = _validate_body(body)
    payload_sha256 = canonical_sha256({"model_id": model_id, "source": source})
    with _jobs_lock:
        existing_id = _idempotency.get((owner, request_id))
        existing = _jobs.get(existing_id) if existing_id else None
    if existing is not None:
        if existing.payload_sha256 != payload_sha256:
            raise ResearchCatalogError("idempotency_conflict", 409)
        return existing, False
    entry = catalog.entry(model_id)  # 404 before queuing
    h = hooks()
    if source["kind"] == SOURCE_RESEARCH:
        try:
            h.source_registry().resolve(source["source_id"])
        except ResearchSourceError as exc:
            raise ResearchCatalogError(exc.category, exc.status_code) from None
    job = ResearchJob(job_id="rj-" + uuid.uuid4().hex, owner=owner, request_id=request_id,
                      payload_sha256=payload_sha256, model_id=model_id, source=source,
                      model=_model_identity(entry))
    job.context = {"model": dict(job.model)}
    with _jobs_lock:
        raced = _idempotency.get((owner, request_id))
        if raced is not None and raced in _jobs:
            other = _jobs[raced]
            if other.payload_sha256 != payload_sha256:
                raise ResearchCatalogError("idempotency_conflict", 409)
            return other, False
        _jobs[job.job_id] = job
        _idempotency[(owner, request_id)] = job.job_id
        while len(_jobs) > MAX_JOBS:
            old_id, old = _jobs.popitem(last=False)
            _idempotency.pop((old.owner, old.request_id), None)
    if source["kind"] == SOURCE_RESEARCH and not _authorization(job, h, None):
        # Gate closed: refuse before the container is read.
        _refuse(job, STUDY_AUTHORIZATION_REQUIRED)
        return job, True
    if h.background:
        threading.Thread(target=_run_job, args=(catalog, job), daemon=True,
                         name=f"bremen-research-job-{job.job_id[3:11]}").start()
    else:
        _run_job(catalog, job)
    return job, True


def _authorization(job: ResearchJob, h: Hooks, digest: str | None) -> StudyAuthorization | None:
    try:
        value = h.authorization_provider(job.owner, job.source["source_id"], digest)
    except Exception:  # noqa: BLE001 - a broken provider never opens the gate
        return None
    return value if isinstance(value, StudyAuthorization) else None


def _refuse(job: ResearchJob, code: str) -> None:
    job.status, job.outcome = REFUSED, None
    job.refusal = {
        "code": code,
        "reason": "Real-data research execution requires a study authorization covering this exact "
                  "container; none has been issued. No synthetic input is substituted.",
    }
    job.results = []
    job.finished_at = datetime.now(UTC).isoformat()


def _finish(job: ResearchJob) -> None:
    statuses = {r["status"] for r in job.results}
    if not job.results:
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
    job.finished_at = datetime.now(UTC).isoformat()


def _run_job(catalog: ResearchCatalog, job: ResearchJob) -> None:
    job.status, job.started_at = RUNNING, datetime.now(UTC).isoformat()
    try:
        entry = catalog.entry(job.model_id)
        contract = release_contract(catalog, entry)
        job.context = _context(entry, contract)
        if job.source["kind"] == SOURCE_ENGINEERING:
            _run_engineering_check(catalog, job, contract)
        else:
            _run_research_source(catalog, job, contract)
        if job.status != REFUSED:
            _finish(job)
    except ResearchCatalogError as exc:
        if exc.category == STUDY_AUTHORIZATION_REQUIRED:
            _refuse(job, exc.category)
        else:
            job.status, job.error = FAILED, exc.category
            job.finished_at = datetime.now(UTC).isoformat()
    except Exception as exc:  # noqa: BLE001 - never expose internals
        _log.warning("bremen.research.job.failed\tcategory=%s", type(exc).__name__)
        job.status, job.error = FAILED, "research_job_failed"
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
        "release_contract": {"status": contract.status, "reasons": list(contract.reasons)},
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
            provenance: Mapping[str, Any], not_evaluable: Iterable[str] = ()) -> dict[str, Any]:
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


def _run_research_source(catalog: ResearchCatalog, job: ResearchJob, contract: ReleaseContract) -> None:
    from bremen.platform.research.feature_preparation import STATUS_OK

    h = hooks()
    registry = h.source_registry()
    try:
        source = registry.resolve(job.source["source_id"])
        digest = registry.sha256(source)
    except ResearchSourceError as exc:
        raise ResearchCatalogError(exc.category, exc.status_code) from None
    authorization = _authorization(job, h, digest)
    if authorization is None or not authorization.covers(digest):
        raise ResearchCatalogError(STUDY_AUTHORIZATION_REQUIRED, 403)
    input_source = {"kind": SOURCE_RESEARCH, "source_id": source.source_id, "source_sha256": digest,
                    "synthetic": False}
    prep, feature_vector, installed = research.prepare_container_features(
        catalog, job.model_id, source.path, authorization=authorization,
        extractor_records=h.extractor_records,
    )
    provenance = dict(prep.provenance)
    provenance["study_id"] = authorization.study_id
    job.provenance = provenance
    extractor = extractor_view(provenance.get("extractor"))
    if prep.status != STATUS_OK and not prep.units:
        job.outcome = UNAVAILABLE
        job.results = []
        job.context["preparation"] = {"status": prep.status, "reasons": list(prep.reasons)}
        return
    executed = research.run_prepared_units(catalog, job.model_id, prep, feature_vector, installed,
                                           authorization=authorization, runtime=h.runtime)
    by_unit = {u.analysis_unit_id: u.to_dict() for u in prep.units}
    job.context["preparation"] = {"status": prep.status, "reasons": list(prep.reasons)}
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
