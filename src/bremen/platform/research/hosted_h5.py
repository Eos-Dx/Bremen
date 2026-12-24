"""Research execution on existing hosted H5 sources (additive to Research API v1).

Business logic behind ``/demo/api/research/hosted/v1`` (see
:mod:`bremen.api.http.routers.research_hosted`).  Research API v1 itself is
unchanged: its research-source endpoints keep refusing on hosted deployments
and keep requiring an owner-issued study authorization.

Owner policy: research models reuse the existing Bremen hosted H5 sources
under the existing user access and data-processing policies; no separate
per-model authorization is required.  Consequently this module:

- takes only an opaque ``source_id`` returned by the existing hosted catalog
  (``GET /demo/api/h5/containers``); bucket, prefix and object key stay
  server-side and are resolved by the existing source registry against the
  current configuration (never from the client);
- reads the container through the same storage client, credentials, bucket
  and prefix as the MRI path (:func:`bremen.h5_inputs.stage_h5_input`),
  read-only, into a private temporary directory removed after use;
- admits the read under :class:`HostedPolicyAuthorization`, scoped to the
  exact container digest, the requesting research user, ``read_only`` data
  scope and ``schema_inspection`` + ``inference`` (never labeled evaluation).
  It declares no data-use class, so results are ``UNDECLARED`` and never
  ``ranking_eligible``;
- keeps every research-only restriction of v1: release contract and frozen
  threshold read from the verified release, feature-contract compatibility
  through the inventory adapter registry (unknown schema -> not evaluable,
  never guessed), scoring hold honoured, Worker release attribution, the v1
  result document shape, research-only / non-clinical labelling.
"""

from __future__ import annotations

import contextlib
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from bremen.platform.models import research
from bremen.platform.models.research import (
    DATA_USE_UNDECLARED,
    OP_INFERENCE,
    OP_SCHEMA_INSPECTION,
    ResearchCatalog,
    ResearchCatalogError,
    StudyAuthorization,
)
from bremen.platform.research import api_v1 as v1
from bremen.platform.research.feature_extractors import canonical_sha256

SOURCE_HOSTED = "hosted_h5_source"
LOCATION_HOSTED = "hosted"
POLICY_ID = "bremen-hosted-h5-data-processing-policy"
POLICY_BASIS = "existing_hosted_user_access_and_data_processing_policy"
EXECUTION_AUTHORIZED = "AUTHORIZED"
HOSTED_SOURCE_UNAVAILABLE = "hosted_source_unavailable"
HOSTED_STORAGE_NOT_CONFIGURED = "hosted_h5_storage_not_configured"
HOSTED_SOURCE_TOO_LARGE = "hosted_source_too_large"
HOSTED_SOURCE_READ_FAILED = "hosted_source_read_failed"
MAX_JOBS = 200


@dataclass(frozen=True)
class HostedPolicyAuthorization(StudyAuthorization):
    """Read-only admission of one hosted container under the hosted policy.

    Not a study authorization issued by anyone: it records that the existing
    hosted access + data-processing policy admits this research user to read
    this exact container in place.  It covers only ``execution_location ==
    "hosted"`` and ``data_scope == "read_only"``; it never declares a data-use
    class or a label source.
    """

    def covers(self, container_sha256: str | None) -> bool:
        return (
            self.study_id == POLICY_ID
            and self.execution_location == LOCATION_HOSTED
            and self.data_scope == "read_only"
            and container_sha256 is not None
            and container_sha256 in self.approved_container_sha256
            and not self.expired()
        )

    def public(self) -> dict[str, Any]:
        out = super().public()
        out["basis"] = POLICY_BASIS
        return out


def policy_authorization(container_sha256: str, subject: str) -> HostedPolicyAuthorization:
    return HostedPolicyAuthorization(
        study_id=POLICY_ID,
        approved_container_sha256=frozenset({container_sha256}),
        execution_location=LOCATION_HOSTED,
        data_scope="read_only",
        operations=frozenset({OP_SCHEMA_INSPECTION, OP_INFERENCE}),
        authorization_id=POLICY_ID,
        subjects=frozenset({subject}),
    )


