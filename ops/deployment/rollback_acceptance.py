#!/usr/bin/python3
"""Opt-in host acceptance: real disposable Docker HTTP slots + isolated TLS Nginx.

Exercise production controller recovery using a temporary journal and synthetic
endpoints. Only promotion is fault-injected; route reload and Docker stop are
real. No production mounts, secrets, external H5, cache, state or Nginx mutation.
"""
from __future__ import annotations

import base64
import fcntl
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller as c

HOST = "bremen-accept.invalid"
APP = r'''
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        if self.path == '/health':
            data = {'status':'ok','model_ready':True}
        elif self.path == '/__bremen_cd/status' and self.headers.get('X-Bremen-CD-Token') == Path('/fixture/token').read_text().strip():
            data = {'protocol':2,'pid':os.getpid(),'pending':0,'inflight':0,'draining':Path('/fixture/drain').exists()}
        else:
            self.send_error(403); return
        raw=json.dumps(data).encode(); self.send_response(200); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
HTTPServer(('0.0.0.0',8080),Handler).serve_forever()
'''


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def slot(base, image, name, digest):
    directory = base / "controls" / name
    directory.mkdir(parents=True, mode=0o755)
    directory.chmod(0o755)
    (directory / "token").write_text(secrets.token_hex(32))
    (directory / "token").chmod(0o444)
    (directory / "drain").touch(mode=0o444)
    c.docker("run", "-d", "--name", name, "--label", "bremen.cd.managed=true",
             "--label", "bremen.cd.acceptance=true", "--restart=no", "--network=bridge",
             "-p", "127.0.0.1::8080", "--user", "65534:65534", "--read-only", "--cap-drop=ALL",
             "--security-opt=no-new-privileges", "--memory=96m", "--memory-swap=96m", "--cpus=0.25",
             "--pids-limit=32", "--no-healthcheck", "--mount", f"type=bind,src={directory},dst=/fixture,readonly",
             "--entrypoint", "/usr/local/bin/python", image, "-B", "-c", APP, stage="acceptance container")
    info = c.inspect(name)
    port = int(info["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"])
    result = {"name": name, "port": port, "image_id": image, "digest": digest, "managed": True}
    c.wait_until(lambda: c.health(result) and c.idle(result), 30, "acceptance slot readiness")
    return result


def cleanup_container(name):
    # Inspect by exact random name and label. Never remove an unrelated container.
    result = c.docker("ps", "-a", "--filter", "name=^/" + name + "$", "--format", "{{.Names}}")
    if name not in result.stdout.decode().splitlines():
        return
    row = c.inspect(name)
    c.require((row["Config"].get("Labels") or {}).get("bremen.cd.acceptance") == "true", "unexpected acceptance container")
    if row["State"]["Running"]:
        c.docker("stop", "--time", "2", name, timeout=15)
    c.docker("container", "rm", name)


