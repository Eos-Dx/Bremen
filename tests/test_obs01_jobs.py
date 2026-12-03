"""Exercise the existing HTTP and job service lifecycle with synthetic results."""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from bremen.contracts.execution import WorkflowResult
from bremen.platform.jobs import service
from bremen.platform.models import registry
from bremen.platform.observability import lifecycle as obs


@pytest.fixture
def job_env(tmp_path, monkeypatch):
    service.reset_for_tests()
    entries = {name + '-obs01-test': SimpleNamespace(model_id=name + '-obs01-test',
               workflow_id=name, model_version='test-v1', get_runtime_release=lambda: None)
               for name in ('bremen', 'aramina')}
    monkeypatch.setattr(registry, 'get_model_entry', entries.get)
    monkeypatch.setattr(registry, 'get_registry', lambda: registry.ModelRegistry())
    pool = ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(service, '_executor', pool)
    collector = obs.initialize(obs.Config(enabled=True, db_path=tmp_path / 'analytics.sqlite3',
                                         environment='test', activity_kind='test'))
    assert collector.ready.wait(5) and collector.healthy()
    yield collector, pool
    pool.shutdown(wait=True)
    obs.reset_for_tests()
    service.reset_for_tests()


def rows(collector, sql):
    # All writers are joined before assertions in the integration tests.
    collector.queue.join()
    with contextlib.closing(sqlite3.connect(collector.config.db_path)) as db:
        return db.execute(sql).fetchall()


def synthetic_workflow(job, *, container_id, workflow_id, h5_path, model_id, registry,
                       aramina_request, patient_display_name, analysis_author, prediction_comment):
    # Exact existing _run_analysis_job signature deliberately rejects private
    # analytics keyword leaks. No real model or patient data is used.
    job.overall_status = 'completed'
    return job


def request_kwargs(workflow='bremen'):
    values = {
        'workflow_id': workflow, 'model_id': workflow + '-obs01-test',
        'source_key': 'private-synthetic-source', 'patient_display_name': 'synthetic-patient',
        'patient_id': 'synthetic-patient', 'h5_path': '/private/synthetic/input.h5',
        'analysis_author': 'private-synthetic-author', 'prediction_comment': 'private-synthetic-comment',
    }
    if workflow == 'aramina':
        values.update(target_side='left', aramina_request=SimpleNamespace(
            patient_id='synthetic-patient', target_side='left',
            analysis_author='private-synthetic-author', prediction_comment='private-synthetic-comment'))
    return values


@pytest.mark.parametrize('workflow', ['bremen', 'aramina'])
def test_direct_sync_run_committed_before_workflow(job_env, monkeypatch, workflow):
    collector, _ = job_env
    def checked(job, **kwargs):
        # A read-only SQLite connection is safe; the writer owns all writes.
        with contextlib.closing(sqlite3.connect(collector.config.db_path)) as db:
            assert db.execute('SELECT phase FROM analysis_runs WHERE run_id=?', (job.job_id,)).fetchone() == ('running',)
        return synthetic_workflow(job, **kwargs)
    monkeypatch.setattr(service, '_run_analysis_job', checked)
    job = service.create_analysis_job(**request_kwargs(workflow))
    assert job.overall_status == 'completed'
    assert rows(collector, 'SELECT request_outcome,reused,workflow_id FROM model_requests') == [('new_job', 0, workflow)]
    result = rows(collector, 'SELECT phase,harness_status,outcome_category,workflow_id,execution_duration_ms FROM analysis_runs')
    assert len(result) == 1 and result[0][:4] == ('terminal', 'completed', 'completed', workflow)
    assert result[0][4] >= 0
    assert 'analytics' not in job.to_dict()
    with contextlib.closing(sqlite3.connect(collector.config.db_path)) as db:
        dump = '\n'.join(db.iterdump())
    for secret in ('private-synthetic-source', 'synthetic-patient', '/private/synthetic/input.h5',
                   'private-synthetic-author', 'private-synthetic-comment'):
        assert secret not in dump


