"""Controller and admission unit tests; no AWS, Docker daemon or real Nginx needed."""
import asyncio
import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

OPS = Path(__file__).resolve().parents[1]
ROOT = OPS.parents[1]
sys.path.insert(0, str(OPS))
# Directly load the pure tracker in a local test environment without Bremen dependencies.
module_name = 'bremen.platform.jobs.deployment'
try:
    from bremen.api.http.deployment import DeploymentGate
    from bremen.platform.jobs.deployment import DeploymentExecutor, pending_tasks
except ModuleNotFoundError:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise
    spec = importlib.util.spec_from_file_location(module_name, ROOT / 'src/bremen/platform/jobs/deployment.py')
    tracking = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = tracking
    spec.loader.exec_module(tracking)
    DeploymentExecutor, pending_tasks = tracking.DeploymentExecutor, tracking.pending_tasks
    spec = importlib.util.spec_from_file_location('cd_gate_test', ROOT / 'src/bremen/api/http/deployment.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    DeploymentGate = gate.DeploymentGate
import controller as c


class RouteTests(unittest.TestCase):
    def test_exact_route_and_maintenance(self):
        original = b'server {\n  location / {\n    proxy_pass http://127.0.0.1:8081;\n  }\n}\n'
        self.assertIn(b'127.0.0.1:8080;', c.route_for(original, 8081, 8080))
        self.assertIn(b'return 503;', c.route_for(original, 8081, maintenance=True))
        self.assertEqual(c.route_for(original, 8081), original)
    def test_refuse_ambiguous_or_wrong_route(self):
        for data in (b'proxy_pass http://127.0.0.1:8080;\n', b'proxy_pass http://127.0.0.1:8081;\n'*2, b'# proxy_pass http://127.0.0.1:8081;\n'):
            with self.assertRaises(c.Blocked):
                c.route_for(data, 8081, 8080)
    def test_digest_validation(self):
        self.assertTrue(c.DIGEST.fullmatch('sha256:' + 'a'*64))
        self.assertFalse(c.DIGEST.fullmatch('latest'))
    def test_atomic_file_replacement(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/'state'
            c.atomic(p, b'old'); c.atomic(p,b'new')
            self.assertEqual(p.read_bytes(), b'new')
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)


class ExecutorTests(unittest.TestCase):
    def test_running_queued_and_cancelled_count(self):
        self.assertEqual(pending_tasks(), 0)
        started, release = threading.Event(), threading.Event()
        def work():
            started.set(); release.wait(3)
        with DeploymentExecutor(max_workers=1) as ex:
            first = ex.submit(work)
            self.assertTrue(started.wait(2))
            second = ex.submit(lambda: None)
            self.assertEqual(pending_tasks(),2)
            self.assertTrue(second.cancel())
            self.assertEqual(pending_tasks(),1)
            release.set(); first.result(2)
        self.assertEqual(pending_tasks(),0)
    def test_executor_submission_failure_balanced(self):
        ex = DeploymentExecutor(max_workers=1); ex.shutdown()
        with self.assertRaises(RuntimeError):
            ex.submit(lambda: None)
        self.assertEqual(pending_tasks(),0)
    def test_executor_exception_balanced(self):
        def bad():
            raise ValueError('test')
        with DeploymentExecutor(max_workers=1) as ex, self.assertRaises(ValueError):
            ex.submit(bad).result(2)
        self.assertEqual(pending_tasks(),0)


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        (self.path/'token').write_text('secret')
        self.calls=0
        async def app(scope, receive, send):
            self.calls+=1
            await send({'type':'http.response.start','status':200,'headers':[]})
            await send({'type':'http.response.body','body':b'ok'})
        self.app=app
        with patch.dict(os.environ, {'BREMEN_CD_CONTROL_DIR':str(self.path)}):
            self.gate=DeploymentGate(app)
    async def asyncTearDown(self):
        self.tmp.cleanup()
    async def call(self,path,method='GET',headers=(),gate=None):
        output=[]
        async def send(m): output.append(m)
        async def receive(): return {'type':'http.request','body':b''}
        await (gate or self.gate)({'type':'http','path':path,'method':method,'headers':list(headers)},receive,send)
        return output
    async def test_drain_blocks_new_jobs_and_keeps_health(self):
        (self.path/'drain').touch()
        self.assertEqual((await self.call('/demo/api/jobs','POST'))[0]['status'],503)
        self.assertEqual((await self.call('/health'))[0]['status'],200)
        self.assertEqual(self.calls,1)
        (self.path/'drain').unlink()
        self.assertEqual((await self.call('/demo/api/jobs','POST'))[0]['status'],200)
    async def test_unauthorized_control_returns_404(self):
        self.assertEqual((await self.call('/__bremen_cd/status'))[0]['status'],404)
        self.assertEqual((await self.call('/__bremen_cd/status',headers=[(b'x-bremen-cd-token',b'wrong')]))[0]['status'],404)
    async def test_missing_token_fail_closed(self):
        (self.path/'token').unlink()
        self.assertEqual((await self.call('/demo/api/jobs','POST'))[0]['status'],503)
    async def test_disabled_passthrough(self):
        with patch.dict(os.environ, {'BREMEN_CD_CONTROL_DIR':''}):
            gate=DeploymentGate(self.app)
        self.assertEqual((await self.call('/demo/api/jobs','POST',gate=gate))[0]['status'],200)
    async def test_managed_child_process_fails_closed(self):
        with patch.dict(os.environ, {'BREMEN_CD_REQUIRE_PID1':'true'}), patch.object(os,'getpid',return_value=42):
            self.assertEqual((await self.call('/demo/api/jobs','POST'))[0]['status'],503)

    async def test_stream_lifetime_count(self):
        started, release=asyncio.Event(), asyncio.Event()
        async def stream(scope,receive,send):
            started.set(); await release.wait()
        with patch.dict(os.environ,{'BREMEN_CD_CONTROL_DIR':str(self.path)}): gate=DeploymentGate(stream)
        task=asyncio.create_task(self.call('/events',gate=gate))
        await started.wait(); self.assertEqual(gate.inflight,1)
        (self.path/'drain').touch()
        self.assertEqual((await self.call('/other',gate=gate))[0]['status'],503)
        release.set(); await task; self.assertEqual(gate.inflight,0)


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.old = {'name':'old','port':8081,'image_id':'oldid','digest':'sha256:'+'b'*64,'managed':True}
        self.new = {'name':'new','port':8080,'image_id':'newid','digest':'sha256:'+'a'*64,'managed':True}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.route = Path(self.temp.name)/'nginx.conf'
        self.original = b'proxy_pass http://127.0.0.1:8081;\n'
        self.route.write_bytes(self.original)
        self.tx = {'old':self.old,'new':self.new,'phase':'prepared','nginx':str(self.route),'fingerprints':{'model':'digest'}}
        self.st = {'active':self.old,'blocked':[]}
        self.cfg = {'enable_analytics':False,'drain_seconds':1,'nginx_config':'AUTO'}
        self.ready = {'draining':True,'inflight':0,'pending':0,'analytics_ready':True,'release_fingerprints':{'model':'digest'}}

    def mocks(self, **extra):
        common = {'load': Mock(return_value=self.tx), 'inspect': Mock(side_effect=lambda n:{'Image':n+'id','State':{'Running':True}}),
                      'approved': Mock(return_value=self.new['digest']), 'health': Mock(return_value=True),
                      'status': Mock(return_value=self.ready), 'mark': Mock(),
                      'wait_until': Mock(side_effect=lambda fn,*a: self.assertTrue(fn())),
                      'nginx_apply': Mock(), 'original': Mock(return_value=self.original),
                      'find_route': Mock(return_value=self.route), 'proxy_health': Mock(return_value=None),
                      'qualify': Mock(), 'save': Mock(), 'clear': Mock(), 'stop_candidate': Mock(), 'announce': Mock(), 'finalize': Mock()}
        common.update(extra)
        return patch.multiple(c, **common)

    def test_drain_then_qualification_then_commit(self):
        order=[]
        with self.mocks(mark=Mock(side_effect=lambda *a:order.append('close old')),
                        wait_until=Mock(side_effect=lambda fn,*a: (self.assertTrue(fn()),order.append(a[-1]))),
                        qualify=Mock(side_effect=lambda *a:order.append('qualify')),
                        save=Mock(side_effect=lambda p,v:order.append(v['phase'])),
                        finalize=Mock(side_effect=lambda *a:order.append('finalize'))):
            c.promote(self.cfg,self.st)
        self.assertEqual(order,['close old','old requests and executor drain','qualify','switching','Nginx cutover validation','committed','finalize'])

    def test_drain_timeout_never_starts_candidate(self):
        with self.mocks(wait_until=Mock(side_effect=c.Blocked('drain timeout'))):
            with self.assertRaises(c.Blocked): c.promote(self.cfg,self.st)
            c.qualify.assert_not_called()
            c.nginx_apply.assert_not_called()

    def test_abort_verifies_route_then_stops_candidate_then_opens_old(self):
        order=[]
        with self.mocks(nginx_apply=Mock(side_effect=lambda *a:order.append('route')),
                        proxy_health=Mock(side_effect=lambda *a:order.append('verify')),
                        stop_candidate=Mock(side_effect=lambda *a:order.append('stop new')),
                        mark=Mock(side_effect=lambda *a:order.append('open old')),
                        status=Mock(return_value={**self.ready,'draining':False})):
            c.abort(self.cfg,self.st)
        self.assertEqual(order,['route','verify','stop new','open old'])
        self.assertIn(self.new['digest'],self.st['blocked'])

    def test_failed_rollback_identity_preserves_journal_and_candidate(self):
        with self.mocks(proxy_health=Mock(side_effect=c.Blocked('wrong upstream'))):
            with self.assertRaises(c.Blocked): c.abort(self.cfg,self.st)
            c.clear.assert_not_called()
            c.stop_candidate.assert_not_called()
            c.mark.assert_not_called()
            self.assertEqual(c.announce.call_args.args[1],'ROLLBACK_FAILED')

    def test_committed_abort_refused(self):
        self.tx['phase']='committed'
        with patch.object(c, 'load', return_value=self.tx), self.assertRaises(c.Blocked):
            c.abort(self.cfg, self.st)

    def test_legacy_qualification_requires_supervised_quiescence(self):
        self.old['managed']=False
        with self.mocks():
            with self.assertRaises(c.Blocked): c.promote(self.cfg,self.st)
            c.qualify.assert_not_called()

    def test_legacy_rollback_requires_second_attestation(self):
        self.old['managed']=False
        with self.mocks(proxy_basic_health=Mock(return_value=None),maintenance_probe=Mock()):
            with self.assertRaises(c.Blocked): c.abort(self.cfg,self.st,legacy_route_verified=True)
            self.assertEqual(self.tx['phase'],'legacy-restored')
            c.clear.assert_not_called()
            c.maintenance_probe.assert_called_once()
            c.stop_candidate.assert_called_once()
            c.abort(self.cfg,self.st,legacy_route_verified=True)
            c.clear.assert_called_once()

    def test_approval_change_after_proxy_before_commit(self):
        with self.mocks(approved=Mock(side_effect=[self.new['digest'],self.new['digest'],'sha256:'+'c'*64])):
            with self.assertRaises(c.Blocked): c.promote(self.cfg,self.st)
            self.assertEqual(self.tx['phase'],'switching')
            c.finalize.assert_not_called()

    def test_daemon_failure_not_treated_as_absent(self):
        with patch.object(c, 'docker', side_effect=c.Blocked('daemon unavailable')), self.assertRaises(c.Blocked):
            c.stop_candidate(self.tx)

    def test_resource_budget_requires_explicit_acceptance(self):
        with self.assertRaises(c.Blocked): c.resource_gate({})
        with self.assertRaises(c.Blocked): c.resource_gate({'resource_budget_confirmed':True})

    def test_resource_gate_reserves_full_candidate_cap(self):
        cfg={'resource_budget_confirmed':True,'exclusive_cache_access_confirmed':True,
             'candidate_memory_mib':1536,'host_reserve_mib':1024,'candidate_cpus':1,
             'min_available_mib':1536,'min_disk_gib':12}
        with patch.object(Path, 'read_text', return_value='MemAvailable: 2000000 kB\n'), self.assertRaises(c.Blocked):
            c.resource_gate(cfg)
        with patch.object(Path,'read_text',return_value='MemAvailable: 3000000 kB\n'), patch.object(c.shutil,'disk_usage',return_value=Mock(free=100*1024**3)):
            c.resource_gate(cfg)

    def test_budget_verifies_kernel_not_just_inspect(self):
        cfg={'candidate_memory_mib':1024,'candidate_cpus':1}
        with patch.object(c, 'inspect', return_value={'HostConfig': {'Memory': 1024 ** 3, 'MemorySwap': 1024 ** 3, 'NanoCpus': 10 ** 9}}), patch.object(c, 'docker', return_value=Mock(stdout=b'max')), self.assertRaises(c.Blocked):
            c.verify_budget('new', cfg)

    def test_finalize_stops_old_before_opening_new(self):
        self.tx['phase']='committed'
        self.route.write_bytes(c.route_for(self.original,8081,8080))
        order=[]
        real_finalize=c.finalize
        with self.mocks(docker=Mock(side_effect=lambda *a,**k:order.append(a[0])),
                        mark=Mock(side_effect=lambda *a:order.append('open')),
                        status=Mock(side_effect=[self.ready,{**self.ready,'draining':False}])):
            real_finalize(self.cfg,self.st)
        self.assertEqual(order,['stop','update','open'])

if __name__=='__main__': unittest.main()


class ECRAuthenticationTests(unittest.TestCase):
    def test_explicit_credentials_without_role_fallback(self):
        cfg = {"region": "eu-west-2"}
        with patch.object(c, "run") as run:
            c.aws(cfg, "ecr", "get-login-password")
        args = run.call_args.args[0]
        self.assertEqual(args[:2], ["env", "-i"])
        self.assertIn(
            "AWS_SHARED_CREDENTIALS_FILE=/etc/bremen/aws/credentials",
            args,
        )
        self.assertIn("AWS_EC2_METADATA_DISABLED=true", args)
        self.assertIn("AWS_CONFIG_FILE=/dev/null", args)
        self.assertNotIn("runuser", args)

    def test_approved_digest_uses_explicit_registry(self):
        cfg = {
            "registry": "851725451903.dkr.ecr.eu-west-2.amazonaws.com",
            "repository": "in_vivo/bremen",
        }
        digest = "sha256:" + "a" * 64
        with patch.object(c, "aws", return_value=digest.encode()) as aws:
            self.assertEqual(c.approved(cfg), digest)
        args = aws.call_args.args
        self.assertEqual(args[args.index("--registry-id") + 1], "851725451903")
        self.assertIn("imageTag=cd-approved", args)

    def test_invalid_registry_fails_closed(self):
        with patch.object(c, "aws") as aws:
            with self.assertRaises(c.Blocked):
                c.approved({"registry": "invalid"})
            aws.assert_not_called()


class UlimitTests(unittest.TestCase):
    def test_preserve_nofile(self):
        self.assertEqual(
            c.nofile_args([
                {"Name": "nofile", "Soft": 32768, "Hard": 65536}
            ]),
            ["--ulimit", "nofile=32768:65536"],
        )

    def test_default_ulimits(self):
        self.assertEqual(c.nofile_args(None), [])
        self.assertEqual(c.nofile_args([]), [])

    def test_unsupported_ulimits(self):
        for limit in (
            {"Name": "nproc", "Soft": 100, "Hard": 200},
            {"Name": "nofile", "Soft": 200, "Hard": 100},
        ):
            with self.assertRaises(c.Blocked):
                c.nofile_args([limit])


class NginxReloadTests(unittest.TestCase):
    def test_maintenance_retries_until_ready(self):
        responses = [
            Mock(stdout=b"200"),
            Mock(stdout=b"503"),
        ]
        with (
            patch.object(c, "run", side_effect=responses) as run,
            patch.object(c.time, "sleep"),
        ):
            c.maintenance_probe({"hostname": "example.com"})
        self.assertEqual(run.call_count, 2)

    def test_maintenance_timeout_fails_closed(self):
        with (
            patch.object(c, "run", return_value=Mock(stdout=b"200")),
            patch.object(c.time, "monotonic", side_effect=[0, 0, 46]),
            self.assertRaises(c.Blocked),
        ):
            c.maintenance_probe({"hostname": "example.com"})

    def test_probe_respects_remaining_budget(self):
        with (
            patch.object(c.time, "monotonic",
                         side_effect=[0, 44.5, 44.75, 45]),
            patch.object(c.time, "sleep") as sleep,
            patch.object(c, "run",
                         return_value=Mock(stdout=b"200")) as run,
            self.assertRaises(c.Blocked),
        ):
            c.maintenance_probe({"hostname": "example.com"})

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"], 0.5)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--max-time") + 1], "0.5")
        sleep.assert_called_once_with(0.25)

    def test_late_success_is_rejected(self):
        with (
            patch.object(c.time, "monotonic",
                         side_effect=[0, 44.5, 45]),
            patch.object(c, "run",
                         return_value=Mock(stdout=b"503")),
            self.assertRaises(c.Blocked),
        ):
            c.maintenance_probe({"hostname": "example.com"})

    def test_legacy_health_retries(self):
        check = Mock(side_effect=[c.Blocked("transient"), None])
        with patch.object(c.time, "sleep"):
            c.wait_legacy_probe(check, "rollback readiness")
        self.assertEqual(check.call_count, 2)


