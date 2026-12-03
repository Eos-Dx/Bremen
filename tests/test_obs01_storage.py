"""OBS-01 persistence and failure isolation using only local synthetic data."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from bremen.platform.observability import lifecycle as obs
from bremen.platform.observability.contracts import Observation, new_id, utc_now
from bremen.platform.observability.storage import (
    Conflict,
    Ledger,
    LedgerError,
    take_owner_lock,
)


def config(tmp_path, **kwargs):
    return obs.Config(enabled=True, db_path=tmp_path / 'analytics.sqlite3',
                      environment='test', activity_kind='test', **kwargs)


def request_event(owner, request_id=None):
    return Observation.make('model_requests', request_id or new_id(), True,
                            owner_id=owner, environment='test', activity_kind='test',
                            created_at_utc=utc_now(), request_outcome='pending')


def run_event(owner, run_id=None):
    run_id = run_id or new_id()
    return Observation.make('analysis_runs', run_id, True, job_id=run_id,
                            owner_id=owner, environment='test', activity_kind='test',
                            created_at_utc=utc_now(), phase='reserved')


def done(receipt, expected=True):
    assert receipt.done.wait(5), 'writer did not acknowledge'
    assert receipt.success is expected


def ledger_at(path, owner=None, **kwargs):
    return Ledger(path, owner or new_id(), busy_ms=100,
                  max_bytes=kwargs.get('max_bytes', 268435456),
                  wal_bytes=kwargs.get('wal_bytes', 67108864))


@pytest.fixture
def collector(tmp_path):
    value = obs.initialize(config(tmp_path))
    assert value.ready.wait(5) and value.healthy()
    yield value
    obs.reset_for_tests()


def test_disabled_does_not_create_database(tmp_path):
    assert obs.initialize(obs.Config(db_path=tmp_path / 'disabled.sqlite3')) is None
    assert not list(tmp_path.iterdir())
    assert obs.health_snapshot()['enabled'] is False


def test_schema_reopen_and_constraints(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    ledger = ledger_at(path)
    assert ledger.db.execute('PRAGMA user_version').fetchone() == (1,)
    assert ledger.db.execute('PRAGMA foreign_keys').fetchone() == (1,)
    assert ledger.db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
    assert ledger.db.execute('PRAGMA synchronous').fetchone() == (2,)
    event = run_event(ledger.owner_id)
    ledger.write(event)
    ledger.write(event)
    terminal = Observation.make('analysis_runs', event.entity_id, phase='terminal',
                                outcome_category='completed', completed_at_utc=utc_now())
    ledger.write(terminal)
    ledger.write(terminal)
    # Delayed nonterminal records cannot undo the terminal outcome.
    ledger.write(Observation.make('analysis_runs', event.entity_id, phase='running'))
    with pytest.raises(Conflict):
        ledger.write(Observation.make('analysis_runs', event.entity_id, phase='terminal',
                                      outcome_category='runtime_failure'))
    with pytest.raises(sqlite3.IntegrityError):
        ledger.db.execute("UPDATE analysis_runs SET queue_duration_ms=-1")
    ledger.close()
    reopened = ledger_at(path, max_bytes=4 * 1024 * 1024)
    try:
        assert reopened.db.execute('SELECT phase,outcome_category,queue_duration_ms FROM analysis_runs').fetchall() == [('terminal', 'completed', None)]
        page_size = reopened.db.execute('PRAGMA page_size').fetchone()[0]
        assert reopened.db.execute('PRAGMA max_page_count').fetchone()[0] == (4 * 1024 * 1024) // page_size
        assert reopened.db.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        reopened.close()


def test_future_schema_is_never_downgraded(tmp_path):
    path = tmp_path / 'future.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=99')
    os.chmod(path, 0o600)
    with pytest.raises(LedgerError, match='unsupported_schema_version'):
        ledger_at(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (99,)


def test_missing_parent_keeps_request_fact(collector):
    event = request_event(collector.owner_id)
    done(collector.submit(event))
    end = Observation.make('model_requests', event.entity_id, request_outcome='new_job',
                           run_id=new_id(), reused=0, terminal_at_utc=utc_now())
    done(collector.submit(end))
    done(collector.submit(end))
    with sqlite3.connect(collector.config.db_path) as db:
        assert db.execute('SELECT request_outcome,run_id,reused FROM model_requests').fetchall() == [('new_job', None, 0)]
        assert db.execute('SELECT COUNT(*) FROM analysis_runs').fetchone() == (0,)
    assert collector.health()['missing_parents'] == 1


def test_missing_reuse_and_orphan_attempt(collector):
    event = request_event(collector.owner_id)
    done(collector.submit(event))
    missing = new_id()
    done(collector.submit(Observation.make('model_requests', event.entity_id, request_outcome='reused_job',
                                           run_id=missing, reused=1, reuse_type='completed')))
    attempt = Observation.make('execution_attempts', new_id(), True, owner_id=collector.owner_id,
                               environment='test', activity_kind='test', run_id=missing,
                               operation='predict', phase='started', started_at_utc=utc_now())
    done(collector.submit(attempt), False)
    with sqlite3.connect(collector.config.db_path) as db:
        assert db.execute('SELECT request_outcome,run_id FROM model_requests').fetchall() == [('reused_unobserved_job', None)]
        assert db.execute('SELECT COUNT(*) FROM execution_attempts').fetchone() == (0,)
    assert collector.health()['missing_parents'] == 2


def test_concurrent_producers_and_second_writer(collector):
    second = obs.Collector(collector.config)
    try:
        assert second.ready.wait(5) and second.healthy()
        def write(i):
            target = collector if i % 2 else second
            event = request_event(target.owner_id)
            done(target.submit(event))
            done(target.submit(Observation.make('model_requests', event.entity_id,
                                                request_outcome='rejected', safe_error_code='MISSING_SOURCE')))
        with ThreadPoolExecutor(max_workers=6) as executor:
            list(executor.map(write, range(30)))
        with sqlite3.connect(collector.config.db_path) as db:
            assert db.execute('SELECT COUNT(*) FROM model_requests WHERE request_outcome=\'rejected\'').fetchone() == (30,)
            assert db.execute('SELECT COUNT(*) FROM runtime_instances').fetchone() == (2,)
    finally:
        second.close(test_release=True)


def test_recovery_requires_existing_dead_owner_lock(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    owners = tmp_path / 'owners'
    owner = new_id()
    # A real isolated process holds the owner lock until its stdin closes.
    code = '''import sys
from pathlib import Path
from bremen.platform.observability.storage import take_owner_lock
fd = take_owner_lock(Path(sys.argv[1]), sys.argv[2], create=True)
import os
assert not os.get_inheritable(fd)
print("ready", flush=True)
sys.stdin.read()
'''
    env = dict(os.environ)
    # Ensure the isolated child resolves the same tested source tree.
    source = Path(obs.__file__).resolve().parents[3]
    env['PYTHONPATH'] = str(source)
    child = subprocess.Popen([sys.executable, '-c', code, str(owners), owner],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    writer = None
    try:
        assert child.stdout.readline().strip() == 'ready'
        prior = ledger_at(path, owner)
        prior.write(run_event(owner))
        prior.write(request_event(owner))
        prior.close()
        writer = ledger_at(path)
        assert writer.recover(owners, confirmed_local=True) == 0
        assert writer.db.execute("SELECT phase FROM analysis_runs").fetchone() == ('reserved',)
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        writer.cursor = ''
        assert writer.recover(owners, confirmed_local=False) == 0
        assert writer.db.execute('SELECT phase FROM analysis_runs').fetchone() == ('reserved',)
        writer.recover(owners, confirmed_local=True)
        assert writer.db.execute('SELECT phase,outcome_category,completed_at_utc,execution_duration_ms FROM analysis_runs').fetchone() == ('terminal', 'unknown_outcome', None, None)
        assert writer.db.execute('SELECT request_outcome,terminal_at_utc FROM model_requests').fetchone() == ('unknown_outcome', None)
        writer.cursor = ''
        writer.recover(owners, confirmed_local=True)
        assert writer.db.execute('SELECT COUNT(*) FROM analysis_runs').fetchone() == (1,)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        if writer is not None:
            writer.close()


def test_missing_lock_is_not_proof_of_death(tmp_path):
    prior = ledger_at(tmp_path / 'ledger.sqlite3')
    prior.write(run_event(prior.owner_id))
    prior.close()
    current = ledger_at(tmp_path / 'ledger.sqlite3')
    try:
        assert current.recover(tmp_path / 'owners', confirmed_local=True) == 1
        assert current.db.execute('SELECT phase FROM analysis_runs').fetchone() == ('reserved',)
    finally:
        current.close()


def test_owner_fd_is_not_inheritable(tmp_path):
    fd = take_owner_lock(tmp_path / 'owners', new_id(), create=True)
    try:
        assert not os.get_inheritable(fd)
    finally:
        os.close(fd)


def test_ack_timeout_opens_circuit_and_later_commit_heals(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = Ledger.write
    def stalled(self, event):
        entered.set()
        assert release.wait(5)
        return original(self, event)
    monkeypatch.setattr(Ledger, 'write', stalled)
    value = obs.initialize(config(tmp_path, ack_timeout_ms=10))
    try:
        assert value.ready.wait(5) and value.healthy()
        receipt = value.submit(request_event(value.owner_id))
        assert entered.wait(5)
        value.acknowledge((receipt,))
        assert value.health()['reason'] == 'ack_timeout'
        class NoWait:
            def is_set(self):
                raise AssertionError('unhealthy writer must not inspect or wait for receipt')
        next_receipt = obs.Receipt(done=NoWait())
        value.acknowledge((next_receipt,))
        release.set()
        done(receipt)
        assert value.healthy()
    finally:
        release.set()
        obs.reset_for_tests()


def test_locked_database_drops_observation_without_blocking_business(collector):
    db = sqlite3.connect(collector.config.db_path, isolation_level=None)
    try:
        db.execute('BEGIN IMMEDIATE')
        receipt = collector.submit(request_event(collector.owner_id))
        done(receipt, False)
        assert collector.health()['write_errors'] >= 1
    finally:
        db.rollback()
        db.close()
    done(collector.submit(request_event(collector.owner_id)))
    assert collector.healthy()


def test_queue_overflow_and_bounded_shutdown(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = Ledger.write
    def stalled(self, event):
        entered.set()
        assert release.wait(5)
        return original(self, event)
    monkeypatch.setattr(Ledger, 'write', stalled)
    value = obs.initialize(config(tmp_path, queue_capacity=1, shutdown_timeout_ms=20))
    try:
        assert value.ready.wait(5) and value.healthy()
        first = value.submit(request_event(value.owner_id))
        assert entered.wait(5)
        second = value.submit(request_event(value.owner_id))
        done(value.submit(request_event(value.owner_id)), False)
        assert value.health()['dropped'] >= 1
        assert value.thread.daemon
        value.close()
        assert value.thread.is_alive()
        assert value.health()['reason'] == 'shutdown_timeout'
        release.set()
        done(first)
        done(second, False)
        value.thread.join(5)
    finally:
        release.set()
        value.thread.join(5)
        obs.reset_for_tests()


def test_invalid_storage_fails_open(tmp_path):
    unsafe = tmp_path / 'unsafe'
    unsafe.mkdir(mode=0o755)
    value = obs.initialize(config(unsafe))
    try:
        assert value.ready.wait(5)
        assert not value.healthy()
        done(value.submit(request_event(value.owner_id)), False)
        assert value.health()['write_errors'] >= 1
        assert not value.config.db_path.exists()
    finally:
        obs.reset_for_tests()


def test_safe_observation_schema_rejects_unrestricted_payloads():
    with pytest.raises(ValueError):
        Observation.make('model_requests', new_id(), patient_id='synthetic-secret')
    with pytest.raises(ValueError):
        Observation.make('model_requests', new_id(), safe_error_code='secret path')
    with pytest.raises(ValueError):
        Observation.make('analysis_runs', new_id(), verified_release_digest='not-a-digest')
    with pytest.raises(ValueError):
        Observation.make('execution_attempts', new_id(), spawned=2)
    with pytest.raises(ValueError):
        Observation.make('execution_attempts', new_id(), duration_ms=-1)


def test_new_private_storage_directory_is_created(tmp_path):
    value = obs.initialize(config(tmp_path / 'new-storage'))
    try:
        assert value.ready.wait(5) and value.healthy()
        assert value.config.db_path.parent.stat().st_mode & 0o777 == 0o700
        done(value.submit(request_event(value.owner_id)))
    finally:
        obs.reset_for_tests()


def test_full_storage_failure_is_counted(collector, monkeypatch):
    original = Ledger.write
    def full(self, event):
        raise sqlite3.OperationalError('database or disk is full')
    monkeypatch.setattr(Ledger, 'write', full)
    done(collector.submit(request_event(collector.owner_id)), False)
    assert collector.health()['write_errors'] >= 1
    assert not collector.healthy()
    monkeypatch.setattr(Ledger, 'write', original)
    done(collector.submit(request_event(collector.owner_id)))
    assert collector.healthy()


def test_soft_wal_budget_refuses_growth_without_deleting_history(tmp_path):
    ledger = ledger_at(tmp_path / 'ledger.sqlite3', wal_bytes=131072)
    count = 0
    try:
        for _ in range(100):
            try:
                ledger.write(request_event(ledger.owner_id))
            except LedgerError as exc:
                assert str(exc) == 'wal_budget'
                break
            count += 1
        else:
            pytest.fail('small WAL budget was not enforced')
        assert count > 0
        assert ledger.db.execute('SELECT COUNT(*) FROM model_requests').fetchone() == (count,)
    finally:
        ledger.close()


def test_facade_request_run_attempt_and_reuse_order(collector):
    from types import SimpleNamespace
    job = SimpleNamespace(job_id=new_id(), overall_status='completed')
    entry = SimpleNamespace(model_id='synthetic-model', model_version='v1', workflow_id='bremen',
                            get_runtime_release=lambda: {'manifest_sha256': 'a' * 64})
    class SyntheticRuntime:
        _entry = entry

        @obs.runtime_operation('predict')
        def predict(self):
            obs.cache_reference(SimpleNamespace(manifest_sha256='a' * 64))
            obs.cache_initial(True)
            obs.cache_outcome('immediate_hit')
            obs.installed_release(SimpleNamespace(manifest_sha256='a' * 64, manifest={'model': {'model_version': 'v1'}}))
            obs.admitted(True)
            obs.spawned()
            obs.worker_finished(timed_out=False, returncode=0)
            return {'probability': 0.77}
    with obs.request_scope(), obs.request_scope():
        run = obs.reserve_job(job, entry)
        obs.submit_run(run)
        with obs.run_scope(run):
            result = SyntheticRuntime().predict()
            assert result == {'probability': 0.77}
            obs.finish_run(run, job)
    with obs.request_scope():
        obs.reuse_job(job)
    collector.queue.join()
    with sqlite3.connect(collector.config.db_path) as db:
        assert db.execute('SELECT request_outcome,run_id,model_version FROM model_requests ORDER BY request_outcome').fetchall() == [
            ('new_job', job.job_id, 'v1'), ('reused_job', job.job_id, 'v1')]
        assert db.execute('SELECT phase,verified_release_digest,outcome_category FROM analysis_runs').fetchall() == [('terminal', 'a' * 64, 'completed')]
        assert db.execute('SELECT run_id,spawned,operation,cache_outcome FROM execution_attempts').fetchall() == [(job.job_id, 1, 'predict', 'immediate_hit')]
        assert 'probability' not in '\n'.join(db.iterdump())
