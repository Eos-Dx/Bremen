"""Automatic release-cache reconciliation: every enabled release is prepared without a request.

One background thread per Bremen process.  Each pass reads the enabled releases of
the production registry and the research catalog (whose own change detection picks
up publications, withdrawals and re-enablement), records them for eviction
protection, reuses valid READY releases and installs missing ones one at a time
through the existing ``ReleaseCache.install`` (immutable S3 objects verified
against the catalog manifest digest, dependency install, compatibility checks and
every manifest golden test, the strict cache cap and disk admission).  There is no
second installer and no READY marker is written here.

States are evidence only: ``Ready`` (a valid READY marker for the catalog digest),
``Preparing`` (an install is running now) and ``Blocked`` (the installer refused;
its reason category is kept).  A blocked release is retried when its catalog
changes, or after ``BLOCKED_RETRY_SECONDS``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

ENV_RECONCILE_SECONDS = "BREMEN_RELEASE_RECONCILE_SECONDS"
DEFAULT_RECONCILE_SECONDS = 30
BLOCKED_RETRY_SECONDS = 3600

READY, PREPARING, BLOCKED = "Ready", "Preparing", "Blocked"


def _interval(env: Any = None) -> int | None:
    raw = (env if env is not None else os.environ).get(ENV_RECONCILE_SECONDS, "")
    try:
        value = int(str(raw).strip()) if str(raw).strip() else DEFAULT_RECONCILE_SECONDS
    except ValueError:
        return DEFAULT_RECONCILE_SECONDS
    return None if value <= 0 else max(5, value)


def _digest(entry: Any) -> str | None:
    raw = entry.get_runtime_release() if hasattr(entry, "get_runtime_release") else None
    return raw.get("manifest_sha256") if isinstance(raw, dict) else None


class ReleaseReconciler:
    """``sources`` returns ``[(catalog_name, entries, cache), ...]`` for the current pass."""

    def __init__(self, sources: Callable[[], list[tuple[str, Any, Any]]], *,
                 clock: Callable[[], float] = time.time) -> None:
        self._sources = sources
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}
        self._ready_digests: set[str] = set()
        self._blocked_at: dict[str, float] = {}
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._states.items()}

    def _set(self, model_id: str, catalog: str, digest: str, state: str, reason: str | None = None) -> None:
        with self._lock:
            self._states[model_id] = {"catalog": catalog, "release_digest": digest, "state": state,
                                      **({"reason": reason} if reason else {})}

    def reconcile_once(self) -> None:
        from bremen.platform.models.release_cache import (
            ReleaseCacheError,
            record_catalog_releases,
        )

        seen: set[str] = set()
        work = []
        for catalog, entries, cache in self._sources():
            enabled = [e for e in entries if getattr(e, "availability", None) == "available" and _digest(e)]
            record_catalog_releases(catalog, enabled)
            for entry in enabled:
                seen.add(entry.model_id)
                work.append((catalog, entry, cache))
        with self._lock:
            for gone in set(self._states) - seen:
                del self._states[gone]  # withdrawn or disabled: no longer prepared
        for catalog, entry, cache in work:  # sequential: one install at a time
            if self._stop.is_set():
                return
            digest = _digest(entry)
            if digest in self._ready_digests and os.path.isfile(os.path.join(cache.root, digest, "READY")):
                self._set(entry.model_id, catalog, digest, READY)
                continue
            if self._clock() - self._blocked_at.get(digest, float("-inf")) < BLOCKED_RETRY_SECONDS:
                continue  # still Blocked; retried after the window or when the catalog digest changes
            if cache.read_ready(digest) is None:
                self._set(entry.model_id, catalog, digest, PREPARING)
                try:
                    cache.install(entry)
                except ReleaseCacheError as exc:
                    self._blocked_at[digest] = self._clock()
                    self._set(entry.model_id, catalog, digest, BLOCKED, exc.category)
                    logger.warning("release preparation blocked: %s %s", entry.model_id, exc.category)
                    continue
                except Exception as exc:  # noqa: BLE001 - one release must not stop the others
                    self._blocked_at[digest] = self._clock()
                    self._set(entry.model_id, catalog, digest, BLOCKED, type(exc).__name__)
                    logger.warning("release preparation failed: %s %s", entry.model_id, type(exc).__name__)
                    continue
                if cache.read_ready(digest) is None:
                    self._blocked_at[digest] = self._clock()
                    self._set(entry.model_id, catalog, digest, BLOCKED, "ready_marker_missing")
                    continue
            self._blocked_at.pop(digest, None)
            self._ready_digests.add(digest)
            self._set(entry.model_id, catalog, digest, READY)

    def start(self, interval: int) -> None:
        def run() -> None:
            while not self._stop.is_set():
                try:
                    self.reconcile_once()
                except Exception as exc:  # noqa: BLE001 - keep reconciling; states keep their evidence
                    logger.warning("release reconciliation pass failed: %s", type(exc).__name__)
                self._stop.wait(interval)

        self._thread = threading.Thread(target=run, name="bremen-release-reconciler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def _default_sources() -> list[tuple[str, Any, Any]]:
    from bremen.platform.models.registry import get_registry
    from bremen.platform.models.release_cache import ReleaseCache
    from bremen.platform.models.research import get_research_catalog

    out = []
    if os.environ.get("BREMEN_MODEL_CATALOG_URI", "").strip():
        out.append(("production", get_registry().available_entries, ReleaseCache()))
    research = get_research_catalog()
    if research is not None:
        out.append(("research", research.registry().available_entries, research.release_cache()))
    out.extend(_xrd_production_sources())
    return out


def _xrd_production_sources() -> list[tuple[str, Any, Any]]:
    """XRD production serving: served versions and waiting candidates, prepared ahead of activation.

    A misconfigured tier is skipped here (its API reports why); it never stops the other catalogs."""
    from bremen.platform.models.production_xrd import (
        ENGINEERING,
        PRODUCTION,
        get_tier_catalog,
    )
    from bremen.platform.models.research import ResearchCatalogError

    out = []
    for tier in (PRODUCTION, ENGINEERING):
        try:
            catalog = get_tier_catalog(tier)
        except ResearchCatalogError:
            continue
        if catalog is not None:
            out.append((f"xrd-{tier}-candidates", catalog.reconcile_entries(), catalog.release_cache()))
    return out


_reconciler: ReleaseReconciler | None = None


def start_release_reconciler() -> ReleaseReconciler | None:
    global _reconciler
    interval = _interval()
    if interval is None or _reconciler is not None:
        return _reconciler
    _reconciler = ReleaseReconciler(_default_sources)
    _reconciler.start(interval)
    return _reconciler


def stop_release_reconciler() -> None:
    """Stop this process's reconciler (app shutdown); a later startup starts a fresh one."""
    global _reconciler
    if _reconciler is not None:
        _reconciler.stop()
        _reconciler = None


def release_cache_states() -> dict[str, dict[str, Any]]:
    return _reconciler.snapshot() if _reconciler is not None else {}
