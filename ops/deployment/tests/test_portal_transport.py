"""Local transport and actual installer verifier tests; no host mutation."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
import portal_history as history

DIGEST = "sha256:" + "b" * 64
PAYLOAD = (
    "install-portal.sh", "controller.py", "portal_history.py", "portal_worker.py",
    "portal/web.py", "portal/index.html", "portal/app.js", "portal/style.css",
    "portal/bremen-cd-portal.service", "portal/bremen-cd-portal.sudoers",
    "portal/bremen-cd-events.socket", "portal/bremen-cd-events.service",
)


class TransportTests(unittest.TestCase):
    def test_producer_has_no_db_or_wait_even_when_queue_full(self):
        fake = MagicMock()
        sender = fake.__enter__.return_value
        sender.sendto.side_effect = BlockingIOError("queue full")
        with (
            patch.object(history.socket, "socket", return_value=fake),
            patch.object(history.sqlite3, "connect") as connect,
            patch.object(history.time, "sleep") as sleep,
            patch.object(history, "persist") as persist,
        ):
            history.record(Path("/unused"), "DEPLOYED", DIGEST, "Bearer sensitive")
        sender.setblocking.assert_called_once_with(False)
        sender.sendto.assert_called_once()
        self.assertNotIn(b"sensitive", sender.sendto.call_args.args[0])
        connect.assert_not_called()
        sleep.assert_not_called()
        persist.assert_not_called()

    def test_no_listener_is_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(history, "EVENT_SOCKET", base / "missing.sock"):
                history.record(base, "DEPLOYED", DIGEST)
            self.assertEqual(list(base.iterdir()), [])

    def test_live_datagram_retention_and_redaction(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver,
        ):
            base = Path(directory)
            path = base / "events.sock"
            receiver.bind(str(path))
            receiver.settimeout(2)
            with (
                patch.object(history, "EVENT_SOCKET", path),
                patch.object(history, "MAX_EVENTS", 3),
            ):
                for detail in ("first", "Bearer secret-token", "proxied health: exit 60", "insufficient memory for bounded candidate"):
                    history.record(base, "DEPLOYMENT_ERROR", DIGEST, detail)
                    self.assertTrue(history.receive_one(receiver, base))
                history.record(base, "UNRECOGNIZED", DIGEST, "ignored")
                events = history.recent(base)
            self.assertEqual(len(events), 3)
            self.assertEqual(events[0]["detail"], "insufficient memory for bounded candidate")
            self.assertEqual(events[1]["detail"], "proxied health: exit 60")
            self.assertNotIn("secret-token", json.dumps(events))
            self.assertEqual(events[0]["attempt"], events[1]["attempt"])
            receiver.setblocking(False)
            with self.assertRaises(BlockingIOError):
                receiver.recv(2048)

    def test_storage_boundary_rejects_bad_rows(self):
        row = {"ts": 1, "attempt": "a" * 32, "event": "DEPLOYED", "digest": DIGEST, "detail": "Bearer private"}
        safe = history.decode_event(json.dumps(row).encode())
        self.assertNotIn("private", safe["detail"])
        for field, invalid in (("ts", True), ("ts", -1), ("attempt", "wrong"),
                               ("event", []), ("event", "UNKNOWN"), ("digest", "latest"),
                               ("detail", {})):
            with self.subTest(field=field, invalid=invalid):
                self.assertIsNone(history.decode_event(json.dumps({**row, field: invalid}).encode()))
        for data in (b"", b"[]", b"{", b"x" * (history.MAX_DATAGRAM + 1), b"\xff"):
            self.assertIsNone(history.decode_event(data))

    def test_collector_db_failure_separate_from_producer(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver,
        ):
            base = Path(directory)
            path = base / "events.sock"
            receiver.bind(str(path))
            receiver.settimeout(2)
            with (
                patch.object(history, "EVENT_SOCKET", path),
                patch.object(history.sqlite3, "connect", side_effect=history.sqlite3.OperationalError("disk")) as connect,
            ):
                history.record(base, "DEPLOYED", DIGEST)
                connect.assert_not_called()
                with self.assertRaises(history.sqlite3.OperationalError):
                    history.receive_one(receiver, base)
                connect.assert_called_once()

    def test_collector_requires_systemd_activation(self):
        with (patch.dict(os.environ, {"LISTEN_PID": "0", "LISTEN_FDS": "0"}),
              self.assertRaises(SystemExit)):
            history.collect()


class InstallerVerifierTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source"
        self.stage = self.root / "stage"
        self.stage.mkdir()
        script = (OPS / "install-portal.sh").read_text()
        self.verifier = script.split("<<'VERIFY_PAYLOAD'\n", 1)[1].split("\nVERIFY_PAYLOAD\n", 1)[0]
        for name in PAYLOAD:
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((OPS / name).read_bytes())
        self.installer = self.root / "trusted.sh"
        self.installer.write_bytes((self.source / "install-portal.sh").read_bytes())
        self.manifest = self.source / "PORTAL_PAYLOAD.sha256"
        self.manifest.write_text("".join(f"{self.sha(self.source / name)}  {name}\n" for name in PAYLOAD))
        self.pin = self.sha(self.manifest)

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def verify(self, pin=None):
        return subprocess.run(
            [sys.executable, "-I", "-c", self.verifier, str(self.source), str(self.stage), pin or self.pin, str(self.installer)],
            capture_output=True, text=True, timeout=5, check=False,
        )

    def test_exact_payload_staged_and_independent_of_source(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.relative_to(self.stage).as_posix() for p in self.stage.rglob("*") if p.is_file()}, set(PAYLOAD))
        target = self.stage / "portal_worker.py"
        before = target.read_bytes()
        (self.source / "portal_worker.py").write_text("changed after verification")
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_modified_worker_or_sudoers_blocked(self):
        (self.source / "portal/bremen-cd-portal.sudoers").write_text("tampered")
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("digest mismatch", result.stderr)

    def test_manifest_substitution_blocked_even_with_matching_files(self):
        file = self.source / "portal_worker.py"
        file.write_text("tampered")
        old = self.manifest.read_text().splitlines()
        self.manifest.write_text("\n".join(f"{self.sha(file)}  portal_worker.py" if line.endswith("  portal_worker.py") else line for line in old) + "\n")
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("manifest digest differs", result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_incomplete_or_extra_manifest_blocked_even_if_pin_matches(self):
        original = self.manifest.read_text()
        for data in (original.split("\n", 1)[1], original + "0" * 64 + "  ../escape\n", original + original.splitlines()[0] + "\n"):
            with self.subTest(data=data[-100:]):
                self.manifest.write_text(data)
                self.assertNotEqual(self.verify(self.sha(self.manifest)).returncode, 0)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_executing_installer_mismatch_blocked(self):
        self.installer.write_text("other installer")
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("executing installer differs", result.stderr)
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_symlink_payload_blocked_even_when_bytes_match(self):
        path = self.source / "portal_worker.py"
        original = self.root / "worker-copy.py"
        original.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(original)
        self.assertNotEqual(self.verify().returncode, 0)

    def test_symlink_intermediate_directory_blocked(self):
        directory = self.source / "portal"
        target = self.root / "real-portal"
        directory.rename(target)
        directory.symlink_to(target, target_is_directory=True)
        self.assertNotEqual(self.verify().returncode, 0)
