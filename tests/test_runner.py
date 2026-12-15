"""Check the firmware full-suite configuration and retry sequence."""

import contextlib
import io
import os
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


class TestFullSuite(unittest.TestCase):
    def test_full_suite_runs_all_configurations_and_retries(self):
        runner = runpy.run_path("runtests")
        channels = []

        def execute(command, **kwargs):
            if "--tag=channels" in command:
                channels.append(command)
                status = 1 if len(channels) < 3 else 0
            else:
                status = 1 if "--parallel" in command else 0
            if status and kwargs.get("check"):
                raise subprocess.CalledProcessError(status, command)
            return subprocess.CompletedProcess(command, status)

        with patch.dict(os.environ, {"SAMPLE_APP": "1"}):
            with patch("subprocess.run") as run, patch("builtins.print"):
                run.side_effect = execute
                runner["run_full_suite"]()
            calls = run.call_args_list
            self.assertEqual(len(calls), 11)
            for index in (1, 2, 3, 4, 5, 6):
                self.assertNotIn("SAMPLE_APP", calls[index].kwargs["env"])
            for index in (7, 8):
                self.assertEqual(calls[index].kwargs["env"]["SAMPLE_APP"], "1")
            for index in (4, 5, 6):
                self.assertIn("--tag=channels", calls[index].args[0])

    def test_exhausted_channels_retries_fail_before_sample_suite(self):
        runner = runpy.run_path("runtests")

        def execute(command, **kwargs):
            status = 1 if "--tag=channels" in command else 0
            return subprocess.CompletedProcess(command, status)

        with patch("subprocess.run", side_effect=execute) as run:
            with patch("builtins.print"):
                with self.assertRaises(subprocess.CalledProcessError):
                    runner["run_full_suite"]()
        self.assertEqual(run.call_count, 6)

    def test_selenium_failure_stops_before_channels(self):
        runner = runpy.run_path("runtests")

        def execute(command, **kwargs):
            if "--tag=selenium_tests" in command:
                if kwargs.get("check"):
                    raise subprocess.CalledProcessError(1, command)
                return subprocess.CompletedProcess(command, 1)
            return subprocess.CompletedProcess(command, 0)

        with patch("subprocess.run", side_effect=execute) as run:
            with patch("builtins.print"):
                with self.assertRaises(subprocess.CalledProcessError):
                    runner["run_full_suite"]()
        self.assertEqual(run.call_count, 3)

    def test_signal_failure_reports_shell_compatible_status(self):
        error = subprocess.CalledProcessError(-11, ["./runtests", "--suite"])
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run", side_effect=error):
                with contextlib.redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as exit_error:
                        runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(exit_error.exception.code, 139)
        self.assertIn("signal", stderr.getvalue().lower())
        self.assertIn("./runtests", stderr.getvalue())

    @patch.dict(os.environ)
    def test_focused_test_accepts_standard_channel_backend_flag(self):
        label = "openwisp_firmware_upgrader.tests.test_utils.TestUtils.test_reinterpret_in_timezone"
        arguments = ["runtests", label, "--exclude-tag=selenium_tests"]
        with patch.object(sys, "path", sys.path.copy()), patch.object(
            sys, "argv", arguments
        ):
            with patch("django.setup"), patch(
                "openwisp_utils.test.runner.validate_test_labels"
            ), patch("django.core.management.execute_from_command_line") as django:
                with self.assertRaises(SystemExit) as error:
                    runpy.run_path("runtests", run_name="__main__")
                self.assertEqual(error.exception.code, 0)
                self.assertEqual(
                    django.call_args.args[0],
                    ["runtests", "test", label, "--exclude-tag=selenium_tests"],
                )

    def test_full_entrypoint_runs_runner_tests(self):
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run") as run, patch("builtins.print"):
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(
            run.call_args_list[0].args[0],
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_runner.py",
            ],
        )

    def test_focused_runner_tests_do_not_run_full_suite(self):
        with patch.object(sys, "argv", ["runtests", "tests/test_runner.py"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once()

    def test_failing_runner_tests_stop_full_suite(self):
        failure = subprocess.CalledProcessError(1, "unittest")
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run", side_effect=failure) as run:
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        run.assert_called_once()
