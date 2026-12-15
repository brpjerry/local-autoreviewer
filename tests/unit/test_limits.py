# SPDX-License-Identifier: GPL-3.0-or-later
"""Plan usage limits: reading them per agent type, and deciding which reviews to skip."""

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from tests.helpers import agent_command  # noqa: F401  (puts src/ on sys.path)
from local_autoreviewer import config, limits
from local_autoreviewer.agents import make_agent
from local_autoreviewer.agents.agy import agy_limits
from local_autoreviewer.agents.claude import claude_limits
from local_autoreviewer.agents.codex import codex_limits
from local_autoreviewer.agents.opencode import opencode_limits
from local_autoreviewer.limits import Limit, Unavailable

NOW = 1_800_000_000
LATER = NOW + 3600

# Shaped like a real /api/oauth/usage reply (2026-11-11), with made-up figures.
CLAUDE_USAGE = {
    "five_hour": {"utilization": 12.0, "resets_at": "2027-01-15T10:20:00.586156+00:00"},
    "seven_day": {"utilization": 64.0, "resets_at": "2027-01-18T01:00:00.586177+00:00"},
    "limits": [
        {"kind": "session", "group": "session", "percent": 12, "resets_at": "2027-01-15T10:20:00.586156+00:00",
         "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": 64, "resets_at": "2027-01-18T01:00:00.586177+00:00",
         "scope": None},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 57, "resets_at": "2027-01-18T00:59:59.586352+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}},
    ],
}
# Shaped like a real `agy usage --json` reply (agy 1.5.30, 2026-12-15), with made-up figures.
AGY_USAGE = {"conversation_id": "", "status": "SUCCESS", "response": "...", "command": {"name": "usage", "data": {
    "description": "Within each group, models share a weekly limit and a 5-hour limit.",
    "groups": [
        {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
         "buckets": [{"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                      "remaining_fraction": 0.75, "reset_time": "2027-01-18T01:00:00Z"},
                     {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                      "remaining_fraction": 0.5, "reset_time": "2027-01-15T10:20:00Z"}]},
        {"name": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5",
         "buckets": [{"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                      "remaining_fraction": 1},
                     {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1}]},
    ]}}}
# Shaped like a real account/rateLimits/read reply (codex-cli 0.166.0), with made-up figures.
CODEX_REPLY = {
    "ordinaryUsageAllowed": True,
    "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 41, "windowDurationMins": 10080,
                                                   "resetsAt": 1800003600}, "secondary": None},
    "rateLimitsByLimitId": {"codex": {"limitId": "codex", "normalModelSlug": None, "primary": {
        "usedPercent": 41, "windowDurationMins": 10080, "resetsAt": 1800003600}, "secondary": None}},
}


class LimitTests(unittest.TestCase):
    def test_left_and_reset(self):
        self.assertEqual(Limit("weekly", 93.0, LATER).left(NOW), 7.0)
        self.assertEqual(Limit("weekly", 93.0, NOW - 1).left(NOW), 100.0)  # the window has reset since
        self.assertEqual(Limit("weekly", 120.0).left(NOW), 0.0)

    def test_low(self):
        weekly, fable = Limit("weekly", 85.0, LATER), Limit("weekly (Fable)", 95.0, LATER, "Fable")
        self.assertIsNone(limits.low([weekly, fable], "opus", 10, NOW))  # Fable's own limit isn't Opus's
        self.assertIs(limits.low([weekly, fable], "claude-fable-5-1", 10, NOW), fable)
        self.assertIs(limits.low([weekly, fable], "opus", 20, NOW), weekly)
        self.assertIsNone(limits.low([fable], "", 10, NOW))  # the default model: a model's own limit isn't known
        self.assertIsNone(limits.low([Limit("weekly", 100.0, LATER)], "opus", 0, NOW))  # 0: don't check
        self.assertIsNone(limits.low(Unavailable("offline"), "opus", 10, NOW))  # unknown isn't low
        self.assertIsNone(limits.low([Limit("weekly", 90.0, LATER)], "opus", 10, NOW))  # exactly 10% left
        self.assertIn("weekly limit 7% left, resets ", limits.describe(Limit("weekly", 93.0, LATER), NOW))

    def test_used_up_or_throttled(self):
        """Only an error saying the plan is used up skips the review; a brief throttle is waited out."""
        for message, used in (("provider.free-limit Free usage limit reached. Connect a provider", True),
                              ("You've hit your usage limit. Try again later.", True),
                              ("success: Claude AI usage limit reached|1800003600", True),
                              ("success: You've hit your Fable limit · resets 5pm (usage_limit_reached)", True),
                              ("insufficient_quota", True), ("You're out of credits", True),
                              ("provider.rate-limit Rate limit exceeded", False),
                              ("HTTP 429 Too Many Requests", False), ("", False), (None, False)):
            with self.subTest(message=message):
                self.assertEqual(limits.used_up(message), used)

    def test_epoch(self):
        self.assertEqual(limits.epoch("1970-01-01T00:01:40+00:00"), 100)
        self.assertEqual(limits.epoch(1800003600), 1800003600)
        for value in (None, "soon", -5, float("nan"), True):
            self.assertEqual(limits.epoch(value), 0, value)


