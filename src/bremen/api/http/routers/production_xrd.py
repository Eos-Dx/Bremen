"""XRD Production API v1: serving of promoted XRD research releases (additive routes only).

Two tiers, one implementation:

- ``/demo/api/production/xrd/v1``: production serving of EMPIRICAL releases promoted under the standing
  policy (``environment: PRODUCTION_SERVING``);
- ``/demo/api/production-engineering/xrd/v1``: the isolated synthetic fixture tier that tests the serving
  infrastructure (``environment: ENGINEERING_TEST_ONLY``, ``approved_model: false``).

Business logic is Research API v1 (:mod:`bremen.platform.research.api_v1`), unchanged, called with the
tier's catalog (:mod:`bremen.platform.models.production_xrd`). Nothing here executes a model on its own.

Access: Bremen authentication (503 when not configured, 401 without/with an invalid token) and the tier's
user list (``BREMEN_XRD_PRODUCTION_USERS`` / ``BREMEN_XRD_ENGINEERING_USERS``; unset = nobody, 403). Jobs run
under a tier-scoped owner (``xrd-production:<user>``), so they never mix with research jobs or idempotency
keys, and a real-source job needs a study authorization naming that owner.

Serving is not clinical-use approval: every response says ``clinical_use: NOT_APPROVED``.
"""

from __future__ import annotations

import json
import uuid
from collections import OrderedDict
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bremen.api.http.http_policy import _check_auth_gate

API_SCHEMA = "bremen.xrd-production-api.v1"
TIERS = {
    "production": {"prefix": "/demo/api/production/xrd/v1", "environment": "PRODUCTION_SERVING",
                   "approved_model": True},
    "engineering": {"prefix": "/demo/api/production-engineering/xrd/v1", "environment": "ENGINEERING_TEST_ONLY",
                    "approved_model": False},
}
CLINICAL_USE = "NOT_APPROVED"
MAX_JOB_BODY_BYTES = 4096
MAX_TRACKED_JOBS = 500
_JOB_FIELDS = frozenset({"request_id", "model_id", "source", "operation", "units", "version"})

_jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()  # job_id -> {tier, promotion}


def _request_id(request: Request) -> str:
    return request.headers.get("X-Request-ID") or str(uuid.uuid4())


def _envelope(tier: str) -> dict[str, Any]:
    t = TIERS[tier]
    out = {"schema": API_SCHEMA, "tier": tier, "environment": t["environment"], "clinical_use": CLINICAL_USE,
           "approved_model": t["approved_model"]}
    if tier == "engineering":
        out["label"] = "ENGINEERING_TEST_ONLY"
    return out


def _error(tier: str, category: str, status: int, request_id: str, **extra: Any) -> JSONResponse:
    return JSONResponse(content={"error": category, **_envelope(tier), **extra, "http_request_id": request_id},
                        status_code=status, headers={"X-Request-ID": request_id})


def _ok(tier: str, content: dict[str, Any], request_id: str, status: int = 200) -> JSONResponse:
    body = {**content, **_envelope(tier), "http_request_id": request_id}
    return JSONResponse(content=body, status_code=status, headers={"X-Request-ID": request_id})


def tier_users(tier: str, env: dict | None = None) -> frozenset[str]:
    """Users of the tier's API. Unset or empty: nobody (fail closed, unlike the research default)."""
    import os

    from bremen.platform.models.production_xrd import TIER_ENV

    raw = (os.environ if env is None else env).get(TIER_ENV[tier][3]) or ""
    return frozenset(u.strip() for u in raw.split(",") if u.strip())


def tier_access(request: Request, tier: str) -> tuple[str | None, JSONResponse | None, str]:
    """(tier-scoped owner, error, request id)."""
    from bremen.api.http.auth_config import _get_auth_config
    from bremen.auth import AuthError, decode_access_token

    request_id = _request_id(request)
    config = _get_auth_config()
    if not config.enabled or config.validation_error:
        return None, _error(tier, "xrd_production_requires_authentication", 503, request_id), request_id
    denied = _check_auth_gate(request)
    if denied is not None:
        return None, denied, request_id
    parts = request.headers.get("Authorization", "").split(None, 1)
    try:
        subject = decode_access_token(config, parts[1].strip()).sub if len(parts) == 2 else None
    except AuthError:
        subject = None
    if subject is None or subject not in tier_users(tier):
        return None, _error(tier, "xrd_production_access_denied", 403, request_id), request_id
    return f"xrd-{tier}:{subject}", None, request_id


