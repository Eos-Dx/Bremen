"""Best-effort datagram producer and isolated SQLite operational event collector."""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

ATTEMPT = uuid.uuid4().hex
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONTEXT = ""
MAX_EVENTS = 5000
MAX_DATAGRAM = 2048
EVENT_SOCKET = Path("/run/bremen-cd-events.sock")
LEDGER_BASE = Path("/var/lib/bremen-cd")
# Only fixed, reviewed controller messages leave the root boundary. Unknown
# exceptions are not copied, even if they happen to look like harmless text.
REASONS = frozenset({
    "insufficient memory for bounded candidate", "insufficient free disk",
    "reviewed memory budget required", "exclusive cache writer policy required",
    "explicit ephemeral history acceptance required", "active health not ready",
    "active already draining", "active identity changed", "active missing required models",
    "candidate port occupied", "unsupported custom Docker settings",
    "unsupported custom ulimits", "unsupported custom ulimit",
    "candidate budget exceeds existing memory limit", "candidate CPU budget exceeds existing limit",
    "candidate kernel memory limit mismatch", "candidate kernel CPU limit mismatch",
    "candidate cgroup budget mismatch", "candidate catalog incomplete", "candidate catalog regressed",
    "candidate catalog changed", "golden catalog snapshot mismatch", "candidate degraded after golden smoke",
    "release cache preparation report missing", "candidate degraded after cache preparation",
    "candidate readiness timeout", "old requests and executor drain timeout",
    "Nginx cutover validation timeout", "restored proxy identity timeout",
    "legacy maintenance readiness timeout", "legacy rollback readiness timeout",
    "approval changed before pull", "approval changed during qualification",
    "approval changed before commit", "approved digest changed; abort and prepare current release",
    "approved digest differs from operator selection", "no CI-approved digest",
    "already running approved image", "old no longer drained", "old not drained; leave running",
    "invalid deployment control protocol", "proxy routed to unexpected instance", "proxied health failed",
    "Nginx changed externally; refusing overwrite", "active route changed",
    "unresolved transaction; use status / abort / finalize", "operator abort",
    "transaction retained; operator recovery required", "committed candidate health failed; operator recovery required",
    "committed deployment cannot be aborted; finalize or manual recovery",
    "new admission failed to open", "old admission did not reopen", "candidate gate marker missing",
    "candidate identity changed", "old identity changed", "catalog unavailable or incomplete",
    "operator snapshot changed; refresh", "operator command not allowed in current phase",
    "operator requires a managed active slot", "operator requires a managed transaction",
    "operator selection changed", "operator requires maintenance acknowledgement",
    "operator retry requires quarantined approved digest", "operator selection already active",
    "inference jobs queued or running", "memory recovery: unavailable", "controller lock busy", "operator continue", "operator recover", "operator retry",
    "operator finalize", "operator resume", "operator recovery requested",
    "plan only; candidate starts after old quiescence", "catalog and release-bound golden checks passed",
    "DEPLOYED", "ROLLBACK_OK", "ROLLBACK_FAILED", "FINALIZE_FAILED",
})
STAGES = frozenset({
    "filesystem sync", "AWS CLI", "ECR login", "immutable image pull", "candidate create", "release cache preparation", "release golden smoke",
    "proxied health", "proxied identity check", "legacy maintenance probe", "nginx effective config",
    "nginx config test", "nginx reload", "restorecon", "inspect", "docker", "port check",
    "kernel memory limit", "kernel CPU limit", "candidate existence", "stop unadmitted candidate",
    "retire old container", "enable committed restart policy", "analytics filesystem",
})
EVENTS = frozenset({
    "APPROVAL_RESOLVED", "PREFLIGHT_START", "PREFLIGHT_OK", "PREPARED", "CACHE_PREPARE_START", "CACHE_PREPARED", "LEGACY_MAINTENANCE",
    "DRAIN_START", "DRAIN_OK", "PULL_START", "PULL_OK", "RESOURCE_OK", "CANDIDATE_START",
    "CANDIDATE_READY", "GOLDEN_START", "QUALIFIED", "SWITCH_START", "COMMITTED", "FINALIZE_START",
    "DEPLOYED", "ROLLBACK_START", "ROLLBACK_OK", "ROLLBACK_FAILED", "FINALIZE_FAILED",
    "DEPLOYMENT_ERROR", "DEPLOYMENT_BLOCKED", "ERROR", "TEAMS_NOTIFICATION_FAILED",
    "OPERATOR_REQUEST", "OPERATOR_REJECTED", "OPERATOR_FINISHED", "OPERATOR_RETRY", "PORTAL_INSTALLED",
    "MEMORY_RECOVERY_START", "MEMORY_RECOVERY_OK", "MEMORY_RECOVERY_INSUFFICIENT", "MEMORY_RECOVERY_SKIPPED",
})