@pytest.mark.parametrize('terminal', ['completed', 'failed'])
def test_background_reuse_running_and_terminal(job_env, monkeypatch, terminal):
    collector, pool = job_env
    entered, release = threading.Event(), threading.Event()
    def blocked(job, **kwargs):
        entered.set()
        assert release.wait(5)
        synthetic_workflow(job, **kwargs)
        job.overall_status = terminal
        return job
    monkeypatch.setattr(service, '_run_analysis_job', blocked)
    try:
        first, reused = service.submit_analysis_job(**request_kwargs())
        assert not reused and entered.wait(5)
        again, reused = service.submit_analysis_job(**request_kwargs())
        assert reused and again is first
    finally:
        release.set()
        pool.shutdown(wait=True)
    last, reused = service.submit_analysis_job(**request_kwargs())
    assert reused and last is first and last.overall_status == terminal
    assert rows(collector, 'SELECT COUNT(*) FROM analysis_runs') == [(1,)]
    observed = rows(collector, 'SELECT request_id,run_id,request_outcome,reuse_type FROM model_requests')
    assert len(observed) == 3 and len({r[0] for r in observed}) == 3
    assert {r[1] for r in observed} == {first.job_id}
    assert {r[2:] for r in observed} == {('new_job', None), ('reused_job', 'running'),
                                         ('reused_job', terminal if terminal == 'completed' else 'other')}


def test_queued_reuse_preserves_existing_identity(job_env, monkeypatch):
    collector, _ = job_env
    pending = []
    monkeypatch.setattr(service, '_executor', SimpleNamespace(submit=lambda *a, **k: pending.append((a, k))))
    monkeypatch.setattr(service, '_run_analysis_job', synthetic_workflow)
    job, reused = service.submit_analysis_job(**request_kwargs())
    assert not reused and job.overall_status == 'queued'
    reused_job, reused = service.submit_analysis_job(**request_kwargs())
    assert reused and reused_job is job
    assert len(pending) == 1
    args, kwargs = pending.pop()
    args[0](*args[1:], **kwargs)
    assert rows(collector, 'SELECT reuse_type FROM model_requests WHERE reused=1') == [('queued',)]
    assert rows(collector, 'SELECT COUNT(*) FROM analysis_runs') == [(1,)]


def test_scheduling_failure_records_no_execution(job_env, monkeypatch):
    collector, _ = job_env
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic-secret-error')
    monkeypatch.setattr(service._executor, 'submit', fail)
    job, reused = service.submit_analysis_job(**request_kwargs())
    assert not reused and job.overall_status == 'failed'
    assert rows(collector, 'SELECT phase,outcome_category,failure_stage,started_at_utc,execution_duration_ms FROM analysis_runs') == [('terminal', 'infrastructure_failure', 'job_submission', None, None)]
    assert rows(collector, 'SELECT request_outcome FROM model_requests') == [('new_job',)]


def test_early_model_resolution_failure_creates_existing_failed_job(job_env, monkeypatch):
    from bremen.platform.models import catalog
    collector, _ = job_env
    def fail(*args, **kwargs):
        raise ValueError('synthetic-private-model-error')
    monkeypatch.setattr(catalog, 'resolve_model', fail)
    job = service.create_analysis_job(workflow_id='bremen')
    assert job.overall_status == 'failed'
    assert rows(collector, 'SELECT phase,failure_stage,started_at_utc,execution_duration_ms FROM analysis_runs') == [('terminal', 'model_resolution', None, None)]


def test_http_early_rejections_and_exclusions(job_env, monkeypatch):
    from fastapi.testclient import TestClient

    from bremen.api.http.app import create_app
    from bremen.api.http.routers import jobs
    collector, _ = job_env
    monkeypatch.setattr(jobs, '_check_auth_gate', lambda request: None)
    client = TestClient(create_app(), raise_server_exceptions=False)
    try:
        assert client.post('/demo/api/jobs', json={}).status_code == 400
        assert client.post('/demo/api/jobs', json={'source_id': [], 'model_id': 'bremen-obs01-test'}).status_code == 400
        assert client.post('/demo/api/jobs', json={'source_id': 's', 'upload_id': 'u'}).status_code == 400
        assert client.post('/demo/api/jobs', json={'model_id': 'aramina-obs01-test'}).status_code == 400
        client.post('/demo/api/jobs', json=['not-an-object'])
        client.post('/demo/api/jobs', content=b'not-json')
        client.post('/demo/api/jobs', json={'action': 'delete_report'})
        client.get('/demo/api/jobs')
    finally:
        client.close()
    assert sorted(rows(collector, 'SELECT safe_error_code FROM model_requests')) == sorted([
        ('MISSING_SOURCE',), ('INVALID_REQUEST_SCHEMA',), ('AMBIGUOUS_SOURCE',), ('ARAMINA_INVALID_REQUEST',)])
    assert rows(collector, 'SELECT COUNT(*) FROM analysis_runs') == [(0,)]


