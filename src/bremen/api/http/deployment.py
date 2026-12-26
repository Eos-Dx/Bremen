"""Opt-in deployment HTTP boundary; single ASGI worker only."""
import os
from hmac import compare_digest
from pathlib import Path

from starlette.responses import JSONResponse

from bremen.platform.jobs.deployment import pending_tasks


class DeploymentGate:
    """ASGI gate: block admission before counting; include full response lifetime."""

    def __init__(self, app):
        self.app = app
        directory = os.environ.get("BREMEN_CD_CONTROL_DIR", "")
        self.directory = Path(directory) if directory else None
        self.inflight = 0

    def draining(self):
        # Missing/unreadable control token fails closed for configured deployments.
        try:
            if os.getpid() != 1 and os.environ.get("BREMEN_CD_REQUIRE_PID1") == "true":
                return True
            return (not (self.directory / "token").read_bytes().strip()
                    or (self.directory / "drain").exists())
        except OSError:
            return True

    async def __call__(self, scope, receive, send):
        if self.directory is None or scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if scope["type"] == "http" and path == "/__bremen_cd/status":
            try:
                expected = (self.directory / "token").read_bytes().strip()
            except OSError:
                expected = b""
            supplied = [v for k, v in scope.get("headers", []) if k == b"x-bremen-cd-token"]
            if (scope.get("method") != "GET" or not expected or len(supplied) != 1
                    or not compare_digest(supplied[0], expected)):
                response = JSONResponse({"error": "Not found"}, status_code=404)
            else:
                from bremen.platform.models.registry import get_registry
                from bremen.platform.observability.lifecycle import health_snapshot
                from bremen.platform.models.release_reconciler import release_cache_states
                ledger = health_snapshot()
                registry = get_registry()
                response = JSONResponse({
                    "protocol": 2, "pid": os.getpid(), "draining": self.draining(),
                    "inflight": self.inflight, "pending": pending_tasks(),
                    "available_models": sorted(e.model_id for e in registry.available_entries),
                    "catalog_complete": registry.catalog_status == "available" and not registry.unavailable_count and not registry.rejected_count,
                    "release_fingerprints": {e.model_id: (e.get_runtime_release() or {}).get("manifest_sha256") for e in registry.available_entries},
                    "analytics_ready": ledger.get("ready") is True and not ledger.get("degraded"),
                    "release_cache": release_cache_states(),
                }, headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        if (scope["type"] == "http" and path == "/health"
                and scope.get("method") == "GET"):
            await self.app(scope, receive, send)
            return
        if self.draining():
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                await JSONResponse({"error": "Deployment maintenance"}, status_code=503,
                                   headers={"Retry-After": "30"})(scope, receive, send)
            return
        # No await between admission and increment: single ASGI event loop.
        self.inflight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.inflight -= 1
