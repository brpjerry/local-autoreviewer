# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.helpers import ROOT  # noqa: F401
from local_autoreviewer import config, limits
from local_autoreviewer.agents import make_agent
from local_autoreviewer.agents.base import JobPaths, agent_env, classify_error
from local_autoreviewer.runner import RunResult

PATHS = JobPaths(root="/s/jobs/1", worktree="/s/jobs/1/repo", context="/s/jobs/1/context", out="/s/jobs/1/out")
SECRET_ENV = {"GH_TOKEN": "ghp_x", "GITHUB_TOKEN": "y", "SSH_AUTH_SOCK": "/run/ssh", "OTHER_AGENT_TOKEN": "z",
              "ANTHROPIC_API_KEY": "k", "HOME": "/home/u", "PATH": "/usr/bin", "LANG": "C.UTF-8"}


_STATE = tempfile.TemporaryDirectory(prefix="lar-agents-")
unittest.addModuleCleanup(_STATE.cleanup)
STATE = _STATE.name


def agents(**codex):
    cfg = config.parse({"agents": {"claude": {"model": "opus", "effort": "high"},
                                   "codex": {"model": "m1", "effort": "high", **codex}}})
    return make_agent(cfg.agents["claude"], STATE), make_agent(cfg.agents["codex"], STATE)


def opencode_agent(**table):
    cfg = config.parse({"agents": {"opencode": {"model": "opencode/deepseek-v4.1-flash-free", **table}}})
    return make_agent(cfg.agents["opencode"], STATE)


def agy_agent(**table):
    cfg = config.parse({"agents": {"agy": {"model": "gemini-4-neon-high", "effort": "high", **table}}})
    return make_agent(cfg.agents["agy"], STATE)


def opencode_config(env):
    import json
    return json.loads(env["OPENCODE_CONFIG_CONTENT"])


