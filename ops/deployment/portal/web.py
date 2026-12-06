#!/usr/bin/env python3
"""Small unprivileged, loopback-only operator UI. No third-party JS or Python deps."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
BASE = "/ops/cd/"
ROOT_COMMAND = ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "/opt/bremen-cd/portal_worker.py"]
REPO = "Eos-Dx/Bremen"
API = "https://api.github.com/repos/" + REPO
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{40,100}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
REV = re.compile(r"[0-9a-f]{64}\Z")
STATES = {"queued", "in_progress", "completed", "requested", "waiting", "pending"}
CONCLUSIONS = {"success", "failure", "cancelled", "skipped", "timed_out", "action_required", "neutral", "stale", "startup_failure"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class SourceUnavailable(RuntimeError):
    pass


def root_call(command, request=None, timeout=15):
    if command not in {"snapshot", "registry", "submit"}:
        raise SourceUnavailable("unsupported bridge command")
    try:
        result = subprocess.run([*ROOT_COMMAND, command], input=None if request is None else json.dumps(request).encode(),
                                capture_output=True, timeout=timeout, check=False)
        if result.returncode or len(result.stdout) > 512_000:
            raise SourceUnavailable("host bridge unavailable")
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise SourceUnavailable("invalid bridge response")
        return data
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise SourceUnavailable("host bridge unavailable") from exc


def github_request(path, token):
    # Constructed only by server, never from user input. Refuse redirects, never
    # forward a bearer credential to a response-selected host.
    request = Request(API + path, headers={"Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Bremen-CD-Control-Room"})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=12) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise SourceUnavailable("GitHub response too large")
        return json.loads(raw)
    except HTTPError as exc:
        raise SourceUnavailable(f"GitHub API HTTP {exc.code}") from None
    except (OSError, ValueError):
        raise SourceUnavailable("GitHub API unavailable") from None


def timestamp(value):
    return value if isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value) else None


def phase(value, valid):
    return value if isinstance(value, str) and value in valid else "unknown"


def job_view(job):
    # Jobs are chosen by workflow code, not the user. Limit text and retain no
    # logs, commit messages, actor IDs, arbitrary URLs or API response bodies.
    name = job.get("name", "unknown")
    name = name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_ /.-]{1,100}", name) else "Other job"
    steps = []
    for step in job.get("steps") or []:
        if step.get("status") == "in_progress":
            title = step.get("name", "")
            if isinstance(title, str) and re.fullmatch(r"[A-Za-z0-9_ /().:-]{1,100}", title):
                steps.append(title)
    return {"name": name, "status": phase(job.get("status"), STATES),
            "conclusion": phase(job.get("conclusion"), CONCLUSIONS), "started_at": timestamp(job.get("started_at")),
            "completed_at": timestamp(job.get("completed_at")), "active_steps": steps[:5]}


def github_snapshot(token):
    if not token:
        return {"configured": False, "runs": [], "timestamp": int(time.time())}
    data = github_request("/actions/workflows/quality.yml/runs?branch=main&event=push&per_page=8", token)
    runs = []
    for run in (data.get("workflow_runs") or [])[:8]:
        run_id = run.get("id")
        sha = run.get("head_sha")
        if type(run_id) is not int or run_id <= 0 or not isinstance(sha, str) or not SHA.fullmatch(sha):
            continue
        row = {"id": run_id, "sha": sha, "status": phase(run.get("status"), STATES),
               "conclusion": phase(run.get("conclusion"), CONCLUSIONS),
               "created_at": timestamp(run.get("created_at")), "updated_at": timestamp(run.get("updated_at")),
               "run_number": run.get("run_number") if type(run.get("run_number")) is int else None,
               "jobs": [], "jobs_error": None}
        try:
            jobs = github_request(f"/actions/runs/{run_id}/jobs?per_page=100", token)
            row["jobs"] = [job_view(j) for j in (jobs.get("jobs") or [])[:50]]
        except SourceUnavailable as exc:
            row["jobs_error"] = str(exc)
        runs.append(row)
    return {"configured": True, "runs": runs, "timestamp": int(time.time())}


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.sources = {key: {"data": None, "error": "Waiting for first observation", "checked_at": None}
                        for key in ("host", "registry", "github")}

    def refresh(self, key, fn):
        try:
            value, error = fn(), None
        except SourceUnavailable as exc:
            value, error = None, str(exc)
        except Exception:  # noqa: BLE001 -- upstream shape or transport errors are sanitized
            value, error = None, "Source unavailable"
        with self.lock:
            prior = self.sources[key]
            self.sources[key] = {"data": value if error is None else prior["data"],
                                 "error": error, "checked_at": int(time.time())}

    def read(self):
        with self.lock:
            # No mutation by request threads. JSON serialization occurs outside lock.
            return dict(self.sources)

    def poll(self, key, fn, interval):
        while True:
            self.refresh(key, fn)
            time.sleep(interval)


def authorized(header, expected_hash):
    if not isinstance(header, str) or not header.startswith("Bearer "):
        return False
    token = header[7:]
    if not TOKEN_RE.fullmatch(token):
        return False
    return hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), expected_hash)


def valid_action(data):
    return (isinstance(data, dict) and set(data) == {"action", "digest", "revision", "confirm"}
            and isinstance(data["action"], str) and data["action"] in {"continue", "recover", "retry"}
            and isinstance(data["digest"], str) and DIGEST.fullmatch(data["digest"]) is not None
            and isinstance(data["revision"], str) and REV.fullmatch(data["revision"]) is not None
            and data["confirm"] is True)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, expected_hash, cache, public_origin=""):
        self.expected_hash = expected_hash
        self.cache = cache
        # The default is SSH-forwarded HTTP over the encrypted SSH channel.
        self.origins = {"http://127.0.0.1:8765", "http://localhost:8765"}
        self.hosts = {"127.0.0.1:8765", "localhost:8765"}
        if public_origin:
            if public_origin not in {"https://bremen.matur.co.uk", "https://cd.matur.co.uk"}:
                raise ValueError("unreviewed public origin")
            self.origins.add(public_origin)
            self.hosts.add(public_origin.removeprefix("https://"))
        self.slots = threading.BoundedSemaphore(8)
        self.submit_lock = threading.Lock()
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Do not emit raw request bodies, Authorization or tracebacks.
        print("Control Room request failed", flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "Bremen-CD"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, format, *args):
        return

    def respond(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(content)

    def json_response(self, status, content):
        self.respond(status, json.dumps(content, separators=(",", ":")).encode(), "application/json; charset=utf-8")

    def check_host(self):
        if self.headers.get("Host") not in self.server.hosts:
            self.json_response(403, {"error": "Unexpected host"})
            return False
        return True

    def check_auth(self):
        if not authorized(self.headers.get("Authorization"), self.server.expected_hash):
            self.json_response(401, {"error": "Operator token required"})
            return False
        return True

    def do_GET(self):
        if not self.check_host():
            return
        assets = {BASE: ("index.html", "text/html; charset=utf-8"),
                  BASE + "app.js": ("app.js", "text/javascript; charset=utf-8"),
                  BASE + "style.css": ("style.css", "text/css; charset=utf-8")}
        if self.path in assets:
            name, mime = assets[self.path]
            self.respond(200, (HERE / name).read_bytes(), mime)
        elif self.path == BASE + "api/status":
            if self.check_auth():
                self.json_response(200, self.server.cache.read())
        else:
            self.json_response(404, {"error": "Not found"})

    def do_POST(self):
        if not self.check_host():
            return
        if self.path != BASE + "api/action":
            self.json_response(404, {"error": "Not found"})
            return
        if not self.check_auth():
            return
        # Explicit Origin + bearer, no cookie auth or CORS. Reject forms,
        # cross-origin requests, transfer-encoding and oversized bodies.
        if self.headers.get("Origin") not in self.server.origins or self.headers.get("Content-Type") != "application/json" or self.headers.get("Transfer-Encoding"):
            self.json_response(403, {"error": "Origin or content type refused"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024:
                raise ValueError
            data = json.loads(self.rfile.read(size))
        except (ValueError, OSError):
            self.json_response(400, {"error": "Invalid request"})
            return
        if not valid_action(data):
            self.json_response(400, {"error": "Invalid or unconfirmed action"})
            return
        if not self.server.submit_lock.acquire(blocking=False):
            self.json_response(409, {"error": "Another request is being submitted"})
            return
        try:
            try:
                result = root_call("submit", data, timeout=12)
            except SourceUnavailable:
                self.json_response(409, {"error": "Request not accepted; refresh controller state"})
                return
            self.json_response(202, result)
        finally:
            self.server.submit_lock.release()


def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    expected = (credentials / "auth_hash").read_text().strip()
    if not REV.fullmatch(expected):
        raise ValueError("invalid operator credential")
    github_token = (credentials / "github_token").read_text().strip()
    cache = Cache()
    for key, fn, interval in (("host", lambda: root_call("snapshot", timeout=12), 4),
                              ("registry", lambda: root_call("registry", timeout=100), 60),
                              ("github", lambda: github_snapshot(github_token), 60)):
        threading.Thread(target=cache.poll, args=(key, fn, interval), daemon=True).start()
    with Server(("127.0.0.1", 8765), expected, cache, os.environ.get("PORTAL_PUBLIC_ORIGIN", "")) as server:
        print("Bremen CD Control Room listening on loopback", flush=True)
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