class ReadTests(unittest.TestCase):
    def setUp(self):
        limits._readings.clear()
        self.addCleanup(limits._readings.clear)

    def test_one_reading_per_login_for_a_while(self):
        agent = mock.Mock()
        agent.limits_key.return_value = "codex:/home"
        agent.read_limits.side_effect = [[Limit("weekly", 50.0)], [Limit("weekly", 60.0)]]
        self.assertEqual(limits.read(agent, NOW)[0].used, 50.0)
        self.assertEqual(limits.read(agent, NOW + limits.FRESH - 1)[0].used, 50.0)
        self.assertEqual(limits.read(agent, NOW + limits.FRESH)[0].used, 60.0)
        self.assertEqual(agent.read_limits.call_count, 2)

    def test_a_failed_reading_is_kept_too(self):
        agent = mock.Mock()
        agent.limits_key.return_value = "claude"
        agent.read_limits.side_effect = Unavailable("HTTP 429")
        with self.assertLogs("local_autoreviewer.limits", "INFO") as logs:
            self.assertIsInstance(limits.read(agent, NOW), Unavailable)
        self.assertIn("claude: can't read the plan's usage limits (HTTP 429)", logs.output[0])
        self.assertIsInstance(limits.read(agent, NOW + 60), Unavailable)
        self.assertEqual(agent.read_limits.call_count, 1)  # not asked again on every review

    def test_an_unexpected_failure_counts_as_unknown(self):
        agent = mock.Mock()
        agent.limits_key.return_value = "codex:/home"
        agent.read_limits.side_effect = RuntimeError("boom")
        with self.assertLogs("local_autoreviewer.limits", "WARNING") as logs:
            reading = limits.read(agent, NOW)
        self.assertIsInstance(reading, Unavailable)
        self.assertEqual(str(reading), "unexpected RuntimeError")
        self.assertIn("reviews run without the check", logs.output[0])

    def test_reviews_starting_together_share_one_reading(self):
        started, calls = threading.Event(), []

        def slow():
            calls.append(1)
            started.wait(5)
            return [Limit("weekly", 10.0)]
        agent = mock.Mock(read_limits=slow, limits_key=lambda: "codex:/home")
        threads = [threading.Thread(target=limits.read, args=(agent, NOW)) for _ in range(3)]
        for thread in threads:
            thread.start()
        started.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(calls), 1)


