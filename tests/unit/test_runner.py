# SPDX-License-Identifier: GPL-3.0-or-later
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT  # noqa: F401  (puts src/ on sys.path)
from local_autoreviewer.runner import DirectRunner, Invocation, LocalRunner


class RunnerTests(unittest.TestCase):
    def test_interrupt_stops_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp, "pid")
            inv = Invocation(
                argv=[sys.executable, "-c", "import os, sys, time\n"
                      "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)", str(pid_file)],
                cwd=tmp, env={"PATH": os.environ["PATH"]}, stdin=b"", stdout_path=str(Path(tmp, "out")),
                stderr_path=str(Path(tmp, "err")), unit="test-unit")

            def ctrl_c_once_running():
                if pid_file.exists() and pid_file.read_text():
                    raise KeyboardInterrupt
                return False

            with self.assertRaises(KeyboardInterrupt):
                DirectRunner().run(inv, timeout=30, should_cancel=ctrl_c_once_running)
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            with self.assertRaises(ProcessLookupError):  # stopped and reaped, not left running
                os.kill(pid, 0)


    def test_interrupt_while_sending_input_stops_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp, "pid")
            inv = Invocation(  # an agent that never reads its input, so writing more than a pipe holds blocks
                argv=[sys.executable, "-c", "import os, sys, time\n"
                      "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)", str(pid_file)],
                cwd=tmp, env={"PATH": os.environ["PATH"]}, stdin=b"x" * (4 << 20), stdout_path=str(Path(tmp, "out")),
                stderr_path=str(Path(tmp, "err")), unit="test-unit")

            def interrupt(signum, frame):
                raise KeyboardInterrupt

            previous = signal.signal(signal.SIGALRM, interrupt)
            signal.setitimer(signal.ITIMER_REAL, 0.5)
            try:
                with self.assertRaises(KeyboardInterrupt):
                    DirectRunner().run(inv, timeout=30)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
            pid = int(pid_file.read_text())
            with self.assertRaises(ProcessLookupError):  # stopped and reaped
                os.kill(pid, 0)

    def ignores_input(self, tmp):
        """An agent that never reads its 200 KB prompt, more than a pipe holds, so writing it blocks. It writes
        its pid to <tmp>/pid once it runs."""
        return Invocation(
            argv=[sys.executable, "-c", "import os, sys, time\n"
                  "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(20)", str(Path(tmp, "pid"))],
            cwd=tmp, env={"PATH": os.environ["PATH"]}, stdin=b"x" * 200_000, stdout_path=str(Path(tmp, "out")),
            stderr_path=str(Path(tmp, "err")), unit="test-unit")

    # Bugs caught: 0, False positives: 0
    def test_an_agent_that_ignores_its_prompt_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = DirectRunner().run(self.ignores_input(tmp), timeout=0.5)
        self.assertEqual((result.timed_out, result.cancelled), (True, False))
        self.assertLess(result.duration, 10)

    # Bugs caught: 0, False positives: 0
    def test_an_agent_that_ignores_its_prompt_can_be_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = DirectRunner().run(self.ignores_input(tmp), timeout=60, should_cancel=Path(tmp, "pid").exists)
        self.assertEqual((result.timed_out, result.cancelled), (False, True))
        self.assertLess(result.duration, 10)

    # Bugs caught: 0, False positives: 0
    def test_the_whole_prompt_reaches_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            inv = self.ignores_input(tmp)
            inv.argv = [sys.executable, "-c", "import sys, time; time.sleep(0.3)\n"
                        "sys.stdout.buffer.write(sys.stdin.buffer.read())"]  # it starts reading late
            inv.stdin = os.urandom(200_000)
            result = DirectRunner().run(inv, timeout=30)
            self.assertEqual((result.returncode, result.timed_out, result.cancelled), (0, False, False))
            self.assertEqual(Path(inv.stdout_path).read_bytes(), inv.stdin)

    # Bugs caught: 0, False positives: 0
    def test_a_slow_scope_stop_still_reports_why_the_agent_was_stopped(self):
        """systemd can take longer to stop a scope than we wait for it, as when the agent ignores SIGTERM."""
        agents = []

        class Unscoped(LocalRunner):  # the agent runs directly: only the scope's stop is under test
            poll_interval = 0.1

            def _command(self, inv):
                return inv.argv

            def _stop(self, inv, proc):
                agents.append(proc)
                super()._stop(inv, proc)

        def systemctl(argv, **kwargs):
            commands.append(argv[2:])
            if argv[2] == "stop":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            agents[-1].kill()

        for timeout, cancel in ((0.3, False), (60, True)):
            commands = []
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("local_autoreviewer.runner.subprocess.run", side_effect=systemctl), \
                    self.assertLogs("local_autoreviewer.runner", "WARNING"):
                result = Unscoped().run(self.ignores_input(tmp), timeout=timeout, should_cancel=lambda: cancel)
                self.assertEqual((result.timed_out, result.cancelled), (not cancel, cancel))
                self.assertEqual(commands, [["stop", "test-unit.scope"],
                                            ["kill", "--signal=SIGKILL", "test-unit.scope"]])


if __name__ == "__main__":
    unittest.main()