# ---------------------------------------------------------------------------
# Reading a hosted container (same storage path as the MRI workflow)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def stage_hosted_source(source_id: str) -> Iterator[str]:
    """Stage one catalog container read-only into a private temp dir.

    Resolution goes through the existing opaque source registry with the
    current bucket/prefix configuration (``consume=False``: the MRI one-shot
    semantics of the id are untouched).  The download uses the same
    :func:`bremen.h5_inputs.stage_h5_input` (default boto3 client and
    credentials) as the MRI path.  The temp directory is removed on exit.
    """
    from bremen.demo_config import read_demo_h5_config
    from bremen.h5_inputs import stage_h5_input
    from bremen.platform.sources.registry import resolve_source_id

    config = read_demo_h5_config()
    if config["h5_bucket"] is None:
        raise ResearchCatalogError(HOSTED_STORAGE_NOT_CONFIGURED, 404)
    try:
        object_key, _filename, size_bytes = resolve_source_id(
            source_id, current_bucket=config["h5_bucket"], current_prefix=config["h5_prefix"], consume=False)
    except ValueError:
        raise ResearchCatalogError(HOSTED_SOURCE_UNAVAILABLE, 404) from None
    if size_bytes > config["upload_max_bytes"]:
        raise ResearchCatalogError(HOSTED_SOURCE_TOO_LARGE, 413)
    with tempfile.TemporaryDirectory(prefix="bremen-research-hosted-") as tmp:
        try:
            path = stage_h5_input(f"s3://{config['h5_bucket']}/{object_key}", staging_dir=tmp)
        except (ValueError, OSError):
            raise ResearchCatalogError(HOSTED_SOURCE_READ_FAILED, 502) from None
        yield str(path)


@dataclass
class HostedHooks:
    """Injection points (tests only)."""

    stager: Callable[[str], contextlib.AbstractContextManager[str]] = stage_hosted_source


_hooks = HostedHooks()


def set_hooks_for_tests(value: HostedHooks | None) -> None:
    global _hooks
    _hooks = value or HostedHooks()
    with _lock:
        _jobs.clear()
        _idempotency.clear()


def _check_source_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or not value.replace("-", "").isalnum():
        raise ResearchCatalogError("invalid_source", 400)
    return value


# ---------------------------------------------------------------------------
# Compatibility
# ---------------------------------------------------------------------------


def compatibility(catalog: ResearchCatalog, owner: str, source_id: str, model_id: str) -> dict[str, Any]:
    """Aggregate compatibility of one hosted container with one research model."""
    from bremen.platform.sources.xrd_session_inventory import (
        build_measurement_inventory,
        sha256_file,
    )

    source_id = _check_source_id(source_id)
    model_id = v1._check_model_id(model_id)
    model_entry = catalog.entry(model_id)
    contract = v1.release_contract(catalog, model_entry)
    with _hooks.stager(source_id) as path:
        digest = sha256_file(path)
        authorization = policy_authorization(digest, owner)
        inventory = build_measurement_inventory(path)
    if inventory.source_sha256 != digest:
        raise ResearchCatalogError("container_changed_during_inspection", 409)
    summary = inventory.summary()
    extractor = v1._required_extractor(contract, catalog, model_entry)
    reasons = []
    if not inventory.supported:
        reasons.append("container_schema_unsupported")
    if extractor["status"] != "INSTALLED":
        reasons.append(str(extractor["status"]))
    if contract.status != "AVAILABLE":
        reasons.extend(contract.reasons)
    return {
        "schema": v1.API_SCHEMA,
        "source": {"kind": SOURCE_HOSTED, "source_id": source_id},
        "source_sha256": digest,
        "authorization": authorization.public(),
        "data_use_class": DATA_USE_UNDECLARED,
        "compatibility": {k: summary[k] for k in ("status", "reasons", "adapter", "identity", "report")},
        "model_compatibility": {
            "model_id": model_id,
            "status": "COMPATIBLE" if not reasons else "NOT_COMPATIBLE",
            "reasons": reasons,
            "feature_contract_id": contract.feature_vector.get("feature_set"),
            "required_extractor": extractor,
            "execution": EXECUTION_AUTHORIZED,
            "scoring": v1._scoring_view(model_id),
        },
        "research_only": True,
        "clinical_use": research.CLINICAL_USE,
    }


