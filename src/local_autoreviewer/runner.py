# SPDX-License-Identifier: GPL-3.0-or-later
"""Run one agent process with limits, a wall-clock timeout and cooperative cancellation.

LocalRunner wraps the process in a transient `systemd-run --user --scope` unit in
autoreviewer.slice, so limits are enforced by the cgroup and a stop kills the whole
tree (including Codex's sandbox children). DirectRunner uses a process group and is
for tests and hosts without a user manager. A future PodmanRunner fits the same shape.
"""

import logging
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)
SLICE = "autoreviewer.slice"  # no dashes: systemd treats them as slice nesting


@dataclass
class RunResult:
    returncode: int
    timed_out: bool
    cancelled: bool
    duration: float


@dataclass
class Invocation:
    argv: list
    cwd: str
    env: dict
    stdin: bytes
    stdout_path: str
    stderr_path: str
    unit: str
    memory_max: str = "3G"
    tasks_max: int = 512


class _Runner:
    poll_interval = 1.0

    def _command(self, inv):
        raise NotImplementedError

    def _stop(self, inv, proc):
        raise NotImplementedError

    def run(self, inv, *, timeout, should_cancel=lambda: False):
        start = time.monotonic()
        with open(inv.stdout_path, "wb") as out, open(inv.stderr_path, "wb") as err:
            proc = subprocess.Popen(self._command(inv), cwd=inv.cwd, env=inv.env, stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, start_new_session=True)
            timed_out = cancelled = False
            try:  # from the first byte of input, so an interrupt at any point stops the agent
                # In a thread, as an agent that doesn't read a prompt larger than the pipe's buffer blocks the
                # write: the timeout and cancel checks run meanwhile, and stopping the agent ends the write.
                threading.Thread(target=_feed, args=(proc.stdin, inv.stdin), daemon=True).start()
                while True:
                    try:
                        returncode = proc.wait(timeout=self.poll_interval)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if time.monotonic() - start > timeout:
                        timed_out = True
                    elif should_cancel():
                        cancelled = True
                    if timed_out or cancelled:
                        self._stop(inv, proc)
                        try:
                            returncode = proc.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            os.killpg(proc.pid, signal.SIGKILL)
                            returncode = proc.wait()
                        break
            except BaseException:  # Ctrl-C: the agent runs in its own session, so stop it here
                self._stop(inv, proc)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait(timeout=5)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
                raise
        return RunResult(returncode, timed_out, cancelled, time.monotonic() - start)


def _feed(stream, data):
    try:
        with stream:
            stream.write(data)
    except BrokenPipeError:  # the agent ended, or was stopped, without reading all of it
        pass


class LocalRunner(_Runner):
    def _command(self, inv):
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                f"--unit={inv.unit}", f"--slice={SLICE}",
                "-p", f"MemoryMax={inv.memory_max}", "-p", "MemorySwapMax=0",
                "-p", f"TasksMax={inv.tasks_max}", "--", *inv.argv]

    def _stop(self, inv, proc):
        stop_unit(inv.unit)

    def cleanup(self, unit):
        """Stop a scope left behind by a crashed worker."""
        stop_unit(unit)


class DirectRunner(_Runner):
    poll_interval = 0.1

    def _command(self, inv):
        return list(inv.argv)

    def _stop(self, inv, proc):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def cleanup(self, unit):
        pass


def stop_unit(unit):
    """Stop a scope, killing it if it takes too long (systemd itself gives a scope 90 seconds by default). Never
    raises for a slow stop, so the job still ends as timed out or cancelled."""
    for command, limit in (("stop", 60), ("kill --signal=SIGKILL", 30)):
        try:
            subprocess.run(["systemctl", "--user", *command.split(), f"{unit}.scope"], capture_output=True,
                           timeout=limit)
            return
        except subprocess.TimeoutExpired:
            log.warning("%s.scope: `systemctl %s` did not finish in %d seconds", unit, command, limit)


def make_runner():
    if os.environ.get("LOCAL_AUTOREVIEWER_RUNNER") == "direct":
        return DirectRunner()
    return LocalRunner()
