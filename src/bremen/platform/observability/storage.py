"""Writer-thread-only SQLite ledger and local POSIX ownership recovery."""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from .contracts import KEYS, PHASES, Observation, is_id, utc_now

DDL = """
CREATE TABLE runtime_instances (
 owner_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL, closed_at_utc TEXT, recovery_status TEXT
);
CREATE TABLE analysis_runs (
 run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL REFERENCES runtime_instances(owner_id),
 created_at_utc TEXT NOT NULL, environment TEXT NOT NULL, activity_kind TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN ('reserved','queued','running','terminal')),
 model_id TEXT, model_version TEXT, workflow_id TEXT, requested_release_digest TEXT, verified_release_digest TEXT,
 runtime_contract_version TEXT, trace_id TEXT, submitted_at_utc TEXT, executor_entered_at_utc TEXT, started_at_utc TEXT, completed_at_utc TEXT, recovered_at_utc TEXT,
 queue_duration_ms INTEGER CHECK(queue_duration_ms>=0), telemetry_gate_delay_ms INTEGER CHECK(telemetry_gate_delay_ms>=0),
 execution_duration_ms INTEGER CHECK(execution_duration_ms>=0), end_to_end_duration_ms INTEGER CHECK(end_to_end_duration_ms>=0),
 harness_status TEXT, outcome_category TEXT, failure_stage TEXT, safe_error_code TEXT
);
CREATE TABLE model_requests (
 request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES runtime_instances(owner_id),
 created_at_utc TEXT NOT NULL, environment TEXT NOT NULL, activity_kind TEXT NOT NULL,
 request_outcome TEXT NOT NULL CHECK(request_outcome IN ('pending','new_job','reused_job','reused_unobserved_job','rejected','error','unknown_outcome')),
 model_id TEXT, model_version TEXT, workflow_id TEXT, run_id TEXT REFERENCES analysis_runs(run_id),
 reused INTEGER CHECK(reused IN (0,1)), reuse_type TEXT, terminal_at_utc TEXT, recovered_at_utc TEXT,
 admission_duration_ms INTEGER CHECK(admission_duration_ms>=0), failure_stage TEXT, safe_error_code TEXT
);
CREATE TABLE execution_attempts (
 attempt_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES runtime_instances(owner_id),
 run_id TEXT REFERENCES analysis_runs(run_id), operation TEXT NOT NULL CHECK(operation IN ('requirements','validate','predict')),
 environment TEXT NOT NULL, activity_kind TEXT NOT NULL, started_at_utc TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('started','terminal')),
 model_id TEXT, model_version TEXT, requested_release_digest TEXT, verified_release_digest TEXT,
 cache_initial TEXT, cache_outcome TEXT, admitted INTEGER CHECK(admitted IN (0,1)), spawned INTEGER CHECK(spawned IN (0,1)),
 worker_started_at_utc TEXT, worker_completed_at_utc TEXT, completed_at_utc TEXT, recovered_at_utc TEXT,
 duration_ms INTEGER CHECK(duration_ms>=0), worker_wall_duration_ms INTEGER CHECK(worker_wall_duration_ms>=0),
 exit_status INTEGER, timed_out INTEGER CHECK(timed_out IN (0,1)), outcome_category TEXT, failure_stage TEXT, safe_error_code TEXT
);
CREATE INDEX req_time_model ON model_requests(created_at_utc, model_id, model_version);
CREATE INDEX req_workflow ON model_requests(workflow_id, created_at_utc);
CREATE INDEX run_time_model ON analysis_runs(created_at_utc, model_id, model_version);
CREATE INDEX run_owner_phase ON analysis_runs(owner_id, phase);
CREATE INDEX run_outcome ON analysis_runs(outcome_category, created_at_utc);
CREATE INDEX attempt_run_time ON execution_attempts(run_id, started_at_utc);
CREATE INDEX attempt_owner_phase ON execution_attempts(owner_id, phase);
CREATE INDEX attempt_operation_outcome ON execution_attempts(operation, outcome_category, started_at_utc);
"""


class LedgerError(Exception):
    """Only fixed safe reasons are used by the ledger."""


class MissingParent(LedgerError):
    pass


class Conflict(LedgerError):
    pass


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LedgerError('unsafe_directory')