def isolated(image):
    prefix = "bremen-cd-accept-" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory(prefix="bremen-accept-") as tmp, ExitStack() as stack:
        base = Path(tmp)
        old_name, new_name = prefix + "-old", prefix + "-new"
        stack.callback(cleanup_container, old_name)
        stack.callback(cleanup_container, new_name)
        # Test fixtures use the real active image's Python executable, not its app.
        # Root-only test parent is deliberately isolated from all real control dirs.
        state, txn = base / "state.json", base / "transaction.json"
        for k, v in {"BASE": base, "STATE": state, "TXN": txn}.items():
            stack.enter_context(patch.object(c, k, v))
        # Never send synthetic test messages to production Teams or event socket.
        events = []
        stack.enter_context(patch.object(c, "log", lambda *args: None))
        stack.enter_context(patch.object(c, "announce", lambda _cfg, event, *_args: events.append(event)))
        old = slot(base, image, old_name, "sha256:" + "a" * 64)
        new = slot(base, image, new_name, "sha256:" + "b" * 64)
        proxy_port = available_port()
        route = base / "nginx.conf"
        cert, key = base / "cert.pem", base / "key.pem"
        c.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
               "-subj", "/CN=" + HOST, "-addext", "subjectAltName=DNS:" + HOST,
               "-keyout", str(key), "-out", str(cert)], "acceptance TLS certificate")
        original = (f"worker_processes 1;\nerror_log {base}/error.log;\npid {base}/nginx.pid;\n"
                    "daemon off;\nevents { worker_connections 32; }\nhttp { access_log off;\n"
                    f"server {{ listen 127.0.0.1:{proxy_port} ssl; server_name {HOST};\n"
                    f"ssl_certificate {cert}; ssl_certificate_key {key};\n"
                    "location / {\n"
                    f"    proxy_pass http://127.0.0.1:{old['port']};\n"
                    "}\n}\n}\n").encode()
        route.write_bytes(original)
        stack.enter_context(patch.object(c, "ROUTE", re.compile(
            rb"(?m)^([ \t]*)proxy_pass\s+http://127\.0\.0\.1:(" +
            str(old["port"]).encode() + b"|" + str(new["port"]).encode() + rb");[ \t]*$")))
        # Dedicated Nginx master, no systemctl or production config reload.
        nginx = ["nginx", "-p", str(base) + "/", "-c", str(route)]
        c.run([*nginx, "-t"], "isolated nginx test")
        process = subprocess.Popen(nginx, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def stop_proxy():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        stack.callback(stop_proxy)
        real_run = c.run

        def isolated_run(args, stage, **kwargs):
            if args == ["nginx", "-t"]:
                return real_run([*nginx, "-t"], stage, **kwargs)
            if args == ["systemctl", "reload", "nginx"]:
                c.require(process.poll() is None and (base / "nginx.pid").read_text().strip() == str(process.pid),
                          "isolated nginx identity changed")
                return real_run([*nginx, "-s", "reload"], stage, **kwargs)
            if args[0] == "restorecon":
                c.require(args == ["restorecon", str(route)], "unexpected restorecon target")
            if args[0] == "curl":
                args = [a.replace(HOST + ":443:", HOST + f":{proxy_port}:").replace(
                    "https://" + HOST + "/", f"https://{HOST}:{proxy_port}/") for a in args]
                c.require(any(a.startswith(f"https://{HOST}:{proxy_port}/") for a in args), "unexpected TLS destination")
            return real_run(args, stage, **kwargs)
        stack.enter_context(patch.object(c, "run", isolated_run))
        stack.enter_context(patch.dict(os.environ, {"CURL_CA_BUNDLE": str(cert)}))
        cfg = {"hostname": HOST}
        st = {"active": old, "previous": None, "blocked": []}
        c.save(state, st)
        c.wait_until(lambda: c.proxy_health(cfg, old) is None, 20, "isolated old TLS identity")
        for recovery in (False, True):
            if recovery:
                st["blocked"] = []
                c.save(state, st)
                c.docker("start", new_name)
                c.mark(old_name, True)
                c.wait_until(lambda: c.idle(new) and c.idle(old), 30, "isolated recovery readiness")
            tx = {"phase": "switching", "old": old, "new": new, "nginx": str(route),
                  "original": base64.b64encode(original).decode()}
            c.save(txn, tx)

            def switch_then_fail(*_args, tx=tx):
                c.nginx_apply(tx, c.route_for(original, old["port"], new["port"]))
                c.wait_until(lambda: c.proxy_health(cfg, new) is None, 20, "isolated candidate TLS identity")
                raise c.Blocked("injected isolated precommit failure")

            if recovery:
                try:
                    switch_then_fail()
                except c.Blocked as exc:
                    c.require(str(exc) == "injected isolated precommit failure", "unexpected recovery setup failure")
                c.abort(cfg, st, "isolated interrupted recovery")
            else:
                with patch.object(c, "promote", switch_then_fail):
                    try:
                        c.run_deployment(cfg, st, "promote")
                    except c.Blocked as exc:
                        c.require(str(exc) == "injected isolated precommit failure", "unexpected injected failure result")
                    else:
                        raise RuntimeError("expected injected failure")
            c.require(not txn.exists() and c.load(state)["active"] == old and new["digest"] in c.load(state)["blocked"],
                      "isolated journal/state did not recover")
            c.require(route.read_bytes() == original and not c.status(old)["draining"] and not c.inspect(new_name)["State"]["Running"],
                      "isolated slot/route did not recover")
            c.proxy_health(cfg, old)
            c.require(events[-1] == "ROLLBACK_OK", "rollback success event missing")
            print("INTERRUPTED RECOVERY PASS" if recovery else "PRECOMMIT FAILURE ROLLBACK PASS")


def main():
    c.require(os.geteuid() == 0, "root required")
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    os.environ["CURL_CA_BUNDLE"] = "/etc/bremen/cd/origin-ca.pem"
    with open(c.BASE / "lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cfg, st = c.load(c.CONFIG), c.load(c.STATE)
        c.require(not c.TXN.exists() and cfg["auto_enabled"] is False, "manual idle host required")
        c.require(c.is_managed(st["active"]), "managed active required")
        c.resource_gate(cfg)
        c.proxy_health(cfg, st["active"])
        saved_state = c.STATE.read_bytes()
        route = c.find_route(cfg["nginx_config"], st["active"]["port"])
        saved_route = route.read_bytes()
        isolated(st["active"]["image_id"])
        c.require(c.STATE.read_bytes() == saved_state and route.read_bytes() == saved_route and not c.TXN.exists(),
                  "production state changed during acceptance")
        c.proxy_health(cfg, st["active"])
        print("ISOLATED ROLLBACK ACCEPTANCE PASS; production route and journal unchanged")


if __name__ == "__main__":
    main()
