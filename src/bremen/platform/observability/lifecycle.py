"""Fail-open observation facade. No scientific inputs or outputs cross it."""
from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import os
import queue
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from .contracts import (
    ACTIVITIES,
    ENVIRONMENTS,
    ERRORS,
    HARNESS_STATUSES,
    STAGES,
    Observation,
    digest,
    elapsed,
    identity_text,
    is_id,
    new_id,
    now_ns,
    utc_now,
)
from .storage import (
    Conflict,
    Ledger,
    MissingParent,
    _private_directory,
    take_owner_lock,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    db_path: Path = Path('/var/lib/bremen-observability/analytics.sqlite3')
    environment: str = 'unknown'
    activity_kind: str = 'unknown'
    queue_capacity: int = 1024
    busy_timeout_ms: int = 100
    ack_timeout_ms: int = 250
    shutdown_timeout_ms: int = 1000
    max_db_bytes: int = 268435456
    wal_soft_limit_bytes: int = 67108864
    # Explicit operator assertion; a container hostname is not host identity.
    local_ownership_confirmed: bool = False

    def __post_init__(self):
        if self.environment not in ENVIRONMENTS or self.activity_kind not in ACTIVITIES:
            raise ValueError('invalid_classification')
        for name, low, high in (
            ('queue_capacity', 1, 65536), ('busy_timeout_ms', 1, 5000),
            ('ack_timeout_ms', 1, 250), ('shutdown_timeout_ms', 1, 1000),
            ('max_db_bytes', 131072, 268435456), ('wal_soft_limit_bytes', 131072, 67108864),
        ):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError('invalid_analytics_budget')

    @classmethod
    def from_env(cls):
        def flag(name, default='false'):
            value = os.environ.get('BREMEN_ANALYTICS_' + name, default).strip().lower()
            if value not in ('true', 'false', '1', '0'):
                raise ValueError('invalid_analytics_flag')
            return value in ('true', '1')
        if not flag('ENABLED'):
            return cls()
        return cls(
            enabled=True,
            db_path=Path(os.environ.get('BREMEN_ANALYTICS_DB_PATH', str(cls().db_path))),
            environment=os.environ.get('BREMEN_ANALYTICS_ENVIRONMENT', 'unknown'),
            activity_kind=os.environ.get('BREMEN_ANALYTICS_ACTIVITY_KIND', 'unknown'),
            local_ownership_confirmed=flag('LOCAL_OWNERSHIP_CONFIRMED'),
            **{name: int(os.environ.get('BREMEN_ANALYTICS_' + name.upper(), str(getattr(cls(), name))))
               for name in ('queue_capacity', 'busy_timeout_ms', 'ack_timeout_ms',
                            'shutdown_timeout_ms', 'max_db_bytes', 'wal_soft_limit_bytes')},
        )


@dataclass(slots=True)
class Receipt:
    done: threading.Event = field(default_factory=threading.Event)
    success: bool = False

    def finish(self, success):
        self.success = success
        self.done.set()


# Retain ownership until process exit, even when an ASGI lifespan ends while
# existing ThreadPoolExecutor jobs are still active. Forked children must not
# retain the parent's open-file-description lock or use its collector.
_OWNER_FDS: list[int] = []
_COLLECTOR = None
_INIT_LOCK = threading.Lock()
_REQUEST = contextvars.ContextVar('obs01_request', default=None)
_RUN = contextvars.ContextVar('obs01_run', default=None)
_ATTEMPT = contextvars.ContextVar('obs01_attempt', default=None)


class Collector:
    def __init__(self, config: Config):
        self.config = config
        self.owner_id = new_id()
        self.pid = os.getpid()
        self.queue = queue.Queue(maxsize=config.queue_capacity)
        self._lock = threading.Lock()
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.accepting = False
        self.degraded = False
        self.dropped = 0
        self.write_errors = 0
        self.conflicts = 0
        self.missing_parents = 0
        self.recovery_uncertain = 0
        self.last_success_utc = None
        self.reason = 'starting'
        self._last_warning = float('-inf')
        self._warning_pending = None
        self._shutdown_deadline = float('inf')
        self._owner_fd = None
        self.thread = threading.Thread(target=self._writer, name='bremen-analytics', daemon=True)
        self.thread.start()

    def health(self):
        with self._lock:
            return {
                'enabled': True,
                'ready': self.ready.is_set() and self.thread.is_alive() and self.accepting,
                'degraded': self.degraded, 'queue_depth': self.queue.qsize(),
                'dropped': self.dropped, 'write_errors': self.write_errors,
                'conflicts': self.conflicts, 'missing_parents': self.missing_parents,
                'recovery_uncertain': self.recovery_uncertain,
                'last_success_utc': self.last_success_utc, 'reason': self.reason,
            }

    def healthy(self):
        with self._lock:
            return (self.pid == os.getpid() and self.ready.is_set() and self.accepting
                    and self.thread.is_alive() and not self.degraded)

    def loss(self, reason, *, dropped=0, write_error=False, conflict=False, missing=False):
        with self._lock:
            self.degraded = True
            self.reason = reason
            self.dropped += dropped
            self.write_errors += int(write_error)
            self.conflicts += int(conflict)
            self.missing_parents += int(missing)
            warn = monotonic() - self._last_warning >= 60
            if warn:
                self._last_warning = monotonic()
        # Producers can be inside existing job locks. Only the writer or
        # the shutdown caller may emit logs; counters are always available.
        if warn:
            with self._lock:
                self._warning_pending = reason

    def _warn(self):
        with self._lock:
            reason = self._warning_pending
            self._warning_pending = None
        if reason is not None:
            try:
                _LOG.warning('analytics degraded: %s', reason)
            except Exception:  # noqa: BLE001, S110 -- logging failure must not escape or recurse
                pass

    def _healthy_commit(self):
        with self._lock:
            self.last_success_utc = utc_now()
            self.degraded = False
            self.reason = 'healthy'

    def submit(self, observation: Observation):
        receipt = Receipt()
        # Lock covers acceptance and enqueue, so close cannot race an enqueue
        # behind a completed writer shutdown. Never blocks on queue capacity.
        with self._lock:
            if self.pid != os.getpid() or not self.accepting or not self.thread.is_alive():
                reason = 'writer_unavailable'
            else:
                try:
                    self.queue.put_nowait((observation, receipt))
                    return receipt
                except queue.Full:
                    reason = 'queue_full'
        receipt.finish(False)
        self.loss(reason, dropped=1)
        return receipt

    def acknowledge(self, receipts):
        deadline = monotonic() + self.config.ack_timeout_ms / 1000
        for receipt in receipts:
            if receipt is None or not self.healthy():
                return
            if receipt.done.is_set():
                if not receipt.success:
                    return
                continue
            if not receipt.done.wait(max(0, deadline - monotonic())):
                self.loss('ack_timeout')
                return
            if not receipt.success:
                return

    def close(self, *, test_release=False):
        with self._lock:
            self.accepting = False
            self._shutdown_deadline = monotonic() + self.config.shutdown_timeout_ms / 1000
            self.stop.set()
        self.thread.join(self.config.shutdown_timeout_ms / 1000)
        if self.thread.is_alive():
            self.loss('shutdown_timeout')
            self._warn()
        elif test_release and self._owner_fd is not None:
            # Tests only, after all jobs have joined.
            _OWNER_FDS.remove(self._owner_fd)
            os.close(self._owner_fd)
            self._owner_fd = None

    def _writer(self):
        ledger = None
        try:
            _private_directory(self.config.db_path.parent)
            owners = self.config.db_path.parent / 'owners'
            self._owner_fd = take_owner_lock(owners, self.owner_id, create=True)
            _OWNER_FDS.append(self._owner_fd)
            ledger = Ledger(self.config.db_path, self.owner_id, busy_ms=self.config.busy_timeout_ms,
                            max_bytes=self.config.max_db_bytes, wal_bytes=self.config.wal_soft_limit_bytes)
            with self._lock:
                self.accepting = not self.stop.is_set()
            self._healthy_commit()
            self.ready.set()
            next_recovery = monotonic()
            while True:
                self._warn()
                if self.stop.is_set() and (self.queue.empty() or monotonic() >= self._shutdown_deadline):
                    break
                try:
                    observation, receipt = self.queue.get(timeout=0.05)
                except queue.Empty:
                    if self.stop.is_set():
                        break
                    now = monotonic()
                    if now >= next_recovery and not self.degraded and self.queue.empty():
                        next_recovery = now + 60
                        try:
                            if not self.config.local_ownership_confirmed:
                                with self._lock:
                                    self.recovery_uncertain = 1
                            else:
                                uncertain = ledger.recover(owners, confirmed_local=True,
                                                           should_yield=lambda: not self.queue.empty() or self.stop.is_set())
                                with self._lock:
                                    self.recovery_uncertain += uncertain
                        except Exception:  # noqa: BLE001 -- isolate all recovery failures
                            self.loss('recovery_failed', write_error=True)
                    continue
                try:
                    missing = ledger.write(observation)
                    if missing:
                        with self._lock:
                            self.missing_parents += missing
                    self._healthy_commit()
                    receipt.finish(True)
                except MissingParent:
                    self.loss('missing_parent', dropped=1, missing=True)
                    receipt.finish(False)
                except Conflict:
                    self.loss('observation_conflict', dropped=1, conflict=True)
                    receipt.finish(False)
                except Exception:  # noqa: BLE001 -- isolate all ledger write failures
                    self.loss('write_failed', dropped=1, write_error=True)
                    receipt.finish(False)
                finally:
                    self.queue.task_done()
        except Exception:  # noqa: BLE001 -- writer failure containment
            self.loss('writer_start_or_loop_failed', write_error=True)
        finally:
            with self._lock:
                self.accepting = False
            while True:
                try:
                    _, receipt = self.queue.get_nowait()
                except queue.Empty:
                    break
                receipt.finish(False)
                self.queue.task_done()
                self.loss('writer_stopped', dropped=1)
            if ledger is not None:
                try:
                    ledger.close()
                except Exception:  # noqa: BLE001 -- contain writer cleanup errors
                    self.loss('writer_close_failed', write_error=True)
            self._warn()
            self.ready.set()


def _after_fork():
    global _COLLECTOR, _INIT_LOCK
    for fd in _OWNER_FDS:
        with contextlib.suppress(OSError):
            os.close(fd)
    _OWNER_FDS.clear()
    _COLLECTOR = None
    _INIT_LOCK = threading.Lock()
    _REQUEST.set(None)
    _RUN.set(None)
    _ATTEMPT.set(None)


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork)


