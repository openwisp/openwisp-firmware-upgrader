"""Check the firmware full-suite configuration and retry sequence."""

import os
import runpy
import unittest
from unittest.mock import patch


class TestFullSuite(unittest.TestCase):
    def test_full_suite_runs_all_configurations_and_retries(self):
        runner = runpy.run_path("runtests")
        with patch.dict(os.environ, {"SAMPLE_APP": "1"}):
            with patch("subprocess.run") as run, patch("builtins.print"):
                run.return_value.returncode = 1
                runner["run_full_suite"]()
            calls = run.call_args_list
            self.assertEqual(len(calls), 11)
            for index in (1, 2, 3, 4, 5, 6):
                self.assertNotIn("SAMPLE_APP", calls[index].kwargs["env"])
            for index in (7, 8):
                self.assertEqual(calls[index].kwargs["env"]["SAMPLE_APP"], "1")
            for index in (4, 5, 6):
                self.assertIn("--tag=channels", calls[index].args[0])
