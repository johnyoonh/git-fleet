import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
UNITS = ROOT / "contrib" / "systemd"


class WorkerUnitTests(unittest.TestCase):
    def test_scheduled_command_is_fetch_only(self):
        service = (UNITS / "git-fleet-fetch.service").read_text()
        commands = [line for line in service.splitlines() if line.startswith("Exec")]
        self.assertEqual(commands, [
            "ExecStart=%h/.local/bin/git-fleet fetch --registry-only --local-only"
        ])
        self.assertIn("Environment=GIT_TERMINAL_PROMPT=0", service)
        self.assertIn("TimeoutStartSec=10min", service)

    def test_timer_has_bounded_recurrence(self):
        timer = (UNITS / "git-fleet-fetch.timer").read_text()
        self.assertIn("Unit=git-fleet-fetch.service", timer)
        self.assertIn("OnUnitInactiveSec=15min", timer)
        self.assertNotIn("ExecStart", timer)

    def test_installer_is_opt_in(self):
        script = (UNITS / "install-fetch-timer.sh").read_text()
        self.assertIn('mode="${1:---plan}"', script)
        self.assertIn('if [[ "$mode" == --enable ]]', script)
        self.assertNotIn("enable-linger", script)
