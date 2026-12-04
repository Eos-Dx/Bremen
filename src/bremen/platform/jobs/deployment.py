"""Opt-in, single-process deployment admission and executor accounting.

No scientific results or job identifiers are exposed by the control endpoint.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

_lock = Lock()
_pending = 0


def pending_tasks():
    with _lock:
        return _pending


class DeploymentExecutor(ThreadPoolExecutor):
    """Count queued AND running tasks until their entire Future completes."""

    def submit(self, fn, /, *args, **kwargs):
        global _pending
        with _lock:
            _pending += 1
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            self._finished(None)
            raise
        future.add_done_callback(self._finished)
        return future

    @staticmethod
    def _finished(_future):
        global _pending
        with _lock:
            _pending -= 1
