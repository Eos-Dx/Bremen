"""Bounded memory recovery in the CD preflight: opt-in, once per candidate digest, idle-only, same thresholds."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
import controller as c
import portal_history

DIGEST = 'sha256:' + '3' * 64
OTHER = 'sha256:' + '4' * 64
OLD = {'name': 'bremen-cd-8080-aaaaaaaaaaaa-bbbbbb', 'port': 8080, 'managed': True}
# Threshold: max(min_available 1536, cap 1664 + reserve 768) = 2432 MiB, as on the host.
CFG = {'resource_budget_confirmed': True, 'exclusive_cache_access_confirmed': True,
       'candidate_memory_mib': 1664, 'host_reserve_mib': 768, 'candidate_cpus': 1,
       'min_available_mib': 1536, 'min_disk_gib': 12, 'memory_recovery': {'enabled': True, 'drop_caches': 2}}


def meminfo(avail, reclaim=600, cached=1000):
    return (f'MemTotal:        3931784 kB\nMemAvailable:    {avail * 1024} kB\n'
            f'Cached:          {cached * 1024} kB\nSReclaimable:    {reclaim * 1024} kB\n')


class Host:
    """Fake kernel: MemAvailable before and after a drop_caches write; records every privileged call."""

    def __init__(self, tmp, before, after, pending=0, inflight=0):
        self.tmp, self.before, self.after = tmp, before, after
        self.dropped, self.calls, self.events = [], [], []
        self.job_status = {'pending': pending, 'inflight': inflight, 'draining': False}

    def read(self):
        return meminfo(self.after if self.dropped else self.before, 50 if self.dropped else 600,
                       300 if self.dropped else 1000)

    def __enter__(self):
        host = self

        class Meminfo:
            def read_text(self):
                return host.read()

        class Drop:
            def write_text(self, value):
                host.dropped.append(value)

        def run(args, stage, **_):
            host.calls.append((args, stage))

        def docker(*args, **_):  # the active container and its images are never touched
            raise AssertionError(f'docker called: {args}')

        self._p = [patch.object(c, 'MEMINFO', Meminfo()), patch.object(c, 'DROP_CACHES', Drop()),
                   patch.object(c, 'STATE', self.tmp / 'state.json'), patch.object(c, 'run', run),
                   patch.object(c, 'docker', docker), patch.object(c, 'status', lambda slot: dict(host.job_status)),
                   patch.object(c, 'log', lambda e, d='', detail='': host.events.append((e, d, detail))),
                   patch.object(c.shutil, 'disk_usage', lambda _p: type('U', (), {'free': 100 * 1024 ** 3})())]
        for p in self._p:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._p):
            p.stop()

    def saved(self):
        return json.loads((self.tmp / 'state.json').read_text())

    def names(self):
        return [e for e, _, _ in self.events]


class MemoryRecoveryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_enough_memory_never_recovers(self):
        st = {'active': OLD}
        with Host(self.tmp, before=3000, after=3000) as h:
            c.preflight_resources(CFG, st, OLD, DIGEST)
        self.assertEqual((h.dropped, h.calls, h.events), ([], [], []))
        self.assertNotIn('memory_recovery', st)

    def test_recovers_once_records_measurements_and_passes_the_same_gate(self):
        with Host(self.tmp, before=1817, after=2500) as h:
            c.preflight_resources(CFG, {'active': OLD}, OLD, DIGEST)
            saved = h.saved()['memory_recovery'][DIGEST]
        self.assertEqual(h.calls, [(['sync'], 'filesystem sync')])
        self.assertEqual(h.dropped, ['2\n'])
        self.assertEqual((saved['result'], saved['level']), ('RECOVERED', 2))
        self.assertIsInstance(saved['duration_ms'], int)
        self.assertEqual(saved['before_mib'], {'MemAvailable': 1817, 'SReclaimable': 600, 'Cached': 1000})
        self.assertEqual(saved['after_mib'], {'MemAvailable': 2500, 'SReclaimable': 50, 'Cached': 300})
        self.assertEqual(h.names(), ['MEMORY_RECOVERY_START', 'MEMORY_RECOVERY_OK'])
        for _, _, detail in h.events:  # exported to the portal history, not redacted
            self.assertEqual(portal_history.safe_reason(detail), detail)

    def test_still_insufficient_stays_blocked_and_is_never_retried_for_that_digest(self):
        with Host(self.tmp, before=1817, after=2300) as h:  # 2300 < 2432: threshold unchanged
            with self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):
                c.preflight_resources(CFG, {'active': OLD}, OLD, DIGEST)
            self.assertEqual(h.saved()['memory_recovery'][DIGEST]['result'], 'INSUFFICIENT')
            self.assertEqual(h.names(), ['MEMORY_RECOVERY_START', 'MEMORY_RECOVERY_INSUFFICIENT'])
            h.dropped.clear()
            h.after = h.before
            with self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):  # timer re-run: plain block, no second drop
                c.preflight_resources(CFG, h.saved(), OLD, DIGEST)
        self.assertEqual(h.dropped, [])

    def test_a_new_candidate_digest_gets_its_own_single_attempt(self):
        st = {'active': OLD, 'memory_recovery': {DIGEST: {'result': 'INSUFFICIENT'}}}
        with Host(self.tmp, before=1817, after=2500) as h:
            c.preflight_resources(CFG, st, OLD, OTHER)
            self.assertEqual(set(h.saved()['memory_recovery']), {DIGEST, OTHER})
        self.assertEqual(h.dropped, ['2\n'])

    def test_queued_or_running_jobs_prevent_recovery(self):
        for pending, inflight in ((1, 0), (0, 1)):
            with self.subTest(pending=pending, inflight=inflight):
                st = {'active': OLD}
                with Host(self.tmp, before=1817, after=2500, pending=pending, inflight=inflight) as h, \
                        self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):
                    c.preflight_resources(CFG, st, OLD, DIGEST)
                self.assertEqual((h.dropped, h.calls, h.names()), ([], [], ['MEMORY_RECOVERY_SKIPPED']))
                self.assertNotIn('memory_recovery', st)  # not consumed: a later idle run may still try once

    def test_disabled_or_absent_configuration_keeps_the_old_preflight(self):
        for rc in (None, {'enabled': False}, {'enabled': False, 'drop_caches': 3}):
            with self.subTest(rc=rc):
                cfg = {k: v for k, v in CFG.items() if k != 'memory_recovery'}
                if rc is not None:
                    cfg['memory_recovery'] = rc
                with Host(self.tmp, before=1817, after=2500) as h, self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):
                    c.preflight_resources(cfg, {'active': OLD}, OLD, DIGEST)
                self.assertEqual((h.dropped, h.events), ([], []))

    def test_malformed_configuration_is_refused(self):
        for rc in ({'enabled': 'yes'}, {'enabled': True, 'drop_caches': 4}, {'enabled': True, 'drop_caches': True},
                   {'enabled': True, 'extra': 1}, ['enabled']):
            with self.subTest(rc=rc):
                with Host(self.tmp, before=1817, after=2500) as h, \
                        self.assertRaisesRegex(c.Blocked, 'invalid memory_recovery configuration'):
                    c.preflight_resources({**CFG, 'memory_recovery': rc}, {'active': OLD}, OLD, DIGEST)
                self.assertEqual(h.dropped, [])

    def test_only_the_memory_refusal_triggers_recovery(self):
        no_disk = patch.object(c.shutil, 'disk_usage', lambda _p: type('U', (), {'free': 0})())
        with Host(self.tmp, before=1817, after=2500) as h:
            with self.assertRaisesRegex(c.Blocked, 'reviewed memory budget required'):
                c.preflight_resources({**CFG, 'resource_budget_confirmed': False}, {'active': OLD}, OLD, DIGEST)
            h.before = 3000
            with no_disk, self.assertRaisesRegex(c.Blocked, 'insufficient free disk'):
                c.preflight_resources(CFG, {'active': OLD}, OLD, DIGEST)
        self.assertEqual(h.dropped, [])

    def test_unmanaged_active_slot_is_never_recovered(self):
        legacy = {**OLD, 'managed': False}
        with Host(self.tmp, before=1817, after=2500) as h, self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):
            c.preflight_resources(CFG, {'active': legacy}, legacy, DIGEST)
        self.assertEqual(h.dropped, [])

    def test_attempt_is_persisted_before_the_kernel_write(self):
        test = self
        with Host(self.tmp, before=1817, after=2500) as h:
            class Failing:
                def write_text(self, _value):
                    test.assertEqual(h.saved()['memory_recovery'][DIGEST]['result'], 'STARTED')
                    raise PermissionError
            with patch.object(c, 'DROP_CACHES', Failing()), \
                    self.assertRaisesRegex(c.Blocked, 'memory recovery: unavailable'):
                c.preflight_resources(CFG, {'active': OLD}, OLD, DIGEST)
            with self.assertRaisesRegex(c.Blocked, c.MEMORY_BLOCK):
                c.preflight_resources(CFG, h.saved(), OLD, DIGEST)
        self.assertEqual(h.dropped, [])

    def test_attempt_history_is_bounded(self):
        st = {'active': OLD, 'memory_recovery': {f'sha256:{i:064x}': {'result': 'RECOVERED'} for i in range(40)}}
        with Host(self.tmp, before=1817, after=2500) as h:
            c.preflight_resources(CFG, st, OLD, DIGEST)
            kept = h.saved()['memory_recovery']
        self.assertEqual(len(kept), c.RECOVERY_KEEP)
        self.assertIn(DIGEST, kept)

    def test_prepare_uses_the_bounded_preflight_not_the_bare_gate(self):
        src = (OPS / 'controller.py').read_text()
        prepare = src[src.index('def prepare('):src.index('def qualify(')]
        self.assertIn('preflight_resources(cfg, st, old, digest)', prepare)
        self.assertNotIn('resource_gate(cfg)', prepare)
        qualify = src[src.index('def qualify('):src.index('def qualify(') + 1200]
        self.assertEqual(qualify.count('resource_gate(cfg)'), 2)  # post-pull rechecks unchanged, never recover


if __name__ == '__main__':
    unittest.main()
