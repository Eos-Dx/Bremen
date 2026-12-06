"""Regression for the systemd operator worker's fixed administrative PATH."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
import portal_worker as worker


class WorkerPathTests(unittest.TestCase):
    def test_main_restores_admin_directories_without_inheriting_path(self):
        with (
            patch.dict(worker.os.environ, {"PATH": "/untrusted"}),
            patch.object(worker.os, "geteuid", return_value=0),
            patch.object(worker.sys, "argv", ["portal_worker.py", "snapshot"]),
            patch.object(worker, "snapshot", return_value={}),
            patch("builtins.print"),
        ):
            self.assertEqual(worker.main(), 0)
            self.assertEqual(
                worker.os.environ["PATH"],
                "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            )
