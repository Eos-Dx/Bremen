"""Automatic release-cache reconciliation (fake cache; no S3, no installs)."""

from __future__ import annotations

import os

import pytest

from bremen.platform.models import release_cache as rc
from bremen.platform.models.release_reconciler import BLOCKED, READY, ReleaseReconciler, _interval
from bremen.platform.models.release_cache import ReleaseCacheError


class Entry:
    def __init__(self, model_id, digest, availability="available"):
        self.model_id, self._digest, self.availability = model_id, digest, availability

    def get_runtime_release(self):
        return {"manifest_sha256": self._digest}


class FakeCache:
    def __init__(self, root, fail=()):
        self.root, self.fail, self.installs = str(root), set(fail), []

    def read_ready(self, digest):
        return {"ok": 1} if os.path.isfile(os.path.join(self.root, digest, "READY")) else None

    def install(self, entry):
        digest = entry.get_runtime_release()["manifest_sha256"]
        self.installs.append(entry.model_id)
        if entry.model_id in self.fail:
            raise ReleaseCacheError("insufficient_cache_budget")
        os.makedirs(os.path.join(self.root, digest))
        open(os.path.join(self.root, digest, "READY"), "w").close()  # the fake installer's own marker


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(rc, "_CATALOG_RELEASES", {})


def test_missing_release_installed_without_request_and_cached_reused(tmp_path):
    cache = FakeCache(tmp_path)
    cached, missing = Entry("m-cached", "a" * 64), Entry("m-missing", "b" * 64)
    cache.install(cached); cache.installs.clear()
    rec = ReleaseReconciler(lambda: [("production", [cached, missing], cache)])
    rec.reconcile_once()
    assert cache.installs == ["m-missing"]
    assert {k: v["state"] for k, v in rec.snapshot().items()} == {"m-cached": READY, "m-missing": READY}
    assert rc.catalog_protected_digests() == {"a" * 64, "b" * 64}
    rec.reconcile_once()
    assert cache.installs == ["m-missing"]  # nothing reinstalled


def test_refused_install_is_blocked_with_reason_and_others_continue(tmp_path):
    cache = FakeCache(tmp_path, fail={"m-big"})
    rec = ReleaseReconciler(lambda: [("research", [Entry("m-big", "c" * 64), Entry("m-ok", "d" * 64)], cache)])
    rec.reconcile_once()
    snap = rec.snapshot()
    assert snap["m-big"] == {"catalog": "research", "release_digest": "c" * 64, "state": BLOCKED,
                             "reason": "insufficient_cache_budget"}
    assert snap["m-ok"]["state"] == READY
    rec.reconcile_once()
    assert cache.installs.count("m-big") == 1  # not retried inside the blocked window


def test_disabled_release_not_prepared_and_reenabled_release_prepared(tmp_path):
    cache = FakeCache(tmp_path)
    entries = [Entry("m", "e" * 64, availability="disabled")]
    rec = ReleaseReconciler(lambda: [("research", entries, cache)])
    rec.reconcile_once()
    assert cache.installs == [] and rec.snapshot() == {}
    entries[0] = Entry("m", "e" * 64)
    rec.reconcile_once()
    assert cache.installs == ["m"] and rec.snapshot()["m"]["state"] == READY


def test_deleted_release_is_detected_and_reinstalled(tmp_path):
    cache = FakeCache(tmp_path)
    entry = Entry("m", "f" * 64)
    rec = ReleaseReconciler(lambda: [("production", [entry], cache)])
    rec.reconcile_once()
    os.remove(os.path.join(cache.root, "f" * 64, "READY"))
    rec.reconcile_once()
    assert cache.installs == ["m", "m"]


def test_interval_configuration():
    assert _interval({}) == 30
    assert _interval({"BREMEN_RELEASE_RECONCILE_SECONDS": "0"}) is None
    assert _interval({"BREMEN_RELEASE_RECONCILE_SECONDS": "1"}) == 5
    assert _interval({"BREMEN_RELEASE_RECONCILE_SECONDS": "x"}) == 30


def test_app_shutdown_stops_the_process_reconciler(monkeypatch, tmp_path):
    from bremen.platform.models import release_reconciler as rr

    monkeypatch.setattr(rr, "_reconciler", None)
    monkeypatch.setenv("BREMEN_RELEASE_RECONCILE_SECONDS", "5")
    monkeypatch.setattr(rr, "_default_sources", lambda: [])
    started = rr.start_release_reconciler()
    assert started is not None and started._thread.is_alive()
    rr.stop_release_reconciler()
    started._thread.join(2)
    assert not started._thread.is_alive() and rr._reconciler is None


def test_stopped_reconciler_does_not_continue_a_pass(tmp_path):
    cache = FakeCache(tmp_path)
    rec = ReleaseReconciler(lambda: [("research", [Entry("m", "9" * 64)], cache)])
    rec.stop()
    rec.reconcile_once()
    assert cache.installs == []