class ArgvTests(unittest.TestCase):
    def test_claude_locked_flags(self):
        claude, _ = agents()
        inv = claude.invocation(unit="u", paths=PATHS, prompt="p", session_id="sid")
        argv = inv.argv
        for flag in ("-p", "--restricted", "--safe-mode", "--strict-mcp-config"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Grep,Glob")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertEqual(argv[argv.index("--add-dir") + 1], PATHS.context)
        self.assertEqual(argv[argv.index("--session-id") + 1], "sid")
        self.assertIn("--json-schema", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("bypassPermissions", argv)
        self.assertEqual(inv.cwd, PATHS.worktree)
        self.assertEqual(inv.stdin, b"p")

    def test_codex_locked_flags(self):
        _, codex = agents()
        argv = codex.invocation(unit="u", paths=PATHS, prompt="p", session_id=None).argv
        self.assertEqual(argv[1], "exec")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertIn("--ignore-user-config", argv)
        self.assertIn("--ignore-rules", argv)
        self.assertIn('approval_policy="never"', argv)
        self.assertIn("project_doc_max_bytes=0", argv)
        self.assertIn('web_search="disabled"', argv)
        disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
        self.assertTrue({"hooks", "plugins", "multi_agent", "apps"} <= disabled)
        self.assertNotIn("shell_tool", disabled)
        self.assertNotIn("danger-full-access", " ".join(argv))
        self.assertEqual(argv[-1], "-")

    def test_further_reviewers_run_their_types_locked_flags(self):
        cfg = config.parse({"agents": {"codex-sol": {"model": "gpt-6.1-sol", "effort": "xhigh"},
                                       "claude-sonnet": {"model": "sonnet"}}})
        claude, codex = agents()
        sol = make_agent(cfg.agents["codex-sol"], STATE)
        sonnet = make_agent(cfg.agents["claude-sonnet"], STATE)
        self.assertIs(type(sol), type(codex))
        self.assertIs(type(sonnet), type(claude))
        self.assertEqual(sol.home, codex.home)  # every Codex reviewer uses the reviews' one login
        self.assertEqual(sol._locked_flags(), codex._locked_flags())
        self.assertEqual(sonnet._locked_flags(PATHS), claude._locked_flags(PATHS))
        argv = sol.invocation(unit="u", paths=PATHS, prompt="p", session_id=None).argv
        self.assertEqual(argv[:2], ["codex", "exec"])
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.1-sol")
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        argv = sonnet.invocation(unit="u", paths=PATHS, prompt="p", session_id="sid").argv
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")

    def test_opencode_locked_flags(self):
        opencode = opencode_agent()
        inv = opencode.invocation(unit="u", paths=PATHS, prompt="p", session_id=None)
        self.assertEqual(inv.argv, ["opencode", "run", "--standalone", "--agent", "review", "--format", "json",
                                    "--model", "opencode/deepseek-v4.1-flash-free"])
        self.assertNotIn("--auto", inv.argv)  # it would approve whatever isn't denied
        self.assertEqual(inv.cwd, PATHS.worktree)
        prompt = inv.stdin.decode()
        self.assertTrue(prompt.startswith("p\n\n## Output format"))  # the schema, in place of a schema flag
        self.assertIn('"findings"', prompt)

    def test_opencode_locked_config(self):
        """Only the read-only file tools, reads outside the checkout only in the context directory, and nothing
        that loads instructions, tools or code from elsewhere."""
        env = opencode_agent().invocation(unit="u", paths=PATHS, prompt="p", session_id=None).env
        cfg = opencode_config(env)
        rules = [{"action": "*", "resource": "*", "effect": "deny"},
                 {"action": "read", "resource": "*", "effect": "allow"},
                 {"action": "grep", "resource": "*", "effect": "allow"},
                 {"action": "glob", "resource": "*", "effect": "allow"},
                 {"action": "external_directory", "resource": f"{PATHS.context}/*", "effect": "allow"}]
        self.assertEqual(cfg["permissions"], rules)
        self.assertEqual(cfg["agents"], {"review": {"description": "Read-only code review", "mode": "primary",
                                                    "permissions": rules}})
        self.assertEqual(cfg["default_agent"], "review")
        self.assertEqual({(p["action"], p["resource"], p["effect"]) for p in cfg["policies"]},
                         {(action, "*", "deny") for action in ("mcp.use", "skill.use", "plugin.use", "websearch.use")})
        for key in ("instructions", "plugins", "skills"):
            self.assertEqual(cfg[key], [], key)
        for key in ("lsp", "formatter", "snapshots", "websearch", "warming"):
            self.assertIs(cfg[key], False, key)
        self.assertEqual((cfg["share"], cfg["update"]), ("disabled", "disable"))
        self.assertNotIn("mcp", cfg)
        for switch in ("OPENCODE_CONFIG_PROJECT_DISABLE", "OPENCODE_DISABLE_PROJECT_CONFIG",
                       "OPENCODE_DISABLE_CLAUDE_CODE", "OPENCODE_DISABLE_AUTOUPDATE", "OPENCODE_DISABLE_FILEWATCHER"):
            self.assertEqual(env[switch], "1", switch)
        home = f"{STATE}/opencode-home"
        self.assertEqual((env["HOME"], env["XDG_CONFIG_HOME"], env["XDG_DATA_HOME"], env["XDG_STATE_HOME"],
                          env["XDG_CACHE_HOME"]),
                         (home, f"{home}/.config", f"{home}/.local/share", f"{home}/.local/state", f"{home}/.cache"))
        self.assertEqual(env["OPENCODE_CONFIG_DIR"], f"{PATHS.root}/opencode-config")  # the job's own, empty

    def test_opencode_further_reviewers_and_effort(self):
        cfg = config.parse({"agents": {"opencode-go": {"model": "opencode-go/glm-5", "effort": "high"}}})
        go = make_agent(cfg.agents["opencode-go"], STATE)
        base = opencode_agent()
        self.assertIs(type(go), type(base))
        self.assertEqual(go.home, base.home)  # one login for every opencode reviewer
        self.assertEqual(go._locked_flags(), base._locked_flags())
        argv = go.invocation(unit="u", paths=PATHS, prompt="p", session_id=None).argv
        self.assertEqual(argv[argv.index("--model") + 1], "opencode-go/glm-5#high")  # effort is the variant
        self.assertEqual(opencode_agent(model="a/b#max", effort="high")._model_flags(), ["--model", "a/b#max"])
        self.assertEqual(opencode_agent(model="")._model_flags(), [])

    def test_opencode_resume_keeps_the_locks(self):
        """`resume` runs the TUI in the review's whole environment, not the operator's with overrides."""
        hostile = {**SECRET_ENV, "OPENCODE_CONFIG": "/home/u/evil.json", "XDG_DATA_HOME": "/home/u/.local/share",
                   "TERM": "xterm-256color"}
        with mock.patch.dict(os.environ, hostile, clear=True):
            argv, env = opencode_agent().resume_interactive(paths=PATHS, session_id="ses_1")
            _, claude_env = agents()[0].resume_interactive(paths=PATHS, session_id="s")
        self.assertEqual(argv, ["opencode", "--standalone", "--session", "ses_1"])  # the TUI has no --agent
        self.assertEqual(env["HOME"], f"{STATE}/opencode-home")
        self.assertEqual(env["XDG_DATA_HOME"], f"{STATE}/opencode-home/.local/share")
        self.assertEqual(env["TERM"], "xterm-256color")  # a real terminal this time
        self.assertEqual(opencode_config(env)["permissions"][0], {"action": "*", "resource": "*", "effect": "deny"})
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "OPENCODE_CONFIG", "ANTHROPIC_API_KEY"):
            self.assertNotIn(key, env)
        self.assertNotIn("GH_TOKEN", claude_env)  # Claude's stays the operator's own session, as before
        self.assertEqual(claude_env["GITHUB_TOKEN"], "y")
        self.assertEqual(opencode_agent().login_argv(), ["opencode", "auth", "login", "--standalone", "opencode-go"])

    # Bugs caught: 0, False positives: 0
    def test_agy_locked_flags_and_settings(self):
        import json
        from pathlib import Path
        agy = agy_agent()
        with tempfile.TemporaryDirectory() as tmp:
            paths = JobPaths(root=tmp, worktree=f"{tmp}/repo", context=f"{tmp}/context", out=f"{tmp}/out")
            inv = agy.invocation(unit="u", paths=paths, prompt="secret PR title and guidance", session_id=None)
            argv = inv.argv
            prompt_file = Path(paths.context) / "review.schema.prompt.md"
            self.assertEqual(prompt_file.read_text(encoding="utf-8"), "secret PR title and guidance")
            self.assertEqual(prompt_file.parent.stat().st_mode & 0o777, 0o700)  # owner-only context dir
            self.assertNotIn("secret PR title", " ".join(argv))  # never exposed in process list
            self.assertEqual(argv[0], "agy")
            self.assertEqual(argv[argv.index("--mode") + 1], "plan")
            self.assertIn("--sandbox", argv)
            self.assertEqual(argv[argv.index("--add-dir") + 1], paths.context)
            self.assertEqual(argv[argv.index("--output-format") + 1], "json")
            self.assertIn("--json-schema", argv)
            self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-neon-high")
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            self.assertEqual(argv[-1], f"-p=Read and follow the review instructions in {prompt_file}")
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertEqual(inv.cwd, paths.worktree)
            self.assertEqual(inv.stdin, b"")
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertEqual(settings["agentMode"], "plan")
            self.assertIs(settings["enableTerminalSandbox"], True)
            self.assertEqual(settings["toolPermission"], "request-review")
            self.assertEqual(settings["permissions"]["allow"], [])
            self.assertTrue({"command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)"}
                            <= set(settings["permissions"]["deny"]))

    # Bugs caught: 0, False positives: 0
    def test_agy_further_reviewer_and_resume_env(self):
        cfg = config.parse({"agents": {"agy-neon": {"model": "gemini-4-neon-xhigh"}}})
        neon = make_agent(cfg.agents["agy-neon"], STATE)
        base = agy_agent()
        self.assertIs(type(neon), type(base))
        self.assertEqual(neon._locked_flags(PATHS), base._locked_flags(PATHS))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, SECRET_ENV, clear=True):
            paths = JobPaths(root=tmp, worktree=f"{tmp}/repo", context=f"{tmp}/context", out=f"{tmp}/out")
            env = neon.invocation(unit="u", paths=paths, prompt="p", session_id=None).env
            for key in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "OTHER_AGENT_TOKEN", "ANTHROPIC_API_KEY"):
                self.assertNotIn(key, env)
            resume_argv, resume_env = neon.resume_interactive(paths=paths, session_id="conv-1")
        self.assertEqual(resume_argv, ["agy", "--resume", "conv-1"])
        self.assertNotIn("GH_TOKEN", resume_env)

    def test_codex_inline_mode_disables_shell(self):
        _, codex = agents(mode="inline")
        argv = codex._locked_flags()
        disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
        self.assertTrue({"shell_tool", "unified_exec"} <= disabled)

    def test_codex_inline_mode_keeps_the_latest_author_comments(self):
        import json
        from pathlib import Path
        from local_autoreviewer.agents import codex as codex_mod
        _, codex = agents(mode="inline")
        with tempfile.TemporaryDirectory() as tmp:
            paths = JobPaths(root=tmp, worktree=f"{tmp}/repo", context=f"{tmp}/context", out=f"{tmp}/out")
            Path(paths.context).mkdir()
            Path(paths.context, "pr.diff").write_text("diff")
            Path(paths.context, "files.txt").write_text("")
            comments = [{"kind": "comment", "body": f"note {n} " + "é" * 2900} for n in range(40)]
            comments[-1]["body"] = "Won't fix 2: the caller closes it."
            Path(paths.context, "author-comments.json").write_text(json.dumps(comments, indent=2))
            Path(paths.context, "pr.json").write_text(json.dumps({"body": "Not done: the reader version."}))
            Path(paths.context, "project-docs").mkdir()
            Path(paths.context, "project-docs", "AGENTS.md").write_text("Only Linux is supported.")
            text = codex.inline_context(paths)
        self.assertIn("Not done: the reader version.", text)  # declared limits reach a reviewer without tools
        self.assertIn("## project-docs/AGENTS.md\n\n```\nOnly Linux is supported.", text)
        self.assertNotIn("## commits.txt", text)  # absent files are skipped
        with tempfile.TemporaryDirectory() as tmp:  # the PR's text can't crowd out the changed files
            paths = JobPaths(root=tmp, worktree=f"{tmp}/repo", context=f"{tmp}/context", out=f"{tmp}/out")
            Path(paths.context).mkdir()
            Path(paths.worktree).mkdir()
            Path(paths.context, "pr.diff").write_text("d" * codex_mod.INLINE_LIMIT)
            Path(paths.context, "project-docs").mkdir()
            for name in ("commits.txt", "project-docs/CLAUDE.md", "project-docs/AGENTS.md"):
                Path(paths.context, name).write_text("c" * codex_mod.INLINE_LIMIT)
            Path(paths.worktree, "small.py").write_text("x = 1\n")
            Path(paths.context, "files.txt").write_text("M\tsmall.py\n")
            self.assertIn("## small.py", codex.inline_context(paths))
        self.assertIn("## author-comments.json", text)
        self.assertIn("Won't fix 2: the caller closes it.", text)  # the latest survives the cut
        self.assertNotIn("note 0 ", text)
        self.assertIn("oldest comments left out: size limit", text)
        self.assertNotIn("\\u00e9", text)  # not spent on escapes
        self.assertEqual(codex_mod._latest_comments("not json", 10), ("not json", ""))
        # The numbering of a review whose first comment is left out goes to the next comment answering it.
        numbered = {"id": 9, "commit": "c", "numbered_findings": ["1. **Leak**", "2. **Race**"]}
        kept = [{"kind": "comment", "body": "x" * 500, "review_id": 9, "review": numbered},
                {"kind": "comment", "body": "won't fix 2", "review_id": 9}]
        shown, _ = codex_mod._latest_comments(json.dumps(kept), 400)
        self.assertEqual(json.loads(shown), [dict(kept[1], review=numbered)])


