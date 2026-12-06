#!/usr/bin/python3
"""Root-side allowlisted bridge. HTTP is intentionally NOT served as root."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

# The sudo rule invokes Python with -I; only this root-owned directory is added.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import controller as c
import portal_history

PYTHON = "/usr/bin/python3"
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
WORKER = "/opt/bremen-cd/portal_worker.py"
UNIT = "bremen-cd-operator.service"
ACTIONS = frozenset({"continue", "recover", "retry"})
CA = "/etc/bremen/cd/origin-ca.pem"
HEX = re.compile(r"[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")


def read_state():
    cfg = c.load(c.CONFIG)
    st = c.load(c.STATE)
    try:
        tx = c.load(c.TXN)
    except FileNotFoundError:
        tx = None
    return cfg, st, tx


def revision(cfg, st, tx):
    # Full state, config and transaction are hashed, never serialized to the UI.
    return hashlib.sha256(json.dumps([cfg, st, tx], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_request(value):
    c.require(isinstance(value, dict) and set(value) == {"action", "revision", "digest", "confirm"}, "invalid operator request")
    c.require(isinstance(value["action"], str) and value["action"] in ACTIONS, "invalid operator request")
    c.require(isinstance(value["revision"], str) and HEX.fullmatch(value["revision"]), "invalid operator revision")
    c.require(isinstance(value["digest"], str) and c.DIGEST.fullmatch(value["digest"]), "invalid operator digest")
    c.require(value["confirm"] is True, "operator requires maintenance acknowledgement")
    return value


def select_operation(cfg, st, tx, request, approved=None):
    """Pure authorization/state policy. Caller holds controller lock for execution."""
    validate_request(request)
    c.require(request["revision"] == revision(cfg, st, tx), "operator snapshot changed; refresh")
    action, digest = request["action"], request["digest"]
    c.require(c.is_managed(st["active"]), "operator requires a managed active slot")
    if tx is not None:
        c.require(c.is_managed(tx["old"]) and c.is_managed(tx["new"]), "operator requires a managed transaction")
        c.require(tx["new"]["digest"] == digest, "operator selection changed")
        phase = tx["phase"]
        if action == "continue" and phase == "committed":
            return "finalize"
        if action == "recover" and phase in {"prepared", "qualifying", "switching"}:
            return "abort"
        if action == "continue" and phase == "prepared":
            c.require(cfg.get("accept_ephemeral_history_loss") is True, "explicit ephemeral history acceptance required")
            c.require(approved == digest, "approved digest differs from operator selection")
            return "promote"
        raise c.Blocked("operator command not allowed in current phase")
    c.require(action in {"continue", "retry"}, "operator command not allowed in current phase")
    c.require(cfg.get("accept_ephemeral_history_loss") is True, "explicit ephemeral history acceptance required")
    c.require(approved == digest, "approved digest differs from operator selection")
    c.require(st["active"].get("digest") != digest, "operator selection already active")
    blocked = digest in st.get("blocked", [])
    if action == "retry":
        c.require(blocked, "operator retry requires quarantined approved digest")
        return "retry"
    c.require(not blocked, "operator command not allowed in current phase")
    return "run"


def unit_property(unit, prop):
    result = subprocess.run([SYSTEMCTL, "show", unit, "--property", prop, "--value"], capture_output=True, timeout=3, check=False)
    value = result.stdout.decode().strip()[:80]
    # systemctl may return nonzero for an absent transient unit, but an explicit
    # inactive value is still an observation. Never treat empty output as idle.
    if result.returncode and value != "inactive":
        if unit == UNIT and prop == "ActiveState":
            listed = subprocess.run([SYSTEMCTL, "list-units", "--all", "--type=service", "--no-legend", "--plain", UNIT], capture_output=True, timeout=3, check=False)
            if listed.returncode == 0 and not listed.stdout.strip():
                return "inactive"
        return "unknown"
    return value or "unknown"


def slot_view(slot):
    if slot is None:
        return None
    return {k: slot.get(k) for k in ("name", "port", "digest", "image_id", "managed")}


def snapshot():
    # Atomic files are safe to inspect while the controller holds the lock.
    # Such a snapshot is explicitly busy/non-actionable, not a consistency claim.
    busy = False
    with open(c.BASE / "lock", "r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            busy = True
        cfg, st, tx = read_state()
        rev = revision(cfg, st, tx)
    unit = unit_property(UNIT, "ActiveState")
    # Transient unit may not yet exist; unknown is conservatively busy only
    # when systemctl itself failed. systemctl show normally returns inactive.
    busy = busy or unit not in {"inactive", "failed"}
    mem = Path("/proc/meminfo").read_text()
    avail = int(re.search(r"^MemAvailable:\s+(\d+)", mem, re.MULTILINE)[1]) // 1024
    total = int(re.search(r"^MemTotal:\s+(\d+)", mem, re.MULTILINE)[1]) // 1024
    try:
        events = portal_history.recent(c.BASE)
        history_status = ("ok" if (c.BASE / "portal-events.sqlite3").is_file()
                          and unit_property("bremen-cd-events.socket", "ActiveState") == "active"
                          and unit_property("bremen-cd-events.service", "ActiveState") == "active"
                          else "unavailable")
    except Exception:  # noqa: BLE001 -- telemetry must not mask the controller state
        events, history_status = [], "unavailable"
    active = st["active"]
    draining = (c.control(active["name"]) / "drain").is_file() if active.get("managed") is True else None
    return {
        "timestamp": int(time.time()), "revision": rev, "busy": busy,
        "operator_unit": unit,
        "timer": unit_property("bremen-deploy.timer", "ActiveState"),
        "auto_enabled": cfg.get("auto_enabled") is True,
        "managed_acceptance_confirmed": cfg.get("managed_acceptance_confirmed") is True,
        "active": slot_view(active), "previous": slot_view(st.get("previous")),
        "drain_marker": draining,
        "last_success_epoch": st.get("last_success_epoch"), "last_rollback_epoch": st.get("last_rollback_epoch"),
        "blocked": st.get("blocked", [])[-100:], "blocked_count": len(st.get("blocked", [])),
        "transaction": None if tx is None else {"phase": tx["phase"], "old": slot_view(tx["old"]), "new": slot_view(tx["new"])},
        "resources": {"available_mib": avail, "total_mib": total,
                      "candidate_mib": cfg.get("candidate_memory_mib"), "reserve_mib": cfg.get("host_reserve_mib"),
                      "min_available_mib": cfg.get("min_available_mib"), "free_disk_gib": round(shutil.disk_usage('/').free / 1024**3, 1),
                      "min_disk_gib": cfg.get("min_disk_gib"), "cpu_limit": cfg.get("candidate_cpus"),
                      "budget_confirmed": cfg.get("resource_budget_confirmed") is True,
                      "cache_policy_confirmed": cfg.get("exclusive_cache_access_confirmed") is True},
        "history_status": history_status, "events": events,
    }


def registry():
    cfg, _, _ = read_state()
    registry_id = cfg["registry"].split(".", 1)[0]
    c.require(re.fullmatch(r"[0-9]{12}", registry_id), "invalid ECR registry")
    data = c.aws(cfg, "ecr", "describe-images", "--registry-id", registry_id,
                 "--repository-name", cfg["repository"], "--image-ids", "imageTag=cd-approved",
                 "--query", "imageDetails[0].{digest:imageDigest,tags:imageTags}", "--output", "json")
    v = json.loads(data)
    c.require(isinstance(v, dict) and isinstance(v.get("digest"), str) and c.DIGEST.fullmatch(v["digest"]), "no CI-approved digest")
    tags = sorted({tag for tag in (v.get("tags") or []) if isinstance(tag, str) and SHA.fullmatch(tag)})
    return {"timestamp": int(time.time()), "digest": v["digest"], "commit_tags": tags[:50], "commit_tags_truncated": len(tags) > 50}


def submit(request):
    validate_request(request)
    # No shell, caller-selected unit, executable, environment, path or flag.
    # A single transient unit survives browser closure and UI process restart.
    argv = [SYSTEMD_RUN, "--unit=bremen-cd-operator", "--collect", "--no-block",
            "--property=Type=exec", "--property=RuntimeMaxSec=5400", "--property=UMask=0077",
            "--setenv=CURL_CA_BUNDLE=" + CA, PYTHON, "-I", WORKER, "execute",
            request["action"], request["revision"], request["digest"]]
    result = subprocess.run(argv, capture_output=True, timeout=10, check=False)
    c.require(result.returncode == 0, "operator request not queued; check existing unit")
    return {"accepted": True, "message": "Queued; deployment result is not yet known."}


def execute(request):
    validate_request(request)
    digest = request["digest"]
    os.umask(0o077)
    try:
        with open(c.BASE / "lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise c.Blocked("controller lock busy") from None
            cfg, st, tx = read_state()
            # Reject stale state before spending time querying ECR.
            c.require(request["revision"] == revision(cfg, st, tx), "operator snapshot changed; refresh")
            needs_approval = request["action"] in {"continue", "retry"} and (tx is None or tx["phase"] == "prepared")
            approved = c.approved(cfg) if needs_approval else None
            operation = select_operation(cfg, st, tx, request, approved)
            c.log("OPERATOR_REQUEST", digest, "operator " + request["action"])
            if operation == "abort":
                c.abort(cfg, st, "operator recovery requested")
            elif operation == "finalize":
                c.finalize(cfg, st)
            else:
                if operation == "retry":
                    c.resource_gate(cfg)
                    st["blocked"] = [d for d in st.get("blocked", []) if d != digest]
                    c.save(c.STATE, st)
                    c.log("OPERATOR_RETRY", digest, "operator retry")
                    operation = "run"
                c.run_deployment(cfg, st, operation, expected_digest=digest)
            c.log("OPERATOR_FINISHED", digest)
    except Exception as exc:  # noqa: BLE001 -- boundary: never output a traceback or secret
        c.log("OPERATOR_REJECTED", digest, str(exc) if isinstance(exc, c.Blocked) else type(exc).__name__)
        return 1
    return 0


def main():
    c.require(os.geteuid() == 0, "run as root")
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    # Only the execute process uses curl for the existing verified local TLS route.
    os.environ["CURL_CA_BUNDLE"] = CA
    argv = sys.argv[1:]
    if argv == ["snapshot"]:
        result = snapshot()
    elif argv == ["registry"]:
        result = registry()
    elif argv == ["submit"]:
        raw = sys.stdin.buffer.read(1025)
        c.require(len(raw) <= 1024, "operator request too large")
        result = submit(json.loads(raw))
    elif len(argv) == 4 and argv[0] == "execute":
        return execute({"action": argv[1], "revision": argv[2], "digest": argv[3], "confirm": True})
    else:
        raise c.Blocked("unsupported operator command")
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 -- root read/submit failures expose no raw exceptions
        print(json.dumps({"error": "Operator bridge unavailable or request refused."}))
        sys.exit(1)