def _catalog(request: Request, tier: str):
    from bremen.platform.models.production_xrd import get_tier_catalog
    from bremen.platform.models.research import ResearchCatalogError

    owner, denied, request_id = tier_access(request, tier)
    if denied is not None:
        return None, None, denied, request_id
    try:
        catalog = get_tier_catalog(tier)
    except ResearchCatalogError as exc:
        return None, None, _error(tier, exc.category, exc.status_code, request_id), request_id
    if catalog is None:
        return None, None, _error(tier, "xrd_production_not_configured", 404, request_id), request_id
    return catalog, owner, None, request_id


def _promotion_view(promo: dict[str, Any]) -> dict[str, Any]:
    keep = ("record_sha256", "model_version", "release_id", "manifest_sha256", "intended_use", "promoted_by",
            "promoted_at", "expires_at", "policy_id", "data_origin", "previous", "candidate")
    out = {k: promo.get(k) for k in keep}
    out["clinical_use_authorized"] = False  # serving never implies clinical approval
    return out


def _readiness(catalog: Any, entry: Any) -> dict[str, Any]:
    from bremen.platform.research.api_v1 import release_contract

    contract = release_contract(catalog, entry)
    ready = contract.status == "AVAILABLE"
    return {"status": "READY" if ready else "UNAVAILABLE", "reasons": list(contract.reasons),
            "verified_manifest_digest": contract.release_digest}


def _model(catalog: Any, entry: Any, promo: dict[str, Any]) -> dict[str, Any]:
    from bremen.platform.research.api_v1 import model_v1

    out = model_v1(catalog, entry)
    out.update({"active_version": promo["model_version"], "promotion": _promotion_view(promo),
                "readiness": _readiness(catalog, entry)})
    return out


def _executed(doc: dict[str, Any], promo: dict[str, Any] | None) -> dict[str, Any]:
    digests = sorted({(r.get("executed_release") or {}).get("manifest_digest") for r in doc.get("results") or []}
                     - {None})
    promoted = promo.get("manifest_sha256") if promo else None
    return {"promoted_manifest_sha256": promoted, "executed_manifest_digests": digests,
            "executed_matches_promoted": (digests == [promoted]) if digests and promoted else None}


def _job_view(doc: dict[str, Any], tracked: dict[str, Any] | None) -> dict[str, Any]:
    promo = (tracked or {}).get("promotion")
    out = dict(doc)
    out.pop("schema", None)
    out["result_schema"] = doc.get("schema")
    out["promotion"] = _promotion_view(promo) if promo else None
    out["release_identity"] = _executed(doc, promo)
    return out


def _track(job_id: str, tier: str, promo: dict[str, Any]) -> None:
    _jobs[job_id] = {"tier": tier, "promotion": promo}
    while len(_jobs) > MAX_TRACKED_JOBS:
        _jobs.popitem(last=False)


def register(app: FastAPI, version=None) -> None:
    for tier in TIERS:
        _register_tier(app, tier)