@pytest.mark.parametrize('workflow', ['bremen', 'aramina'])
def test_http_new_and_reuse_count_once(job_env, monkeypatch, tmp_path, workflow):
    from fastapi.testclient import TestClient

    from bremen.api.http.app import create_app
    from bremen.api.http.routers import jobs
    from bremen.platform.sources import service as sources
    collector, pool = job_env
    monkeypatch.setattr(jobs, '_check_auth_gate', lambda request: None)
    monkeypatch.setattr(sources, 'extract_patient_display_name', lambda path: 'synthetic-patient')
    monkeypatch.setattr(service, '_run_analysis_job', synthetic_workflow)
    path = tmp_path / 'synthetic.h5'
    path.write_bytes(b'synthetic source only')
    body = {'workflow_id': workflow, 'model_id': workflow + '-obs01-test',
            'h5_path': str(path), 'patient_id': 'synthetic-patient',
            'target_side': 'left' if workflow == 'aramina' else ''}
    client = TestClient(create_app())
    try:
        first = client.post('/demo/api/jobs', json=body)
        assert first.status_code == 201, first.text
        second = client.post('/demo/api/jobs', json=body)
        assert second.status_code == 200 and second.json()['reused_existing'] is True
        assert second.json()['job']['job_id'] == first.json()['job']['job_id']
    finally:
        client.close()
        pool.shutdown(wait=True)
    assert rows(collector, 'SELECT COUNT(*) FROM model_requests') == [(2,)]
    assert rows(collector, 'SELECT COUNT(*) FROM analysis_runs') == [(1,)]
    assert rows(collector, 'SELECT COUNT(DISTINCT run_id) FROM model_requests') == [(1,)]


def test_report_failure_has_explicit_boundary(job_env, monkeypatch):
    collector, _ = job_env
    monkeypatch.setattr(service, 'run_workflow_request', lambda **kwargs: SimpleNamespace(
        normalization_status='completed', overall_status='completed',
        workflows={'bremen': WorkflowResult('bremen', 'completed', {'model_version': 'test-v1'})}))
    monkeypatch.setattr(service, '_register_default_providers', lambda: None)
    def report_failure(job):
        raise RuntimeError('private synthetic error')
    monkeypatch.setattr(service, '_generate_job_reports', report_failure)
    job = service.create_analysis_job(**request_kwargs())
    assert job.overall_status == 'failed'
    assert rows(collector, 'SELECT outcome_category,failure_stage,safe_error_code FROM analysis_runs') == [('infrastructure_failure', 'report_generation', 'JOB_EXECUTION_FAILED')]


def test_normalization_failure_is_not_a_spawn(job_env, monkeypatch):
    from bremen.platform.runtime import executor
    from bremen.platform.runtime.registry import RuntimeRegistry
    collector, _ = job_env
    def fail(path):
        raise ValueError('private synthetic path')
    monkeypatch.setattr(executor, 'source_checksum', fail)
    job = service.create_analysis_job(**request_kwargs(), registry=RuntimeRegistry())
    assert job.overall_status == 'failed'
    assert rows(collector, 'SELECT failure_stage FROM analysis_runs') == [('normalization',)]
    assert rows(collector, 'SELECT COUNT(*) FROM execution_attempts') == [(0,)]


def test_disabled_and_unavailable_analytics_do_not_change_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(service, '_run_analysis_job', synthetic_workflow)
    service.reset_for_tests()
    try:
        assert obs.initialize(obs.Config(db_path=tmp_path / 'disabled.sqlite3')) is None
        baseline = service.create_analysis_job(**request_kwargs())
        unsafe = tmp_path / 'unsafe'
        unsafe.mkdir(mode=0o755)
        collector = obs.initialize(obs.Config(enabled=True, db_path=unsafe / 'ledger.sqlite3'))
        assert collector.ready.wait(5) and not collector.healthy()
        degraded = service.create_analysis_job(**request_kwargs())
        assert baseline.overall_status == degraded.overall_status == 'completed'
        assert baseline.to_dict().keys() == degraded.to_dict().keys()
        assert baseline.input_summary == degraded.input_summary
        assert not collector.config.db_path.exists()
        assert not (tmp_path / 'disabled.sqlite3').exists()
    finally:
        obs.reset_for_tests()
        service.reset_for_tests()
