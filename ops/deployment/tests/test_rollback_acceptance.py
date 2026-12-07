"""Rollback harness sequencing regression; no Docker or Nginx mutation."""
import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rollback_acceptance as acceptance


class RollbackHarnessTests(unittest.TestCase):
    def test_each_case_builds_independent_topology(self):
        with patch.object(acceptance, "isolated") as isolated:
            acceptance.run_cases("image-id")
        self.assertEqual(isolated.call_args_list, [call("image-id", False), call("image-id", True)])

    def test_failed_first_case_stops_acceptance(self):
        with (patch.object(acceptance, "isolated", side_effect=RuntimeError("fixture failed")) as isolated,
              self.assertRaises(RuntimeError)):
            acceptance.run_cases("image-id")
        isolated.assert_called_once_with("image-id", False)