def test_cache_preparation_runs_before_golden_smoke_through_the_installer():
    from pathlib import Path
    here = Path(__file__).resolve().parents[1]
    controller = (here / "controller.py").read_text()
    assert controller.index("'prepare.py'") < controller.index("'golden.py'")
    prepare = (here / "prepare.py").read_text()
    assert "cache.install(entry)" in prepare and "READY_MARKER" not in prepare and "_write_atomic_json" not in prepare
    assert "prepare.py" in (here / "install-host.sh").read_text()


def test_prepare_uses_the_apps_research_discovery_and_installs_only_missing(monkeypatch, tmp_path):
    """Regression (2026-12-26): direct discovery without the research workflow allowlist rejected
    every research package and failed CD preparation."""
    import runpy
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    here = Path(__file__).resolve().parents[1]
    calls = {"force": [], "installs": [], "recorded": []}

    class Entry:
        def __init__(self, model_id, digest):
            self.model_id, self.availability, self._d = model_id, "available", digest

        def get_runtime_release(self):
            return {"manifest_sha256": self._d}

    ready = {"a" * 64}

    class Cache:
        max_cache_bytes = 16 * 1024**3

        def resolve(self, entry):
            return SimpleNamespace(digest=entry._d)

        def read_ready(self, digest):
            return {"ok": 1} if digest in ready else None

        def install(self, entry):
            calls["installs"].append(entry.model_id)
            ready.add(entry._d)

        def cache_bytes(self):
            return 0

    production = SimpleNamespace(catalog_status="available", unavailable_count=0, rejected_count=0,
                                 entries=[Entry("cached", "a" * 64), Entry("missing", "b" * 64)])
    research = SimpleNamespace(registry=lambda force=False: calls["force"].append(force) or
                               SimpleNamespace(catalog_status="available", rejected_count=1, unavailable_count=0))
    monkeypatch.setenv("BREMEN_MODEL_CATALOG_URI", "s3://bucket/catalog/")
    import bremen.platform.models.discovery as discovery
    import bremen.platform.models.release_cache as release_cache
    import bremen.platform.models.research as research_mod
    monkeypatch.setattr(discovery, "discover_models", lambda uri, **kw: production)
    monkeypatch.setattr(release_cache, "ReleaseCache", Cache)
    monkeypatch.setattr(release_cache, "record_catalog_releases", lambda name, entries: calls["recorded"].append(name))
    monkeypatch.setattr(research_mod, "get_research_catalog", lambda: research)
    monkeypatch.setattr(sys, "argv", ["prepare.py"])
    runpy.run_path(str(here / "prepare.py"), run_name="__main__")
    assert calls["force"] == [True]  # the app's ResearchCatalog discovery, not a bare discover_models
    assert calls["installs"] == ["missing"] and calls["recorded"] == ["production"]
