"""Additive hosted-H5 research endpoints (``/demo/api/research/hosted/v1``).

New paths only; Research API v1 (:mod:`bremen.api.http.routers.research_v1`)
is unchanged.  Access is exactly the research namespace admission
(:func:`bremen.api.http.routers.research.research_access`: the same
authentication gate as the MRI catalog/run endpoints, plus the research-user
gate).  Sources are the opaque ids of the existing hosted catalog
``GET /demo/api/h5/containers``.  Business logic:
:mod:`bremen.platform.research.hosted_h5`.  OpenAPI:
``/demo/api/research/hosted/v1/openapi.json`` and
``docs/api/research-api-v1-hosted.openapi.json``.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bremen.api.http.routers.research import _error, _gate, research_access

PREFIX = "/demo/api/research/hosted/v1"
MAX_JOB_BODY_BYTES = 4096


def _ok(content: dict, request_id: str, status: int = 200) -> JSONResponse:
    content = dict(content)
    content["http_request_id"] = request_id
    return JSONResponse(content=content, status_code=status, headers={"X-Request-ID": request_id})


def _catalog_or_error(request: Request):
    catalog, denied, request_id = _gate(request)
    if denied is not None:
        return None, None, denied, request_id
    subject, denied, request_id = research_access(request)
    return catalog, subject, denied, request_id


def register(app: FastAPI, version=None):

    @app.get(f"{PREFIX}/openapi.json")
    async def research_hosted_openapi(request: Request) -> JSONResponse:
        _subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        return JSONResponse(openapi_document(), headers={"X-Request-ID": request_id})

    @app.get(f"{PREFIX}/sources/{{source_id}}/compatibility")
    async def research_hosted_compatibility(source_id: str, request: Request) -> JSONResponse:
        from starlette.concurrency import run_in_threadpool

        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.hosted_h5 import compatibility

        catalog, subject, denied, request_id = _catalog_or_error(request)
        if denied is not None:
            return denied
        try:
            doc = await run_in_threadpool(compatibility, catalog, subject, source_id,
                                          request.query_params.get("model_id"))
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)
        return _ok(doc, request_id)

    @app.post(f"{PREFIX}/jobs")
    async def research_hosted_job_create(request: Request) -> JSONResponse:
        from starlette.concurrency import run_in_threadpool

        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.hosted_h5 import submit_job

        catalog, subject, denied, request_id = _catalog_or_error(request)
        if denied is not None:
            return denied
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _error("invalid_request", 415, request_id)
        raw = await request.body()
        if len(raw) > MAX_JOB_BODY_BYTES:
            return _error("request_too_large", 413, request_id)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return _error("invalid_request", 400, request_id)
        try:
            job, created = await run_in_threadpool(submit_job, catalog, subject, body)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)
        return _ok(job.to_dict(), request_id, status=202 if created else 200)

    @app.get(f"{PREFIX}/jobs/{{job_id}}")
    async def research_hosted_job(job_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.hosted_h5 import get_job

        subject, denied, request_id = research_access(request)
        if denied is not None:
            return denied
        try:
            return _ok(get_job(subject, job_id).to_dict(), request_id)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)


# ---------------------------------------------------------------------------
# OpenAPI 3.1 for the additive paths only (v1 document stays unchanged)
# ---------------------------------------------------------------------------


def openapi_document() -> dict[str, Any]:
    from bremen.api.http.routers.research_v1 import openapi_document as v1_document
    from bremen.platform.research.hosted_h5 import SOURCE_HOSTED

    v1 = v1_document()
    v1_ref = "research-api-v1.openapi.json#/components/schemas/"
    err = {"$ref": "#/components/schemas/Error"}

    def resp(description, schema=None):
        out = {"description": description}
        if schema is not None:
            out["content"] = {"application/json": {"schema": schema}}
        return out

    errors = {
        "401": resp("Missing, invalid or expired access token.", err),
        "403": resp("Not a research user (research_access_denied).", err),
        "503": resp("Authentication not configured (research_requires_authentication).", err),
    }
    source_id = {"name": "source_id", "in": "path", "required": True,
                 "schema": {"type": "string", "maxLength": 128},
                 "description": "Opaque source_id returned by GET /demo/api/h5/containers (existing hosted catalog)."}
    paths = {
        f"{PREFIX}/openapi.json": {"get": {"summary": "This OpenAPI document", "responses": {
            "200": resp("OpenAPI 3.1 document.", {"type": "object"}), **errors}}},
        f"{PREFIX}/sources/{{source_id}}/compatibility": {"get": {
            "summary": "Compatibility of one existing hosted H5 container with a research model's feature contract",
            "parameters": [source_id, {"name": "model_id", "in": "query", "required": True,
                                       "schema": {"type": "string", "maxLength": 128}}],
            "responses": {
                "200": resp("Aggregate compatibility report (no patient-level fields).",
                            {"$ref": "#/components/schemas/HostedCompatibility"}),
                "400": resp("invalid_source / invalid_model_id.", err),
                "404": resp("hosted_source_unavailable (refresh the catalog), hosted_h5_storage_not_configured, "
                            "unknown model.", err),
                "413": resp("hosted_source_too_large.", err),
                "502": resp("hosted_source_read_failed.", err),
                **errors}}},
        f"{PREFIX}/jobs": {"post": {
            "summary": "Run a research model on one existing hosted H5 container (research only, not clinical)",
            "requestBody": {"required": True, "content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/HostedJobRequest"}}}},
            "responses": {
                "200": resp("Existing job (same request_id and payload).", {"$ref": v1_ref + "Job"}),
                "202": resp("Job accepted; poll GET .../hosted/v1/jobs/{job_id}.", {"$ref": v1_ref + "Job"}),
                "400": resp("invalid_request / invalid_source / invalid_operation / invalid_request_id.", err),
                "404": resp("Unknown model.", err),
                "409": resp("idempotency_conflict.", err),
                "413": resp("request_too_large.", err),
                "415": resp("Body must be application/json.", err),
                **errors}}},
        f"{PREFIX}/jobs/{{job_id}}": {"get": {
            "summary": "Hosted research job (same document as Research API v1 jobs)",
            "parameters": [{"name": "job_id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": resp("Job document.", {"$ref": v1_ref + "Job"}),
                          "404": resp("research_job_not_found.", err), **errors}}},
    }
    schemas = {
        "Error": v1["components"]["schemas"]["Error"],
        "HostedJobRequest": {
            "type": "object", "additionalProperties": False, "required": ["request_id", "model_id", "source"],
            "properties": {
                "request_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$"},
                "model_id": {"type": "string", "maxLength": 128},
                "operation": {"enum": ["inference", "preflight"], "default": "inference"},
                "source": {"type": "object", "additionalProperties": False, "required": ["kind", "source_id"],
                           "properties": {"kind": {"const": SOURCE_HOSTED},
                                          "source_id": {"type": "string", "maxLength": 128}}},
            }},
        "HostedCompatibility": {
            "type": "object",
            "required": ["schema", "source", "source_sha256", "authorization", "data_use_class", "compatibility",
                         "model_compatibility", "research_only", "clinical_use"],
            "properties": {
                "data_use_class": {"const": "UNDECLARED"},
                "authorization": {"type": "object", "description": "Hosted policy admission (basis "
                                  "existing_hosted_user_access_and_data_processing_policy); read_only."},
                "model_compatibility": {"type": "object", "properties": {
                    "status": {"enum": ["COMPATIBLE", "NOT_COMPATIBLE"]},
                    "execution": {"const": "AUTHORIZED"}}},
                "research_only": {"const": True},
            }},
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "Bremen Research API v1 — hosted H5 sources (additive)", "version": "1.0.0",
                 "description": "Additive paths for running research models on the existing hosted H5 catalog "
                                "(GET /demo/api/h5/containers) under the existing hosted user access and "
                                "data-processing policy. Research only; not for clinical use. Results use the "
                                "Research API v1 Job document; data_use_class is UNDECLARED and "
                                "ranking_eligible is always false."},
        "paths": paths,
        "components": {"schemas": schemas, "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
        "security": [{"bearer": []}],
    }
