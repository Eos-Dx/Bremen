"""Run context: environment contract, store layout, events and stage reports.

Environment contract (provided by the private runner; see
``docs/mlops/xrd_release_pipeline.md``)::

    XRD_MLFLOW_URI       loopback MLflow tracking URI (read-only use)
    XRD_PRIVATE_STORE    private artifact store root (models, runs, releases)
    XRD_DEPLOY_ROOT      private deployment root (research-staging pointer)
    XRD_EVIDENCE_ROOT    evidence root (events, stage reports, run summary)
    XRD_ONNX_PYTHON      interpreter of the pinned ONNX qualification env
    XRD_MLFLOW_PYTHON    interpreter of the pinned MLflow client env
    XRD_MLFLOW_CREDENTIALS_FILE  (optional) owner-only MLflow credentials file
                         for MLflow basic-auth; given only to MLflow client
                         subprocesses (see mlflow_credentials.py)
    XRD_RUNNER_ID        identity of the private runner
    XRD_WORKFLOW_RUN_ID  (optional) workflow run id; GITHUB_RUN_ID fallback

Evidence layout (``$XRD_EVIDENCE_ROOT/<pipeline_run_id>/``)::

    events.jsonl         xrd.release-pipeline.event.v1 lines (append-only)
    <stage>.json         stage report (xrd.release-pipeline.stage-report.v1)
    <stage>.json.sha256  sha256 of the exact stage-report bytes
    PIPELINE_RUN.json    every stage report hash (xrd.release-pipeline.run.v1)

Events and stage reports never contain filesystem paths, logged-model ids,
credentials or patient data; private locations are referenced as
``store:<relative key>``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bremen.release_pipeline import (
    EVENT_SCHEMA,
    PIPELINE_RUN_SCHEMA,
    STAGE_REPORT_SCHEMA,
)
from bremen.release_pipeline.errors import StageBlocked

__all__ = [
    "ENV_VARS",
    "PipelineEnv",
    "RunContext",
    "canonical_bytes",
    "read_json",
    "sha256_bytes",
    "sha256_file",
    "utc_now",
    "write_json",
]

ENV_VARS = (
    "XRD_MLFLOW_URI",
    "XRD_PRIVATE_STORE",
    "XRD_DEPLOY_ROOT",
    "XRD_EVIDENCE_ROOT",
    "XRD_ONNX_PYTHON",
    "XRD_MLFLOW_PYTHON",
    # Optional owner-only MLflow credentials file (path, never a credential);
    # set by the runner profile only.
    "XRD_MLFLOW_CREDENTIALS_FILE",
    "XRD_RUNNER_ID",
    # Owner trust anchor for deployment authorizations (an OpenSSH
    # allowed-signers file); set by the runner profile, never by a caller.
    "XRD_DEPLOY_ALLOWED_SIGNERS",
    # Current owner-signed standing research deployment policy (v2 deploy
    # records); set by the runner profile, never by a caller.
    "XRD_DEPLOY_POLICY",
    # Bremen research catalog (s3://bucket/prefix/) mirrored by deploy,
    # rollback and research-catalog-sync; empty -> not mirrored.
    "XRD_RESEARCH_CATALOG_URI",
    # Path of the runner's temporary, scoped catalog session credentials
    # (research-catalog-sync workflow only; never a credential value).
    "XRD_RESEARCH_CATALOG_CREDENTIALS_FILE",
    # XRD production serving (production-catalog-sync; additive). Catalog locations and trust-anchor paths
    # come from the runner profile; credential FILE paths only from the production-/engineering-catalog-s3
    # capabilities (never credential values). Engineering = the isolated synthetic-fixture tier.
    "XRD_PRODUCTION_CATALOG_URI",
    "XRD_PRODUCTION_CATALOG_CREDENTIALS_FILE",
    "XRD_PROMOTION_ALLOWED_SIGNERS",
    "XRD_ENGINEERING_CATALOG_URI",
    "XRD_ENGINEERING_CATALOG_CREDENTIALS_FILE",
    "XRD_ENGINEERING_PROMOTION_ALLOWED_SIGNERS",
)
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FORBIDDEN_EVENT_KEYS = frozenset({"path", "paths", "logged_model_id", "patient_id"})


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_bytes(data: Any) -> bytes:
    """Stable on-disk JSON form used for every pipeline record."""
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_json(path: str | os.PathLike[str], data: Any) -> str:
    """Write a JSON record atomically; return the sha256 of its bytes."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = canonical_bytes(data)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    tmp.write_bytes(payload)
    os.replace(tmp, target)
    return sha256_bytes(payload)