def initialize(config=None):
    global _COLLECTOR
    try:
        config = Config.from_env() if config is None else config
        if not config.enabled:
            return None
        if os.name != 'posix':
            raise ValueError('unsupported_platform')
        with _INIT_LOCK:
            if _COLLECTOR is None:
                _COLLECTOR = Collector(config)
            collector = _COLLECTOR
        # Startup only, never an HTTP handler or an existing job lock. A slow
        # or unavailable writer cannot delay service startup indefinitely.
        if not collector.ready.wait(collector.config.ack_timeout_ms / 1000):
            collector.loss('writer_start_timeout')
        return collector
    except Exception:  # noqa: BLE001 -- startup must fail open
        try:
            _LOG.warning('analytics disabled: initialization_failed')
        except Exception:  # noqa: BLE001, S110 -- logging failure must not escape or recurse
            pass
        return None


def shutdown(collector):
    if collector is not None:
        try:
            collector.close()
        except Exception:  # noqa: BLE001 -- shutdown must fail open
            collector.loss('shutdown_failed')


def reset_for_tests():
    global _COLLECTOR
    if _COLLECTOR is not None:
        _COLLECTOR.close(test_release=True)
        if _COLLECTOR.thread.is_alive():
            raise RuntimeError('test writer still alive')
    _COLLECTOR = None


