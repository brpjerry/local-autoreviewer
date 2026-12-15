# SPDX-License-Identifier: GPL-3.0-or-later
"""Antigravity CLI (`agy`) adapter: headless print mode, plan mode, terminal sandbox, read-only permissions."""

import json
import subprocess
from pathlib import Path

from .. import review
from ..limits import WEEK, Limit, Unavailable, epoch, number
from ..runner import Invocation
from .base import AgentResult, agent_env, classify_error, missing_flags, operator_env, tail

REQUIRED_FLAGS = ("--mode", "--sandbox", "--add-dir", "--settings", "--output-format", "--json-schema",
                  "--resume", "--model", "--effort", "-p")


def locked_settings():
    """Session-only settings passed via --settings (never saved): plan mode, terminal sandbox, request-review
    permission base, and explicit deny rules blocking commands, file writes, web access and MCP tools."""
    return {
        "agentMode": "plan",
        "enableTerminalSandbox": True,
        "toolPermission": "request-review",
        "permissions": {
            "allow": [],
            "ask": [],
            "deny": [
                "command(*)",
                "write_file(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ],
        },
    }


def _parse_models(output):
    """Model IDs from `agy models` (one `<id>\\t<display name>` per line)."""
    models = set()
    for line in output.splitlines():
        line = line.rsplit("\r", 1)[-1].strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if parts:
            models.add(parts[0])
    return models


_USAGE_WINDOWS = {"5h": ("5-hour", 5 * 3600), "weekly": ("weekly", WEEK)}
_GROUP_FILLER = {"and", "model", "models"}


def agy_limits(reply):
    """The limits in an `agy usage --json` reply. Models share them by group ("Gemini Models", "Claude and GPT
    models"): a group's limits count for a reviewer whose model names one of the group's words."""
    data = (reply.get("command") or {}).get("data") if isinstance(reply.get("command"), dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    found = []
    for group in groups if isinstance(groups, list) else ():
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        label = str(group.get("name") or "")
        words = [word for word in label.lower().split() if word not in _GROUP_FILLER] or [""]
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or not number(bucket.get("remaining_fraction")):
                continue
            name, window = _USAGE_WINDOWS.get(bucket.get("window"), (str(bucket.get("window") or "plan"), 0))
            used = 100.0 * (1 - min(1.0, max(0.0, bucket["remaining_fraction"])))
            for word in words:
                found.append(Limit(f"{name} ({label})" if label else name, used, epoch(bucket.get("reset_time")),
                                   word, window))
    return found


class AgyAgent:
    name = "agy"

    def __init__(self, cfg, state_dir):
        self.cfg = cfg
        self.state_dir = state_dir

    def _locked_flags(self, paths):
        return [
            "--mode", "plan",
            "--sandbox",
            "--add-dir", paths.context,
            "--settings", json.dumps(locked_settings(), separators=(",", ":")),
        ]

    def _model_flags(self):
        flags = []
        if self.cfg.model:
            flags += ["--model", self.cfg.model]
        if self.cfg.effort:
            flags += ["--effort", self.cfg.effort]
        return flags

    def new_session_id(self):
        return None  # assigned by agy as conversation_id; read from the JSON envelope

    def agent_note(self):
        return ("You have read-only file tools for the checkout and the context directory. "
                "Shell commands, file edits, web access and MCP tools are denied; use file tools only to read code.")

    def invocation(self, *, unit, paths, prompt, session_id, schema=None):
        schema = Path(schema or review.schema_path())
        prompt_path = Path(paths.context) / f"{schema.stem}.prompt.md"
        prompt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        prompt_path.parent.chmod(0o700)
        prompt_path.write_text(prompt, encoding="utf-8")
        argv = [
            self.cfg.command,
            *self._locked_flags(paths),
            "--output-format", "json",
            "--json-schema", str(schema),
            *self._model_flags(),
            f"-p=Read and follow the review instructions in {prompt_path}",
        ]
        return Invocation(
            argv=argv, cwd=paths.worktree, env=agent_env(), stdin=b"",
            stdout_path=f"{paths.out}/agent.stdout", stderr_path=f"{paths.out}/agent.stderr",
            unit=unit, memory_max=self.cfg.memory_max, tasks_max=self.cfg.tasks_max,
        )

    def parse(self, run, paths, session_id):
        stdout = f"{paths.out}/agent.stdout"
        try:
            raw = Path(stdout).read_text(errors="replace").strip()
            try:
                data = json.loads(raw)
            except ValueError:
                data = json.loads(raw.splitlines()[-1])
        except (OSError, ValueError, IndexError):
            message = tail(f"{paths.out}/agent.stderr") or tail(stdout) or f"exit {run.returncode}"
            return AgentResult(session_id=session_id, error_kind=classify_error(message), error=message[:2000])
        if not isinstance(data, dict):
            message = tail(f"{paths.out}/agent.stderr") or "agy output is not a JSON object"
            return AgentResult(session_id=session_id, error_kind=classify_error(message), error=message[:2000])
        result = AgentResult(
            session_id=data.get("conversation_id") or session_id,
            usage={
                "usage": data.get("usage"),
                "num_turns": data.get("num_turns"),
                "duration_seconds": data.get("duration_seconds"),
            },
        )
        if run.returncode != 0 or data.get("status") != "SUCCESS":
            message = str(data.get("error") or data.get("response") or tail(f"{paths.out}/agent.stderr")
                          or data.get("status") or f"exit {run.returncode}")
            result.error_kind = classify_error(message)
            result.error = message[:2000]
            return result
        structured = data.get("structured_output")
        if structured is None:
            try:
                structured = json.loads(data.get("response") or "")
            except ValueError:
                structured = None
        if not isinstance(structured, dict):
            result.error_kind, result.error = "error", "no structured output in Antigravity result"
            return result
        result.review = structured
        return result

    def resume_interactive(self, *, paths, session_id):
        # A normal interactive session with the operator's own config and tools.
        return [self.cfg.command, "--resume", session_id], operator_env()

    def ask(self, *, paths, session_id, question, timeout=900):
        argv = [
            self.cfg.command, "--resume", session_id,
            *self._locked_flags(paths),
            "--output-format", "text",
            *self._model_flags(),
            f"-p={question}",
        ]
        proc = subprocess.run(argv, cwd=paths.worktree, env=agent_env(), capture_output=True, text=True,
                              timeout=timeout)
        return proc.returncode, proc.stdout or proc.stderr

    def limits_key(self):
        return "agy"

    def read_limits(self):
        """The account's quota, as `agy usage` shows it (1.5.30+); it starts no session."""
        try:
            proc = subprocess.run([self.cfg.command, "usage", "--json"], capture_output=True, text=True, timeout=60,
                                  env=agent_env(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(f"agy usage failed: {type(exc).__name__}") from None
        if proc.returncode != 0:
            raise Unavailable(f"agy usage exited {proc.returncode} (agy 1.5.30 or later reports usage)")
        try:
            reply = json.loads(proc.stdout)
        except ValueError:
            raise Unavailable("agy usage's reply isn't JSON") from None
        if not isinstance(reply, dict) or reply.get("status") != "SUCCESS":
            raise Unavailable("agy usage didn't succeed")
        found = agy_limits(reply)
        if not found:
            raise Unavailable("agy usage reported no limits")
        return found

    def doctor(self):
        env = agent_env()
        try:
            proc = subprocess.run([self.cfg.command, "--version"], capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"agy not runnable: {exc}"
        version = (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else "?"
        missing = missing_flags([self.cfg.command, "--help"], REQUIRED_FLAGS, env)
        if missing:
            return False, f"agy is too old: its --help lacks {', '.join(missing)} (tested with 1.5.20)"
        try:
            proc = subprocess.run([self.cfg.command, "models"], capture_output=True, text=True, timeout=120, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"agy models failed: {exc}"
        models = _parse_models(proc.stdout)
        if proc.returncode != 0 or not models:
            detail = (proc.stderr or proc.stdout).strip()[:200]
            return False, f"agy models failed (run `agy` interactively to log in): {detail}"
        if not self.cfg.model:
            return True, f"agy {version}: no model set, so agy picks one"
        if self.cfg.model not in models:
            return False, f"agy {version}: model {self.cfg.model} isn't available to agy (check `agy models`)"
        return True, f"agy {version}: {self.cfg.model} available"
