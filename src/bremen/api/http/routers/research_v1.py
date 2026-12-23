"""Research API v1 (``/demo/api/research/v1``) for authorized research users.

Same authentication and research-user admission as the research namespace
(:func:`bremen.api.http.routers.research.research_access`: 503 when
authentication is not configured, 401 without/with an invalid token, 403 for
non-research users).  Business logic: :mod:`bremen.platform.research.api_v1`.
The OpenAPI 3.1 description is served at ``/demo/api/research/v1/openapi.json``
and documented in ``docs/api/research-api-v1.md``.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bremen.api.http.routers.research import _error, _gate, _ok, research_access

PREFIX = "/demo/api/research/v1"
MAX_JOB_BODY_BYTES = 4096


def _catalog_or_error(request: Request):
    catalog, denied, request_id = _gate(request)
    if denied is not None:
        return None, None, denied, request_id
    subject, denied, request_id = research_access(request)
    return catalog, subject, denied, request_id


def register(app: FastAPI, version=None):

    @app.get(f"{PREFIX}/openapi.json")
    async def research_v1_openapi(request: Request) -> JSONResponse:
        _subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        return JSONResponse(openapi_document(), headers={"X-Request-ID": request_id})

    @app.get(f"{PREFIX}/models")
    async def research_v1_models(request: Request) -> JSONResponse:
        from bremen.platform.research.api_v1 import list_models_v1

        catalog, _subject, denied, request_id = _catalog_or_error(request)
        if denied is not None:
            return denied
        return _ok(list_models_v1(catalog), request_id)

    @app.get(f"{PREFIX}/models/{{model_id}}")
    async def research_v1_model(model_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import get_model_v1

        catalog, _subject, denied, request_id = _catalog_or_error(request)
        if denied is not None:
            return denied
        try:
            return _ok(get_model_v1(catalog, model_id), request_id)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)

    @app.get(f"{PREFIX}/sources")
    async def research_v1_sources(request: Request) -> JSONResponse:
        from bremen.platform.research.api_v1 import list_sources_v1

        _subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        return _ok(list_sources_v1(), request_id)

    @app.post(f"{PREFIX}/sources")
    async def research_v1_source_upload(request: Request) -> JSONResponse:
        from bremen.platform.research.api_v1 import hooks
        from bremen.platform.research.sources import (
            MAX_UPLOAD_BYTES,
            ResearchSourceError,
            upload_policy,
        )

        _subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        registry = hooks().source_registry()
        policy = upload_policy(registry.env)
        if not policy["enabled"]:
            # Refused before any byte of the body is read.
            return _error(policy["reason"], 403, request_id)
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type not in ("application/x-hdf5", "application/octet-stream"):
            return _error("research_upload_content_type_unsupported", 415, request_id)
        try:
            declared = int(request.headers.get("content-length") or "0")
        except ValueError:
            declared = 0
        if declared > MAX_UPLOAD_BYTES:
            return _error("research_upload_invalid_size", 413, request_id)
        data = await request.body()
        try:
            source = registry.store_upload(data)
        except ResearchSourceError as exc:
            return _error(exc.category, exc.status_code, request_id)
        return _ok({"source": source.public()}, request_id, status=201)

    @app.get(f"{PREFIX}/sources/{{source_id}}/schema")
    async def research_v1_source_schema(source_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import detect_schema_v1
        from bremen.platform.research.sources import ResearchSourceError

        model_id = request.query_params.get("model_id") or None
        if model_id:
            catalog, _subject, denied, request_id = _catalog_or_error(request)
        else:
            catalog = None
            _subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        try:
            return _ok(detect_schema_v1(catalog, source_id, model_id), request_id)
        except (ResearchCatalogError, ResearchSourceError) as exc:
            return _error(exc.category, exc.status_code, request_id)

    @app.post(f"{PREFIX}/jobs")
    async def research_v1_job_create(request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import submit_job

        catalog, subject, denied, request_id = _catalog_or_error(request)
        if denied is not None:
            return denied
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            # Multipart uploads and any other inline input are real-data input.
            return _error("study_authorization_required", 403, request_id)
        raw = await request.body()
        if len(raw) > MAX_JOB_BODY_BYTES:
            return _error("request_too_large", 413, request_id)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return _error("invalid_request", 400, request_id)
        try:
            job, created = submit_job(catalog, subject, body)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)
        return _ok(job.to_dict(), request_id, status=202 if created else 200)

    @app.get(f"{PREFIX}/jobs/{{job_id}}")
    async def research_v1_job(job_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import get_job

        subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        try:
            return _ok(get_job(subject, job_id).to_dict(), request_id)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)


# ---------------------------------------------------------------------------
# OpenAPI 3.1 description (the app-wide OpenAPI endpoint stays disabled)
# ---------------------------------------------------------------------------


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema: dict[str, Any], description: str) -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


_ERRORS = {
    "401": _json(_ref("Error"), "Missing, invalid or expired access token."),
    "403": _json(_ref("Error"), "Not a research user (research_access_denied), or input that needs a study "
                                "authorization (study_authorization_required)."),
    "503": _json(_ref("Error"), "Authentication not configured (research_requires_authentication)."),
}


def openapi_document() -> dict[str, Any]:
    nullable_str = {"type": ["string", "null"]}
    unavailable_note = ("UNAVAILABLE / NOT_EVALUABLE results carry reasons and null score/class; "
                        "they are never negative results.")
    schemas: dict[str, Any] = {
        "Error": {"type": "object", "required": ["error", "request_id"], "properties": {
            "error": {"type": "string"}, "research_only": {"type": "boolean"},
            "request_id": {"type": "string"}}},
        "FrozenThreshold": {"type": "object", "properties": {
            "value": {"type": ["number", "null"]}, "status": {"enum": ["AVAILABLE", "UNAVAILABLE"]},
            "source": {"type": "string"}, "access": {"const": "READ_ONLY_IDENTITY"}},
            "description": "Read from the verified release; never hard-coded or tuned."},
        "Qualification": {"type": "object", "properties": {
            "status_label": nullable_str, "scientific_status": nullable_str,
            "clinical_validation": nullable_str, "research_only": {"const": True},
            "clinical_use": {"const": "NOT_AUTHORIZED"}, "scientifically_certified": {"const": False}}},
        "RequiredExtractor": {"type": "object", "properties": {
            "contract_id": nullable_str, "pin": {"type": ["object", "null"]},
            "status": {"type": "string", "description": "INSTALLED | FEATURE_EXTRACTOR_UNAVAILABLE | "
                                                         "FEATURE_EXTRACTOR_AMBIGUOUS | FEATURE_EXTRACTOR_INVALID | UNAVAILABLE"},
            "installed": {"type": ["object", "null"]}, "reasons": {"type": "array", "items": {"type": "string"}}}},
        "InputRequirements": {"type": "object", "properties": {
            "status": {"enum": ["AVAILABLE", "UNAVAILABLE"]},
            "primary_input": {"const": "real_h5_container"},
            "supported_container_formats": {"type": "array", "items": {"type": "string"}},
            "supported_schema_versions": {"type": "array", "items": {"type": "string"}},
            "feature_contract_id": nullable_str, "n_features": {"type": ["integer", "null"]},
            "feature_ordering_sha256": nullable_str, "worker_aggregation": nullable_str,
            "required_extractor": _ref("RequiredExtractor"),
            "real_data_execution": {"const": "requires_study_authorization"},
            "study_authorization": {"const": "NOT_ISSUED"}}},
        "Model": {"type": "object", "required": ["model_id", "model_version", "release_digest"], "properties": {
            "model_id": {"type": "string"}, "display_name": {"type": "string"},
            "model_version": {"type": "string"}, "release_id": nullable_str,
            "release_digest": {"type": ["string", "null"], "description": "Catalog-declared release manifest SHA-256."},
            "input_requirements": _ref("InputRequirements"), "frozen_threshold": _ref("FrozenThreshold"),
            "qualification": _ref("Qualification"), "preprocessing": {"type": "object"},
            "engineering_checks": {"type": "object", "description": "Synthetic release fixtures: "
                                   "ENGINEERING_CHECK_ONLY, ranking_eligible=false."}}},
        "ModelList": {"type": "object", "properties": {
            "schema": {"const": "bremen.research-api.v1"}, "status": {"type": "string"},
            "models": {"type": "array", "items": _ref("Model")}}},
        "Source": {"type": "object", "properties": {
            "source_id": {"type": "string", "description": "Opaque server-generated reference."},
            "kind": {"const": "local_h5_container"}, "label": {"type": "string"},
            "size_bytes": {"type": "integer"}, "modified_at": {"type": "string"}}},
        "SourceList": {"type": "object", "properties": {
            "status": {"enum": ["AVAILABLE", "NO_SOURCES", "UNAVAILABLE"]},
            "blocker": {"type": ["string", "null"], "description": "The actual blocker, e.g. "
                        "research_sources_refused_on_hosted_deployment; never a synthetic substitute."},
            "sources": {"type": "array", "items": _ref("Source")},
            "execution_location": {"enum": ["local", "hosted"]},
            "upload": {"type": "object"}, "synthetic_substitution": {"const": False}}},
        "SchemaDetection": {"type": "object", "properties": {
            "source_id": {"type": "string"}, "source_sha256": nullable_str,
            "compatibility": {"type": "object", "description": "Aggregate inventory report only "
                              "(counts, roles, PONI coverage, QC); no patient-level fields."},
            "model_compatibility": {"type": "object"}}},
        "JobRequest": {"type": "object", "additionalProperties": False,
                       "required": ["request_id", "model_id", "source"], "properties": {
            "request_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$",
                           "description": "Client idempotency key: same request_id + same payload returns the "
                                          "same job (200); a different payload is 409 idempotency_conflict."},
            "model_id": {"type": "string"},
            "source": {"oneOf": [
                {"type": "object", "additionalProperties": False, "required": ["kind", "source_id"],
                 "properties": {"kind": {"const": "research_source"}, "source_id": {"type": "string"}}},
                {"type": "object", "additionalProperties": False, "required": ["kind", "fixture_id"],
                 "properties": {"kind": {"const": "engineering_check"}, "fixture_id": {"type": "string"}},
                 "description": "Synthetic release fixture; ENGINEERING_CHECK_ONLY, excluded from ranking."},
            ]}}},
        "Result": {"type": "object", "description": unavailable_note, "properties": {
            "analysis_unit_id": {"type": "string"},
            "status": {"enum": ["EVALUATED", "NOT_EVALUABLE", "UNAVAILABLE"]},
            "reasons": {"type": "array", "items": {"type": "string"}},
            "model": {"type": "object", "properties": {"model_id": {"type": "string"},
                      "model_version": {"type": "string"}, "release_id": nullable_str}},
            "executed_release": {"type": "object", "properties": {
                "manifest_digest": nullable_str,
                "attribution": {"enum": ["WORKER_VERIFIED", "NO_WORKER_EXECUTION"]},
                "source": nullable_str}},
            "input_source": {"type": "object", "properties": {"kind": {"type": "string"},
                             "source_id": {"type": "string"}, "source_sha256": nullable_str}},
            "feature_schema": {"type": "object"}, "extractor": {"type": ["object", "null"]},
            "lineage_sha256": nullable_str, "preprocessing": {"type": "object"},
            "research_score": {"type": ["number", "null"], "description": "Research-only score; not a clinical probability."},
            "predicted_class": {"type": ["integer", "null"]}, "registered_class_label": nullable_str,
            "frozen_threshold": _ref("FrozenThreshold"), "threshold_applied": {"type": ["number", "null"]},
            "qc": {"type": "object"}, "provenance": {"type": "object"},
            "qualification": _ref("Qualification")}},
        "Job": {"type": "object", "properties": {
            "schema": {"const": "bremen.research-result.v1"},
            "job_id": {"type": "string"}, "request_id": {"type": "string"},
            "payload_sha256": {"type": "string"},
            "status": {"enum": ["QUEUED", "RUNNING", "COMPLETED", "REFUSED", "FAILED"]},
            "outcome": {"type": ["string", "null"],
                        "description": "EVALUATED | PARTIAL | NOT_EVALUABLE | UNAVAILABLE (COMPLETED jobs)."},
            "refusal": {"type": ["object", "null"], "description": "e.g. {code: study_authorization_required}"},
            "error": nullable_str, "input": {"type": "object"},
            "input_label": {"enum": ["REAL_H5_SOURCE", "ENGINEERING_CHECK_ONLY"]},
            "ranking_eligible": {"type": "boolean"},
            "results": {"type": "array", "items": _ref("Result")},
            "provenance": {"type": "object"}, "research_only": {"const": True},
            "clinical_use": {"const": "NOT_AUTHORIZED"}}},
    }
    security = [{"bearerAuth": []}]

    def op(summary, responses, **extra):
        out = {"summary": summary, "security": security, "responses": {**responses, **_ERRORS}}
        out.update(extra)
        return out

    paths = {
        f"{PREFIX}/models": {"get": op("List research models with input requirements",
                                       {"200": _json(_ref("ModelList"), "Research models.")})},
        f"{PREFIX}/models/{{model_id}}": {"get": op(
            "One research model", {"200": _json(_ref("Model"), "Model."),
                                   "404": _json(_ref("Error"), "research_model_not_found")},
            parameters=[{"name": "model_id", "in": "path", "required": True, "schema": {"type": "string"}}])},
        f"{PREFIX}/sources": {
            "get": op("List authorized research sources (or the actual blocker)",
                      {"200": _json(_ref("SourceList"), "Sources.")}),
            "post": op("Upload an H5 container (prepared capability; refused by policy on hosted deployments)",
                       {"201": _json({"type": "object", "properties": {"source": _ref("Source")}}, "Stored."),
                        "415": _json(_ref("Error"), "Unsupported content type.")},
                       requestBody={"content": {"application/x-hdf5": {"schema": {"type": "string",
                                                                                   "format": "binary"}}}}),
        },
        f"{PREFIX}/sources/{{source_id}}/schema": {"get": op(
            "Detect the container schema (aggregate compatibility report)",
            {"200": _json(_ref("SchemaDetection"), "Report."),
             "404": _json(_ref("Error"), "research_source_not_found")},
            parameters=[{"name": "source_id", "in": "path", "required": True, "schema": {"type": "string"}},
                        {"name": "model_id", "in": "query", "required": False, "schema": {"type": "string"}}])},
        f"{PREFIX}/jobs": {"post": op(
            "Submit an asynchronous research job",
            {"202": _json(_ref("Job"), "Created."), "200": _json(_ref("Job"), "Idempotent replay."),
             "404": _json(_ref("Error"), "Unknown model or source."),
             "409": _json(_ref("Error"), "idempotency_conflict")},
            requestBody={"required": True, "content": {"application/json": {"schema": _ref("JobRequest")}}})},
        f"{PREFIX}/jobs/{{job_id}}": {"get": op(
            "Job status and structured result", {"200": _json(_ref("Job"), "Job."),
                                                  "404": _json(_ref("Error"), "research_job_not_found")},
            parameters=[{"name": "job_id", "in": "path", "required": True, "schema": {"type": "string"}}])},
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "Bremen Research API", "version": "1.0.0",
                 "description": "Research-only API for authorized research users. Not clinical decision "
                                "support. Real-data execution requires a study authorization (none is issued)."},
        "paths": paths,
        "components": {"schemas": schemas,
                       "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}}},
    }