# ---------------------------------------------------------------------------
# Jobs (separate store; same ResearchJob document as v1)
# ---------------------------------------------------------------------------

_jobs: OrderedDict[str, v1.ResearchJob] = OrderedDict()
_idempotency: dict[tuple[str, str], str] = {}
_lock = threading.Lock()
_run_lock = threading.Lock()  # one hosted container read at a time


def get_job(owner: str, job_id: str) -> v1.ResearchJob:
    with _lock:
        job = _jobs.get(job_id)
    if job is None or job.owner != owner:
        raise ResearchCatalogError("research_job_not_found", 404)
    return job


def submit_job(catalog: ResearchCatalog, owner: str, body: Any) -> tuple[v1.ResearchJob, bool]:
    if not isinstance(body, Mapping):
        raise ResearchCatalogError("invalid_request", 400)
    if set(body) - {"request_id", "model_id", "source", "operation"}:
        raise ResearchCatalogError("invalid_request", 400)
    request_id = v1._check_request_id(body.get("request_id"))
    model_id = v1._check_model_id(body.get("model_id"))
    operation = body.get("operation", OP_INFERENCE)
    if operation not in v1.JOB_OPERATIONS:
        raise ResearchCatalogError("invalid_operation", 400)
    raw = body.get("source")
    if not isinstance(raw, Mapping) or set(raw) != {"kind", "source_id"} or raw.get("kind") != SOURCE_HOSTED:
        raise ResearchCatalogError("invalid_source", 400)
    source = {"kind": SOURCE_HOSTED, "source_id": _check_source_id(raw.get("source_id"))}
    payload = {"model_id": model_id, "source": source}
    if operation != OP_INFERENCE:
        payload["operation"] = operation
    payload_sha256 = canonical_sha256(payload)
    key = (owner, request_id)
    with _lock:
        existing_id = _idempotency.get(key)
        existing = _jobs.get(existing_id) if existing_id else None
    if existing is not None:
        if existing.payload_sha256 != payload_sha256:
            raise ResearchCatalogError("idempotency_conflict", 409)
        return existing, False
    entry = catalog.entry(model_id)  # 404 before queuing
    job = v1._new_job(entry, owner, request_id, payload_sha256, model_id, source, operation)
    job.job_id = "rh-" + uuid.uuid4().hex
    with _lock:
        raced = _idempotency.get(key)
        if raced is not None and raced in _jobs:
            other = _jobs[raced]
            if other.payload_sha256 != payload_sha256:
                raise ResearchCatalogError("idempotency_conflict", 409)
            return other, False
        _jobs[job.job_id] = job
        _idempotency[key] = job.job_id
        while len(_jobs) > MAX_JOBS:
            _old, old = _jobs.popitem(last=False)
            _idempotency.pop((old.owner, old.request_id), None)
    if v1.hooks().background:
        threading.Thread(target=_run_job, args=(catalog, job), daemon=True,
                         name=f"bremen-research-hosted-{job.job_id[3:11]}").start()
    else:
        _run_job(catalog, job)
    return job, True