class ParserTests(unittest.TestCase):
    def test_claude(self):
        found = claude_limits(CLAUDE_USAGE)
        self.assertEqual([(l.name, l.used, l.model) for l in found],
                         [("5-hour", 12.0, ""), ("weekly", 64.0, ""), ("weekly (Fable)", 57.0, "Fable")])
        self.assertEqual(found[1].resets_at, limits.epoch("2027-01-18T01:00:00.586177+00:00"))
        # Without the limits list, the two windows.
        older = {key: CLAUDE_USAGE[key] for key in ("five_hour", "seven_day")}
        self.assertEqual([(l.name, l.used) for l in claude_limits(older)], [("5-hour", 12.0), ("weekly", 64.0)])
        self.assertEqual(claude_limits({"limits": "x", "five_hour": None}), [])

    def test_codex(self):
        (weekly,) = codex_limits(CODEX_REPLY)
        self.assertEqual((weekly.name, weekly.used, weekly.resets_at, weekly.model), ("weekly", 41.0, 1800003600, ""))
        reply = json.loads(json.dumps(CODEX_REPLY))
        reply["rateLimitsByLimitId"]["codex"]["secondary"] = {"usedPercent": 40, "windowDurationMins": 300}
        reply["rateLimitsByLimitId"]["sol"] = {"normalModelSlug": "gpt-6.1-sol", "primary": {"usedPercent": 95}}
        reply["rateLimitsByLimitId"]["cloud"] = {"primary": {"usedPercent": 99}}  # another product's quota
        self.assertEqual([(l.name, l.used, l.model) for l in codex_limits(reply)],
                         [("weekly", 41.0, ""), ("5-hour", 40.0, ""), ("plan (gpt-6.1-sol)", 95.0, "gpt-6.1-sol")])
        # Only rateLimits, under another id; and a plan that is blocked outright.
        only = {"rateLimits": {"limitId": "pro", "primary": {"usedPercent": 20, "windowDurationMins": 10080}},
                "ordinaryUsageAllowed": False}
        self.assertEqual([(l.name, l.used) for l in codex_limits(only)], [("weekly", 20.0), ("plan", 100.0)])
        renamed = {"rateLimits": {"limitId": "pro"}, "rateLimitsByLimitId": {"pro": {"primary": {"usedPercent": 30}}}}
        self.assertEqual([l.used for l in codex_limits(renamed)], [30.0])

    # Bugs caught: 0, False positives: 0
    def test_agy(self):
        found = agy_limits(AGY_USAGE)
        self.assertEqual([(l.name, l.used, l.model, l.window) for l in found],
                         [("weekly (Gemini Models)", 25.0, "gemini", limits.WEEK),
                          ("5-hour (Gemini Models)", 50.0, "gemini", 5 * 3600),
                          ("weekly (Claude and GPT models)", 0.0, "claude", limits.WEEK),
                          ("weekly (Claude and GPT models)", 0.0, "gpt", limits.WEEK),
                          ("5-hour (Claude and GPT models)", 0.0, "claude", 5 * 3600),
                          ("5-hour (Claude and GPT models)", 0.0, "gpt", 5 * 3600)])
        self.assertEqual(found[0].resets_at, limits.epoch("2027-01-18T01:00:00Z"))
        self.assertEqual(found[2].resets_at, 0)  # none given
        # A group's limits count for its own models only.
        self.assertEqual([l.name for l in found if l.applies_to("gemini-4-neon-high")],
                         ["weekly (Gemini Models)", "5-hour (Gemini Models)"])
        for reply in ({}, {"command": None}, {"command": {"data": {"groups": "x"}}},
                      {"command": {"data": {"groups": [{"name": "G", "buckets": [{"window": "5h"}]}]}}}):
            with self.subTest(reply=reply):
                self.assertEqual(agy_limits(reply), [])

    # Bugs caught: 0, False positives: 0
    def test_windows(self):
        """A smart choice tells the 5-hour limits from the weekly ones by their windows."""
        self.assertEqual([l.window for l in claude_limits(CLAUDE_USAGE)], [5 * 3600, limits.WEEK, limits.WEEK])
        older = {key: CLAUDE_USAGE[key] for key in ("five_hour", "seven_day")}
        self.assertEqual([l.window for l in claude_limits(older)], [5 * 3600, limits.WEEK])
        reply = json.loads(json.dumps(CODEX_REPLY))
        reply["rateLimitsByLimitId"]["codex"]["secondary"] = {"usedPercent": 40, "windowDurationMins": 300}
        self.assertEqual([l.window for l in codex_limits(reply)], [limits.WEEK, 5 * 3600])
        self.assertEqual([l.window for l in codex_limits({"rateLimits": {"primary": {"usedPercent": 1}},
                                                          "ordinaryUsageAllowed": False})], [0, 0])

    def test_opencode(self):
        self.assertEqual(opencode_limits({"location": {}, "data": None}), [])  # free models: none reported
        # As the operator's usage bar reads an OpenCode Go reply (epoch milliseconds).
        reply = {"data": {"go": {"rolling": {"percent": 40, "resetsAt": 1_800_000_000_000},
                                 "weekly": {"percent": 50, "limited": True},
                                 "monthly": {"percent": 20, "status": "rate-limited"}},
                          "budgets": [{"ruleID": "r1", "per": "monthly", "limitDollars": 20, "spentDollars": 19},
                                      {"limitDollars": 0, "spentDollars": 1}]}}
        found = opencode_limits(reply)
        self.assertEqual([(l.name, l.used, l.resets_at, l.window) for l in found],
                         [("Go rolling", 40.0, 1_800_000_000, 0), ("Go weekly", 100.0, 0, limits.WEEK),
                          ("Go monthly", 100.0, 0, 30 * 86400), ("Go monthly budget", 95.0, 0, 30 * 86400)])
        # The reply is OpenCode Go's usage: it counts for Go models only, not for a free or another provider's.
        for model, low in (("opencode-go/glm-5", True), ("opencode/deepseek-v4.1-flash-free", False),
                           ("anthropic/claude-x", False), ("", False)):
            with self.subTest(model=model):
                self.assertEqual(limits.low(found, model, 10, NOW) is not None, low)


