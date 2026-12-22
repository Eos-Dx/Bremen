"""Standalone execution of the ``requirements`` / ``validate`` / ``predict``
operations against one local Model Release.

This is the ML-owned scientific execution path.  It uses the unchanged model
package runtimes and the neutral IR-02 JSON codecs.  Harness concerns
(installation, supervision, process limits, activation) are deliberately not
implemented here.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from bremen.contracts.model_runtime import (
    ModelConfigurationRequiredError,
    ModelInferenceFailedError,
    ModelInputInvalidError,
    ModelPreprocessingFailedError,
    ModelRuntimeError,
)
from bremen.contracts.worker_protocol import (
    ERROR_CODE_INFERENCE_FAILED,
    ERROR_CODE_INPUT_INVALID,
    ERROR_CODE_MODEL_NOT_READY,
    ERROR_CODE_PROTOCOL_ERROR,
    ERROR_CODE_QC_FAILED,
    RESULT_STATUS_ERROR,
    RESULT_STATUS_OK,
    WorkerError,
    WorkerProtocolError,
    WorkerRequest,
    WorkerResult,
    encode_model_requirements,
    encode_model_validation,
    encode_runtime_prediction,
)
from bremen.ml_plugin.errors import (
    PluginArtifactError,
    PluginContractRejection,
    PluginError,
    PluginInputError,
    PluginReleaseError,
)
from bremen.ml_plugin.release import (
    ReleaseConfig,
    apply_feature_library_backend,
    apply_preprocessing_environment,
    file_sha256,
    load_release_config,
    manifest_file_digests,
)
from bremen.ml_plugin.variants import (
    CONTRACT_FEATURE_VECTOR_VARIANT,
    VariantSpec,
    build_model_input,
    contract_pins,
    contract_variant_spec,
    load_feature_vector_runtime,
    load_runtime,
    runtime_pins,
    variant_spec,
)

__all__ = [
    "execute_operation",
    "runtime_for_requirements",
]

RuntimeLoader = Callable[..., Any]


def runtime_for_requirements(spec: VariantSpec, config: ReleaseConfig | None = None) -> Any:
    """Construct the runtime needed to describe requirements.

    No artifact is deserialized: ``model_requirements()`` is static
    model-owned metadata, and the release avoids touching the artifact until a
    scientific operation actually needs it.
    """
    if spec.runtime_kind == "bremen":
        from bremen.model_packages.bremen_v01 import BremenRuntime

        return BremenRuntime(None)
    if spec.runtime_kind == "aramina":
        from bremen.ml_plugin.variants import ArtifactEntry
        from bremen.model_packages.aramina_v0213 import AraminaRuntime

        return AraminaRuntime(
            entry=ArtifactEntry(spec, artifact_path="", checksum=spec.artifact_checksum)
        )
    if spec.runtime_kind in ("feature_vector", "contract_feature_vector"):
        from bremen.ml_plugin.feature_vector import FeatureVectorRuntime

        return FeatureVectorRuntime(
            pins=runtime_pins(spec, config) if config is not None else contract_pins(spec),
            workflow_id=spec.workflow_id,
            model_id=spec.model_id,
        )
    raise PluginReleaseError("unknown_runtime_kind")


def _error_result(
    request: WorkerRequest,
    code: str,
    safe_reason: str,
    details: dict[str, Any] | None = None,
) -> WorkerResult:
    return WorkerResult(
        protocol=request.protocol,
        request_id=request.request_id,
        operation=request.operation,
        model_id=request.model_id,
        release_digest=request.release_digest,
        status=RESULT_STATUS_ERROR,
        payload=None,
        error=WorkerError(code=code, safe_reason=safe_reason, details=details),
    )


def _error_details(exc: BaseException) -> dict[str, Any] | None:
    """Extract safe structured details from Aramina errors for transport.

    Returns only already-sanitized diagnostic fields. Never includes
    traceback, exception text, paths, patient data, or artifact internals.
    ``preprocessing_diagnostic`` is transported as the structured dict the
    public Aramina contract defines — never coerced to a string.

    Contract rejections transport exactly their ``REJ_*`` rejection code
    and the contract id.
    """
    if isinstance(exc, PluginContractRejection):
        return {
            "rejection_code": exc.rejection_code,
            "contract_id": exc.contract_id,
        }
    try:
        from bremen.model_packages.aramina_v0213.errors import AraminaWorkflowError
    except Exception:  # pragma: no cover - defensive import guard
        return None

    if not isinstance(exc, AraminaWorkflowError):
        return None

    details: dict[str, Any] = {"aramina_error_code": exc.code}
    if exc.code != "ARAMINA_UNSUPPORTED_INPUT":
        return details

    # ``stage`` is already normalized to the allowlisted failure vocabulary by
    # ``AraminaWorkflowError``; only transport it when present.
    stage = getattr(exc, "stage", None)
    if isinstance(stage, str) and stage:
        details["failure_stage"] = stage

    diagnostic = getattr(exc, "preprocessing_diagnostic", None)
    if isinstance(diagnostic, Mapping) and diagnostic:
        # Already sanitized by the Aramina package's safe diagnostic helper;
        # copy so the worker never shares mutable state with the exception.
        details["preprocessing_diagnostic"] = dict(diagnostic)

    return details


def _safe_reason(exc: BaseException) -> str:
    if isinstance(exc, PluginError):
        reason = exc.safe_reason or exc.code
        return reason if isinstance(reason, str) and reason else exc.code
    if isinstance(exc, WorkerProtocolError):
        return "protocol_error"
    if isinstance(exc, ModelRuntimeError):
        reason = exc.safe_reason
        if isinstance(reason, str) and reason:
            return reason
        return exc.category or "model_runtime_error"
    try:
        from bremen.model_packages.aramina_v0213.errors import (
            AraminaWorkflowError,
        )
    except Exception:  # pragma: no cover - defensive import guard
        AraminaWorkflowError = ()  # type: ignore[assignment]
    if isinstance(exc, AraminaWorkflowError):
        code = exc.code if isinstance(exc.code, str) else "ARAMINA_EXECUTION_FAILED"
        stage = getattr(exc, "stage", None)
        if code == "ARAMINA_UNSUPPORTED_INPUT" and isinstance(stage, str) and stage:
            return f"{code}:{stage}"
        return code
    return "inference_failed"


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, PluginContractRejection):
        return exc.worker_error_code
    if isinstance(exc, PluginInputError):
        return ERROR_CODE_INPUT_INVALID
    if isinstance(exc, PluginArtifactError):
        return ERROR_CODE_MODEL_NOT_READY
    if isinstance(exc, PluginReleaseError):
        return ERROR_CODE_PROTOCOL_ERROR
    if isinstance(exc, ModelInputInvalidError):
        return ERROR_CODE_INPUT_INVALID
    if isinstance(exc, ModelConfigurationRequiredError):
        return ERROR_CODE_MODEL_NOT_READY
    if isinstance(exc, ModelInferenceFailedError):
        return ERROR_CODE_INFERENCE_FAILED
    if isinstance(exc, ModelPreprocessingFailedError):
        return ERROR_CODE_QC_FAILED
    if isinstance(exc, ModelRuntimeError):
        return ERROR_CODE_INFERENCE_FAILED
    try:
        from bremen.model_packages.aramina_v0213.errors import (
            AraminaWorkflowError,
        )
    except Exception:  # pragma: no cover - defensive import guard
        AraminaWorkflowError = ()  # type: ignore[assignment]
    if isinstance(exc, AraminaWorkflowError):
        if exc.code == "ARAMINA_INVALID_REQUEST":
            return ERROR_CODE_INPUT_INVALID
        if exc.code == "ARAMINA_UNSUPPORTED_INPUT":
            return ERROR_CODE_QC_FAILED
        if exc.code in {
            "ARAMINA_UNSUPPORTED_ARTIFACT",
            "ARAMINA_ARTIFACT_INTEGRITY_FAILED",
            "ARAMINA_MODEL_IDENTITY_MISMATCH",
        }:
            return ERROR_CODE_MODEL_NOT_READY
        return ERROR_CODE_INFERENCE_FAILED
    return ERROR_CODE_INFERENCE_FAILED


def _verify_contract_release_binding(
    request: WorkerRequest, spec: VariantSpec, config: ReleaseConfig,
) -> None:
    """Bind a contract-driven release's pins to the requested manifest digest.

    The pins live in ``configs/runtime.json`` and the output contract file;
    both must carry exactly the bytes the digest-bound manifest declares.
    """
    if request.model_id != spec.model_id:
        raise PluginReleaseError("model_identity_mismatch")
    if request.release_digest != config.manifest_sha256:
        raise PluginReleaseError("release_digest_mismatch")
    declared = manifest_file_digests(config.release_dir)
    for relative in ("configs/runtime.json", config.output_contract_relative_path):
        if not relative or declared.get(relative) != file_sha256(
            os.path.join(config.release_dir, *relative.split("/"))
        ):
            raise PluginReleaseError("release_file_digest_mismatch")
    pins = runtime_pins(spec, config)
    if config.artifact_sha256 != pins.estimator_sha256:
        raise PluginContractRejection(
            "REJ_IDENTITY",
            worker_error_code=pins.worker_code_by_rejection["REJ_IDENTITY"],
            contract_id=pins.contract_id,
        )


def _verify_release_binding(
    request: WorkerRequest, spec: VariantSpec, config: ReleaseConfig,
) -> None:
    if spec.runtime_kind == "contract_feature_vector":
        _verify_contract_release_binding(request, spec, config)
        return
    if config.release_id != spec.release_id:
        raise PluginReleaseError("release_identity_mismatch")
    if request.model_id != spec.model_id:
        raise PluginReleaseError("model_identity_mismatch")
    if request.release_digest != config.manifest_sha256:
        raise PluginReleaseError("release_digest_mismatch")
    if config.artifact_sha256 != spec.artifact_checksum:
        if spec.runtime_kind == "feature_vector":
            pins = contract_pins(spec)
            raise PluginContractRejection(
                "REJ_IDENTITY",
                worker_error_code=ERROR_CODE_MODEL_NOT_READY,
                contract_id=pins.contract_id,
            )
        raise PluginArtifactError("artifact_identity_mismatch")


def execute_operation(
    request: WorkerRequest,
    *,
    release_dir: str,
    job_dir: str,
    runtime_loader: RuntimeLoader | None = None,
) -> WorkerResult:
    """Execute one request against a local release and return a contract result.

    Any failure becomes a typed ``status=error`` result; no exception text,
    path, traceback or patient data is carried.  The function itself never
    raises for a request that already passed ``validate_worker_request``.
    """
    try:
        config = load_release_config(release_dir)
        spec = (
            contract_variant_spec(config)
            if config.variant == CONTRACT_FEATURE_VECTOR_VARIANT
            else variant_spec(config.variant)
        )
        _verify_release_binding(request, spec, config)
        apply_preprocessing_environment(config)
        apply_feature_library_backend(config)

        if request.operation == "requirements":
            runtime = runtime_for_requirements(spec, config)
            payload = encode_model_requirements(runtime.model_requirements())
            # The model package's static requirements view is release-family
            # metadata; the release descriptor owns the concrete artifact
            # identity.  B1/B2/B3 share the Bremen package manifest, so bind
            # the requirements payload to this release's exact model_version
            # without changing any scientific field.
            payload["model_version"] = spec.model_version
            return WorkerResult(
                protocol=request.protocol,
                request_id=request.request_id,
                operation=request.operation,
                model_id=request.model_id,
                release_digest=request.release_digest,
                status=RESULT_STATUS_OK,
                payload=payload,
                error=None,
            )

        if (
            spec.runtime_kind in ("feature_vector", "contract_feature_vector")
            and runtime_loader is None
        ):
            runtime = load_feature_vector_runtime(spec, config)
        else:
            loader = runtime_loader or load_runtime
            runtime = loader(
                spec,
                artifact_path=config.artifact_path,
                checksum=config.artifact_sha256,
            )
        model_input = build_model_input(
            spec, release_dir=release_dir, job_dir=job_dir, payload=request.payload,
        )
        if request.operation == "validate":
            payload = encode_model_validation(runtime.validate_model_input(model_input))
        elif request.operation == "predict":
            payload = encode_runtime_prediction(runtime.predict_model(model_input))
        else:  # pragma: no cover - request validation already rejects this
            raise PluginReleaseError("unknown_operation")

        return WorkerResult(
            protocol=request.protocol,
            request_id=request.request_id,
            operation=request.operation,
            model_id=request.model_id,
            release_digest=request.release_digest,
            status=RESULT_STATUS_OK,
            payload=payload,
            error=None,
        )
    except Exception as exc:  # noqa: BLE001 -- fixed, safe boundary translation
        return _error_result(
            request,
            _error_code(exc),
            _safe_reason(exc),
            details=_error_details(exc),
        )
