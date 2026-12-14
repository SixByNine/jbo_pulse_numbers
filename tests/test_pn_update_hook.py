import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pn_update.sh"


class NewToaHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        shutil.copy(SCRIPT, self.scripts / "pn_update.sh")
        for name in ("manual_followup.py", "postponed_followup.py"):
            (self.scripts / name).write_text("print('inactive')\n")
        for name in ("apply_web_updates.sh", "change_data_symlink_to_vraid1", "check_harmonic.py"):
            self.executable(self.scripts / name, ":")

        self.pulsar = self.root / "J1234"
        for name in ("dfb_data", "data_dir/roach", "data_dir/dfb", "timing_dir", "analysis"):
            (self.pulsar / name).mkdir(parents=True, exist_ok=True)
        (self.pulsar / "best.tim").write_text(
            "20200101_000000 610 55000 1 jb42 -be jbcobra2\n"
        )
        (self.pulsar / "analysis/final.par").write_text("PSR J1234\n")
        (self.pulsar / "timing_dir/cobra2.tim").write_text(
            "20250104_000000 0 1 610 60003 0 1 i\n"
        )
        (self.pulsar / "data_dir/roach/20250102_000000.ft").touch()
        (self.pulsar / "dfb_data/ROACH_20250102_000000.FT").touch()
        (self.pulsar / "dfb_data/ROACH_20250103_000000_harmonic_2.FT").touch()
        (self.pulsar / "dfb_data/harm2_1520.std").touch()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # The production script uses GNU sed's \+ syntax for harmonic numbers.
        self.executable(self.bin / "sed", r"""
if [ "$1" = "-e" ] && [ "$2" = 's/.*harmonic_\([0-9]\+\).FT/\1/' ]; then
    exec /usr/bin/sed -E 's/.*harmonic_([0-9]+).FT/\1/'
fi
exec /usr/bin/sed "$@"
""")
        self.executable(self.bin / "pat", """
if [ "$1" = "-FT" ]; then
    echo "harmonic 1520 60002 1 roach"
else
    echo "ordinary 1520 60001 1 roach"
fi
""")
        self.executable(self.bin / "tempo2", 'cp extended.tim withpn.tim')

    def executable(self, path, body):
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def run_update(self):
        env = os.environ.copy()
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        return subprocess.run(
            ["bash", str(self.scripts / "pn_update.sh"), "--no-auto"],
            cwd=self.pulsar, env=env, text=True, capture_output=True,
        )

    def test_without_hook_keeps_all_toas_unchanged(self):
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        extended = (self.pulsar / "updates/extended.tim").read_text()
        self.assertIn("20200101_000000 610 55000 1 jb42 -be jbcobra2", extended)
        self.assertIn("ordinary 1520 60001 1 roach -be jbroach", extended)
        self.assertIn("harmonic 1520 60002 1 roach -be jbroach -harmonic 2", extended)
        self.assertIn("20250104_000000 610 60003 1 jb42 -be jbcobra2", extended)
        self.assertNotIn("Found special-case", result.stdout)

    def test_hook_processes_all_new_toas_but_not_trusted_toas(self):
        self.executable(
            self.pulsar / "timing_dir/process_new_toas.sh",
            """awk '{print $0 " -special yes"}' "$1" > "$2" """,
        )
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Found special-case new TOA script", result.stdout)
        extended = (self.pulsar / "updates/extended.tim").read_text().splitlines()
        self.assertEqual(len(extended), 4)
        self.assertNotIn("-special", extended[0])
        for line in extended[1:]:
            self.assertIn("-special yes", line)
        self.assertEqual(
            extended, (self.pulsar / "updates/withpn.tim").read_text().splitlines()
        )

    def test_hook_can_filter_toas_without_42ft_input(self):
        (self.pulsar / "timing_dir/cobra2.tim").unlink()
        self.executable(
            self.pulsar / "timing_dir/process_new_toas.sh",
            'grep -v "^ordinary " "$1" > "$2"',
        )
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        extended = (self.pulsar / "updates/extended.tim").read_text()
        self.assertNotIn("ordinary", extended)
        self.assertIn("harmonic 1520", extended)
        self.assertIn("20200101_000000", extended)

    def test_failed_or_missing_output_stops_processing(self):
        hook = self.pulsar / "timing_dir/process_new_toas.sh"
        for body, error in (
            ('echo partial > "$2"; exit 3', "script failed"),
            (":", "did not create processed_new_toas.tim"),
        ):
            with self.subTest(body=body):
                self.executable(hook, body)
                result = self.run_update()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((self.pulsar / "updates/extended.tim").exists())

    def test_non_executable_hook_stops_processing(self):
        hook = self.pulsar / "timing_dir/process_new_toas.sh"
        hook.write_text("#!/bin/sh\nexit 0\n")
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not executable", result.stderr)
        self.assertFalse((self.pulsar / "updates/extended.tim").exists())


if __name__ == "__main__":
    unittest.main()
