"""Allowlisted research configuration read from the host runtime env file."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import controller as c

PROD = 's3://bucket/bremen/models/classifier/canary/'
RESEARCH = 's3://bucket/bremen/models/research/'
SECRET = 'BREMEN_AUTH_JWT_SECRET=do-not-leak-0123456789'


class EnvFile:
    def __init__(self, text, mode=0o600):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / 'bremen.env'
        self.path.write_text(text)
        os.chmod(self.path, mode)

    def __enter__(self):
        return self.path

    def __exit__(self, *exc):
        self.dir.cleanup()


def running(**extra):
    env = {'BREMEN_MODEL_CATALOG_URI': PROD, 'BREMEN_AUTH_ENABLED': 'true'}
    env.update(extra)
    return env


class ReadTests(unittest.TestCase):
    def test_missing_file_keeps_previous_behaviour(self):
        self.assertEqual(c.research_config('/nonexistent/bremen.env'), {})
        self.assertEqual(c.apply_research_config(running(), {}), running())

    def test_only_allowlisted_keys_are_read(self):
        text = f'{SECRET}\n# comment\n\nBREMEN_MODEL_CATALOG_URI=s3://other/x/\nBREMEN_RESEARCH_CATALOG_URI={RESEARCH}\nBREMEN_RESEARCH_USERS=a, b\n'
        with EnvFile(text) as path:
            self.assertEqual(c.research_config(path), {'BREMEN_RESEARCH_CATALOG_URI': RESEARCH,
                                                       'BREMEN_RESEARCH_USERS': 'a, b'})

    def test_duplicate_key_blocks_without_value(self):
        with EnvFile('BREMEN_RESEARCH_USERS=a\nBREMEN_RESEARCH_USERS=b\n') as path, \
                self.assertRaises(c.Blocked) as e:
            c.research_config(path)
        self.assertIn('BREMEN_RESEARCH_USERS', str(e.exception))

    def test_group_or_world_writable_file_blocks(self):
        with EnvFile(f'BREMEN_RESEARCH_CATALOG_URI={RESEARCH}\n', mode=0o620) as path, \
                self.assertRaises(c.Blocked):
            c.research_config(path)

    def test_symlink_blocks(self):
        with EnvFile('') as path:
            link = path.with_name('link.env')
            link.symlink_to(path)
            with self.assertRaises(c.Blocked):
                c.research_config(link)

    def test_foreign_owner_blocks(self):
        with EnvFile('') as path, patch.object(c.os, 'geteuid', return_value=os.geteuid() + 1), \
                self.assertRaises(c.Blocked):
            c.research_config(path)


class PrecedenceTests(unittest.TestCase):
    def test_file_wins_over_running_container(self):
        merged = c.apply_research_config(running(BREMEN_RESEARCH_USERS='old'),
                                         {'BREMEN_RESEARCH_USERS': 'new'})
        self.assertEqual(merged['BREMEN_RESEARCH_USERS'], 'new')

    def test_absent_key_keeps_running_value(self):
        merged = c.apply_research_config(running(BREMEN_RESEARCH_CATALOG_URI=RESEARCH),
                                         {'BREMEN_RESEARCH_USERS': 'a'})
        self.assertEqual(merged['BREMEN_RESEARCH_CATALOG_URI'], RESEARCH)

    def test_empty_value_removes(self):
        merged = c.apply_research_config(running(BREMEN_RESEARCH_CATALOG_URI=RESEARCH),
                                         {'BREMEN_RESEARCH_CATALOG_URI': ''})
        self.assertNotIn('BREMEN_RESEARCH_CATALOG_URI', merged)

    def test_other_values_preserved_exactly(self):
        base = running(OTHER='x=y', BREMEN_AUTH_USERNAME='u')
        merged = c.apply_research_config(base, {'BREMEN_RESEARCH_CATALOG_URI': RESEARCH})
        self.assertEqual({k: v for k, v in merged.items() if k != 'BREMEN_RESEARCH_CATALOG_URI'}, base)

    def test_non_allowlisted_override_refused(self):
        with self.assertRaises(c.Blocked):
            c.apply_research_config(running(), {'BREMEN_MODEL_CATALOG_URI': RESEARCH})


class ValidationTests(unittest.TestCase):
    def test_invalid_uris(self):
        for uri in ('https://bucket/x/', 's3://bucket/', 's3://bucket/no-slash', '"s3://bucket/x/"',
                    's3://bucket/x y/', PROD, 's3://bucket/bremen/models/', PROD + 'research/'):
            with self.subTest(uri=uri), self.assertRaises(c.Blocked) as e:
                c.apply_research_config(running(), {'BREMEN_RESEARCH_CATALOG_URI': uri})
            self.assertNotIn(uri, str(e.exception))

    def test_other_bucket_same_path_allowed(self):
        uri = 's3://another-bucket/bremen/models/classifier/canary/'
        merged = c.apply_research_config(running(), {'BREMEN_RESEARCH_CATALOG_URI': uri})
        self.assertEqual(merged['BREMEN_RESEARCH_CATALOG_URI'], uri)

    def test_invalid_users(self):
        for users in ('a;b', 'a,,b', ',', 'a b c$'):
            with self.subTest(users=users), self.assertRaises(c.Blocked):
                c.apply_research_config(running(), {'BREMEN_RESEARCH_USERS': users})

    def test_valid_users(self):
        merged = c.apply_research_config(running(), {'BREMEN_RESEARCH_USERS': 'alice, bob.r@lab'})
        self.assertEqual(merged['BREMEN_RESEARCH_USERS'], 'alice, bob.r@lab')


class CloneArgsTests(unittest.TestCase):
    """clone_args merges the file into the candidate overrides only."""

    def _clone(self, env_text, running_env):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        mounts = []
        for dst, rw in (('/run/secrets/aws/credentials', False), ('/var/lib/bremen/model-staging', True),
                        ('/var/lib/bremen/release-cache', True)):
            src = root / dst.strip('/').replace('/', '_')
            src.mkdir()
            mounts.append({'Destination': dst, 'Source': str(src), 'Type': 'bind', 'RW': rw})
        image = {'Config': {'Entrypoint': ['python'], 'Cmd': ['serve'], 'User': 'bremen', 'WorkingDir': '/app',
                            'Env': ['PATH=/usr/bin'], 'Healthcheck': None, 'Labels': {}}}
        old = {'HostConfig': {'NetworkMode': 'bridge', 'PortBindings': {'8080/tcp': [{'HostIp': '127.0.0.1'}]},
                              'RestartPolicy': {'Name': 'no'}},
               'Config': dict(image['Config'], Env=['PATH=/usr/bin'] + [f'{k}={v}' for k, v in running_env.items()]),
               'Mounts': mounts}
        analytics = root / 'analytics'
        analytics.mkdir(mode=0o700)
        cfg = {'enable_analytics': False, 'local_ownership_confirmed': False, 'candidate_memory_mib': 512,
               'candidate_cpus': 1, 'analytics_dir': str(analytics)}
        env = root / 'bremen.env'
        if env_text is not None:
            env.write_text(env_text)
            os.chmod(env, 0o600)
        with patch.object(c, 'RUNTIME_ENV', env), patch.object(c, 'control', return_value=root / 'ctl'), \
                patch.object(c.os, 'chown'), patch.object(c, 'atomic'), patch.object(c, 'mark'):
            args, overrides = c.clone_args(old, image, image, cfg, {'name': 'cand', 'port': 8081},
                                           os.getuid(), os.getgid())
        return args, overrides

    def test_research_settings_reach_candidate_and_nothing_else_changes(self):
        args, overrides = self._clone(f'{SECRET}\nBREMEN_RESEARCH_CATALOG_URI={RESEARCH}\n', running())
        self.assertEqual(overrides['BREMEN_RESEARCH_CATALOG_URI'], RESEARCH)
        self.assertEqual(overrides['BREMEN_MODEL_CATALOG_URI'], PROD)
        self.assertNotIn('BREMEN_AUTH_JWT_SECRET', overrides)
        self.assertFalse(any('do-not-leak' in a for a in args))

    def test_without_env_file_matches_previous_controller(self):
        _, with_missing = self._clone(None, running(BREMEN_RESEARCH_USERS='x'))
        self.assertEqual(with_missing['BREMEN_RESEARCH_USERS'], 'x')
        self.assertNotIn('BREMEN_RESEARCH_CATALOG_URI', with_missing)

    def test_rollback_compatibility(self):
        # Rollback (abort) restores the untouched old container; it never calls
        # clone_args or reads the env file, so an invalid file cannot block it.
        import inspect
        src = inspect.getsource(c.abort)
        self.assertNotIn('clone_args', src)
        self.assertNotIn('research_config', src)
        # A candidate created from a running container that already carries the
        # research settings keeps them when the file is later removed.
        _, overrides = self._clone(None, running(BREMEN_RESEARCH_CATALOG_URI=RESEARCH))
        self.assertEqual(overrides['BREMEN_RESEARCH_CATALOG_URI'], RESEARCH)

    def test_invalid_file_blocks_candidate_before_any_side_effect(self):
        with patch.object(c, 'mark') as mark, self.assertRaises(c.Blocked):
            self._clone('BREMEN_RESEARCH_CATALOG_URI=https://x/\n', running())
        mark.assert_not_called()


class LogTests(unittest.TestCase):
    def test_log_names_keys_only(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(c.portal_history, 'record', create=True):
            c.log('RUNTIME_CONFIG', 'sha256:' + '0' * 64, 'research=' + ','.join(c.RESEARCH_KEYS))
        self.assertNotIn('s3://', out.getvalue())


if __name__ == '__main__':
    unittest.main()


ENG = 's3://bucket/bremen/models/xrd-production-engineering/'
PUB = 'ssh-ed25519 ' + 'A' * 68
TRUST = f'xrd-engineering@controller namespaces="xrd-production-promotion-engineering" {PUB}'


def engineering(**extra):
    cfg = {'BREMEN_XRD_ENGINEERING_CATALOG_URI': ENG, 'BREMEN_XRD_ENGINEERING_USERS': 'acceptance-a',
           'BREMEN_XRD_ENGINEERING_PROMOTION_TRUST': TRUST}
    cfg.update(extra)
    return cfg


class EngineeringTierTests(unittest.TestCase):
    """Additive allowlist for the isolated engineering-fixture tier; production promotion keys stay out."""

    def test_read_from_env_file_only_allowlisted_keys(self):
        text = (f'{SECRET}\nBREMEN_XRD_ENGINEERING_CATALOG_URI={ENG}\nBREMEN_XRD_ENGINEERING_USERS=acceptance-a\n'
                f'BREMEN_XRD_ENGINEERING_PROMOTION_TRUST={TRUST}\nBREMEN_XRD_PRODUCTION_CATALOG_URI=s3://bucket/p/\n'
                'BREMEN_XRD_PROMOTION_TRUST=x\n')
        with EnvFile(text) as path:
            self.assertEqual(c.research_config(path), engineering())

    def test_valid_engineering_config_passes_through(self):
        merged = c.apply_research_config(running(BREMEN_RESEARCH_CATALOG_URI=RESEARCH), engineering())
        for k, v in engineering().items():
            self.assertEqual(merged[k], v)

    def test_production_promotion_keys_are_not_allowlisted(self):
        for key in ('BREMEN_XRD_PRODUCTION_CATALOG_URI', 'BREMEN_XRD_PROMOTION_TRUST', 'BREMEN_XRD_PRODUCTION_USERS'):
            self.assertNotIn(key, c.RUNTIME_KEYS)
            with self.assertRaises(c.Blocked):
                c.apply_research_config(running(), {key: 'x'})

    def test_refusals(self):
        bad = [
            engineering(BREMEN_XRD_ENGINEERING_CATALOG_URI='s3://bucket/'),
            engineering(BREMEN_XRD_ENGINEERING_CATALOG_URI='s3://bucket/bremen/models/'),  # contains research
            engineering(BREMEN_XRD_ENGINEERING_CATALOG_URI=RESEARCH + 'eng/'),
            engineering(BREMEN_XRD_ENGINEERING_CATALOG_URI=PROD + 'eng/'),
            engineering(BREMEN_XRD_ENGINEERING_USERS='a;b'),
            engineering(BREMEN_XRD_ENGINEERING_PROMOTION_TRUST=TRUST.replace('-engineering"', '"')),  # production ns
            engineering(BREMEN_XRD_ENGINEERING_PROMOTION_TRUST=f'x {PUB}'),
            engineering(BREMEN_XRD_ENGINEERING_PROMOTION_TRUST=''),
        ]
        for cfg in bad:
            with self.assertRaises(c.Blocked, msg=str(cfg)):
                c.apply_research_config(running(BREMEN_RESEARCH_CATALOG_URI=RESEARCH), cfg)

    def test_errors_never_echo_values(self):
        with self.assertRaises(c.Blocked) as err:
            c.apply_research_config(running(), engineering(BREMEN_XRD_ENGINEERING_PROMOTION_TRUST='secret-ish-value'))
        self.assertNotIn('secret-ish-value', str(err.exception))