def _private_file(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LedgerError('unsafe_file')


def take_owner_lock(directory: Path, owner_id: str, *, create: bool) -> int:
    import fcntl

    if not is_id(owner_id):
        raise LedgerError('invalid_owner')
    _private_directory(directory)
    path = directory / (owner_id + '.lock')
    flags = os.O_RDWR | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        os.set_inheritable(fd, False)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise LedgerError('unsafe_owner_lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _schema_objects(connection):
    return connection.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()


def _normalize_sql(value):
    return ' '.join(value.split())


def _check_schema(connection):
    # Compare against our own fixed DDL; no production DB inode is opened by
    # a raw descriptor. Reference connection is transient and private.
    reference = sqlite3.connect(':memory:')
    try:
        reference.executescript(DDL)
        expected = [(a, b, _normalize_sql(c)) for a, b, c in _schema_objects(reference)]
        actual = [(a, b, _normalize_sql(c)) for a, b, c in _schema_objects(connection)]
        if expected != actual:
            raise LedgerError('schema_mismatch')
    finally:
        reference.close()


class Ledger:
    """A connection and its transactions are confined to one writer thread."""

    def __init__(self, path: Path, owner_id: str, *, busy_ms: int, max_bytes: int, wal_bytes: int):
        self.path = path
        self.owner_id = owner_id
        self.max_bytes = max_bytes
        self.wal_bytes = wal_bytes
        self.cursor = ''
        if os.name != 'posix' or not path.is_absolute():
            raise LedgerError('unsupported_storage')
        _private_directory(path.parent)
        for candidate in (path, Path(str(path) + '-wal'), Path(str(path) + '-shm')):
            _private_file(candidate)
        if path.exists() and path.stat().st_size > max_bytes:
            raise LedgerError('database_budget')
        self.db = sqlite3.connect(path, timeout=busy_ms / 1000, isolation_level=None)
        try:
            os.chmod(path, 0o600)
            self.db.execute(f'PRAGMA busy_timeout={busy_ms}')
            self.db.execute('PRAGMA foreign_keys=ON')
            if self.db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
                raise LedgerError('foreign_keys_unavailable')
            if self.db.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() != 'wal':
                raise LedgerError('wal_unavailable')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('BEGIN IMMEDIATE')
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                if _schema_objects(self.db):
                    raise LedgerError('unrecognized_database')
                for statement in DDL.split(';'):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute('PRAGMA user_version=1')
            elif version != 1:
                raise LedgerError('unsupported_schema_version')
            _check_schema(self.db)
            self.db.commit()
            page_size = self.db.execute('PRAGMA page_size').fetchone()[0]
            pages = max_bytes // page_size
            if pages < self.db.execute('PRAGMA page_count').fetchone()[0]:
                raise LedgerError('database_budget')
            if self.db.execute(f'PRAGMA max_page_count={pages}').fetchone()[0] != pages:
                raise LedgerError('database_budget')
            self.db.execute('PRAGMA wal_autocheckpoint=1000')
            self.check_budget()
            self.db.execute('INSERT INTO runtime_instances(owner_id,created_at_utc) VALUES (?,?)',
                            (owner_id, utc_now()))
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def check_budget(self):
        if self.path.stat().st_size > self.max_bytes:
            raise LedgerError('database_budget')
        wal = Path(str(self.path) + '-wal')
        try:
            size = wal.stat().st_size
        except FileNotFoundError:
            size = 0
        if size >= self.wal_bytes:
            self.db.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            # PASSIVE may keep the allocated WAL file for reuse. Outstanding
            # frames, not file truncation, determine checkpoint progress; the
            # allocated high-water remains a conservative soft refusal limit.
            if wal.exists() and wal.stat().st_size >= self.wal_bytes:
                raise LedgerError('wal_budget')

    def write(self, event: Observation) -> int:
        """Return one for an observed request whose run parent was unavailable."""
        self.check_budget()
        self.db.execute('BEGIN IMMEDIATE')
        try:
            missing = self._apply(event)
            self.db.commit()
            return missing
        except BaseException:
            self.db.rollback()
            raise

    def _apply(self, event: Observation) -> int:
        table, key = event.table, KEYS[event.table]
        fields = dict(event.fields)
        row = self.db.execute(f'SELECT * FROM {table} WHERE {key}=?', (event.entity_id,))
        values = row.fetchone()
        old = dict(zip((col[0] for col in row.description), values)) if values is not None else None
        missing = 0
        if event.create:
            initial = {'model_requests': ('request_outcome', 'pending'),
                       'analysis_runs': ('phase', 'reserved'),
                       'execution_attempts': ('phase', 'started')}[table]
            if fields.get(initial[0]) != initial[1]:
                raise Conflict('invalid_initial_phase')
            if fields.get('owner_id') != self.owner_id:
                raise Conflict('owner_mismatch')
            if old is not None:
                # Replayed initial records remain valid even after enrichment.
                for name, value in fields.items():
                    if name not in ('phase', 'request_outcome') and value is not None and old[name] != value:
                        raise Conflict('identity_conflict')
                return 0
            if (
                table == 'execution_attempts'
                and fields.get('run_id') is not None
                and not self.db.execute('SELECT 1 FROM analysis_runs WHERE run_id=?', (fields['run_id'],)).fetchone()
            ):
                raise MissingParent('missing_run')
            fields[key] = event.entity_id
            names = tuple(fields)
            self.db.execute(f'INSERT INTO {table} ({",".join(names)}) VALUES ({",".join("?" for _ in names)})',
                            tuple(fields.values()))
            return 0
        if old is None:
            raise MissingParent('missing_entity')
        if old['owner_id'] != self.owner_id:
            raise Conflict('owner_mismatch')
        # Once the request is terminal, the originally observed missing-link
        # resolution remains stable even if a parent subsequently appears.
        if table == 'model_requests' and fields.get('run_id'):
            parent = self.db.execute('SELECT model_id,model_version,workflow_id FROM analysis_runs WHERE run_id=?',
                                     (fields['run_id'],)).fetchone()
            if parent is None or (old['request_outcome'] != 'pending' and old['run_id'] is None):
                fields['run_id'] = None
                if fields.get('request_outcome') == 'reused_job':
                    fields['request_outcome'] = 'reused_unobserved_job'
                missing = int(old['request_outcome'] == 'pending')
            elif fields.get('request_outcome') == 'reused_job':
                names = ('model_id', 'model_version', 'workflow_id')
                # Replay cannot enrich a terminal request from newer parent metadata.
                fields.update(zip(names, parent if old['request_outcome'] == 'pending'
                                  else (old[n] for n in names)))
        marker = 'request_outcome' if table == 'model_requests' else 'phase'
        terminal = old[marker] not in ('pending',) if table == 'model_requests' else old[marker] == 'terminal'
        incoming_terminal = fields.get(marker) not in (None, 'pending') if table == 'model_requests' else fields.get(marker) == 'terminal'
        if terminal:
            if incoming_terminal and any(old[n] != v for n, v in fields.items() if v is not None):
                raise Conflict('terminal_conflict')
            return 0
        changes = {}
        for name, value in fields.items():
            if value is None:
                continue
            if name == marker:
                if table in PHASES and PHASES[table].index(value) < PHASES[table].index(old[name]):
                    continue
            elif old[name] is not None and old[name] != value:
                raise Conflict('field_conflict')
            if old[name] != value:
                changes[name] = value
        if changes:
            self.db.execute(f'UPDATE {table} SET ' + ','.join(f'{n}=?' for n in changes) + f' WHERE {key}=?',
                            (*changes.values(), event.entity_id))
        return missing

    def recover(self, owners: Path, *, confirmed_local: bool, limit: int = 32,
                should_yield=lambda: False) -> int:
        """Recover only owners with an existing exclusively acquirable lock."""
        if not confirmed_local:
            return 0
        rows = self.db.execute('''SELECT owner_id FROM runtime_instances
            WHERE owner_id>? AND owner_id<>? AND recovery_status IS NULL
            ORDER BY owner_id LIMIT ?''', (self.cursor, self.owner_id, limit)).fetchall()
        if not rows:
            self.cursor = ''
            return 0
        uncertain = 0
        for (owner,) in rows:
            if should_yield():
                break
            self.cursor = owner
            try:
                fd = take_owner_lock(owners, owner, create=False)
            except BlockingIOError:
                continue
            except (OSError, LedgerError):
                uncertain += 1
                continue
            try:
                self.check_budget()
                self.db.execute('BEGIN IMMEDIATE')
                recovered = utc_now()
                for table in ('analysis_runs', 'execution_attempts'):
                    self.db.execute(f'''UPDATE {table} SET phase='terminal',
                        outcome_category='unknown_outcome', recovered_at_utc=?
                        WHERE owner_id=? AND phase<>'terminal' ''', (recovered, owner))
                self.db.execute("""UPDATE model_requests SET request_outcome='unknown_outcome',
                    recovered_at_utc=? WHERE owner_id=? AND request_outcome='pending'""", (recovered, owner))
                self.db.execute("UPDATE runtime_instances SET recovery_status='reconciled' WHERE owner_id=?", (owner,))
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            finally:
                os.close(fd)
        return uncertain
