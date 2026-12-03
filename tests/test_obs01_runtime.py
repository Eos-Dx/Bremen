"""OBS-01 runtime accounting through the real supervisor and existing IR fixtures."""
from __future__ import annotations

import contextlib
import sqlite3
from types import SimpleNamespace

import pytest

from bremen.contracts.model_runtime import (
    ModelConfigurationRequiredError,
    ModelInferenceFailedError,
    ModelInputInvalidError,
    ModelPreprocessingFailedError,
)
from bremen.platform.models.release_cache import ReleaseCacheError
from bremen.platform.observability import lifecycle as obs
from bremen.platform.runtime import subprocess_runtime as sr
from tests import test_ir04_release_cache as ir04
from tests import test_ir05_subprocess_runtime as ir05


@pytest.fixture
def collector(tmp_path):
    storage = tmp_path / 'analytics'
    value = obs.initialize(obs.Config(enabled=True, db_path=storage / 'analytics.sqlite3',
                                     environment='test', activity_kind='patient_analysis'))
    assert value.ready.wait(5) and value.healthy()
    yield value
    obs.reset_for_tests()


def rows(collector, sql):
    collector.queue.join()
    with contextlib.closing(sqlite3.connect(collector.config.db_path)) as db:
        return db.execute(sql).fetchall()


def runtime_for(tmp_path, monkeypatch, body, timeout=5):
    return ir05._make_runtime(tmp_path, script_body=body, monkeypatch=monkeypatch, timeout=timeout)


def test_real_standalone_workers_are_not_patient_analyses(collector, tmp_path, monkeypatch):
    h5 = tmp_path / 'synthetic.h5'
    h5.write_bytes(b'fixture only')
    for operation, body in (('requirements', ir05._OK_REQUIREMENTS_BODY),
                            ('validate', ir05._OK_VALIDATE_BODY), ('predict', ir05._OK_PREDICT_BODY)):
        runtime = runtime_for(tmp_path, monkeypatch, body)
        if operation == 'requirements':
            assert runtime.model_requirements().workflow_id == 'bremen'
        elif operation == 'validate':
            assert runtime.validate_model_input(ir05._model_input(container_path=str(h5))).compatible
        else:
            assert runtime.predict_model(ir05._model_input(container_path=str(h5))).result['probability'] == 0.77
    assert rows(collector, 'SELECT COUNT(*) FROM model_requests') == [(0,)]
    assert rows(collector, 'SELECT COUNT(*) FROM analysis_runs') == [(0,)]
    actual = rows(collector, 'SELECT operation,activity_kind,run_id,admitted,spawned,outcome_category,verified_release_digest FROM execution_attempts ORDER BY operation')
    assert actual == [(operation, 'non_job', None, 1, 1, 'completed', ir05.DIGEST)
                      for operation in ('predict', 'requirements', 'validate')]
    assert rows(collector, 'SELECT COUNT(*) FROM execution_attempts WHERE worker_wall_duration_ms IS NOT NULL AND exit_status=0') == [(3,)]
    with contextlib.closing(sqlite3.connect(collector.config.db_path)) as db:
        dump = '\n'.join(db.iterdump())
    assert str(h5) not in dump and 'probability' not in dump


def test_capacity_and_release_failure_are_not_spawns(collector, tmp_path, monkeypatch):
    runtime = runtime_for(tmp_path, monkeypatch, ir05._OK_REQUIREMENTS_BODY)
    assert sr._CANDIDATE_SEMAPHORE.acquire(blocking=False)
    try:
        with pytest.raises(ModelInferenceFailedError, match='candidate_capacity_exhausted'):
            runtime.model_requirements()
    finally:
        sr._CANDIDATE_SEMAPHORE.release()
    def fail(entry):
        raise ReleaseCacheError('synthetic_release_failure')
    monkeypatch.setattr(runtime._cache, 'install', fail)
    with pytest.raises(ModelConfigurationRequiredError, match='candidate_release_not_ready'):
        runtime.model_requirements()
    assert sorted(rows(collector, 'SELECT admitted,spawned,outcome_category,failure_stage FROM execution_attempts')) == sorted([
        (0, 0, 'capacity_rejected', 'capacity'), (0, 0, 'configuration_required', 'release_preparation')])


def test_staging_and_popen_failures(collector, tmp_path, monkeypatch):
    runtime = runtime_for(tmp_path, monkeypatch, ir05._OK_PREDICT_BODY)
    with pytest.raises(ModelInputInvalidError, match='container_path_unavailable'):
        runtime.predict_model(ir05._model_input(container_path=str(tmp_path / 'missing')))
    def fail(*args, **kwargs):
        raise OSError('private-synthetic-executable-path')
    monkeypatch.setattr(sr.subprocess, 'Popen', fail)
    with pytest.raises(OSError, match='private-synthetic-executable-path'):
        runtime.model_requirements()
    assert sorted(rows(collector, 'SELECT spawned,outcome_category,failure_stage FROM execution_attempts')) == sorted([
        (0, 'input_rejected', 'worker_staging'), (0, 'infrastructure_failure', 'worker_spawn')])