class HeadroomTests(unittest.TestCase):
    """What a smart choice ranks reviewers by: weekly percent left per day until it resets, gated by 5 hours."""
    DAY = 86400

    def weekly(self, used, days, model=""):
        return Limit("weekly", used, NOW + int(days * self.DAY), model, limits.WEEK)

    def five_hour(self, used, model=""):
        return Limit("5-hour", used, NOW + 3600, model, 5 * 3600)

    # Bugs caught: 0, False positives: 0
    def test_a_limit_about_to_reset_may_be_spent_faster(self):
        # 50% left resetting tomorrow beats 55% left resetting in 5 days.
        gpt = limits.headroom([self.weekly(50, 1), self.five_hour(20)], "gpt-6.3-astra", NOW)
        gemini = limits.headroom([self.weekly(45, 5)], "gemini-4-neon-high", NOW)
        self.assertAlmostEqual(gpt.per_day, 50.0)
        self.assertAlmostEqual(gemini.per_day, 11.0)
        self.assertLess(gpt.rank(), gemini.rank())
        self.assertIn("50%/day", gpt.note)
        # With equal resets, more left wins.
        self.assertLess(limits.headroom([self.weekly(40, 3)], "", NOW).rank(),
                        limits.headroom([self.weekly(50, 3)], "", NOW).rank())

    # Bugs caught: 0, False positives: 0
    def test_the_tightest_long_limit_on_the_model_counts(self):
        reading = [self.weekly(10, 5), self.weekly(80, 4, model="fable"),  # another model's: ignored
                   Limit("monthly", 70, NOW + 20 * self.DAY, "", 30 * self.DAY), self.five_hour(50)]
        self.assertAlmostEqual(limits.headroom(reading, "opus", NOW).per_day, 1.5)  # 30% over 20 days
        self.assertAlmostEqual(limits.headroom(reading, "fable", NOW).per_day, 1.5)
        self.assertAlmostEqual(limits.headroom([self.weekly(10, 1), self.weekly(80, 4, model="fable")],
                                               "fable", NOW).per_day, 5.0)
        # A window that has reset is all there for its whole length; one resetting in seconds isn't infinite.
        self.assertAlmostEqual(limits.headroom([Limit("weekly", 90, NOW - 1, "", limits.WEEK)], "", NOW).per_day,
                               100 / 7)
        self.assertAlmostEqual(limits.headroom([Limit("weekly", 90, NOW + 1, "", limits.WEEK)], "", NOW).per_day,
                               10 * 24)
        # No reset time: the whole window is ahead.
        self.assertAlmostEqual(limits.headroom([Limit("weekly", 30, 0, "", limits.WEEK)], "", NOW).per_day, 10.0)

    # Bugs caught: 0, False positives: 0
    def test_short_limits_gate_and_unknowns_rank_between(self):
        lots = [self.weekly(0, 1), self.five_hour(95)]  # the most weekly room, but 5% of its 5 hours
        gated = limits.headroom(lots, "", NOW)
        self.assertFalse(gated.ready)
        self.assertIn("5-hour limit 5% left", gated.note)
        self.assertTrue(limits.headroom([self.weekly(0, 1), self.five_hour(90)], "", NOW).ready)  # 10% will do
        # A limit whose window isn't known gates like a short one: a plan blocked outright.
        self.assertFalse(limits.headroom([self.weekly(0, 1), Limit("plan", 100.0)], "", NOW).ready)
        # A long limit used up, or under the reserve that would skip the review, gates too.
        self.assertFalse(limits.headroom([self.weekly(100, 0.1)], "", NOW).ready)
        self.assertFalse(limits.headroom([self.weekly(95, 0.1)], "", NOW, reserve=10).ready)
        self.assertTrue(limits.headroom([self.weekly(95, 0.1)], "", NOW).ready)  # 5% for 2.4 hours: spend it
        self.assertFalse(limits.headroom([self.weekly(0, 1), self.five_hour(85)], "", NOW, reserve=20).ready)
        unknown = limits.headroom(Unavailable("HTTP 429"), "", NOW)
        no_weekly = limits.headroom([self.five_hour(10)], "", NOW)
        used_up = limits.headroom([self.weekly(0, 1)], "", NOW, used_up=True)
        self.assertFalse(used_up.ready)
        poor = limits.headroom([self.weekly(99, 6)], "", NOW)
        ranked = sorted([gated, unknown, used_up, poor, no_weekly], key=lambda h: h.rank())
        self.assertEqual(ranked[0], poor)  # known beats unknown, however little
        self.assertEqual(set(ranked[1:3]), {unknown, no_weekly})
        self.assertEqual(set(ranked[3:]), {gated, used_up})


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def agent(self, kind, **table):
        cfg = config.parse({"agents": {kind: table}})
        return make_agent(cfg.agents[kind], self.tmp / "state")

    def test_claude_uses_the_login_without_refreshing_it(self):
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        credentials = home / ".claude/.credentials.json"
        response = mock.MagicMock()
        response.__enter__.return_value = response
        with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                mock.patch("urllib.request.urlopen", return_value=response) as urlopen, \
                mock.patch("json.load", return_value=CLAUDE_USAGE):
            with self.assertRaisesRegex(Unavailable, "no Claude login"):
                self.agent("claude").read_limits()
            credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-123", "refreshToken": "r",
                                                                 "expiresAt": (time.time() - 60) * 1000}}))
            with self.assertRaisesRegex(Unavailable, "expired"):
                self.agent("claude").read_limits()
            self.assertFalse(urlopen.called)  # an expired token isn't refreshed or sent
            credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-123", "refreshToken": "r",
                                                                 "expiresAt": (time.time() + 600) * 1000}}))
            self.assertEqual(len(self.agent("claude").read_limits()), 3)
            request = urlopen.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.anthropic.com/api/oauth/usage")
            self.assertEqual(request.get_header("Authorization"), "Bearer tok-123")
            urlopen.side_effect = urllib.error.HTTPError(request.full_url, 429, "busy", {}, None)
            with self.assertRaisesRegex(Unavailable, "HTTP 429") as raised:
                self.agent("claude").read_limits()
            self.assertNotIn("tok-123", str(raised.exception))
            urlopen.side_effect = None
            with mock.patch("json.load", side_effect=http.client.IncompleteRead(b"{")), \
                    self.assertRaisesRegex(Unavailable, "IncompleteRead"):  # a body cut short
                self.agent("claude").read_limits()

    def test_codex_asks_its_app_server(self):
        command, _ = agent_command(self.tmp, "codex", "ok")
        codex = self.agent("codex", command=command)
        (weekly,) = codex.read_limits()
        self.assertEqual((weekly.name, weekly.used), ("weekly", 93.0))
        for mode, why in (("appserver_error", "refused account/rateLimits/read"),
                          ("appserver_noise", "isn't JSON")):
            with self.subTest(mode=mode):
                command, _ = agent_command(self.tmp, "codex", mode)
                with self.assertRaisesRegex(Unavailable, why):
                    self.agent("codex", command=command).read_limits()
        command, _ = agent_command(self.tmp, "codex", "appserver_hang")
        with mock.patch("local_autoreviewer.agents.codex.app_server_call.__defaults__", (1,)), \
                self.assertRaisesRegex(Unavailable, "timed out"):
            self.agent("codex", command=command).read_limits()
        with self.assertRaisesRegex(Unavailable, "can't start"):
            self.agent("codex", command=str(self.tmp / "missing")).read_limits()

    def test_a_codex_app_server_gone_before_the_request(self):
        """The send fails, and closing stdin then flushes the same bytes into the same broken pipe: still
        Unavailable, with both pipes closed."""
        from local_autoreviewer.agents import codex as codex_mod
        read_end, write_end = os.pipe()
        os.close(write_end)
        stdin = mock.Mock(flush=mock.Mock(side_effect=BrokenPipeError), close=mock.Mock(side_effect=BrokenPipeError))
        stdout = os.fdopen(read_end, "rb")
        proc = mock.Mock(stdin=stdin, stdout=stdout)
        with mock.patch("subprocess.Popen", return_value=proc), \
                self.assertRaisesRegex(Unavailable, "BrokenPipeError"):
            codex_mod.app_server_call("codex", {}, self.tmp, "account/rateLimits/read")
        stdin.close.assert_called_once()
        self.assertTrue(stdout.closed)

    def test_opencode_asks_a_private_server(self):
        opencode = self.agent("opencode", model="opencode/deepseek-v4.1-flash-free")
        reply = json.dumps({"data": {"go": {"weekly": {"percent": 91}}}})
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=reply)) as run:
            self.assertEqual([(l.name, l.used) for l in opencode.read_limits()], [("Go weekly", 91.0)])
        self.assertEqual(run.call_args.args[0], ["opencode", "api", "--standalone", "get",
                                                 "/api/experimental/usage/limits"])
        self.assertEqual(run.call_args.kwargs["env"]["HOME"], str(self.tmp / "state/opencode-home"))
        with mock.patch("subprocess.run", return_value=mock.Mock(returncode=1, stdout="")), \
                self.assertRaisesRegex(Unavailable, "exited 1"):
            opencode.read_limits()


class AgyReaderTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_agy_asks_its_usage_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config.parse({"agents": {"agy": {}}})
            agy = make_agent(cfg.agents["agy"], Path(tmp))
            reply = json.dumps(AGY_USAGE)
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout=reply)) as run, \
                    mock.patch.dict(os.environ, {"GH_TOKEN": "gh-secret"}):
                self.assertEqual(len(agy.read_limits()), 6)
            self.assertEqual(run.call_args.args[0], ["agy", "usage", "--json"])
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])  # the agents' environment allowlist
            for result, why in ((mock.Mock(returncode=2, stdout=""), "exited 2"),
                                (mock.Mock(returncode=0, stdout="Gemini Models\t..."), "isn't JSON"),
                                (mock.Mock(returncode=0, stdout='{"status": "ERROR"}'), "didn't succeed"),
                                (mock.Mock(returncode=0, stdout='{"status": "SUCCESS", "command": {}}'),
                                 "no limits")):
                with self.subTest(why=why), mock.patch("subprocess.run", return_value=result), \
                        self.assertRaisesRegex(Unavailable, why):
                    agy.read_limits()
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("agy")), \
                    self.assertRaisesRegex(Unavailable, "FileNotFoundError"):
                agy.read_limits()


class ConfigTests(unittest.TestCase):
    def test_min_limit_left(self):
        self.assertEqual(config.parse({}).service.min_limit_left, 10)
        self.assertEqual(config.parse({"service": {"min_limit_left": 0}}).service.min_limit_left, 0)
        for bad in (-1, 101, "10%", True):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.parse({"service": {"min_limit_left": bad}})