def _register_tier(app: FastAPI, tier: str) -> None:
    prefix = TIERS[tier]["prefix"]
    name = tier.replace("-", "_")

    async def openapi(request: Request) -> JSONResponse:
        _owner, denied, request_id = tier_access(request, tier)
        if denied is not None:
            return denied
        return JSONResponse(openapi_document(tier), headers={"X-Request-ID": request_id})

    async def models(request: Request) -> JSONResponse:
        catalog, _owner, denied, request_id = _catalog(request, tier)
        if denied is not None:
            return denied
        out = []
        for model_id in catalog.admitted_ids():
            promo = catalog.promotion(model_id)
            if promo is not None:
                out.append(_model(catalog, catalog.entry(model_id), promo))
        return _ok(tier, {"models": out, "available_count": len(out)}, request_id)

    async def model(model_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError

        catalog, _owner, denied, request_id = _catalog(request, tier)
        if denied is not None:
            return denied
        try:
            entry = catalog.entry(model_id)
        except ResearchCatalogError as exc:
            return _error(tier, exc.category, exc.status_code, request_id)
        promo = catalog.promotion(model_id)
        if promo is None:
            return _error(tier, "xrd_model_not_promoted", 404, request_id)
        return _ok(tier, _model(catalog, entry, promo), request_id)

    async def model_version(model_id: str, version: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError

        catalog, _owner, denied, request_id = _catalog(request, tier)
        if denied is not None:
            return denied
        try:
            entry = catalog.entry(model_id)
        except ResearchCatalogError as exc:
            return _error(tier, exc.category, exc.status_code, request_id)
        promo = catalog.promotion(model_id)
        if promo is None:
            return _error(tier, "xrd_model_not_promoted", 404, request_id)
        if version != promo["model_version"]:
            return _error(tier, "xrd_version_not_active", 409, request_id, active_version=promo["model_version"])
        return _ok(tier, _model(catalog, entry, promo), request_id)

    async def schema(source_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import detect_schema_v1
        from bremen.platform.research.sources import ResearchSourceError

        if tier == "engineering":
            return _error(tier, "xrd_engineering_tier_uses_release_fixtures_only", 400, _request_id(request))
        catalog, owner, denied, request_id = _catalog(request, tier)
        if denied is not None:
            return denied
        model_id = request.query_params.get("model_id") or None
        try:
            if model_id:
                catalog.entry(model_id)
            return _ok(tier, detect_schema_v1(catalog if model_id else None, source_id, model_id, owner=owner),
                       request_id)
        except (ResearchCatalogError, ResearchSourceError) as exc:
            return _error(tier, exc.category, exc.status_code, request_id)

    async def job_create(request: Request) -> JSONResponse:
        from bremen.platform.models.production_xrd import PinnedCatalog
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import SOURCE_ENGINEERING, submit_job

        catalog, owner, denied, request_id = _catalog(request, tier)
        if denied is not None:
            return denied
        if (request.headers.get("content-type") or "").split(";")[0].strip().lower() != "application/json":
            return _error(tier, "study_authorization_required", 403, request_id)
        raw = await request.body()
        if len(raw) > MAX_JOB_BODY_BYTES:
            return _error(tier, "request_too_large", 413, request_id)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return _error(tier, "invalid_request", 400, request_id)
        if not isinstance(body, dict):
            return _error(tier, "invalid_request", 400, request_id)
        if set(body) - _JOB_FIELDS:
            return _error(tier, "study_authorization_required", 403, request_id)
        if body.get("operation", "inference") != "inference":
            return _error(tier, "invalid_operation", 400, request_id)
        if tier == "engineering" and (body.get("source") or {}).get("kind") != SOURCE_ENGINEERING:
            return _error(tier, "xrd_engineering_tier_uses_release_fixtures_only", 400, request_id)
        pinned_version = body.pop("version", None)
        if pinned_version is not None and not isinstance(pinned_version, str):
            return _error(tier, "invalid_version", 400, request_id)
        model_id = body.get("model_id")
        try:
            entry = catalog.entry(model_id if isinstance(model_id, str) else "")
        except ResearchCatalogError as exc:
            return _error(tier, exc.category, exc.status_code, request_id)
        promo = catalog.promotion(entry.model_id)
        if promo is None:
            return _error(tier, "xrd_model_not_promoted", 404, request_id)
        if pinned_version is not None and pinned_version != promo["model_version"]:
            return _error(tier, "xrd_version_not_active", 409, request_id, active_version=promo["model_version"])
        try:
            job, created = submit_job(PinnedCatalog(catalog, entry), owner, body)
        except ResearchCatalogError as exc:
            return _error(tier, exc.category, exc.status_code, request_id)
        if not created and pinned_version is not None and str(job.model.get("model_version")) != pinned_version:
            return _error(tier, "idempotency_conflict", 409, request_id)
        if created:
            _track(job.job_id, tier, promo)
        tracked = _jobs.get(job.job_id)
        return _ok(tier, _job_view(job.to_dict(), tracked), request_id, status=202 if created else 200)

    async def job(job_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import ResearchCatalogError
        from bremen.platform.research.api_v1 import job_document

        owner, denied, request_id = tier_access(request, tier)
        if denied is not None:
            return denied
        tracked = _jobs.get(job_id)
        if tracked is None or tracked["tier"] != tier:
            return _error(tier, "xrd_job_not_found", 404, request_id)
        try:
            doc = job_document(owner, job_id)  # owner-scoped: another user's job is 404
        except ResearchCatalogError:
            return _error(tier, "xrd_job_not_found", 404, request_id)
        return _ok(tier, _job_view(doc, tracked), request_id)

    routes = (
        ("GET", "/openapi.json", openapi), ("GET", "/models", models), ("GET", "/models/{model_id}", model),
        ("GET", "/models/{model_id}/versions/{version}", model_version),
        ("GET", "/sources/{source_id}/schema", schema),
        ("POST", "/jobs", job_create), ("GET", "/jobs/{job_id}", job),
    )
    for method, path, handler in routes:
        app.add_api_route(prefix + path, handler, methods=[method], name=f"xrd_{name}_{handler.__name__}",
                          include_in_schema=False)


# ---------------------------------------------------------------------------
# OpenAPI 3.1 (the app-wide OpenAPI endpoint stays disabled)
# ---------------------------------------------------------------------------


def _resp(description: str, ref: str = "Envelope") -> dict[str, Any]:
    return {"description": description,
            "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{ref}"}}}}


_COMMON_ERRORS = {
    "401": _resp("Missing or invalid bearer token.", "AuthError"),
    "403": _resp("Not a user of this tier (xrd_production_access_denied).", "Error"),
    "404": _resp("Not configured, model not promoted, or job not found.", "Error"),
    "503": _resp("Authentication or trust anchor not configured, or catalogs overlap.", "Error"),
}


def openapi_document(tier: str = "production") -> dict[str, Any]:
    t = TIERS[tier]
    model_path = {"name": "model_id", "in": "path", "required": True, "schema": {"type": "string"}}
    envelope_props = {
        "schema": {"const": API_SCHEMA}, "tier": {"const": tier}, "environment": {"const": t["environment"]},
        "clinical_use": {"const": CLINICAL_USE}, "approved_model": {"const": t["approved_model"]},
        "http_request_id": {"type": "string"},
    }
    promotion = {"type": "object", "required": ["record_sha256", "model_version", "release_id", "manifest_sha256",
                                                "intended_use", "promoted_by", "promoted_at", "expires_at",
                                                "clinical_use_authorized"],
                 "properties": {"record_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                "model_version": {"type": "string"}, "release_id": {"type": "string"},
                                "manifest_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                "intended_use": {"type": "string"}, "promoted_by": {"type": "string"},
                                "promoted_at": {"type": "string"}, "expires_at": {"type": "string"},
                                "policy_id": {"type": "string"}, "data_origin": {"type": "string"},
                                "previous": {"type": ["object", "null"]},
                                "candidate": {"type": ["object", "null"],
                                              "description": "A promoted version waiting for readiness on this "
                                                             "host; the active version keeps serving until then."},
                                "clinical_use_authorized": {"const": False}}}
    model = {"type": "object", "required": ["model_id", "active_version", "promotion", "readiness",
                                            "input_requirements"],
             "properties": {"model_id": {"type": "string"}, "active_version": {"type": "string"},
                            "promotion": {"$ref": "#/components/schemas/Promotion"},
                            "readiness": {"type": "object", "required": ["status"],
                                          "properties": {"status": {"enum": ["READY", "UNAVAILABLE"]},
                                                         "reasons": {"type": "array"},
                                                         "verified_manifest_digest": {"type": ["string", "null"]}}},
                            "input_requirements": {"type": "object"}}}
    job = {"type": "object", "required": ["job_id", "status", "model", "promotion", "release_identity"],
           "properties": {"job_id": {"type": "string"},
                          "status": {"enum": ["QUEUED", "RUNNING", "COMPLETED", "REFUSED", "FAILED", "HELD"]},
                          "model": {"type": "object"}, "results": {"type": "array"},
                          "promotion": {"$ref": "#/components/schemas/Promotion"},
                          "release_identity": {"type": "object",
                                               "required": ["promoted_manifest_sha256", "executed_manifest_digests",
                                                            "executed_matches_promoted"]}}}
    job_request = {"type": "object", "required": ["request_id", "model_id", "source"], "additionalProperties": False,
                   "properties": {"request_id": {"type": "string"}, "model_id": {"type": "string"},
                                  "version": {"type": "string",
                                              "description": "Pin the expected active version; 409 if not active."},
                                  "source": {"type": "object"}, "operation": {"const": "inference"},
                                  "units": {"type": "array", "items": {"type": "string"}}}}
    paths = {
        "/models": {"get": {"summary": "Promoted models with active version, promotion and readiness",
                            "responses": {"200": _resp("Models.", "ModelList"), **_COMMON_ERRORS}}},
        "/models/{model_id}": {"get": {"parameters": [model_path], "summary": "One promoted model",
                                       "responses": {"200": _resp("Model.", "Model"), **_COMMON_ERRORS}}},
        "/models/{model_id}/versions/{version}": {"get": {
            "parameters": [model_path, {"name": "version", "in": "path", "required": True, "schema": {"type": "string"}}],
            "summary": "Explicit version selection: 200 only for the active version",
            "responses": {"200": _resp("Model.", "Model"), "409": _resp("xrd_version_not_active.", "Error"),
                          **_COMMON_ERRORS}}},
        "/jobs": {"post": {"summary": "Run the active (optionally pinned) version",
                           "requestBody": {"required": True, "content": {"application/json": {
                               "schema": {"$ref": "#/components/schemas/JobRequest"}}}},
                           "responses": {"202": _resp("Created.", "Job"), "200": _resp("Idempotent replay.", "Job"),
                                         "409": _resp("Version not active or idempotency conflict.", "Error"),
                                         **_COMMON_ERRORS}}},
        "/jobs/{job_id}": {"get": {"parameters": [{"name": "job_id", "in": "path", "required": True,
                                                   "schema": {"type": "string"}}],
                                   "summary": "Execution status, result and executed release identity",
                                   "responses": {"200": _resp("Job.", "Job"), **_COMMON_ERRORS}}},
    }
    if tier == "production":
        paths["/sources/{source_id}/schema"] = {"get": {
            "parameters": [{"name": "source_id", "in": "path", "required": True, "schema": {"type": "string"}},
                           {"name": "model_id", "in": "query", "required": False, "schema": {"type": "string"}}],
            "summary": "Input schema discovery (study authorization required for real sources)",
            "responses": {"200": _resp("Schema report.", "Envelope"), **_COMMON_ERRORS}}}
    return {
        "openapi": "3.1.0",
        "info": {"title": f"Bremen XRD Production API ({tier})", "version": "1.0.0",
                 "description": ("Serving of promoted XRD research releases. Not clinical-use approval."
                                 + (" ENGINEERING TEST ONLY: synthetic fixture, not an approved model."
                                    if tier == "engineering" else ""))},
        "servers": [{"url": t["prefix"]}],
        "security": [{"bearer": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
            "schemas": {
                "Envelope": {"type": "object", "required": list(envelope_props), "properties": envelope_props},
                "Error": {"allOf": [{"$ref": "#/components/schemas/Envelope"},
                                    {"type": "object", "required": ["error"],
                                     "properties": {"error": {"type": "string"},
                                                    "active_version": {"type": "string"}}}]},
                "AuthError": {"type": "object"},
                "Promotion": promotion,
                "Model": {"allOf": [{"$ref": "#/components/schemas/Envelope"}, model]},
                "ModelList": {"allOf": [{"$ref": "#/components/schemas/Envelope"},
                                        {"type": "object", "required": ["models", "available_count"],
                                         "properties": {"models": {"type": "array",
                                                                   "items": {"$ref": "#/components/schemas/Model"}},
                                                        "available_count": {"type": "integer"}}}]},
                "JobRequest": job_request,
                "Job": {"allOf": [{"$ref": "#/components/schemas/Envelope"}, job]},
            },
        },
    }
