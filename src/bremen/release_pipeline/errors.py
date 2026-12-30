"""Fixed reason-code vocabulary for the release pipeline.

``StageBlocked``: a mandatory input is missing, unresolvable or invalid; the
release must not proceed and nothing is defaulted or invented.
``StageFailed``: a check ran and did not pass (e.g. a golden case mismatch).

Both carry a fixed ``reason_code`` (safe for events) and a short ``detail``
that never contains paths, logged-model ids, credentials or patient data.
"""

from __future__ import annotations

__all__ = ["REASON_CODES", "StageBlocked", "StageError", "StageFailed"]

REASON_CODES = frozenset({
    # environment / orchestration
    "ENVIRONMENT_INCOMPLETE",
    "RUN_ID_INVALID",
    "PREVIOUS_STAGE_MISSING",
    "PREVIOUS_STAGE_NOT_SUCCEEDED",
    "STAGE_REPORT_TAMPERED",
    "RUN_MODEL_MISMATCH",
    "SOURCE_COMMIT_UNAVAILABLE",
    "TOOL_UNAVAILABLE",
    # release inputs: feature library (IR-07), input reader (IR-08), extractor registry
    "FEATURE_LIBRARY_INVALID",
    "FEATURE_LIBRARY_REQUIRED",
    "INPUT_READER_INVALID",
    "RELEASE_INPUTS_INVALID",
    "EXTRACTOR_REGISTRY_AMBIGUOUS",
    "WORKER_DEPENDENCY_UNAVAILABLE",
    # A01 model input
    "INPUT_URI_INVALID",
    "MLFLOW_UNREACHABLE",
    "MLFLOW_CREDENTIALS_INVALID",
    "MLFLOW_VERSION_NOT_FOUND",
    "MLFLOW_VERSION_NOT_READY",
    # A02 artifact
    "MODEL_ARTIFACT_MISSING",
    "MODEL_ARTIFACT_DIGEST_MISMATCH",
    # A03 TOC
    "TOC_MISSING",
    "TOC_TAG_MISSING",
    "TOC_TAG_MISMATCH",
    "TOC_INVALID",
    "TOC_IDENTITY_MISMATCH",
    "TOC_DERIVED_FROM_MISMATCH",
    # A04/A05/A08/A09
    "OUTPUT_CONTRACT_UNRESOLVED",
    "OUTPUT_CONTRACT_INVALID",
    "THRESHOLD_MISMATCH",
    "FEATURE_CONTRACT_MISMATCH",
    "SIGNATURE_MISSING",
    "SIGNATURE_MISMATCH",
    "LABELS_INVALID",
    "PROVENANCE_MISMATCH",
    "PROVENANCE_LABEL_INVALID",
    # A10/A11
    "GRS_UNRESOLVED",
    "GRS_INVALID",
    "GRS_BLOCK_HASH_MISMATCH",
    "GRS_BINDING_MISMATCH",
    "GRS_CASE_COUNT_MISMATCH",
    "GRS_INPUT_HASH_MISMATCH",
    "FIXTURE_FIDELITY_FAILED",
    # model family / build
    "MODEL_FAMILY_UNSUPPORTED",
    "RUNTIME_REQUIREMENTS_INVALID",
    "TARGET_PROBE_FAILED",
    "DEPENDENCY_CLOSURE_UNRESOLVED",
    "DEPENDENCY_CLOSURE_INCOMPLETE",
    "MANIFEST_INVALID",
    "RELEASE_EXISTS_DIFFERENT",
    # ONNX / qualification / worker
    "ONNX_NOT_COMPATIBLE",
    "ONNX_REUSE_INVALID",
    "REUSED_PRIOR_QUALIFICATION",
    "ONNX_EXPORT_FAILED",
    "ONNX_NONDETERMINISTIC",
    "ONNX_PARITY_FAILED",
    "QUALIFICATION_FAILED",
    "ESTIMATOR_MODIFIED",
    "WORKER_IMAGE_BUILD_FAILED",
    "WORKER_VALIDATION_FAILED",
    # publish / deploy / rollback
    "PUBLICATION_CONFLICT",
    "PUBLICATION_VERIFY_FAILED",
    "DEPLOY_NAMESPACE_FORBIDDEN",
    "DEPLOYMENT_NOT_AUTHORIZED",
    "INPUT_REQUEST_INVALID",
    "REQUEST_ARTIFACT_MISMATCH",
    "REQUEST_TOC_MISMATCH",
    "REQUEST_PIPELINE_COMMIT_MISMATCH",
    "RUN_REQUEST_MISMATCH",
    "DEPLOY_STATE_FORBIDDEN",
    "DEPLOY_VERIFY_FAILED",
    "RELEASE_LAYOUT_INVALID",
    "ROLLBACK_NO_TARGET",
    "ROLLBACK_VERIFY_FAILED",
    "JOURNAL_CORRUPT",
    # research catalog mirror (Bremen research namespace)
    "RESEARCH_CATALOG_URI_INVALID",
    "RESEARCH_CATALOG_NOT_CONFIGURED",
    "RESEARCH_CATALOG_CREDENTIALS_REQUIRED",
    "RESEARCH_CATALOG_CREDENTIALS_INVALID",
    "RESEARCH_LEGACY_RELEASE_UNVERIFIED",
    "RESEARCH_CATALOG_SCOPE",
    "RESEARCH_CATALOG_UNAVAILABLE",
    "RESEARCH_CATALOG_CONFLICT",
    # production promotion projection (L2; additive)
    "PROMOTION_RECORD_INVALID",
    "PROMOTION_RECORD_UNTRUSTED",
    "PROMOTION_RECORD_EXPIRED",
    "PROMOTION_RECORD_NOT_YET_VALID",
    "PROMOTION_RECORD_REVOKED",
    "PROMOTION_VERIFIER_UNAVAILABLE",  # additive: signature verifier missing (fail closed)
    "PROMOTED_RELEASE_MISSING",
    "PROMOTED_RELEASE_MISMATCH",
    "PROMOTED_RELEASE_KEY_INVALID",
    "PROMOTED_RELEASE_OBJECT_UNVERIFIED",
    "PRODUCTION_POINTER_INVALID",
    "PRODUCTION_MODEL_CONFLICT",
    "PRODUCTION_PROMOTION_CONFLICT",
    "PROMOTED_RELEASE_NOT_READY",
    "PRODUCTION_CATALOG_UNAVAILABLE",
    "PRODUCTION_CATALOG_NOT_CONFIGURED",
    "PRODUCTION_CATALOG_CREDENTIALS_REQUIRED",
    "RESEARCH_RELEASE_MISMATCH",
    "RESEARCH_RELEASE_KEY_INVALID",
    "RESEARCH_WORKFLOW_REQUIRED",
    "RESEARCH_POINTER_INVALID",
    "RESEARCH_STAGING_EMPTY",
    "RESEARCH_STAGING_CATALOG_STALE",
    # idempotency
    "ALREADY_SUCCEEDED",
    "INTERNAL_ERROR",
})


class StageError(Exception):
    """Base class for reason-coded stage outcomes."""

    status = "failed"

    def __init__(self, reason_code: str, detail: str = "", *, payload: dict | None = None) -> None:
        if reason_code not in REASON_CODES:  # pragma: no cover - programming error
            detail = f"{reason_code}: {detail}"
            reason_code = "INTERNAL_ERROR"
        self.reason_code = reason_code
        self.detail = str(detail)[:500]
        #: Partial stage results (e.g. loading_paths) kept in the stage report.
        self.payload = dict(payload or {})
        super().__init__(f"{reason_code}: {self.detail}")


class StageBlocked(StageError):
    """A mandatory input is missing or invalid: the release is blocked."""

    status = "blocked"


class StageFailed(StageError):
    """A check executed and did not pass."""

    status = "failed"