def read_json(path: str | os.PathLike[str]) -> Any:
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def deployment_status(stages: Mapping[str, Any]) -> str | None:
    """Deployment status of a run, derived only from its stage records.

    ``VERIFIED`` only when ``deploy-verify`` succeeded for exactly the
    receipt the latest ``deploy`` produced.  A deployment that has not been
    verified, or whose verification failed, is never reported as verified.
    """
    deploy = stages.get("deploy") or {}
    if deploy.get("status") != "succeeded":
        return None
    verify = stages.get("deploy-verify") or {}
    if not verify:
        return "DEPLOYED_UNVERIFIED"
    if verify.get("status") != "succeeded":
        return "VERIFICATION_FAILED"
    if verify.get("receipt_sha256") != deploy.get("receipt_sha256"):
        return "DEPLOYED_UNVERIFIED"  # verified an earlier receipt, not this one
    return "VERIFIED"


@dataclass(frozen=True)
class PipelineEnv:
    """The runner-provided environment contract (values are never logged)."""

    values: Mapping[str, str]

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> PipelineEnv:
        source = os.environ if environ is None else environ
        values = {key: source.get(key, "") for key in ENV_VARS}
        values["XRD_WORKFLOW_RUN_ID"] = (
            source.get("XRD_WORKFLOW_RUN_ID") or source.get("GITHUB_RUN_ID") or ""
        )
        return cls(values=values)

    def require(self, *names: str) -> None:
        missing = [name for name in names if not self.values.get(name)]
        if missing:
            raise StageBlocked("ENVIRONMENT_INCOMPLETE", ",".join(sorted(missing)))

    def get(self, name: str) -> str:
        return self.values.get(name, "")

    @property
    def store(self) -> Path:
        self.require("XRD_PRIVATE_STORE")
        return Path(self.values["XRD_PRIVATE_STORE"]).resolve()

    @property
    def evidence_root(self) -> Path:
        self.require("XRD_EVIDENCE_ROOT")
        return Path(self.values["XRD_EVIDENCE_ROOT"]).resolve()

    @property
    def deploy_root(self) -> Path:
        self.require("XRD_DEPLOY_ROOT")
        return Path(self.values["XRD_DEPLOY_ROOT"]).resolve()


