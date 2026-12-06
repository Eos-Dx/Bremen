"""Control Room tests: no real systemd, sudo, ECR, GitHub or Docker mutation."""
from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
import controller as c
import portal_history as history
import portal_worker as worker

spec = importlib.util.spec_from_file_location("bremen_portal_web", OPS / "portal/web.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
OTHER = "sha256:" + "c" * 64


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"accept_ephemeral_history_loss": True}
        self.old = {"name": "old", "digest": OLD, "managed": True}
        self.new = {"name": "new", "digest": NEW, "managed": True}
        self.st = {"active": self.old, "blocked": []}

    def request(self, action="continue", tx=None, digest=NEW):
        return {"action": action, "digest": digest, "revision": worker.revision(self.cfg, self.st, tx), "confirm": True}

    def tx(self, phase):
        return {"phase": phase, "old": self.old, "new": self.new}

    def test_new_release_full_run(self):
        self.assertEqual(worker.select_operation(self.cfg, self.st, None, self.request(), NEW), "run")

    def test_stale_snapshot_rejected(self):
        request = self.request()
        self.st["previous"] = self.old
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, request, NEW)

    def test_wrong_approved_digest_rejected(self):
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, self.request(), OTHER)

    def test_already_active_rejected(self):
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, self.request(digest=OLD), OLD)

    def test_quarantine_requires_explicit_retry(self):
        self.st["blocked"] = [NEW]
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, self.request(), NEW)
        self.assertEqual(worker.select_operation(self.cfg, self.st, None, self.request("retry"), NEW), "retry")

    def test_retry_not_allowed_for_unblocked(self):
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, self.request("retry"), NEW)

    def test_prepared_can_resume_or_recover(self):
        tx = self.tx("prepared")
        self.assertEqual(worker.select_operation(self.cfg, self.st, tx, self.request(tx=tx), NEW), "promote")
        self.assertEqual(worker.select_operation(self.cfg, self.st, tx, self.request("recover", tx), None), "abort")
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, tx, self.request(tx=tx), OTHER)

    def test_partial_candidate_requires_recovery(self):
        for phase in ("qualifying", "switching"):
            tx = self.tx(phase)
            with self.assertRaises(c.Blocked):
                worker.select_operation(self.cfg, self.st, tx, self.request(tx=tx), NEW)
            self.assertEqual(worker.select_operation(self.cfg, self.st, tx, self.request("recover", tx), None), "abort")

    def test_committed_can_only_finalize(self):
        tx = self.tx("committed")
        self.assertEqual(worker.select_operation(self.cfg, self.st, tx, self.request(tx=tx), None), "finalize")
        for action in ("recover", "retry"):
            with self.assertRaises(c.Blocked):
                worker.select_operation(self.cfg, self.st, tx, self.request(action, tx), NEW)

    def test_legacy_attestation_is_not_web_action(self):
        self.old["managed"] = False
        for phase in ("legacy-restored", "legacy-maintenance", "prepared"):
            tx = self.tx(phase)
            with self.assertRaises(c.Blocked):
                worker.select_operation(self.cfg, self.st, tx, self.request("recover", tx), NEW)

    def test_requires_history_policy_and_confirmation(self):
        self.cfg["accept_ephemeral_history_loss"] = False
        with self.assertRaises(c.Blocked):
            worker.select_operation(self.cfg, self.st, None, self.request(), NEW)
        request = self.request()
        request["confirm"] = False
        with self.assertRaises(c.Blocked):
            worker.validate_request(request)

    def test_rejects_command_injection_and_extra_fields(self):
        for key, value in (("action", "continue; id"), ("digest", "latest"), ("revision", "--help"), ("argv", ["sh"])):
            request = self.request()
            request[key] = value
            with self.assertRaises(c.Blocked):
                worker.validate_request(request)

    def test_submission_fixed_executable_and_unit(self):
        with patch.object(worker.subprocess, "run", return_value=Mock(returncode=0)) as run:
            result = worker.submit(self.request())
        self.assertTrue(result["accepted"])
        args = run.call_args.args[0]
        self.assertEqual(args[0], worker.SYSTEMD_RUN)
        self.assertIn("--unit=bremen-cd-operator", args)
        self.assertEqual(args[-7:], [worker.PYTHON, "-I", worker.WORKER, "execute", "continue", self.request()["revision"], NEW])
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_execute_uses_same_controller_under_lock(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(c, 'BASE', Path(temp)),
            patch.object(worker, 'read_state', return_value=(self.cfg, self.st, None)),
            patch.object(c, 'approved', return_value=NEW),
            patch.object(c, 'log'),
            patch.object(c, 'run_deployment') as run,
        ):
            self.assertEqual(worker.execute(self.request()), 0)
            run.assert_called_once_with(self.cfg,self.st,"run",expected_digest=NEW)

    def test_execute_busy_never_deploys(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(c, 'BASE', Path(temp)),
            patch.object(worker.fcntl, 'flock', side_effect=BlockingIOError),
            patch.object(c, 'log'),
            patch.object(c, 'run_deployment') as run,
        ):
            self.assertEqual(worker.execute(self.request()), 1)
            run.assert_not_called()

    def test_execute_stale_never_queries_ecr_or_deploys(self):
        req = self.request()
        self.st["blocked"] = [OTHER]
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(c, 'BASE', Path(temp)),
            patch.object(worker, 'read_state', return_value=(self.cfg, self.st, None)),
            patch.object(c, 'log'),
            patch.object(c, 'approved') as approved,
            patch.object(c, 'run_deployment') as run,
        ):
            self.assertEqual(worker.execute(req), 1)
            approved.assert_not_called()
            run.assert_not_called()

    def test_retry_checks_budget_before_unblocking(self):
        self.st["blocked"] = [NEW]
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(c, 'BASE', Path(temp)),
            patch.object(worker, 'read_state', return_value=(self.cfg, self.st, None)),
            patch.object(c, 'approved', return_value=NEW),
            patch.object(c, 'log'),
            patch.object(c, 'resource_gate', side_effect=c.Blocked('insufficient memory for bounded candidate')),
            patch.object(c, 'save') as save,
            patch.object(c, 'run_deployment') as run,
        ):
            self.assertEqual(worker.execute(self.request("retry")), 1)
            self.assertIn(NEW,self.st["blocked"])
            save.assert_not_called()
            run.assert_not_called()

    def test_prepare_binds_expected_digest_before_mutation(self):
        cfg = {"accept_ephemeral_history_loss":True,"local_ownership_confirmed":False,"enable_analytics":False}
        with tempfile.TemporaryDirectory() as temp:
            with (patch.object(c,"TXN",Path(temp)/"transaction.json"), patch.object(c,"approved",return_value=OTHER),
                  patch.object(c,"save") as save, self.assertRaises(c.Blocked)):
                c.prepare(cfg,self.st,expected_digest=NEW)
            save.assert_not_called()

    def test_absent_transient_unit_is_idle_only_on_successful_listing(self):
        with patch.object(worker.subprocess,"run",side_effect=[Mock(returncode=1,stdout=b""),Mock(returncode=0,stdout=b"")]):
            self.assertEqual(worker.unit_property(worker.UNIT,"ActiveState"),"inactive")
        with patch.object(worker.subprocess,"run",side_effect=[Mock(returncode=1,stdout=b""),Mock(returncode=1,stdout=b"")]):
            self.assertEqual(worker.unit_property(worker.UNIT,"ActiveState"),"unknown")

    def test_shared_boundary_aborts_precommit_and_retains_committed(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/"txn"
            p.touch()
            for phase in ("qualifying","committed"):
                tx=self.tx(phase)
                with (patch.object(c,"TXN",p), patch.object(c,"load",return_value=tx), patch.object(c,"log"),
                      patch.object(c,"promote",side_effect=c.Blocked("synthetic failure")),
                      patch.object(c,"abort") as abort, patch.object(c,"announce") as announce,
                      self.assertRaises(c.Blocked)):
                    c.run_deployment(self.cfg,self.st,"promote")
                if phase=="committed":
                    abort.assert_not_called()
                    announce.assert_called_once()
                else:
                    abort.assert_called_once()
                    announce.assert_not_called()


class HistoryTests(unittest.TestCase):
    def test_record_preserves_attempt_digest_context(self):
        with patch.object(history.socket, "socket") as sock:
            sender = sock.return_value.__enter__.return_value
            history.record(Path("/unused"), "PREFLIGHT_START", NEW)
            history.record(Path("/unused"), "ERROR", detail="Bearer private")
        first, second = [json.loads(call.args[0]) for call in sender.sendto.call_args_list]
        self.assertEqual(first["attempt"], second["attempt"])
        self.assertEqual(second["digest"], NEW)
        self.assertNotIn("private", second["detail"])

    def test_history_write_failure_does_not_fail_controller(self):
        with patch.object(history,"record",side_effect=OSError("disk")):
            c.log("DEPLOYED",NEW)


class WebTests(unittest.TestCase):
    def setUp(self):
        self.token = "z"*43
        self.auth = "Bearer "+self.token
        self.cache = web.Cache()
        self.cache.refresh("host",lambda:{"timestamp":1,"active":{"digest":OLD}})
        self.server = web.Server(("127.0.0.1",0),hashlib.sha256(self.token.encode()).hexdigest(),self.cache)
        self.thread = threading.Thread(target=self.server.serve_forever,kwargs={"poll_interval":0.01},daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join,2)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, headers=None, body=None):
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=2)
        try:
            conn.request(method,path,body=body,headers={"Host":"127.0.0.1:8765",**(headers or {})})
            response=conn.getresponse()
            return response.status,response.read(),dict(response.getheaders())
        finally:
            conn.close()

    def post(self, data=None, auth=True, origin="http://127.0.0.1:8765", extra=None):
        headers={"Origin":origin,"Content-Type":"application/json"}
        if auth:
            headers["Authorization"]=self.auth
        headers.update(extra or {})
        return self.call("POST",web.BASE+"api/action",headers,json.dumps(data or {"action":"continue","digest":NEW,"revision":"f"*64,"confirm":True}))

    def test_assets_and_security_headers(self):
        status,body,headers=self.call("GET",web.BASE)
        self.assertEqual(status,200)
        self.assertIn(b"CI/CD Control Room",body)
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertIn("frame-ancestors 'none'",headers["Content-Security-Policy"])
        self.assertEqual(self.call("GET",web.BASE+"../portal_worker.py")[0],404)

    def test_snapshot_requires_token(self):
        self.assertEqual(self.call("GET",web.BASE+"api/status")[0],401)
        self.assertEqual(self.call("GET",web.BASE+"api/status",{"Authorization":"Bearer "+"a"*43})[0],401)
        status,body,_=self.call("GET",web.BASE+"api/status",{"Authorization":self.auth})
        self.assertEqual(status,200)
        self.assertEqual(json.loads(body)["host"]["data"]["active"]["digest"],OLD)

    def test_actions_require_auth_and_origin(self):
        with patch.object(web,"root_call") as bridge:
            self.assertEqual(self.post(auth=False)[0],401)
            self.assertEqual(self.post(origin="https://evil.example")[0],403)
            self.assertEqual(self.post(extra={"Content-Type":"text/plain"})[0],403)
            self.assertEqual(self.post(extra={"Host":"evil.example"})[0],403)
            bridge.assert_not_called()

    def test_actions_validate_schema_and_confirmation(self):
        with patch.object(web,"root_call") as bridge:
            req={"action":"continue","digest":NEW,"revision":"f"*64,"confirm":False}
            self.assertEqual(self.post(req)[0],400)
            req["confirm"]=True
            req["cmd"]="id"
            self.assertEqual(self.post(req)[0],400)
            self.assertEqual(self.post({"x":"y"*2000})[0],400)
            bridge.assert_not_called()

    def test_accepted_is_not_deployed(self):
        with patch.object(web,"root_call",return_value={"accepted":True,"message":"Queued"}) as bridge:
            status,body,_=self.post()
            self.assertEqual(status,202)
            self.assertEqual(json.loads(body)["message"],"Queued")
            self.assertEqual(bridge.call_args.args[0],"submit")

    def test_bridge_failure_is_conflict(self):
        with patch.object(web,"root_call",side_effect=web.SourceUnavailable("secret")):
            status,body,_=self.post()
            self.assertEqual(status,409)
            self.assertNotIn(b"secret",body)

    def test_github_not_configured_does_not_query(self):
        with patch.object(web,"github_request") as request:
            self.assertFalse(web.github_snapshot("")["configured"])
            request.assert_not_called()

    def test_github_only_projects_fixed_fields(self):
        sha="1"*40
        runs={"workflow_runs":[{"id":12,"head_sha":sha,"status":"completed","conclusion":"success","head_commit":{"message":"private"},"html_url":"https://evil.example"}]}
        jobs={"jobs":[{"name":"ecr / publish","status":"completed","conclusion":"success","logs_url":"secret"}]}
        with patch.object(web,"github_request",side_effect=[runs,jobs]) as req:
            view=web.github_snapshot("test")
        self.assertEqual(view["runs"][0]["sha"],sha)
        self.assertEqual(view["runs"][0]["jobs"][0]["name"],"ecr / publish")
        self.assertNotIn("private",json.dumps(view))
        self.assertNotIn("evil.example",json.dumps(view))
        self.assertNotIn("secret",json.dumps(view))
        self.assertIn("branch=main&event=push",req.call_args_list[0].args[0])

    def test_cache_preserves_last_observation_but_marks_error(self):
        self.cache.refresh("host",lambda:{"timestamp":100})
        def failed():
            raise web.SourceUnavailable("offline")
        self.cache.refresh("host",failed)
        self.assertEqual(self.cache.read()["host"]["data"]["timestamp"],100)
        self.assertEqual(self.cache.read()["host"]["error"],"offline")
