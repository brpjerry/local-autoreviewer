# SPDX-License-Identifier: GPL-3.0-or-later
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import ROOT  # noqa: F401  (puts src/ on sys.path)
from local_autoreviewer import __main__ as cli
from local_autoreviewer import config, costs, db, stats
from local_autoreviewer.worker import start_of_local_day

NOW = 1_800_000_000
AGENT_TEXT = "You've hit your Fable limit · resets 5pm"  # what an agent said; never published


class StatsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name, "state")
        self.conn = db.connect(self.state / "state.sqlite3")
        self.addCleanup(self.conn.close)
        self.cfg = config.parse({"agents": {"claude": {"model": "opus", "effort": "high"}, "codex-sol": {}},
                                 "service": {"max_reviews_per_day": 40}})

    def job(self, agent="claude", number=1, sha="a", post=True, source="poll", findings=(), duplicates=0,
            model="opus", **fields):
        job_id = db.insert_job(self.conn, repo="o/r", number=number, head_sha=sha * 40, base_ref="main",
                               agent=agent, model=model, source=source, not_before=0, now=NOW - 7200,
                               post=post)
        db.update_job(self.conn, job_id, **fields)
        for position, (kind, severity) in enumerate(findings):
            self.conn.execute("INSERT INTO findings (job_id, kind, position, severity, title, duplicate_of) "
                              "VALUES (?, ?, ?, ?, ?, ?)", (job_id, kind, position, severity, "t",
                                                            1 if position < duplicates else None))
        return job_id

    # Bugs caught: 0, False positives: 0
    def test_outcome_codes(self):
        for status, reason, code in (
                ("skipped", f"Claude Code found a usage limit used up (success: {AGENT_TEXT}); not reviewed", "limit"),
                ("skipped", "Codex's weekly limit 8% left, resets Thu 22:16, under the 10% kept for you "
                            "(min_limit_left); not reviewed", "limit"),
                ("skipped", "PR too large for automated review: 336 files", "too_large"),
                ("skipped", "posting disabled; review saved to /x/review.md", "not_posted"),
                ("cancelled", "with job 279: PR is merged", "merged"), ("cancelled", "PR closed", "closed"),
                ("cancelled", "PR is a draft", "draft"), ("cancelled", "cancelled by hand", "other"),
                ("cancelled", "not waiting 30 min in the foreground; retry: gh said: PR is merged", "other"),
                ("queued", f"retry: usage limit: {AGENT_TEXT}", "retry_limit"),
                ("queued", "retry: timed out after 2400s", "retry"), ("queued", None, None),
                ("posted", "review posted", None), ("failed", "giving up after 3 attempts: boom", None)):
            with self.subTest(reason=reason):
                self.assertEqual(stats.outcome(status, reason), code)

    # Bugs caught: 0, False positives: 0
    def test_the_job_list_carries_no_agent_text(self):
        self.job(status="skipped", reason=f"Claude Code found a usage limit used up ({AGENT_TEXT})",
                 error=AGENT_TEXT, summary="the review's summary", session_id="ses_secret",
                 workdir="/home/u/.local/state/job")
        doc = stats.summary(self.conn, self.cfg, NOW, version="1.0")
        published = json.dumps(doc)
        for text in (AGENT_TEXT, "review's summary", "ses_secret", "/home/u"):
            self.assertNotIn(text, published)
        (job,) = doc["jobs"]
        self.assertEqual((job["status"], job["outcome"]), ("skipped", "limit"))
        self.assertNotIn("reason", job)

    # Bugs caught: 1, False positives: 0
    def test_reviewer_and_repo_statistics(self):
        today, yesterday = start_of_local_day(NOW) + 60, start_of_local_day(NOW) - 60
        usage = json.dumps({"seconds": 100})
        self.job(sha="a", status="posted", started_at=yesterday, posted_at=yesterday, usage_json=usage,
                 findings=[("finding", "major"), ("finding", "minor"), ("nit", None), ("test_gap", None)])
        self.job(sha="b", status="posted", review_kind="followup", started_at=today, posted_at=today,
                 usage_json=json.dumps({"seconds": 300}), findings=[("regression", "minor")])
        self.job(sha="c", status="skipped", handed_to_fallback=1, finished_at=today,
                 reason="Claude Code found a usage limit used up in the last 10 minutes; not reviewed")
        self.job(sha="c", agent="codex", status="posted", started_at=today, posted_at=today,
                 findings=[("finding", "major"), ("finding", "minor")], duplicates=1)  # merged into claude's
        self.job(sha="d", number=2, status="queued", reason="retry: usage limit: busy")
        self.job(sha="e", number=3, status="posted", post=False, source=db.FOREGROUND, started_at=today)  # trial
        self.job(sha="f", agent="codex-terra", status="skipped", post=False)  # unposted, no longer configured
        for github_id, number in ((1, 1), (2, 1), (3, 2)):
            self.conn.execute("INSERT INTO feedback (repo, number, source, github_id, author, created_at, body, "
                              "collected_at) VALUES ('o/r', ?, 'comment', ?, 'me', 0, 'Review feedback', 0)",
                              (number, github_id))
        doc = stats.summary(self.conn, self.cfg, NOW, version="1.0", limit=2)

        # Configured reviewers in config order, then the others that ran a review.
        self.assertEqual([r["agent"] for r in doc["reviewers"]],
                         ["claude", "codex", "opencode", "agy", "codex-sol", "codex-terra"])
        claude, terra = doc["reviewers"][0], doc["reviewers"][-1]
        self.assertEqual((claude["label"], claude["model"], claude["effort"], terra["configured"], terra["model"]),
                         ("Claude Code", "opus", "high", False, None))
        self.assertEqual((claude["jobs"], claude["posted"], claude["full_reviews"], claude["follow_ups"]), (4, 2, 1, 1))
        self.assertEqual((claude["started_today"], claude["posted_today"]), (2, 1))  # the cap counts trials
        self.assertEqual((claude["limit_skips"], claude["handed_to_fallback"], claude["waiting_on_limit"]), (1, 1, 1))
        self.assertEqual(claude["last_limit_skip"], cli.iso(today))
        self.assertEqual(claude["median_seconds"], 200)
        self.assertEqual(claude["findings"],
                         {"blocker": 0, "major": 1, "minor": 2, "nit": 1, "question": 0, "test_gap": 1})
        self.assertEqual(claude["findings_per_full_review"]["minor"], 1)  # the follow-up's regression isn't in it
        self.assertEqual(doc["reviewers"][1]["findings"]["major"], 1)  # each reviewer's own count
        (repo,) = doc["repos"]
        self.assertEqual((repo["findings"]["major"], repo["findings"]["minor"]), (1, 3))  # duplicate counted once
        self.assertEqual(doc["feedback"], {"items": 3, "prs": 2})
        self.assertEqual((repo["prs"], repo["posted"], repo["last_posted"]), (2, 3, cli.iso(today)))
        self.assertEqual(doc["by_status"], {"posted": 4, "queued": 1, "skipped": 2})
        self.assertEqual((doc["daily_cap"], doc["schema_version"]), (40, 1))
        self.assertEqual([j["id"] for j in doc["jobs"]], [7, 6])  # the newest two; statistics cover all
        self.assertEqual([(j["trial"], j["post"]) for j in doc["jobs"]], [(False, False), (True, False)])

    # Bugs caught: 0, False positives: 0
    def test_cost_per_reviewer_and_model_all_time_and_recent(self):
        recent, old = NOW - 10 * 86400, NOW - 40 * 86400

        def reported(usd, **usage):
            return json.dumps({"seconds": 60, "total_cost_usd": usd, "usage": usage})

        self.job(sha="a", status="posted", started_at=old, review_kind="followup", usage_json=reported(0.5))
        self.job(sha="b", status="posted", started_at=recent, review_kind="full",
                 usage_json=reported(1.0, input_tokens=10, cache_read_input_tokens=90, output_tokens=5))
        self.job(sha="c", status="failed", started_at=recent, usage_json=reported(0.25))  # ran: its cost counts
        self.job(sha="d", status="skipped", started_at=recent)  # never ran
        self.job(sha="e", status="posted", started_at=recent, review_kind="full", model="fable",
                 usage_json=reported(3.0))
        self.job(sha="f", status="posted", started_at=recent, review_kind="full", post=False, source=db.FOREGROUND,
                 usage_json=reported(100.0))  # a trial
        codex = {"usage": {"input_tokens": 3_000_000, "cached_input_tokens": 2_000_000, "output_tokens": 100_000}}
        self.job(agent="codex-sol", sha="g", status="posted", started_at=recent, review_kind="full",
                 model="gpt-6.1-sol", usage_json=json.dumps(codex))
        self.job(agent="codex-sol", sha="h", status="posted", started_at=recent, review_kind="full", model="",
                 usage_json=json.dumps(codex))  # codex's default model has no price
        doc = stats.summary(self.conn, self.cfg, NOW, version="1.0")
        reviewers = {r["agent"]: r["cost"] for r in doc["reviewers"]}

        claude = reviewers["claude"]
        self.assertEqual({k: claude["all_time"][k] for k in ("runs", "unpriced_runs", "usd", "estimated",
                                                             "per_full_review", "per_follow_up")},
                         {"runs": 4, "unpriced_runs": 0, "usd": 4.75, "estimated": False,
                          "per_full_review": 2.0, "per_follow_up": 0.5})
        self.assertEqual(claude["all_time"]["tokens"], {"input": 10, "cached": 90, "output": 5})
        self.assertEqual((claude["last_30_days"]["runs"], claude["last_30_days"]["usd"],
                          claude["last_30_days"]["per_follow_up"]), (3, 4.25, None))
        # Newest model first, each with its own figures.
        self.assertEqual([(m["model"], m["all_time"]["runs"], m["all_time"]["usd"]) for m in claude["by_model"]],
                         [("fable", 1, 3.0), ("opus", 3, 1.75)])

        sol = reviewers["codex-sol"]
        price_in, price_cached, price_out = costs.PRICES["gpt-6.1-sol"]
        estimate = round(price_in + 2 * price_cached + 0.1 * price_out, 2)
        self.assertEqual((sol["all_time"]["runs"], sol["all_time"]["unpriced_runs"], sol["all_time"]["usd"],
                          sol["all_time"]["estimated"], sol["all_time"]["per_full_review"]),
                         (2, 1, estimate, True, estimate))
        self.assertEqual([(m["model"], m["all_time"]["unpriced_runs"]) for m in sol["by_model"]],
                         [("", 1), ("gpt-6.1-sol", 0)])
        self.assertEqual(reviewers["opencode"]["all_time"]["runs"], 0)

        # The whole service's cost leaves trials out, as the reviewer figures do.
        self.assertEqual((doc["cost"]["prices_as_of"], doc["cost"]["all_time"]["runs"],
                          doc["cost"]["all_time"]["usd"]), (costs.PRICES_AS_OF, 6, round(4.75 + estimate, 2)))
        by_sha = {j["head_sha"][0]: j for j in doc["jobs"]}
        self.assertEqual((by_sha["g"]["cost_usd"], by_sha["g"]["cost_estimated"], by_sha["g"]["tokens"]),
                         (estimate, True, {"input": 1_000_000, "cached": 2_000_000, "output": 100_000}))
        self.assertEqual((by_sha["d"]["cost_usd"], by_sha["d"]["tokens"]), (None, None))


class StatsCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        (tmp / "config.toml").write_text('[[repo]]\nname = "o/r"\n')
        (tmp / "state").mkdir()
        (tmp / "state/status.json").write_text(json.dumps({"updated": "2027-01-15T08:00:00+00:00"}))
        conn = db.connect(tmp / "state/state.sqlite3")
        for sha in "ab":
            job_id = db.insert_job(conn, repo="o/r", number=7, head_sha=sha * 40, base_ref="main", agent="claude",
                                   model="opus", source="poll", not_before=0, now=NOW)
            db.update_job(conn, job_id, status="posted", reason="review posted", posted_at=NOW,
                          usage_json=json.dumps({"seconds": 0, "total_cost_usd": 0.5, "usage": {
                              "input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 50}}))
        db.insert_job(conn, repo="o/r", number=7, head_sha="c" * 40, base_ref="main", agent="codex-terra",
                      model="", source="poll", not_before=0, now=NOW)
        conn.close()
        env = {"STATE_DIRECTORY": str(tmp / "state"), "LOCAL_AUTOREVIEWER_CONFIG": str(tmp / "config.toml")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(list(argv)), 0)
        return out.getvalue()

    # Bugs caught: 0, False positives: 0
    def test_stats(self):
        doc = json.loads(self.run_cli("stats", "--json", "-n", "1"))
        self.assertEqual((doc["worker_updated"], len(doc["jobs"]), doc["reviewers"][0]["posted"]),
                         ("2027-01-15T08:00:00+00:00", 1, 2))
        text = self.run_cli("stats")
        self.assertIn("Claude Code [claude] (default model)\n", text)  # configured, with the CLI's default
        self.assertIn("Codex terra [codex-terra] (not configured)\n", text)
        self.assertIn("posted 2 (2 full, 0 follow-ups); today ", text)
        self.assertIn("; median 0m00s\n", text)
        self.assertIn("o/r: 1 PRs, 2 posted", text)
        self.assertIn("\ncost: $1.00 (2 runs) all time, $1.00 (2 runs) in the last 30 days\n", text)
        self.assertIn("    cost $1.00 (2 runs) all time, $1.00 (2 runs) in the last 30 days\n"
                      "      opus: 2 runs, avg 1k in (90% cached), 50 out\n"
                      "        $0.50 per full review\n", text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["stats", "--json", "-n", "-1"]), 2)
        self.assertIn("--limit must be 0 or more", err.getvalue())

    # Bugs caught: 0, False positives: 0
    def test_status_all_lists_every_job(self):
        self.assertEqual(self.run_cli("status", "-n", "1").count("o/r#7"), 1)
        self.assertEqual(self.run_cli("status", "--all").count("o/r#7"), 3)


if __name__ == "__main__":
    unittest.main()
