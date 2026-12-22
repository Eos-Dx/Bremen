"""Model-agnostic XRD automated model release pipeline (stages 3-10).

Takes one explicit, immutable MLflow model version (``models:/<name>/<int>``)
and drives it through resolution, release construction, ONNX export,
golden qualification, Bremen Worker validation, private publication,
research-staging deployment and rollback.

Everything model-specific comes from the resolved XRD Training Output
Contract (``xrd.training-output-contract.v1``), the output contract it pins
and the Golden Reference Standard block it pins.  There is no per-model
orchestration code in this package.

Status boundaries (never relaxed here): research/staging only; status labels
are propagated unchanged from the contract; no clinical activation; no
``ACTIVE`` / production state; no MLflow writes; no remote publication.
"""

from __future__ import annotations

PIPELINE_SCHEMA_VERSION = "xrd.release-pipeline.v1"
EVENT_SCHEMA = "xrd.release-pipeline.event.v1"
STAGE_REPORT_SCHEMA = "xrd.release-pipeline.stage-report.v1"
PIPELINE_RUN_SCHEMA = "xrd.release-pipeline.run.v1"

STAGES: tuple[str, ...] = (
    "resolve",
    "build",
    "onnx",
    "qualify",
    "worker-validate",
    "publish",
    "deploy",
    "deploy-verify",
    "rollback",
)

__all__ = [
    "EVENT_SCHEMA",
    "PIPELINE_RUN_SCHEMA",
    "PIPELINE_SCHEMA_VERSION",
    "STAGES",
    "STAGE_REPORT_SCHEMA",
]