@dataclass
class RunContext:
    """One pipeline run: identity, private locations and evidence writers."""

    run_id: str
    env: PipelineEnv
    model_uri: str = ""
    labels: list[str] = field(default_factory=list)
    release_id: str | None = None
    manifest_sha256: str | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not _RUN_ID.match(self.run_id):
            raise StageBlocked("RUN_ID_INVALID", "pipeline_run_id")

    # -- locations -------------------------------------------------------

    @property
    def run_dir(self) -> Path:
        return self.env.store / "runs" / self.run_id

    def stage_dir(self, stage: str) -> Path:
        path = self.run_dir / stage
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    @property
    def evidence_dir(self) -> Path:
        path = self.env.evidence_root / self.run_id
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def store_key(self, path: str | os.PathLike[str]) -> str:
        """Path-free reference to a private store location."""
        relative = Path(path).resolve().relative_to(self.env.store)
        return f"store:{relative.as_posix()}"

    def from_store_key(self, key: str) -> Path:
        if not key.startswith("store:"):
            raise StageBlocked("STAGE_REPORT_TAMPERED", "store key")
        relative = key[len("store:"):]
        if relative.startswith("/") or ".." in relative.split("/"):
            raise StageBlocked("STAGE_REPORT_TAMPERED", "store key")
        return self.env.store / relative

    # -- events ----------------------------------------------------------

    def emit(
        self,
        stage: str,
        event: str,
        *,
        duration_s: float | None = None,
        reason_code: str | None = None,
        counts: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "schema": EVENT_SCHEMA,
            "pipeline_run_id": self.run_id,
            "stage": stage,
            "event": event,
            "utc": utc_now(),
            "model_uri": self.model_uri,
            "labels": list(self.labels),
        }
        if self.request_id:
            record["request_id"] = self.request_id
        if self.release_id:
            record["release_id"] = self.release_id
        if self.manifest_sha256:
            record["manifest_sha256"] = self.manifest_sha256
        if duration_s is not None:
            record["duration_s"] = round(float(duration_s), 3)
        if reason_code is not None:
            record["reason_code"] = reason_code
        if counts:
            record["counts"] = dict(counts)
        if _FORBIDDEN_EVENT_KEYS & set(record):  # pragma: no cover - defensive
            raise ValueError("event carries a forbidden key")
        line = json.dumps(record, sort_keys=True, separators=(",", ":"))
        with open(self.evidence_dir / "events.jsonl", "a", encoding="utf-8") as stream:
            stream.write(line + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return record

    # -- stage reports ---------------------------------------------------

    def run_summary_path(self) -> Path:
        return self.evidence_dir / "PIPELINE_RUN.json"

    def read_run_summary(self) -> dict[str, Any]:
        path = self.run_summary_path()
        if not path.is_file():
            return {
                "schema": PIPELINE_RUN_SCHEMA,
                "pipeline_run_id": self.run_id,
                "model_uri": self.model_uri,
                "stages": {},
            }
        return read_json(path)

    def write_stage_report(self, stage: str, report: Mapping[str, Any]) -> str:
        body = dict(report)
        body["schema"] = STAGE_REPORT_SCHEMA
        body["pipeline_run_id"] = self.run_id
        body["stage"] = stage
        if self.request_id:
            body["request_id"] = self.request_id
        digest = write_json(self.evidence_dir / f"{stage}.json", body)
        (self.evidence_dir / f"{stage}.json.sha256").write_text(
            f"{digest}  {stage}.json\n", encoding="utf-8",
        )
        summary = self.read_run_summary()
        if summary.get("model_uri") and self.model_uri and summary["model_uri"] != self.model_uri:
            raise StageBlocked("RUN_MODEL_MISMATCH", "pipeline run bound to another model")
        summary["model_uri"] = summary.get("model_uri") or self.model_uri
        summary.setdefault("stages", {})[stage] = {
            "status": body.get("status"),
            "reason_code": body.get("reason_code"),
            "report_sha256": digest,
            "finished_utc": body.get("finished_utc"),
        }
        results = body.get("results") if isinstance(body.get("results"), dict) else {}
        if stage in ("deploy", "deploy-verify") and results.get("receipt_sha256"):
            summary["stages"][stage]["receipt_sha256"] = results["receipt_sha256"]
        for key in ("release_id", "manifest_sha256", "request_id"):
            if body.get(key):
                summary[key] = body[key]
        if stage == "resolve" and body.get("request"):
            summary["request"] = body["request"]
        summary["labels"] = list(self.labels) or summary.get("labels", [])
        statuses = [entry.get("status") for entry in summary["stages"].values()]
        summary["outcome"] = (
            "FAILED" if "failed" in statuses
            else "BLOCKED" if "blocked" in statuses
            else "SUCCEEDED"
        )
        summary["stages_completed"] = sorted(summary["stages"])
        deployment = deployment_status(summary["stages"])
        if deployment:
            summary["deployment_status"] = deployment
        else:
            summary.pop("deployment_status", None)
        summary["updated_utc"] = utc_now()
        chain = hashlib.sha256()
        for name in sorted(summary["stages"]):
            chain.update(f"{name}:{summary['stages'][name]['report_sha256']}\n".encode())
        summary["stage_reports_sha256"] = chain.hexdigest()
        write_json(self.run_summary_path(), summary)
        return digest

    def load_stage_report(self, stage: str, *, require_success: bool = True) -> dict[str, Any]:
        """Load a previous stage's report and verify it against the run summary."""
        path = self.evidence_dir / f"{stage}.json"
        if not path.is_file():
            raise StageBlocked("PREVIOUS_STAGE_MISSING", stage)
        summary = self.read_run_summary()
        expected = (summary.get("stages") or {}).get(stage, {}).get("report_sha256")
        if not expected or sha256_file(path) != expected:
            raise StageBlocked("STAGE_REPORT_TAMPERED", stage)
        report = read_json(path)
        if require_success and report.get("status") != "succeeded":
            raise StageBlocked("PREVIOUS_STAGE_NOT_SUCCEEDED", stage)
        if self.model_uri and report.get("model_uri") != self.model_uri:
            raise StageBlocked("RUN_MODEL_MISMATCH", stage)
        return report

    def report_sha256(self, stage: str) -> str | None:
        return ((self.read_run_summary().get("stages") or {}).get(stage) or {}).get(
            "report_sha256"
        )


def ensure_sequence(value: Any) -> Sequence[Any]:
    return value if isinstance(value, (list, tuple)) else []
