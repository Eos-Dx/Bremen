"""Research HTTP namespace (``/demo/api/research``), separate from MRI triage.

Same conventions as the existing demo API: Bearer access token via
``_check_auth_gate``, ``X-Request-ID`` echo, safe JSON errors.  Unlike the
public demo routes, research routes are closed when authentication is not
configured, and only research users (``BREMEN_RESEARCH_USERS``, default: the
configured Bremen account) are admitted.  Business logic lives in :mod:`bremen.platform.models.research`.
"""

from __future__ import annotations

import json
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from bremen.api.http.http_policy import _check_auth_gate

MAX_BODY_BYTES = 4096
ENV_RESEARCH_USERS = "BREMEN_RESEARCH_USERS"


def _request_id(request: Request) -> str:
    return request.headers.get("X-Request-ID") or str(uuid.uuid4())


def _error(category: str, status: int, request_id: str) -> JSONResponse:
    return JSONResponse(
        content={"error": category, "research_only": True, "request_id": request_id},
        status_code=status,
        headers={"X-Request-ID": request_id},
    )


def research_users(config: object, env: dict | None = None) -> frozenset[str]:
    """Usernames authorized for the research namespace.

    ``BREMEN_RESEARCH_USERS`` (comma-separated) when set; otherwise only the
    single configured Bremen account.  An explicitly empty value closes the
    namespace to everyone.
    """
    import os

    env = os.environ if env is None else env
    raw = env.get(ENV_RESEARCH_USERS)
    if raw is None:
        user = getattr(config, "username", "") or ""
        return frozenset({user}) if user else frozenset()
    return frozenset(u.strip() for u in raw.split(",") if u.strip())


def research_subject(request: Request, config: object) -> str | None:
    """The (already validated) bearer token's subject when it is a research user."""
    from bremen.auth import AuthError, decode_access_token

    header = request.headers.get("Authorization", "")
    parts = header.split(None, 1)
    if len(parts) != 2:
        return None
    try:
        claims = decode_access_token(config, parts[1].strip())
    except AuthError:
        return None
    return claims.sub if claims.sub in research_users(config) else None


def _is_research_user(request: Request, config: object) -> bool:
    return research_subject(request, config) is not None


def research_access(request: Request) -> tuple[str | None, JSONResponse | None, str]:
    """Return (research subject, error_response, request_id) — no catalog needed."""
    from bremen.api.http.auth_config import _get_auth_config

    request_id = _request_id(request)
    config = _get_auth_config()
    if not config.enabled or config.validation_error:
        return None, _error("research_requires_authentication", 503, request_id), request_id
    denied = _check_auth_gate(request)
    if denied is not None:
        return None, denied, request_id
    subject = research_subject(request, config)
    if subject is None:
        return None, _error("research_access_denied", 403, request_id), request_id
    return subject, None, request_id


def _gate(request: Request) -> tuple[object | None, JSONResponse | None, str]:
    """Return (catalog, error_response, request_id)."""
    from bremen.platform.models.research import (
        ResearchCatalogError,
        get_research_catalog,
    )

    _subject, denied, request_id = research_access(request)
    if denied is not None:
        return None, denied, request_id
    try:
        catalog = get_research_catalog()
    except ResearchCatalogError as exc:
        return None, _error(exc.category, exc.status_code, request_id), request_id
    if catalog is None:
        return None, _error("research_catalog_not_configured", 404, request_id), request_id
    return catalog, None, request_id


def _ok(content: dict, request_id: str, status: int = 200) -> JSONResponse:
    content = dict(content)
    content["request_id"] = request_id
    return JSONResponse(content=content, status_code=status, headers={"X-Request-ID": request_id})


def register(app: FastAPI, version=None):

    @app.get("/demo/api/research/models")
    async def research_models_route(request: Request) -> JSONResponse:
        from bremen.platform.models.research import list_research_models

        catalog, denied, request_id = _gate(request)
        if denied is not None:
            return denied
        return _ok(list_research_models(catalog), request_id)

    @app.get("/demo/api/research/models/{model_id}")
    async def research_model_route(model_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import (
            ResearchCatalogError,
            research_model_detail,
        )

        catalog, denied, request_id = _gate(request)
        if denied is not None:
            return denied
        try:
            return _ok(research_model_detail(catalog, model_id), request_id)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)

    @app.post("/demo/api/research/models/{model_id}/runs")
    async def research_run_create_route(model_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import (
            ResearchCatalogError,
            start_fixture_run,
        )

        catalog, denied, request_id = _gate(request)
        if denied is not None:
            return denied
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            # Multipart uploads and any other input are real-data execution.
            return _error("study_authorization_required", 403, request_id)
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return _error("request_too_large", 413, request_id)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return _error("invalid_request", 400, request_id)
        try:
            run = start_fixture_run(catalog, model_id, body)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)
        return _ok(run.to_dict(), request_id, status=202)

    @app.get("/demo/api/research/runs/{run_id}")
    async def research_run_route(run_id: str, request: Request) -> JSONResponse:
        from bremen.platform.models.research import (
            ResearchCatalogError,
            get_run,
        )

        _catalog, denied, request_id = _gate(request)
        if denied is not None:
            return denied
        try:
            return _ok(get_run(run_id).to_dict(), request_id)
        except ResearchCatalogError as exc:
            return _error(exc.category, exc.status_code, request_id)