def health_snapshot():
    return _COLLECTOR.health() if _COLLECTOR is not None else {'enabled': False, 'ready': False}


def _active():
    collector = _COLLECTOR
    return collector if collector is not None and collector.pid == os.getpid() else None


def _safe(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        collector = _active()
        if collector is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 -- observation must not change scientific outcomes
            collector.loss('observation_failed', dropped=1)
            return None
    return wrapped


@dataclass(slots=True)
class Handle:
    collector: Collector
    table: str
    entity_id: str
    started_ns: int = field(default_factory=now_ns)
    creation: Receipt | None = None
    submitted_ns: int | None = None
    execution_ns: int | None = None
    worker_ns: int | None = None
    stage: str = 'execution'
    failure: tuple[str, str, str] | None = None
    fields: dict = field(default_factory=dict)
    spawned: int | None = None
    admission: int | None = None
    cache_first: str = 'unknown'
    cache_final: str = 'unknown'
    finished: bool = False
    last_attempt_failure: tuple[str, str, str] | None = None
    verified_digest: str | None = None

    def emit(self, *, create=False, **fields):
        return self.collector.submit(Observation.make(self.table, self.entity_id, create, **fields))


def _common(collector, activity=None):
    return {'owner_id': collector.owner_id, 'environment': collector.config.environment,
            'activity_kind': activity or collector.config.activity_kind}


def _identity(entry):
    if entry is None:
        return {}
    workflow = getattr(entry, 'workflow_id', None)
    return {'model_id': identity_text(getattr(entry, 'model_id', None)),
            'model_version': identity_text(getattr(entry, 'model_version', None)),
            'workflow_id': workflow if workflow in ('bremen', 'aramina') else None}


def _registry_identity(model_id):
    from bremen.platform.models.registry import get_model_entry
    return _identity(get_model_entry(model_id)) if isinstance(model_id, str) and model_id else {}


@_safe
def _new_request():
    collector = _active()
    handle = Handle(collector, 'model_requests', new_id())
    handle.creation = handle.emit(create=True, created_at_utc=utc_now(), request_outcome='pending',
                                  **_common(collector))
    return handle


@_safe
def request_identity(model_id):
    request = _REQUEST.get()
    if request is not None and not request.finished and 'request_outcome' not in request.fields:
        request.fields.update(_registry_identity(model_id))


@_safe
def reject_request(code='unknown_error', stage='request_validation', *, error=False):
    request = _REQUEST.get()
    if request is None or request.finished or 'request_outcome' in request.fields:
        return
    request.fields.update(request_outcome='error' if error else 'rejected',
                          safe_error_code=code if code in ERRORS else 'unknown_error',
                          failure_stage=stage if stage in STAGES else 'unknown',
                          terminal_at_utc=utc_now(), admission_duration_ms=elapsed(request.started_ns))


@_safe
def _finish_request(request):
    if request.finished:
        return
    if 'request_outcome' not in request.fields:
        reject_request(error=True, stage='job_submission')
    request.finished = True
    request.emit(**request.fields)


@contextlib.contextmanager
def request_scope(eligible=True):
    if _REQUEST.get() is not None or not eligible or _active() is None:
        yield
        return
    request = _new_request()
    if request is None:
        yield
        return
    token = _REQUEST.set(request)
    try:
        yield
    except Exception:
        reject_request(error=True, stage='job_submission')
        raise
    finally:
        _finish_request(request)
        _REQUEST.reset(token)


def submission(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with request_scope():
            return fn(*args, **kwargs)
    return wrapped


@_safe
def reserve_job(job, entry=None):
    collector = _active()
    if not is_id(job.job_id):
        return None
    run = Handle(collector, 'analysis_runs', job.job_id)
    identity = _identity(entry)
    reference = entry.get_runtime_release() if entry is not None and callable(getattr(entry, 'get_runtime_release', None)) else None
    run.creation = run.emit(create=True, job_id=job.job_id, created_at_utc=utc_now(), phase='reserved',
                            requested_release_digest=digest(reference.get('manifest_sha256')) if isinstance(reference, dict) else None,
                            **_common(collector), **identity)
    request = _REQUEST.get()
    if request is not None and not request.finished:
        request.fields.update(identity)
        request.fields.update(request_outcome='new_job', run_id=job.job_id, reused=0,
                              terminal_at_utc=utc_now(), admission_duration_ms=elapsed(request.started_ns))
    return run


@_safe
def reuse_job(job):
    request = _REQUEST.get()
    if request is None or request.finished or not is_id(job.job_id):
        return
    status = job.overall_status
    # Version of an old reused run must never come from the current catalog.
    for name in ('model_id', 'model_version', 'workflow_id'):
        request.fields.pop(name, None)
    request.fields.update(request_outcome='reused_job', run_id=job.job_id, reused=1,
                          reuse_type=status if status in ('queued', 'running', 'completed') else 'other' if status in HARNESS_STATUSES else 'unknown',
                          terminal_at_utc=utc_now(), admission_duration_ms=elapsed(request.started_ns))


@_safe
def submit_run(run):
    if run is not None:
        run.submitted_ns = now_ns()
        run.emit(phase='queued', submitted_at_utc=utc_now())


@_safe
def executor_entry(run):
    return (now_ns(), utc_now()) if run is not None else None


@_safe
def _enter_run(run, entry):
    entered_ns, entered_utc = entry if entry is not None else (now_ns(), utc_now())
    gate_start = now_ns()
    receipt = run.emit(phase='running', executor_entered_at_utc=entered_utc,
                       queue_duration_ms=elapsed(run.submitted_ns, entered_ns))
    run.collector.acknowledge((run.creation, receipt))
    run.execution_ns = now_ns()
    run.emit(started_at_utc=utc_now(), telemetry_gate_delay_ms=elapsed(gate_start, run.execution_ns))


@contextlib.contextmanager
def run_scope(run, entry=None):
    if run is None:
        yield
        return
    token = _RUN.set(run)
    # Request context is explicitly not inherited into a background job.
    request_token = _REQUEST.set(None)
    try:
        _enter_run(run, entry)
        yield
    finally:
        _REQUEST.reset(request_token)
        _RUN.reset(token)


@_safe
def stage(name):
    run = _RUN.get()
    if run is not None:
        run.stage = name if name in STAGES else 'unknown'


@_safe
def run_identity(descriptor):
    run = _RUN.get()
    if run is not None:
        run.emit(**_identity(descriptor))


@_safe
def run_failure(outcome, code, boundary=None):
    run = _RUN.get()
    if run is not None:
        run.failure = (outcome, code if code in ERRORS else 'unknown_error', boundary or run.stage)


@_safe
def infrastructure_failure(run=None, boundary=None):
    run = run or _RUN.get()
    if run is not None:
        run.failure = ('infrastructure_failure', 'JOB_EXECUTION_FAILED', boundary or run.stage)


@_safe
def finish_run(run, job, *, failure=None):
    if run is None or run.finished:
        return
    run.finished = True
    status = job.overall_status if job.overall_status in HARNESS_STATUSES else None
    observed_failure = failure or run.failure
    if observed_failure is not None:
        outcome, code, boundary = observed_failure
    elif status == 'completed':
        outcome, code, boundary = 'completed', None, None
    elif status == 'workflow_configuration_required':
        outcome, code, boundary = 'configuration_required', None, run.stage
    elif status == 'cancelled':
        outcome, code, boundary = 'cancelled', None, run.stage
    else:
        outcome, code, boundary = 'unknown', None, run.stage
    end = now_ns()
    run.emit(phase='terminal', completed_at_utc=utc_now(), harness_status=status,
             outcome_category=outcome, safe_error_code=code, failure_stage=boundary,
             execution_duration_ms=elapsed(run.execution_ns, end),
             end_to_end_duration_ms=elapsed(run.started_ns, end))


def _typed(exc):
    from bremen.contracts.model_runtime import (
        ModelConfigurationRequiredError,
        ModelInferenceFailedError,
        ModelInputInvalidError,
        ModelInputUnsupportedError,
        ModelPreprocessingFailedError,
        ModelRuntimeError,
    )
    for kind, outcome in (
        (ModelInputInvalidError, 'input_rejected'), (ModelInputUnsupportedError, 'input_rejected'),
        (ModelConfigurationRequiredError, 'configuration_required'),
        (ModelPreprocessingFailedError, 'runtime_failure'), (ModelInferenceFailedError, 'runtime_failure'),
        (ModelRuntimeError, 'runtime_failure'),
    ):
        if isinstance(exc, kind):
            return outcome, kind.category
    # The legacy Aramina exception class may already be loaded by existing
    # business logic. Do not import any scientific package for observation.
    module = sys.modules.get('bremen.model_packages.aramina_v0213.errors')
    kind = getattr(module, 'AraminaWorkflowError', None)
    if isinstance(kind, type) and isinstance(exc, kind):
        mapping = {
            'ARAMINA_INVALID_REQUEST': 'input_rejected',
            'ARAMINA_UNSUPPORTED_INPUT': 'input_rejected',
            'ARAMINA_UNSUPPORTED_ARTIFACT': 'configuration_required',
            'ARAMINA_ARTIFACT_INTEGRITY_FAILED': 'configuration_required',
            'ARAMINA_EXECUTION_FAILED': 'runtime_failure',
            'ARAMINA_INVALID_RESULT': 'runtime_failure',
            'ARAMINA_MODEL_IDENTITY_MISMATCH': 'runtime_failure',
        }
        code = exc.code
        return mapping.get(code, 'unknown'), code if code in mapping else 'unknown_error'
    return 'unknown', 'unknown_error'


@_safe
def typed_run_failure(exc):
    run = _RUN.get()
    if run is not None:
        outcome, code = _typed(exc)
        # A just-failed operation supplies the stronger pre-projection facts.
        run.failure = run.last_attempt_failure or (outcome, code, run.stage)
        run.last_attempt_failure = None


@_safe
def _begin_attempt(entry, operation):
    collector = _active()
    run = _RUN.get()
    if run is not None:
        run.last_attempt_failure = None
    handle = Handle(collector, 'execution_attempts', new_id(), stage='release_preparation')
    identity = _identity(entry)
    identity.pop('workflow_id', None)
    # An attempt's version describes verified installed metadata only.
    identity.pop('model_version', None)
    handle.creation = handle.emit(create=True, started_at_utc=utc_now(), phase='started', operation=operation,
                                  run_id=run.entity_id if run is not None else None,
                                  **_common(collector, 'non_job' if run is None else None), **identity)
    return handle


def runtime_operation(operation):
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(self, *args, **kwargs):
            handle = _begin_attempt(self._entry, operation) if _active() is not None else None
            if handle is None:
                return fn(self, *args, **kwargs)
            token = _ATTEMPT.set(handle)
            try:
                result = fn(self, *args, **kwargs)
            except Exception as exc:
                _finish_attempt(handle, exc)
                raise
            else:
                _finish_attempt(handle, None)
                return result
            finally:
                _ATTEMPT.reset(token)
        return wrapped
    return decorate


@_safe
def attempt_stage(name):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.stage = name if name in STAGES else 'unknown'


@_safe
def cache_reference(reference):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.emit(requested_release_digest=digest(reference.manifest_sha256))


@_safe
def cache_initial(hit):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.cache_first = 'hit' if hit else 'miss'
        attempt.emit(cache_initial=attempt.cache_first)


@_safe
def cache_outcome(outcome):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.cache_final = outcome
        attempt.emit(cache_outcome=outcome)


@_safe
def installed_release(installed):
    attempt = _ATTEMPT.get()
    if attempt is None:
        return
    verified = digest(installed.manifest_sha256)
    # Registry acceptance version belongs to the run; the attempt version
    # is sourced from the installed manifest, not the current catalog.
    model = installed.manifest.get('model', {})
    version = identity_text(model.get('model_version')) if isinstance(model, dict) else None
    attempt.emit(verified_release_digest=verified, model_version=version)
    run = _RUN.get()
    if run is not None and verified is not None:
        if run.verified_digest is None:
            run.verified_digest = verified
            run.emit(verified_release_digest=verified, runtime_contract_version='bremen.worker.v1')
        elif run.verified_digest != verified:
            run.collector.loss('release_identity_conflict', conflict=True)


@_safe
def admitted(value):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.admission = int(value)
        attempt.emit(admitted=attempt.admission)
        if not value:
            attempt.failure = ('capacity_rejected', 'candidate_capacity_exhausted', 'capacity')


@_safe
def spawned():
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.spawned = 1
        attempt.worker_ns = now_ns()
        attempt.stage = 'worker_execution'
        attempt.emit(spawned=1, worker_started_at_utc=utc_now())


@_safe
def worker_finished(*, timed_out, returncode=None):
    attempt = _ATTEMPT.get()
    if attempt is not None:
        attempt.emit(worker_completed_at_utc=utc_now(), worker_wall_duration_ms=elapsed(attempt.worker_ns),
                     timed_out=int(timed_out), exit_status=returncode)
        if timed_out:
            attempt.failure = ('timeout', 'TIMEOUT', 'worker_execution')


@_safe
def worker_error(code):
    attempt = _ATTEMPT.get()
    if attempt is None:
        return
    mapping = {
        'INPUT_INVALID': 'input_rejected', 'QC_FAILED': 'scientific_qc_rejected',
        'MODEL_NOT_READY': 'configuration_required', 'INFERENCE_FAILED': 'runtime_failure',
        'TIMEOUT': 'timeout', 'RESOURCE_EXHAUSTED': 'capacity_rejected', 'PROTOCOL_ERROR': 'runtime_failure',
    }
    attempt.failure = (mapping.get(code, 'unknown'), code if code in mapping else 'unknown_error',
                       'result_validation' if code == 'PROTOCOL_ERROR' else 'worker_execution')


@_safe
def _finish_attempt(handle, exc):
    if handle.finished:
        return
    handle.finished = True
    if handle.cache_first == 'miss' and handle.cache_final == 'unknown':
        handle.cache_final = 'cold_failed' if exc is not None and handle.stage == 'release_preparation' else 'unknown'
    if exc is None:
        outcome, code, boundary = 'completed', None, None
    elif handle.failure is not None:
        outcome, code, boundary = handle.failure
    else:
        outcome, code = _typed(exc)
        boundary = handle.stage
        if handle.stage == 'release_preparation' and outcome == 'configuration_required':
            code = 'candidate_release_not_ready'
        elif handle.stage in ('release_preparation', 'worker_staging', 'worker_spawn') and outcome == 'unknown':
            outcome = 'infrastructure_failure'
    handle.emit(phase='terminal', completed_at_utc=utc_now(), duration_ms=elapsed(handle.started_ns),
                spawned=(1 if handle.spawned == 1 else 0 if exc is not None and handle.stage in
                         ('release_preparation', 'capacity', 'worker_staging', 'worker_spawn') else None),
                admitted=(handle.admission if handle.admission is not None else
                          0 if exc is not None and handle.stage == 'release_preparation' else None),
                cache_initial=handle.cache_first,
                cache_outcome=handle.cache_final, outcome_category=outcome,
                failure_stage=boundary, safe_error_code=code)
    run = _RUN.get()
    if run is not None and exc is not None:
        run.last_attempt_failure = (outcome, code, boundary)
