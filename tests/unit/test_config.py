# SPDX-License-Identifier: GPL-3.0-or-later
import tomllib
import unittest

from tests.helpers import ROOT
from local_autoreviewer import config


class ConfigTests(unittest.TestCase):
    def test_example_config_parses(self):
        cfg = config.load(ROOT / "config.example.toml")
        repo = cfg.repo("YOUR-USER/your-scratch-repo")
        self.assertEqual(repo.agents, ("claude", "codex"))
        self.assertEqual(repo.authors, ("@token-owner",))
        self.assertEqual(cfg.service.review_timeout, 2400)
        self.assertEqual(cfg.service.retain_jobs, 14 * 86400)
        self.assertEqual(cfg.agents["claude"].model, "opus")

    def test_repo_overrides_defaults(self):
        cfg = config.parse({"defaults": {"agents": ["claude"], "post": False},
                            "repo": [{"name": "a/b", "agents": ["codex"]}, {"name": "a/c"}]})
        self.assertEqual(cfg.repo("a/b").agents, ("codex",))
        self.assertFalse(cfg.repo("a/b").post)
        self.assertEqual(cfg.repo("a/c").agents, ("claude",))

    def test_unknown_keys_rejected(self):
        for data in ({"service": {"typo": 1}}, {"repo": [{"name": "a/b", "mounts": ["/"]}]},
                     {"agents": {"claude": {"tools": "Bash"}}}, {"agents": {"gemini": {}}}, {"extra": 1}):
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                config.parse(data)

    def test_invalid_values(self):
        bad = [
            {"service": {"settle": "soon"}},
            {"service": {"bootstrap": "all"}},
            {"repo": [{"name": "not a repo"}]},
            {"repo": [{"name": "a/b"}, {"name": "A/B"}]},
            {"defaults": {"agents": ["claude", "claude"]}},
            {"agents": {"claude": {"mode": "inline"}}},
            {"agents": {"codex": {"memory_max": "lots"}}},
            {"defaults": {"max_changed_files": True}},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                config.parse(data)

    # Bugs caught: 0, False positives: 0
    def test_parallel_reviews(self):
        cfg = config.parse({"service": {"max_running": 4}, "agents": {"codex": {"max_parallel": 3}}})
        self.assertEqual((cfg.agents["codex"].max_parallel, cfg.agents["claude"].max_parallel), (3, 1))
        self.assertEqual(cfg.service.max_running, 4)
        self.assertEqual(config.parse({}).service.max_running, 0)  # no overall limit
        for data in ({"agents": {"codex": {"max_parallel": 0}}}, {"agents": {"codex": {"max_parallel": True}}},
                     {"agents": {"codex": {"max_parallel": "2"}}}, {"service": {"max_running": -1}}):
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                config.parse(data)

    def test_further_reviewers(self):
        cfg = config.parse({
            "defaults": {"agents": ["codex", "codex-sol", "claude-sonnet"]},
            "agents": {"codex": {"model": "gpt-6-astra"},
                       "codex-sol": {"model": "gpt-6.1-sol", "effort": "xhigh", "mode": "inline"},
                       "claude-sonnet": {"model": "sonnet"}},
            "repo": [{"name": "a/b"}, {"name": "a/c", "agents": ["claude"]}],
        })
        self.assertEqual(list(cfg.agents), ["claude", "codex", "opencode", "agy", "codex-sol", "claude-sonnet"])
        sol = cfg.agents["codex-sol"]
        self.assertEqual((sol.type, sol.command, sol.model, sol.effort, sol.mode),
                         ("codex", "codex", "gpt-6.1-sol", "xhigh", "inline"))
        sonnet = cfg.agents["claude-sonnet"]
        self.assertEqual((sonnet.type, sonnet.command, sonnet.model), ("claude", "claude", "sonnet"))
        self.assertEqual(cfg.repo("a/b").agents, ("codex", "codex-sol", "claude-sonnet"))
        self.assertEqual(cfg.repo("a/c").agents, ("claude",))

    def test_opencode_reviewers(self):
        cfg = config.parse({
            "agents": {"opencode": {"model": "opencode/deepseek-v4.1-flash-free"},
                       "opencode-go": {"model": "opencode-go/glm-5", "effort": "high"}},
            "repo": [{"name": "a/b", "agents": ["codex", "opencode", "opencode-go"]}],
        })
        self.assertEqual((cfg.agents["opencode"].type, cfg.agents["opencode"].command), ("opencode", "opencode"))
        go = cfg.agents["opencode-go"]
        self.assertEqual((go.type, go.command, go.model, go.effort), ("opencode", "opencode", "opencode-go/glm-5", "high"))
        self.assertEqual(cfg.repo("a/b").agents, ("codex", "opencode", "opencode-go"))
        with self.assertRaisesRegex(config.ConfigError, "only codex supports 'inline'"):
            config.parse({"agents": {"opencode": {"mode": "inline"}}})

    def test_further_reviewer_errors(self):
        bad = [
            {"agents": {"gemini-pro": {}}},
            {"agents": {"codex-": {}}},
            {"agents": {"codex_sol": {}}},
            {"agents": {"Codex-Sol": {}}},
            {"agents": {"codex\n": {}}},  # $ would match before the newline
            {"agents": {"codex-sol": "gpt-6.1-sol"}},
            {"agents": {"codex-sol": {"tools": "Bash"}}},
            {"agents": {"opencode-go": {"permissions": "allow"}}},
            {"agents": {"opencodex": {}}},
            {"agents": {"claude-sonnet": {"mode": "inline"}}},
            {"defaults": {"agents": ["codex-sol"]}},  # never defined
            {"repo": [{"name": "a/b", "agents": ["claude-haiku"]}]},
            {"agents": {"codex-sol": {}}, "defaults": {"agents": ["codex-sol", "codex-sol"]}},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                config.parse(data)
        with self.assertRaisesRegex(config.ConfigError, r"add an \[agents\.codex-sol\] table"):
            config.parse({"defaults": {"agents": ["codex-sol"]}})

    def test_durations(self):
        self.assertEqual(config.parse_duration("90s", "k"), 90)
        self.assertEqual(config.parse_duration("2h", "k"), 7200)
        self.assertEqual(config.parse_duration(45, "k"), 45)

    def test_toml_types(self):
        data = tomllib.loads('[defaults]\nmax_diff_bytes = 1_000\n[[repo]]\nname = "x/y"\n')
        self.assertEqual(config.parse(data).repo("x/y").max_diff_bytes, 1000)

    # Bugs caught: 0, False positives: 0
    def test_agy_reviewers(self):
        cfg = config.parse({
            "agents": {"agy": {"model": "gemini-4-neon-high", "effort": "high"},
                       "agy-neon": {"model": "gemini-4-neon-xhigh"}},
            "repo": [{"name": "a/b", "agents": ["claude", "agy", "agy-neon"]}],
        })
        self.assertEqual((cfg.agents["agy"].type, cfg.agents["agy"].command, cfg.agents["agy"].model,
                          cfg.agents["agy"].effort), ("agy", "agy", "gemini-4-neon-high", "high"))
        self.assertEqual((cfg.agents["agy-neon"].type, cfg.agents["agy-neon"].command, cfg.agents["agy-neon"].model),
                         ("agy", "agy", "gemini-4-neon-xhigh"))
        self.assertEqual(cfg.repo("a/b").agents, ("claude", "agy", "agy-neon"))
        with self.assertRaisesRegex(config.ConfigError, "only codex supports 'inline'"):
            config.parse({"agents": {"agy": {"mode": "inline"}}})

    # Bugs caught: 0, False positives: 0
    def test_smart_reviewer_config_and_inheritance(self):
        toml_text = """
        [agents.agy-neon]
        model = "gemini-4-neon-high"

        [defaults.smart_reviewer]
        fallback = "codex"
        rules = [
          { match = ["claude", "opus"], agent = "agy-neon" },
          { match = "neon", agent = "claude" },
        ]

        [[repo]]
        name = "a/inherits"

        [[repo]]
        name = "a/static"
        agents = ["claude", "codex"]

        [[repo]]
        name = "a/custom"
        [repo.smart_reviewer]
        fallback = "claude"
        rules = [{ match = "claude", agent = "codex" }]
        """
        cfg = config.parse(tomllib.loads(toml_text))
        inherits = cfg.repo("a/inherits")
        self.assertEqual(inherits.agents, ())
        self.assertIsNotNone(inherits.smart_reviewer)
        self.assertEqual(inherits.smart_reviewer.fallback, "codex")
        self.assertEqual(inherits.all_agents, ("agy-neon", "claude", "codex"))
        static = cfg.repo("a/static")
        self.assertIsNone(static.smart_reviewer)
        self.assertEqual(static.agents, ("claude", "codex"))
        self.assertEqual(static.all_agents, ("claude", "codex"))
        custom = cfg.repo("a/custom")
        self.assertEqual(custom.agents, ())
        self.assertEqual(custom.smart_reviewer.fallback, "claude")
        self.assertEqual(custom.all_agents, ("codex", "claude"))

        # Repo enabling smart_reviewer overrides [defaults] agents cleanly.
        cfg2 = config.parse({
            "defaults": {"agents": ["claude", "codex"]},
            "repo": [{"name": "a/smart", "smart_reviewer": {"fallback": "codex",
                                                            "rules": [{"match": "neon", "agent": "claude"}]}}],
        })
        self.assertEqual(cfg2.repo("a/smart").agents, ())
        self.assertIsNotNone(cfg2.repo("a/smart").smart_reviewer)

    # Bugs caught: 0, False positives: 0
    def test_smart_reviewer_rules_with_several_reviewers(self):
        cfg = config.parse({
            "agents": {"agy-neon": {"model": "gemini-4-neon-high"}},
            "defaults": {"smart_reviewer": {"fallback": "codex", "rules": [
                {"match": "opus", "agents": ["agy-neon", "codex"]},
                {"match": "neon", "agent": "claude"},
            ]}},
            "repo": [{"name": "a/b"}],
        })
        smart = cfg.repo("a/b").smart_reviewer
        self.assertEqual([rule.agents for rule in smart.rules], [("agy-neon", "codex"), ("claude",)])
        self.assertEqual(smart.agents, ("agy-neon", "codex", "claude"))
        for rule, why in (({"match": "x", "agent": "claude", "agents": ["codex"]}, "either agent or agents"),
                          ({"match": "x"}, "either agent or agents"),
                          ({"match": "x", "agents": []}, "at least one"),
                          ({"match": "x", "agents": ["codex", "codex"]}, "duplicate"),
                          ({"match": "x", "agents": "codex"}, "list of strings"),
                          ({"match": "x", "agents": ["codex", "agy-missing"]}, "unknown agent 'agy-missing'")):
            with self.subTest(rule=rule), self.assertRaisesRegex(config.ConfigError, why):
                config.parse({"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [rule]}}})

    # Bugs caught: 0, False positives: 0
    def test_smart_reviewer_validation_and_multi_reviewer_incompatibility(self):
        rule = [{"match": "neon", "agent": "claude"}]
        bad = [
            {"defaults": {"agents": ["claude", "codex"], "smart_reviewer": {"fallback": "codex", "rules": rule}}},
            {"defaults": {"agents": ["claude"], "smart_reviewer": {"fallback": "codex", "rules": rule}}},
            {"repo": [{"name": "a/b", "agents": ["claude", "codex"],
                       "smart_reviewer": {"fallback": "codex", "rules": rule}}]},
            {"defaults": {"smart_reviewer": "codex"}},
            {"defaults": {"smart_reviewer": {"rules": rule}}},  # missing fallback
            {"defaults": {"smart_reviewer": {"fallback": "codex"}}},  # missing rules
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": []}}},  # empty rules
            {"defaults": {"smart_reviewer": {"fallback": "codex-missing", "rules": rule}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": "x", "agent": "agy-missing"}]}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": "", "agent": "claude"}]}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": ["  "], "agent": "claude"}]}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": 123, "agent": "claude"}]}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": "x", "agent": "claude",
                                                                             "extra": 1}]}}},
            {"defaults": {"smart_reviewer": {"fallback": "codex", "rules": rule, "extra": True}}},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                config.parse(data)
        with self.assertRaisesRegex(config.ConfigError, "not compatible"):
            config.parse({"defaults": {"agents": ["claude", "codex"],
                                       "smart_reviewer": {"fallback": "codex", "rules": rule}}})
        with self.assertRaisesRegex(config.ConfigError, r"add an \[agents\.agy-neon\] table"):
            config.parse({"defaults": {"smart_reviewer": {"fallback": "codex",
                                                          "rules": [{"match": "opus", "agent": "agy-neon"}]}}})


if __name__ == "__main__":
    unittest.main()