def safe_reason(detail: str) -> str:
    if not detail:
        return ""
    if detail in REASONS:
        return detail
    match = re.fullmatch(r"(.+): (exit [0-9]{1,3}|unavailable or timed out)", detail)
    if match and match.group(1) in STAGES:
        return detail
    if re.fullmatch(r"reused [0-9]{1,3}, installed [0-9]{1,3}", detail):
        return detail
    if re.fullmatch(r"(before|after [0-9]{1,6}ms) MemAvailable=[0-9]{1,7}MiB SReclaimable=[0-9]{1,7}MiB Cached=[0-9]{1,7}MiB", detail):
        return detail
    if re.fullmatch(r"active bremen-cd-(8080|8081)-[0-9a-f]{12}-[0-9a-f]{6} on (8080|8081); previous retained stopped", detail):
        return detail
    return "Additional detail retained in local controller output; not exported."


def record(_base: Path, event: str, digest: str = "", detail: str = "") -> None:
    """One nonblocking datagram, no disk access, retries, threads or exit flush.

    Socket presence is the opt-in. Missing socket (portal not installed) is
    normal. Queue full/collector unavailable is best effort, never a CD gate.
    The existing controller log remains the primary operational evidence.
    """
    global _CONTEXT
    if event not in EVENTS:
        return
    if isinstance(digest, str) and _DIGEST.fullmatch(digest):
        _CONTEXT = digest
    else:
        digest = _CONTEXT
    row = {"ts": int(time.time()), "attempt": ATTEMPT, "event": event,
           "digest": digest, "detail": safe_reason(detail)}
    payload = json.dumps(row, separators=(",", ":")).encode()
    if len(payload) > MAX_DATAGRAM:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(payload, str(EVENT_SOCKET))
    except FileNotFoundError:
        # Normal before the optional socket is installed.
        return
    except OSError:
        # Do not retry, wait, write to disk, or turn telemetry into a gate.
        return


def decode_event(payload: bytes) -> dict | None:
    """Validate again at the storage boundary; reject malformed datagrams."""
    if not payload or len(payload) > MAX_DATAGRAM:
        return None
    try:
        row = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(row, dict) or set(row) != {"ts", "attempt", "event", "digest", "detail"}:
        return None
    if type(row["ts"]) is not int or not 0 <= row["ts"] < 2**63:
        return None
    if not all(isinstance(row[key], str) for key in ("attempt", "event", "digest", "detail")):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", row["attempt"]) or row["event"] not in EVENTS:
        return None
    if row["digest"] and not _DIGEST.fullmatch(row["digest"]):
        return None
    row["detail"] = safe_reason(row["detail"])
    return row


def persist(base: Path, row: dict) -> None:
    """Collector only. Never called by the controller or privileged bridge."""
    with closing(sqlite3.connect(base / "portal-events.sqlite3", timeout=0.25)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, attempt TEXT NOT NULL, event TEXT NOT NULL, digest TEXT NOT NULL, detail TEXT NOT NULL)")
        db.execute("INSERT INTO events(ts,attempt,event,digest,detail) VALUES(?,?,?,?,?)", tuple(row[k] for k in ("ts", "attempt", "event", "digest", "detail")))
        db.execute("DELETE FROM events WHERE seq <= (SELECT max(seq) - ? FROM events)", (MAX_EVENTS,))
        db.commit()


def receive_one(receiver: socket.socket, base: Path) -> bool:
    row = decode_event(receiver.recv(MAX_DATAGRAM + 1))
    if row is None:
        return False
    persist(base, row)
    return True


def collect() -> None:
    """Only socket-activated by systemd; no public listener or controller lock."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise SystemExit("Expected one systemd activation socket")
    os.umask(0o077)
    with socket.socket(fileno=3) as receiver:
        if (receiver.family != socket.AF_UNIX or receiver.type != socket.SOCK_DGRAM
                or receiver.getsockname() != str(EVENT_SOCKET)):
            raise SystemExit("Unexpected event socket")
        receiver.setblocking(True)
        while True:
            # On disk failure exit and let systemd expose/restart the collector.
            # The controller is independent; queued events may be lost.
            receive_one(receiver, LEDGER_BASE)


def recent(base: Path, limit: int = 200) -> list[dict]:
    path = base / "portal-events.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT seq,ts,attempt,event,digest,detail FROM events ORDER BY seq DESC LIMIT ?", (min(500, max(1, limit)),)).fetchall()
        return [dict(row) for row in rows]


if __name__ == "__main__":
    if sys.argv[1:] != ["--collect"]:
        raise SystemExit("Usage: portal_history.py --collect")
    collect()