class EnvTests(unittest.TestCase):
    def test_env_is_allowlisted(self):
        with mock.patch.dict(os.environ, {**SECRET_ENV, "XDG_DATA_HOME": "/home/u/.local/share",
                                          "OPENCODE_CONFIG": "/home/u/evil.json"}, clear=True):
            claude, codex = agents()
            opencode_env = opencode_agent().invocation(unit="u", paths=PATHS, prompt="", session_id=None).env
            self.assertEqual(opencode_env["XDG_DATA_HOME"], f"{STATE}/opencode-home/.local/share")
            self.assertNotIn("OPENCODE_CONFIG", opencode_env)  # the operator's config file, added to the locked one
            for env in (claude.invocation(unit="u", paths=PATHS, prompt="", session_id="s").env, codex.env(),
                        {**opencode_env, "HOME": "/home/u"}):
                for key in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "OTHER_AGENT_TOKEN", "ANTHROPIC_API_KEY"):
                    self.assertNotIn(key, env)
                self.assertEqual(env["HOME"], "/home/u")
            self.assertEqual(codex.env()["CODEX_HOME"], f"{STATE}/codex-home")

    def test_agent_env_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            env = agent_env()
        self.assertEqual(env["TERM"], "dumb")
        self.assertIn("/usr/bin", env["PATH"])


class ParseTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = JobPaths(root=self._tmp.name, worktree=self._tmp.name, context=self._tmp.name,
                              out=self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, text):
        with open(f"{self._tmp.name}/{name}", "w") as handle:
            handle.write(text)

    def test_claude_rate_limit(self):
        claude, _ = agents()
        self.write("agent.stdout", '{"type":"result","subtype":"success","is_error":true,"api_error_status":429,'
                                   '"result":"limit","session_id":"s"}')
        result = claude.parse(RunResult(1, False, False, 1.0), self.paths, "s")
        self.assertEqual(result.error_kind, "rate_limit")

    # Bugs caught: 0, False positives: 0
    def test_claude_used_up_plan_counts_as_used_up(self):
        """Claude Code 2.x names the model, not "usage limit", in its message; api_error says what happened."""
        claude, _ = agents()
        for status in (429, None):  # api_error alone is enough
            with self.subTest(api_error_status=status):
                self.write("agent.stdout", json.dumps({
                    "type": "result", "subtype": "success", "is_error": True, "api_error_status": status,
                    "api_error": "usage_limit_reached", "session_id": "s",
                    "result": "You've hit your Fable limit · resets 5pm (America/Los_Angeles). Switch models."}))
                result = claude.parse(RunResult(1, False, False, 1.0), self.paths, "s")
                self.assertEqual(result.error_kind, "rate_limit")
                self.assertTrue(limits.used_up(result.error))

    def test_claude_garbage_output(self):
        claude, _ = agents()
        self.write("agent.stdout", "")
        self.write("agent.stderr", "Error: something broke")
        result = claude.parse(RunResult(1, False, False, 1.0), self.paths, "s")
        self.assertEqual(result.error_kind, "error")
        self.assertIn("something broke", result.error)

    def test_codex_success(self):
        _, codex = agents()
        self.write("agent.stdout", '{"type":"thread.started","thread_id":"t1"}\n'
                                   '{"type":"turn.completed","usage":{"input_tokens":3}}\n')
        self.write("review.json", '{"summary":"ok","findings":[],"test_gaps":[],"questions":[],"nits":[]}')
        result = codex.parse(RunResult(0, False, False, 1.0), self.paths, None)
        self.assertEqual(result.session_id, "t1")
        self.assertEqual(result.review["summary"], "ok")
        self.assertIsNone(result.error_kind)

    def opencode_run(self, events, returncode=0):
        import json
        self.write("agent.stdout", "".join(json.dumps(event) + "\n" for event in events))
        return opencode_agent().parse(RunResult(returncode, False, False, 1.0), self.paths, None)

    def test_opencode_success(self):
        import json
        review = {"summary": "ok", "trivial": False, "findings": [], "test_gaps": [], "questions": [], "nits": []}
        step = {"type": "step_start", "sessionID": "ses_9", "part": {}}
        finish = {"type": "step_finish", "sessionID": "ses_9",
                  "part": {"reason": "stop", "cost": 0.5, "tokens": {"input": 7, "output": 3, "reasoning": 1,
                                                                    "cache": {"read": 2, "write": 0}}}}
        tool_step = [step, {"type": "text", "part": {"text": "Reading calc.py."}},
                     {"type": "tool_use", "part": {"tool": "read"}}, dict(finish, part={**finish["part"],
                                                                                       "reason": "tool-calls"})]
        for text in (json.dumps(review), f"Done.\n\n```json\n{json.dumps(review, indent=2)}\n```",
                     f"```\n{json.dumps(review)}\n```"):
            with self.subTest(text=text[:20]):
                result = self.opencode_run([*tool_step, step, {"type": "text", "part": {"text": text}}, finish])
                self.assertIsNone(result.error_kind, result.error)
                self.assertEqual(result.review, review)
                self.assertEqual(result.session_id, "ses_9")
                self.assertEqual(result.usage, {"usage": {"input": 14, "output": 6, "reasoning": 2, "cache_read": 4,
                                                          "cache_write": 0}, "total_cost_usd": 1.0, "num_turns": 2})

    def test_opencode_failures(self):
        step = {"type": "step_start", "sessionID": "ses_9", "part": {}}
        limit = {"type": "error", "error": {"type": "provider.rate-limit", "message": "Rate limit exceeded"}}
        result = self.opencode_run([step, limit], returncode=1)
        self.assertEqual((result.error_kind, result.error), ("rate_limit", "provider.rate-limit Rate limit exceeded"))
        result = self.opencode_run([{"type": "error", "error": {"type": "provider.no-route",
                                                               "message": "Model unavailable: x/y"}}], returncode=1)
        self.assertEqual(result.error_kind, "error")
        self.assertIn("Model unavailable", result.error)
        cases = [([step, {"type": "text", "part": {"text": "I reviewed it; looks fine."}}], "holds no JSON object"),
                 ([step, {"type": "text", "part": {"text": "[1, 2]"}}], "isn't an object"),
                 ([step, {"type": "text", "part": {"text": '{"summary": "x",}'}}], "doesn't parse"),
                 ([step, {"type": "text", "part": {"text": '{"summary": "Found a problem", "issues": []}'}}],
                  "doesn't match the schema: $: missing trivial, findings, test_gaps, questions, nits; $: unexpected "
                  "issues"),
                 ([step, {"type": "text", "part": {"text": '{"summary": "x"}'}},
                   {"type": "step_finish", "part": {"reason": "length"}}], "cut off"),
                 ([], "holds no JSON object")]
        for events, why in cases:
            with self.subTest(why=why):
                result = self.opencode_run(events)
                self.assertEqual(result.error_kind, "error")
                self.assertIn(why, result.error)
        self.write("agent.stderr", "opencode: crashed")
        self.write("agent.stdout", "")
        result = opencode_agent().parse(RunResult(2, False, False, 1.0), self.paths, None)
        self.assertEqual((result.error_kind, result.error), ("error", "opencode: crashed"))

    def test_opencode_answers_are_checked_against_their_runs_schema(self):
        """The follow-up's and the duplicate check's own schemas, not the review's; review.validate() would
        accept an old-shaped or empty answer."""
        import json
        from pathlib import Path
        from local_autoreviewer import review
        opencode = opencode_agent()
        followup = Path(self._tmp.name, "followup.schema.json")
        followup.write_text(json.dumps(review.followup_schema()))
        duplicates = Path(self._tmp.name, "duplicates.schema.json")
        duplicates.write_text((review.paths.prompts_dir() / "duplicates.schema.json").read_text())
        step = {"type": "step_start", "sessionID": "ses_9", "part": {}}
        for schema, answer, why in (
                (followup, {"summary": "All fixed."}, "$: missing new_code, resolutions"),
                (followup, {"summary": "x", "new_code": "no", "resolutions": [{"finding": 1, "status": "done",
                                                                               "detail": ""}],
                            "regressions": [], "test_gaps": [], "questions": [], "nits": []},
                 "$.new_code: expected boolean; $.resolutions[0].status: not one of fixed"),
                (duplicates, {}, "$: missing duplicates")):
            with self.subTest(why=why):
                opencode.invocation(unit="u", paths=self.paths, prompt="p", session_id=None, schema=schema)
                self.write("agent.stdout", "".join(json.dumps(e) + "\n" for e in [
                    step, {"type": "text", "part": {"text": json.dumps(answer)}}]))
                result = opencode.parse(RunResult(0, False, False, 1.0), self.paths, None)
                self.assertEqual(result.error_kind, "error")
                self.assertIn(why, result.error)
        opencode.invocation(unit="u", paths=self.paths, prompt="p", session_id=None, schema=duplicates)
        self.write("agent.stdout", json.dumps({"type": "text", "part": {"text": '{"duplicates": []}'}}) + "\n")
        self.assertEqual(opencode.parse(RunResult(0, False, False, 1.0), self.paths, None).review, {"duplicates": []})

    def test_the_schemas_use_only_what_the_opencode_check_understands(self):
        import json
        from local_autoreviewer import review
        from local_autoreviewer.agents import opencode as opencode_mod

        def keywords(node):
            found = set(node)
            for sub_schema in node.get("properties", {}).values():
                found |= keywords(sub_schema)
            if isinstance(node.get("items"), dict):
                found |= keywords(node["items"])
            return found
        prompts = review.paths.prompts_dir()
        for schema in (json.loads((prompts / "review.schema.json").read_text()), review.followup_schema(),
                       json.loads((prompts / "duplicates.schema.json").read_text())):
            self.assertLessEqual(keywords(schema), opencode_mod.SCHEMA_KEYWORDS)

    def test_opencode_json_extraction(self):
        import json
        from local_autoreviewer.agents.opencode import extract_json, read_events
        review = {"summary": "Uses {count}.", "nits": [{"text": "a}b"}]}
        for text, expected in (
                (f"Checked {{count}} files; here it is: {json.dumps(review)}", review),  # a brace before it
                (f"An example: {{\"a\": 1}}. The review:\n{json.dumps(review)}\nDone.", review),  # the last one
                ("```json\n{\"a\": 1}\n```", {"a": 1})):
            with self.subTest(text=text[:30]):
                self.assertEqual(extract_json(text), expected)
        # U+2028 is legal inside a JSON string, and JSON.stringify leaves it raw: it doesn't end a line.
        line = json.dumps({"type": "text", "part": {"text": "a\u2028b"}}, ensure_ascii=False)
        self.assertEqual(read_events(line + "\n" + line + "\r\n"), [json.loads(line)] * 2)

    def test_opencode_ask(self):
        import json
        opencode = opencode_agent()
        progress = [{"type": "step_start"}, {"type": "text", "part": {"text": "Reading calc.py."}}]
        limit = {"type": "error", "error": {"type": "provider.free-limit", "message": "Free usage limit reached"}}
        answer = [{"type": "step_start"}, {"type": "text", "part": {"text": "Because b can be 0."}}]
        for events, returncode, expected in ((progress + [limit], 1, (1, "provider.free-limit Free usage limit "
                                                                         "reached")),
                                             (progress + [limit], 0, (1, "provider.free-limit Free usage limit "
                                                                         "reached")),
                                             (progress + answer, 0, (0, "Because b can be 0."))):
            proc = mock.Mock(returncode=returncode, stdout="".join(json.dumps(e) + "\n" for e in events), stderr="")
            with self.subTest(expected=expected), mock.patch("subprocess.run", return_value=proc) as run:
                self.assertEqual(opencode.ask(paths=PATHS, session_id="ses_1", question="why?"), expected)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:5], ["opencode", "run", "--standalone", "--agent", "review"])
        self.assertEqual(argv[argv.index("--session") + 1], "ses_1")
        self.assertEqual(run.call_args.kwargs["input"], "why?")
        self.assertEqual(run.call_args.kwargs["env"]["HOME"], f"{STATE}/opencode-home")

    def test_opencode_doctor(self):
        opencode = opencode_agent()
        help_text = "--standalone --agent --format --model --session"

        def runner(models, help_=help_text):
            def run(argv, **kwargs):
                self.assertEqual(kwargs["env"]["HOME"], f"{STATE}/opencode-home")
                out = {"--version": "opencode v2.2.7\n", "--help": help_, "models": models}
                return mock.Mock(returncode=0, stdout=next(v for k, v in out.items() if k in argv), stderr="")
            return run
        listed = "opencode/big-pickle\nopencode/deepseek-v4.1-flash-free\n"
        with mock.patch("subprocess.run", side_effect=runner(listed)):
            self.assertEqual(opencode.doctor(), (True, f"opencode v2.2.7: opencode/deepseek-v4.1-flash-free "
                                                       f"available (HOME={STATE}/opencode-home)"))
        with mock.patch("subprocess.run", side_effect=runner("opencode/big-pickle\n")):
            ok, message = opencode.doctor()
            self.assertFalse(ok)
            self.assertIn("opencode-login", message)
        with mock.patch("subprocess.run", side_effect=runner(listed, help_="--format --model")):
            ok, message = opencode.doctor()
            self.assertFalse(ok)
            self.assertIn("lacks --standalone, --agent, --session", message)

    # Bugs caught: 0, False positives: 1
    def test_agy_parse_ask_doctor_and_limits(self):
        import json
        from local_autoreviewer import limits
        agy = agy_agent()
        review = {"summary": "ok", "trivial": False, "findings": [], "test_gaps": [], "questions": [], "nits": []}
        self.write("agent.stdout", json.dumps({
            "conversation_id": "conv-9", "status": "SUCCESS", "response": json.dumps(review),
            "structured_output": review, "num_turns": 2, "duration_seconds": 3.5,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }))
        result = agy.parse(RunResult(0, False, False, 3.5), self.paths, None)
        self.assertIsNone(result.error_kind)
        self.assertEqual(result.session_id, "conv-9")
        self.assertEqual(result.review, review)
        self.assertEqual(result.usage["usage"]["input_tokens"], 100)

        # Fallback to parsing response when structured_output is omitted
        self.write("agent.stdout", json.dumps({
            "conversation_id": "conv-10", "status": "SUCCESS", "response": json.dumps(review),
        }))
        result = agy.parse(RunResult(0, False, False, 1.0), self.paths, None)
        self.assertEqual((result.error_kind, result.review), (None, review))

        # Rate-limit error classification
        self.write("agent.stdout", json.dumps({
            "conversation_id": "conv-11", "status": "ERROR", "error": "Usage limit reached",
        }))
        result = agy.parse(RunResult(1, False, False, 1.0), self.paths, None)
        self.assertEqual(result.error_kind, "rate_limit")
        self.assertIn("Usage limit reached", result.error)

        # Generic ERROR envelope with empty error/response falls back to stderr before status
        self.write("agent.stdout", json.dumps({"conversation_id": "conv-11b", "status": "ERROR", "error": "",
                                               "response": ""}))
        self.write("agent.stderr", "quota exceeded on backend")
        result = agy.parse(RunResult(1, False, False, 1.0), self.paths, None)
        self.assertEqual(result.error_kind, "rate_limit")
        self.assertIn("quota exceeded", result.error)
        self.write("agent.stderr", "")

        # Missing structured output
        self.write("agent.stdout", json.dumps({"conversation_id": "conv-12", "status": "SUCCESS", "response": "hi"}))
        result = agy.parse(RunResult(0, False, False, 1.0), self.paths, None)
        self.assertEqual(result.error_kind, "error")
        self.assertIn("no structured output", result.error)

        # ask() passes locked flags and --resume
        proc = mock.Mock(returncode=0, stdout="Because b can be 0.\n", stderr="")
        with mock.patch("subprocess.run", return_value=proc) as run:
            self.assertEqual(agy.ask(paths=PATHS, session_id="conv-9", question="why?"), (0, "Because b can be 0.\n"))
        ask_argv = run.call_args.args[0]
        self.assertEqual(ask_argv[:3], ["agy", "--resume", "conv-9"])
        self.assertEqual(ask_argv[ask_argv.index("--mode") + 1], "plan")
        self.assertEqual(ask_argv[-1], "-p=why?")

        # doctor() checks flags and model availability
        help_text = "--mode --sandbox --add-dir --settings --output-format --json-schema --resume --model --effort -p"
        listed = "gemini-4-neon-high\tGemini 4 Neon (High)\ngemini-4-carbon-high\tGemini 4 Carbon (High)\n"

        def runner(models, help_=help_text, rc=0):
            def run_cmd(argv, **kwargs):
                if "--version" in argv:
                    return mock.Mock(returncode=0, stdout="1.5.20\n", stderr="")
                if "--help" in argv:
                    return mock.Mock(returncode=0, stdout=help_, stderr="")
                return mock.Mock(returncode=rc, stdout=models, stderr="auth error" if rc else "")
            return run_cmd

        with mock.patch("subprocess.run", side_effect=runner(listed)):
            self.assertEqual(agy.doctor(), (True, "agy 1.5.20: gemini-4-neon-high available"))
        with mock.patch("subprocess.run", side_effect=runner("gemini-4-carbon-high\tCarbon\n")):
            ok, msg = agy.doctor()
            self.assertFalse(ok)
            self.assertIn("isn't available to agy", msg)
        with mock.patch("subprocess.run", side_effect=runner(listed, help_="--mode --sandbox")):
            ok, msg = agy.doctor()
            self.assertFalse(ok)
            self.assertIn("lacks", msg)
        # --print must NOT satisfy the short -p flag check
        no_short_p = "--mode --sandbox --add-dir --settings --output-format --json-schema --resume --model --effort --print"
        with mock.patch("subprocess.run", side_effect=runner(listed, help_=no_short_p)):
            ok, msg = agy.doctor()
            self.assertFalse(ok)
            self.assertIn("lacks -p", msg)
        with mock.patch("subprocess.run", side_effect=runner("", rc=2)), self.assertRaises(limits.Unavailable):
            agy.read_limits()  # an agy too old for `usage`

    def test_classify(self):
        self.assertEqual(classify_error("You've hit your usage limit"), "rate_limit")
        self.assertEqual(classify_error("HTTP 429 Too Many Requests"), "rate_limit")
        self.assertEqual(classify_error("Your credit balance is too low to access the Anthropic API"), "rate_limit")
        self.assertEqual(classify_error("provider.free-limit"), "rate_limit")
        self.assertEqual(classify_error("segfault"), "error")


if __name__ == "__main__":
    unittest.main()