class DoctorTests(unittest.TestCase):
    def test_limits_line(self):
        from local_autoreviewer import __main__ as cli
        cfg = config.parse({"agents": {"codex-sol": {"model": "gpt-6.1-sol"}}})
        agent = mock.Mock()
        now = int(time.time())
        cases = [([Limit("weekly", 59.0, now + 3600), Limit("plan (other)", 99.0, 0, "gpt-other")], True,
                  "codex-sol: weekly limit 41% left, resets "),
                 ([Limit("weekly", 95.0, now + 3600)], False, "Under 10%: its reviews are skipped"),
                 (Unavailable("HTTP 429"), True, "usage limits unknown (HTTP 429)"),
                 ([], True, "no usage limits reported"),
                 ([Limit("Go weekly", 99.0, now + 3600, "opencode-go/")], True,
                  "none of its plan's usage limits are on its model")]
        for reading, ok, text in cases:
            with self.subTest(text=text), mock.patch.object(cli.limits, "read", return_value=reading):
                line = cli._limits_line(cfg, "codex-sol", agent)
                self.assertEqual(line[0], ok)
                self.assertIn(text, line[1])
                self.assertNotIn("other", line[1])  # another model's limit isn't shown
                self.assertEqual(line[2:], () if ok else (True,))  # a warning, not a failure


if __name__ == "__main__":
    unittest.main()