def _run_job(catalog: ResearchCatalog, job: v1.ResearchJob) -> None:
    with _run_lock:
        job.status, job.started_at = v1.RUNNING, datetime.now(UTC).isoformat()
        job.progress["phase"] = "starting"
        try:
            entry = catalog.entry(job.model_id)
            contract = v1.release_contract(catalog, entry)
            job.context = v1._context(entry, contract)
            job.progress["phase"] = "verifying_source"
            with _hooks.stager(job.source["source_id"]) as path:
                _run_source(catalog, job, contract, path)
            if job.status != v1.REFUSED:
                v1._finish(job)
        except ResearchCatalogError as exc:
            job.status, job.error = v1.FAILED, exc.category
            job.progress["phase"] = "failed"
            job.finished_at = datetime.now(UTC).isoformat()
        except Exception as exc:  # noqa: BLE001 - never expose internals
            v1._log.warning("bremen.research.hosted.job.failed\tcategory=%s", type(exc).__name__)
            job.status, job.error = v1.FAILED, "research_job_failed"
            job.progress["phase"] = "failed"
            job.finished_at = datetime.now(UTC).isoformat()


def _run_source(catalog: ResearchCatalog, job: v1.ResearchJob, contract: v1.ReleaseContract, path: str) -> None:
    from bremen.platform.research.feature_preparation import STATUS_OK
    from bremen.platform.sources.xrd_session_inventory import sha256_file

    h = v1.hooks()
    digest = sha256_file(path)
    authorization = policy_authorization(digest, job.owner)
    job.data_use_class = DATA_USE_UNDECLARED
    job.authorization = authorization.public()
    input_source = {"kind": SOURCE_HOSTED, "source_id": job.source["source_id"], "source_sha256": digest,
                    "synthetic": False, "data_use_class": DATA_USE_UNDECLARED}
    job.provenance = {"input_source_sha256": digest, "study_id": authorization.study_id,
                      "authorization_id": authorization.authorization_id}
    if contract.status != "AVAILABLE":
        job.outcome = v1.UNAVAILABLE
        job.context["preparation"] = {"status": v1.UNAVAILABLE, "reasons": list(contract.reasons)}
        return
    started = time.monotonic()
    job.progress["phase"] = "inventory"
    records = v1.extractor_records_for(catalog, catalog.entry(job.model_id), contract)
    try:
        prep, feature_vector, _installed = research.prepare_container_features(
            catalog, job.model_id, path, authorization=authorization,
            extractor_records=records, feature_vector=contract.feature_vector,
            progress=v1._set_progress(job, "extraction", "measurements_processed", "measurements_total"),
        )
    finally:
        v1.close_extractor_records(records)
    timings = {"preparation_seconds": round(time.monotonic() - started, 3)}
    provenance = dict(prep.provenance)
    provenance["study_id"] = authorization.study_id
    provenance["authorization_id"] = authorization.authorization_id
    job.provenance = provenance
    extractor = v1.extractor_view(provenance.get("extractor"))
    job.context["preparation"] = {"status": prep.status, "reasons": list(prep.reasons)}
    job.progress["units_total"] = len(prep.units)
    if prep.status != STATUS_OK and not prep.units:
        job.outcome = v1.UNAVAILABLE
        job.results = []
        job.context["timings"] = timings
        return
    hold = None if job.operation == v1.OP_PREFLIGHT else v1.scoring_hold(job.model_id, h.environ())
    if hold is not None or job.operation == v1.OP_PREFLIGHT:
        v1._preflight(job, contract, prep, feature_vector, input_source, extractor, hold, timings)
        return
    started = time.monotonic()
    executed = research.run_prepared_units(
        catalog, job.model_id, prep, feature_vector, None, authorization=authorization, runtime=h.runtime,
        progress=v1._set_progress(job, "scoring", "units_processed", "units_total"),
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
            results.append(v1._result(job, contract, unit_id=uid, workflow=None, input_source=input_source,
                                      extractor=extractor, qc=qc, provenance=unit_provenance,
                                      not_evaluable=unit.get("reasons") or ["unit_not_evaluable"]))
        else:
            results.append(v1._result(job, contract, unit_id=uid, workflow=unit, input_source=input_source,
                                      extractor=extractor, qc=qc, provenance=unit_provenance))
    job.results = results
