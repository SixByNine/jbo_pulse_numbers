import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pn_update_all"
SCAN_DIR = "/scratch/mkeith/jbo_dataset/4_ready_for_timing/"


class PassReportingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.scan = self.root / "scan"
        self.scan.mkdir()
        self.report = self.root / "reports"
        self.script = self.root / "pn_update_all"
        self.script.write_text(SCRIPT.read_text().replace(SCAN_DIR, str(self.scan)))
        self.stub("psrmon_report.py", 'printf "%s\\n" "$@" >> "$REPORT"')
        self.stub("postponed_followup.py", """
if [ "$FAIL_STEP" = postponed ]; then
    echo "database unavailable" >&2
    exit 7
fi
echo "follow-up warning" >&2
echo "J1234 postponed"
""")
        self.stub("manual_followup.py", ":")
        self.stub("apply_web_updates.sh", ":")
        self.stub("noise_check", """
if [ "$FAIL_STEP" = noise ]; then
    echo "noise backend unavailable" >&2
    exit 9
fi
echo "noise output"
""")
        self.stub("stat", "echo 123")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def run_pass(self, fail_step=""):
        env = os.environ.copy()
        env.update(
            PATH=str(self.bin) + os.pathsep + env["PATH"],
            HOME=str(self.root),
            REPORT=str(self.report),
            FAIL_STEP=fail_step,
        )
        return subprocess.run(
            ["bash", str(self.script), "--once"], env=env, text=True, capture_output=True, check=True
        )

    def report_args(self):
        return self.report.read_text().splitlines()

    def test_scan_failure_reports_actual_diagnostic(self):
        self.scan.rmdir()
        result = self.run_pass()
        args = self.report_args()
        self.assertEqual(args[:5], ["--event", "start", "--event", "error", "--message"])
        self.assertIn(f"unable to scan {self.scan}", args[5])
        self.assertIn(str(self.scan), args[5])
        self.assertIn("find:", args[5])
        self.assertIn("find:", result.stderr)

    def test_ordering_failure_reports_diagnostic(self):
        self.stub("sort", 'echo "sort: failed to order list" >&2; exit 4')
        result = self.run_pass()
        message = "\n".join(self.report_args())
        self.assertIn("unable to order pulsar directories (exit 4)", message)
        self.assertIn("sort: failed to order list", message)
        self.assertIn("sort: failed to order list", result.stderr)

    def test_pulsars_are_processed_alphabetically(self):
        self.stub("stat", """
case "$*" in
    *B1234*) echo 300 ;;
    *J0001*) echo 200 ;;
    *J9000*) echo 100 ;;
    *) exit 1 ;;
esac
""")
        self.stub("timeout", 'shift; exec "$@"')
        self.stub("pn_update.sh", ":")
        for pulsar in ("J9000", "B1234", "J0001"):
            target = self.root / pulsar
            data = target / "data_dir" / "roach"
            data.mkdir(parents=True)
            (data / "20260101.ft").touch()
            (target / "best.tim").touch()
            (self.scan / pulsar).symlink_to(target, target_is_directory=True)

        self.run_pass()
        args = self.report_args()
        pulsars = [args[i + 1] for i, arg in enumerate(args) if arg == "--pulsar"]
        self.assertEqual(pulsars, ["B1234", "J0001", "J9000"])

    def test_followup_failure_reports_exit_and_diagnostic(self):
        self.run_pass("postponed")
        message = "\n".join(self.report_args())
        self.assertIn("unable to retrieve postponed follow-up list (exit 7)", message)
        self.assertIn("database unavailable", message)

    def test_noise_failure_is_not_mislabeled_as_list_failure(self):
        self.run_pass("noise")
        message = "\n".join(self.report_args())
        self.assertIn("unable to generate noise list (exit 9)", message)
        self.assertIn("noise backend unavailable", message)

    def test_successful_stderr_does_not_change_command_output(self):
        (self.scan / "J1234").symlink_to(self.root, target_is_directory=True)
        result = self.run_pass()
        self.assertEqual(self.report_args(), ["--event", "start", "--event", "idle"])
        self.assertIn("follow-up warning", result.stderr)
        self.assertIn("Skipping", result.stdout)
        self.assertEqual((self.root / "noise.list").read_text(), "noise output\n")

    def test_error_detail_survives_later_successful_pulsar_report(self):
        spec = importlib.util.spec_from_file_location(
            "psrmon_report", SCRIPT.parent / "psrmon_report.py"
        )
        reporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reporter)
        message = "pass failed: unable to order pulsar directories: missing best.tim"
        env = {"PSRMON_API_KEY": "test", "PSRMON_STATE_FILE": str(self.root / "state.json")}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(reporter, "queue_metrics", return_value=None), \
             mock.patch.object(reporter.urllib.request, "urlopen") as urlopen:
            with mock.patch.object(sys, "argv", ["psrmon_report.py", "--event", "error", "--message", message]):
                reporter.main()
            with mock.patch.object(sys, "argv", ["psrmon_report.py", "--event", "pulsar", "--pulsar", "J1234"]):
                reporter.main()

        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual(payload["components"][0]["state"], "ERROR")
        self.assertEqual(payload["components"][0]["detail"], message)
        self.assertEqual(payload["data"]["last_pulsar"], "J1234")

    def test_start_clears_old_error_and_preserves_history(self):
        spec = importlib.util.spec_from_file_location(
            "psrmon_report", SCRIPT.parent / "psrmon_report.py"
        )
        reporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reporter)
        state_file = self.root / "state.json"
        env = {"PSRMON_API_KEY": "test", "PSRMON_STATE_FILE": str(state_file)}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(reporter, "queue_metrics", return_value=None), \
             mock.patch.object(reporter.urllib.request, "urlopen") as urlopen:
            for args in (
                ["--event", "pulsar", "--pulsar", "J1234"],
                ["--event", "error", "--message", "old error"],
                ["--event", "start"],
            ):
                with mock.patch.object(sys, "argv", ["psrmon_report.py", *args]):
                    reporter.main()

            payload = json.loads(urlopen.call_args.args[0].data)
            self.assertEqual(payload["components"][0]["state"], "OK")
            self.assertEqual(payload["data"]["last_pulsar"], "J1234")
            self.assertEqual(payload["data"]["pulsars_processed_7d"], 1)
            self.assertEqual(json.loads(state_file.read_text())["last_error"], "")

            with mock.patch.object(sys, "argv", ["psrmon_report.py", "--event", "error", "--message", "new error"]):
                reporter.main()
            payload = json.loads(urlopen.call_args.args[0].data)
            self.assertEqual(payload["components"][0]["state"], "ERROR")
            self.assertEqual(payload["components"][0]["detail"], "new error")


if __name__ == "__main__":
    unittest.main()