def test_timeout_protocol_and_decode_are_actual_spawns(collector, tmp_path, monkeypatch):
    runtime = runtime_for(tmp_path, monkeypatch, 'time.sleep(30)\n', timeout=0.15)
    with pytest.raises(ModelInferenceFailedError):
        runtime.model_requirements()
    runtime = runtime_for(tmp_path, monkeypatch, 'sys.exit(0)\n')
    with pytest.raises(ModelPreprocessingFailedError):
        runtime.model_requirements()
    runtime = runtime_for(tmp_path, monkeypatch, ir05._OK_REQUIREMENTS_BODY)
    def fail(payload):
        raise sr.WorkerProtocolError('synthetic-invalid-payload')
    monkeypatch.setattr(sr, 'decode_model_requirements', fail)
    with pytest.raises(ModelPreprocessingFailedError, match='worker_result_invalid'):
        runtime.model_requirements()
    assert sorted(rows(collector, 'SELECT spawned,timed_out,outcome_category,failure_stage FROM execution_attempts')) == sorted([
        (1, 1, 'timeout', 'worker_execution'), (1, 0, 'runtime_failure', 'result_validation'),
        (1, 0, 'runtime_failure', 'result_validation')])


def test_linked_run_preserves_typed_worker_failure(collector, tmp_path, monkeypatch):
    from bremen.contracts.execution import WorkflowResult
    from bremen.platform.observability.contracts import new_id
    from bremen.platform.runtime.executor import execute_model
    runtime = runtime_for(tmp_path, monkeypatch, 'sys.exit(0)\n')
    job = SimpleNamespace(job_id=new_id(), overall_status='failed')
    h5 = tmp_path / 'synthetic.h5'
    h5.write_bytes(b'fixture only')
    with obs.request_scope():
        run = obs.reserve_job(job)
        obs.submit_run(run)
        with obs.run_scope(run):
            descriptor = SimpleNamespace(runtime=runtime, bind_patient=False, telemetry=None,
                                         failure=lambda exc: WorkflowResult('bremen', 'failed', error='projected-error'))
            result = execute_model(descriptor, ir05._model_input(container_path=str(h5)))
            assert result.error == 'projected-error'
            obs.finish_run(run, job)
    assert rows(collector, 'SELECT outcome_category,safe_error_code,failure_stage FROM analysis_runs') == [('runtime_failure', 'PROTOCOL_ERROR', 'result_validation')]
    assert rows(collector, 'SELECT run_id,spawned FROM execution_attempts') == [(job.job_id, 1)]


def test_cache_branches_and_golden_not_counted_as_worker_spawns(collector, tmp_path, monkeypatch):
    s3, manifest_bytes, document = ir04.serve_release()
    cache = ir04.make_cache(tmp_path, s3, ir04.FakeRunner())
    entry = ir04.make_entry(document, manifest_bytes)
    runtime = sr.SubprocessRuntime(entry=entry, release_cache=cache)
    # Requirements is admitted and uses the actual supervisor. The fake
    # cache installer already uses the IR04 fake golden/venv runner.
    script = ir05._write_fake_entrypoint(tmp_path, ir05._OK_REQUIREMENTS_BODY)
    ir05._patch_entrypoint(monkeypatch, script)
    runtime.model_requirements()
    runtime.model_requirements()
    original = cache.read_ready
    calls = 0
    def raced(value):
        nonlocal calls
        calls += 1
        return None if calls == 1 else original(value)
    monkeypatch.setattr(cache, 'read_ready', raced)
    runtime.model_requirements()
    def fail(reference):
        raise ReleaseCacheError('synthetic_manifest_failure')
    monkeypatch.setattr(cache, 'read_ready', lambda value: None)
    monkeypatch.setattr(cache, '_fetch_manifest', fail)
    with pytest.raises(ModelConfigurationRequiredError):
        runtime.model_requirements()
    actual = rows(collector, 'SELECT cache_initial,cache_outcome,spawned FROM execution_attempts')
    assert sorted(actual) == sorted([('miss', 'cold_ready', 1), ('hit', 'immediate_hit', 1),
                                      ('miss', 'raced_hit', 1), ('miss', 'cold_failed', 0)])
    assert rows(collector, 'SELECT COUNT(*) FROM execution_attempts') == [(4,)]
