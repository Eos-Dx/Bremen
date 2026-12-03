"""Private, deliberately narrow OBS-01 ledger contract."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter_ns
from uuid import UUID, uuid4

ENVIRONMENTS = frozenset(('production', 'canary', 'development', 'test', 'unknown'))
ACTIVITIES = frozenset(('patient_analysis', 'test', 'qualification', 'demo', 'non_job', 'unknown'))
STAGES = frozenset((
    'request_validation', 'model_resolution', 'source_resolution', 'job_submission',
    'normalization', 'release_preparation', 'capacity', 'worker_staging', 'worker_spawn',
    'worker_execution', 'result_validation', 'report_generation', 'execution', 'unknown',
))
OUTCOMES = frozenset((
    'completed', 'input_rejected', 'scientific_qc_rejected', 'configuration_required',
    'capacity_rejected', 'timeout', 'infrastructure_failure', 'runtime_failure',
    'cancelled', 'unknown_outcome', 'unknown',
))
REQUEST_OUTCOMES = frozenset((
    'pending', 'new_job', 'reused_job', 'reused_unobserved_job', 'rejected', 'error', 'unknown_outcome',
))
HARNESS_STATUSES = frozenset((
    'queued', 'staging', 'normalizing', 'running', 'completed', 'partial_success',
    'workflow_configuration_required', 'failed', 'cancelled', 'expired',
))
ERRORS = frozenset((
    'INVALID_REQUEST_SCHEMA', 'ARAMINA_INVALID_REQUEST', 'AMBIGUOUS_SOURCE',
    'MISSING_SOURCE', 'ARAMINA_PATIENT_MISMATCH', 'SOURCE_ERROR', 'unknown_error',
    'ARAMINA_UNSUPPORTED_INPUT', 'ARAMINA_UNSUPPORTED_ARTIFACT',
    'ARAMINA_ARTIFACT_INTEGRITY_FAILED', 'ARAMINA_EXECUTION_FAILED',
    'ARAMINA_INVALID_RESULT', 'ARAMINA_MODEL_IDENTITY_MISMATCH',
    'JOB_EXECUTION_FAILED', 'INPUT_INVALID', 'QC_FAILED', 'MODEL_NOT_READY',
    'INFERENCE_FAILED', 'TIMEOUT', 'RESOURCE_EXHAUSTED', 'PROTOCOL_ERROR',
    'model_input_invalid', 'model_input_unsupported', 'model_configuration_required',
    'model_preprocessing_failed', 'model_inference_failed', 'model_runtime_error',
    'model_resolution_failed', 'normalization_failed', 'workflow_unavailable',
    'candidate_release_not_ready', 'candidate_capacity_exhausted', 'worker_result_invalid',
))
PHASES = {'analysis_runs': ('reserved', 'queued', 'running', 'terminal'),
          'execution_attempts': ('started', 'terminal')}
KEYS = {'model_requests': 'request_id', 'analysis_runs': 'run_id', 'execution_attempts': 'attempt_id'}
COMMON = frozenset(('owner_id', 'environment', 'activity_kind', 'model_id', 'model_version',
                    'failure_stage', 'safe_error_code', 'recovered_at_utc'))
FIELDS = {
    'model_requests': COMMON | frozenset(('created_at_utc', 'workflow_id', 'request_outcome',
        'run_id', 'reused', 'reuse_type', 'terminal_at_utc', 'admission_duration_ms')),
    'analysis_runs': COMMON | frozenset(('job_id', 'created_at_utc', 'workflow_id', 'phase',
        'requested_release_digest', 'verified_release_digest', 'runtime_contract_version', 'trace_id',
        'submitted_at_utc', 'executor_entered_at_utc', 'started_at_utc', 'completed_at_utc',
        'queue_duration_ms', 'telemetry_gate_delay_ms', 'execution_duration_ms',
        'end_to_end_duration_ms', 'harness_status', 'outcome_category')),
    'execution_attempts': COMMON | frozenset(('run_id', 'operation', 'started_at_utc', 'phase',
        'requested_release_digest', 'verified_release_digest', 'cache_initial', 'cache_outcome',
        'admitted', 'spawned', 'worker_started_at_utc', 'worker_completed_at_utc',
        'completed_at_utc', 'duration_ms', 'worker_wall_duration_ms', 'exit_status',
        'timed_out', 'outcome_category')),
}
ENUMS = {
    'environment': ENVIRONMENTS, 'activity_kind': ACTIVITIES,
    'failure_stage': STAGES, 'outcome_category': OUTCOMES, 'safe_error_code': ERRORS,
    'request_outcome': REQUEST_OUTCOMES, 'harness_status': HARNESS_STATUSES,
    'reuse_type': frozenset(('queued', 'running', 'completed', 'other', 'unknown')),
    'operation': frozenset(('requirements', 'validate', 'predict')),
    'cache_initial': frozenset(('hit', 'miss', 'unknown')),
    'cache_outcome': frozenset(('immediate_hit', 'raced_hit', 'cold_ready', 'cold_failed', 'unknown')),
    'runtime_contract_version': frozenset(('bremen.worker.v1',)),
    'workflow_id': frozenset(('bremen', 'aramina')),
}
BOOLEANS = frozenset(('reused', 'admitted', 'spawned', 'timed_out'))


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec='milliseconds')


def now_ns() -> int:
    return perf_counter_ns()


def elapsed(start: int | None, end: int | None = None) -> int | None:
    if start is None:
        return None
    return max(0, ((now_ns() if end is None else end) - start) // 1_000_000)


def new_id() -> str:
    return str(uuid4())


def is_id(value: object) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def identity_text(value: object) -> str | None:
    """Syntax filter only; callers must obtain identities from trusted metadata."""
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+~-]{0,159}', value) else None


def digest(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) else None


def _valid(table: str, key: str, value: object) -> bool:
    if value is None:
        return True
    if key in ENUMS:
        return isinstance(value, str) and value in ENUMS[key]
    if key == 'phase':
        return value in PHASES.get(table, ())
    if key in BOOLEANS:
        return type(value) is int and value in (0, 1)
    if key in ('owner_id', 'job_id', 'run_id'):
        return is_id(value)
    if key in ('model_id', 'model_version'):
        return identity_text(value) is not None
    if key.endswith('_digest'):
        return digest(value) is not None
    if key.endswith('_at_utc'):
        try:
            return isinstance(value, str) and len(value) <= 35 and datetime.fromisoformat(value).utcoffset() == UTC.utcoffset(None)
        except ValueError:
            return False
    if key.endswith('_ms'):
        return type(value) is int and 0 <= value < 2**63
    if key == 'exit_status':
        return type(value) is int and -(2**31) <= value < 2**31
    # No trace IDs are emitted before OBS-02.
    return False


@dataclass(frozen=True, slots=True)
class Observation:
    table: str
    entity_id: str
    create: bool
    fields: tuple[tuple[str, str | int | None], ...]

    def __post_init__(self) -> None:
        if self.table not in KEYS or not is_id(self.entity_id):
            raise ValueError('invalid_observation_identity')
        seen = set()
        for key, value in self.fields:
            if key in seen or key not in FIELDS[self.table] or not _valid(self.table, key, value):
                raise ValueError('invalid_observation_field')
            seen.add(key)

    @classmethod
    def make(cls, table: str, entity_id: str, create: bool = False, **fields):
        return cls(table, entity_id, create, tuple(fields.items()))
