# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import contextlib
import fcntl
import io
import unittest
from unittest import mock

from tests.helpers import OWNER, REPO, EnvTestCase, make_config
from local_autoreviewer import __main__ as cli
from local_autoreviewer import config, db, events, limits, pipeline
from local_autoreviewer.agents import make_agent
from local_autoreviewer.limits import Limit
from local_autoreviewer.triggers import poll as poll_mod
from local_autoreviewer.worker import Worker

SMART_RULES = {
    "fallback": "codex",
    "rules": [
        {"match": ["claude", "opus"], "agent": "agy-neon"},
        {"match": ["gemini", "neon"], "agent": "claude"},
        {"match": ["codex", "gpt"], "agent": "claude"},
    ],
}


class FromTagExtractionTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_extract_from_tag_first_non_empty_line_only(self):
        cases = [
            ("From: Gemini 4 Neon\n\nAdds feature.", "Gemini 4 Neon"),
            ("  \n\nFrom: Claude Opus 5.5\nDetails", "Claude Opus 5.5"),
            ("**From:** Gemini 4 Neon (High)\nBody", "Gemini 4 Neon (High)"),
            ("**From: Claude Opus 5.5**\nBody", "Claude Opus 5.5"),
            ("*from:* neon\r\nMore text", "neon"),
            ("`From:` Opus 5.5", "Opus 5.5"),
            ("From: custom_model_v1_", "custom_model_v1_"),  # trailing '_' preserved when there was no opener
            ("From: model" + " " * 2000 + "suffix", "model" + " " * 2000 + "suffix"),  # linear time on padded line
            ("Intro sentence.\nFrom: Gemini 4 Neon", None),  # must be first non-empty line
            ("", None),
            ("   \n  \n", None),
            ("From:   ", None),
            ("No tag here", None),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(config.extract_from_tag(body), expected)

    # Bugs caught: 0, False positives: 1
    def test_choose_reviewer_matching_precedence_and_fallback(self):
        cfg = config.parse({
            "agents": {"agy-neon": {"model": "gemini-4-neon-high"}},
            "defaults": {"smart_reviewer": SMART_RULES},
            "repo": [{"name": REPO}],
        })
        smart = cfg.repo(REPO).smart_reviewer
        self.assertEqual(smart.choose("From: Claude Opus 5.5\nBody")[:2], ("agy-neon", "codex"))
        self.assertEqual(smart.choose("**From:** Gemini 4 Neon (High)\nBody")[:2], ("claude", "codex"))
        self.assertEqual(smart.choose("From: Codex\nBody")[:2], ("claude", "codex"))
        # No rule matches: every reviewer competes; with no limits known, the fallback first.
        self.assertEqual(smart.choose("From: Llama 4\nBody")[:2], ("codex", "agy-neon"))
        self.assertEqual(smart.choose("Human-written PR\nFrom: Neon")[:2], ("codex", "agy-neon"))
        self.assertEqual(smart.choose("")[:2], ("codex", "agy-neon"))

        # A rule that routes directly to the fallback agent does not set a self-fallback.
        same_cfg = config.parse({
            "defaults": {"smart_reviewer": {"fallback": "codex", "rules": [{"match": "custom", "agent": "codex"}]}},
            "repo": [{"name": REPO}],
        })
        self.assertEqual(same_cfg.repo(REPO).smart_reviewer.choose("From: custom")[:2], ("codex", None))

        # Overlapping rules: first matching rule wins.
        overlap_cfg = config.parse({
            "defaults": {"smart_reviewer": {"fallback": "codex", "rules": [
                {"match": "opus", "agent": "agy"},
                {"match": "claude", "agent": "opencode"},
            ]}},
            "repo": [{"name": REPO}],
        })
        self.assertEqual(overlap_cfg.repo(REPO).smart_reviewer.choose("From: Claude Opus 5.5")[:2], ("agy", "codex"))


RANKED_RULES = {
    "fallback": "codex",
    "rules": [
        {"match": ["claude", "opus"], "agents": ["agy-neon", "codex"]},
        {"match": ["gemini", "neon"], "agents": ["claude", "codex"]},
        {"match": ["codex", "gpt"], "agents": ["claude", "agy-neon"]},
    ],
}


class RankedChoiceTests(unittest.TestCase):
    def setUp(self):
        self.smart = config.parse({
            "agents": {"agy-neon": {"model": "gemini-4-neon-high"}},
            "defaults": {"smart_reviewer": RANKED_RULES},
            "repo": [{"name": REPO}],
        }).repo(REPO).smart_reviewer

    # Bugs caught: 0, False positives: 0
    def test_the_reviewer_with_the_most_weekly_room_per_day_wins(self):
        room = {"agy-neon": limits.Headroom(11.0, True, "agy room"), "codex": limits.Headroom(50.0, True, "codex room"),
                "claude": limits.Headroom(30.0, True, "claude room")}
        agent, fallback, why = self.smart.choose("From: Claude Opus 5.5", room)
        self.assertEqual((agent, fallback), ("codex", "agy-neon"))  # never claude for Claude's own PR
        self.assertIn("codex (codex room), agy-neon (agy room) -> codex, then agy-neon", why)
        self.assertEqual(self.smart.choose("From: Gemini 4 Neon", room)[:2], ("codex", "claude"))
        self.assertEqual(self.smart.choose("From: GPT-6.3", room)[:2], ("claude", "agy-neon"))
        # Untagged: every reviewer competes.
        self.assertEqual(self.smart.choose("No tag", room)[:2], ("codex", "claude"))

    # Bugs caught: 0, False positives: 0
    def test_a_short_limit_or_an_unknown_reading_moves_a_reviewer_down(self):
        room = {"agy-neon": limits.Headroom(11.0, True), "codex": limits.Headroom(50.0, False, "5-hour 3% left")}
        self.assertEqual(self.smart.choose("From: Opus", room)[:2], ("agy-neon", "codex"))
        # A reviewer whose limits aren't known (missing, or unreadable) comes after one whose are.
        self.assertEqual(self.smart.choose("From: Opus", {"codex": limits.Headroom(0.5, True)})[:2],
                         ("codex", "agy-neon"))
        self.assertEqual(self.smart.choose("From: Opus", {"codex": limits.Headroom(), "agy-neon":
                                                          limits.Headroom(0.5, True)})[:2], ("agy-neon", "codex"))
        # Nothing known: the rule's order, then the fallback first for an untagged PR.
        self.assertEqual(self.smart.choose("From: GPT")[:2], ("claude", "agy-neon"))
        self.assertEqual(self.smart.choose("")[:2], ("codex", "agy-neon"))
        # When every reviewer is short, the one with the most weekly room still runs (and a used-up limit then
        # hands off or waits, as before).
        short = {"agy-neon": limits.Headroom(5.0, False), "codex": limits.Headroom(20.0, False)}
        self.assertEqual(self.smart.choose("From: Opus", short)[:2], ("codex", "agy-neon"))


    # Bugs caught: 0, False positives: 0
    def test_a_free_ready_reviewer_of_the_pr_stands_in_for_a_busy_one(self):
        room = {"agy-neon": limits.Headroom(11.0, True), "codex": limits.Headroom(50.0, True),
                "claude": limits.Headroom(30.0, True)}
        everyone = ("agy-neon", "codex", "claude")
        self.assertEqual(self.smart.stand_in("From: Claude Opus 5.5", "codex", everyone, room), "agy-neon")
        # Never the PR author's own family, nor the busy reviewer, nor one that isn't free.
        self.assertIsNone(self.smart.stand_in("From: Claude Opus 5.5", "codex", ("claude", "codex"), room))
        self.assertIsNone(self.smart.stand_in("From: Claude Opus 5.5", "agy-neon", ("claude",), room))
        # Not one whose plan isn't ready (a short limit nearly used up); one whose limits aren't known may.
        short = {**room, "agy-neon": limits.Headroom(11.0, False, "5-hour 3% left")}
        self.assertIsNone(self.smart.stand_in("From: Claude Opus 5.5", "codex", everyone, short))
        self.assertEqual(self.smart.stand_in("From: Claude Opus 5.5", "codex", everyone), "agy-neon")
        # Untagged: any free reviewer, the best-ranked first.
        self.assertEqual(self.smart.stand_in("No tag", "codex", everyone, room), "claude")
        self.assertEqual(self.smart.stand_in("No tag", "claude", everyone, room), "codex")

    # Bugs caught: 0, False positives: 0
    def test_only_the_reviewers_of_a_choice_between_several_are_read(self):
        self.assertEqual(self.smart.competing(["From: Opus"]), ("agy-neon", "codex"))
        self.assertEqual(self.smart.competing(["From: Opus", "From: Neon"]), ("agy-neon", "codex", "claude"))
        self.assertEqual(self.smart.competing(["No tag"]), ("codex", "agy-neon", "claude"))
        self.assertEqual(self.smart.competing([]), ())
        single = config.parse({"defaults": {"smart_reviewer": SMART_RULES}, "repo": [{"name": REPO}],
                               "agents": {"agy-neon": {}}}).repo(REPO).smart_reviewer
        self.assertEqual(single.competing(["From: Opus"]), ())  # one reviewer: nothing to rank


class SmartReviewerLifecycleTests(EnvTestCase):
    def make_smart_svc(self, **kwargs):
        further = {"agy-neon": {"model": "gemini-4-neon-high"}, **(kwargs.pop("further", None) or {})}
        service = {"settle": "0s", "bootstrap": "review", **(kwargs.pop("service", None) or {})}
        rules = kwargs.pop("smart_reviewer", SMART_RULES)
        cfg = make_config(self.tmp, smart_reviewer=rules, further=further, service=service, **kwargs)
        return self.services(cfg)

    def jobs(self, svc, *where):
        conn = svc.connect()
        try:
            sql = "SELECT * FROM jobs" + (" WHERE " + where[0] if where else "") + " ORDER BY id"
            return [dict(r) for r in conn.execute(sql, where[1:])]
        finally:
            conn.close()

    # Bugs caught: 0, False positives: 1
    def test_poll_routes_each_pr_to_a_single_different_reviewer(self):
        svc = self.make_smart_svc()
        self.github.set_pr(1, "a" * 40, body="From: Claude Opus 5.5\n\nImplements X.")
        self.github.set_pr(2, "b" * 40, body="**From:** Gemini 4 Neon\n\nImplements Y.")
        self.github.set_pr(3, "c" * 40, body="Manual PR without From tag.")
        results, failures = poll_mod.poll(svc)
        self.assertEqual(failures, 0)
        self.assertEqual(len(results[REPO]), 3)
        by_pr = {j["number"]: (j["agent"], j["fallback_agent"]) for j in self.jobs(svc)}
        self.assertEqual(by_pr, {1: ("agy-neon", "codex"), 2: ("claude", "codex"), 3: ("codex", "agy-neon")})
        self.assertEqual(len(self.jobs(svc)), 3)  # single reviewer per PR

    # Bugs caught: 0, False positives: 1
    def test_poll_picks_by_the_plans_limits_and_reads_them_only_for_a_new_head(self):
        svc = self.make_smart_svc(smart_reviewer=RANKED_RULES)
        now, day = self.clock(), 86400
        week, five = limits.WEEK, 5 * 3600
        codex = make_agent(svc.config.agents["codex"], self.state)
        agy = make_agent(svc.config.agents["agy-neon"], self.state)
        # Codex: half its week left, resetting tomorrow. Gemini: 55% left, but for five more days.
        self.plan_limits[codex.limits_key()] = [Limit("weekly", 50.0, now + day, "", week),
                                                Limit("5-hour", 20.0, now + 3600, "", five)]
        self.plan_limits[agy.limits_key()] = [Limit("weekly (Gemini Models)", 45.0, now + 5 * day, "gemini", week)]
        reads = []
        read = svc.limits
        svc.limits = lambda agent, at: reads.append(agent.limits_key()) or read(agent, at)
        self.github.set_pr(1, "a" * 40, body="From: Claude Opus 5.5\n\nImplements X.")
        poll_mod.poll(svc)
        self.assertEqual([(j["agent"], j["fallback_agent"]) for j in self.jobs(svc)], [("codex", "agy-neon")])
        self.assertEqual(sorted(set(reads)), sorted({"agy", codex.limits_key()}))  # not Claude's, for its own PR

        reads.clear()
        poll_mod.poll(svc)  # nothing new: no reading
        self.assertEqual(reads, [])

        # Codex's 5-hour limit runs low: the next head goes to Gemini, however much week codex has.
        self.plan_limits[codex.limits_key()][1] = Limit("5-hour", 95.0, now + 3600, "", five)
        self.github.set_pr(1, "b" * 40, body="From: Claude Opus 5.5\n\nImplements X.")
        poll_mod.poll(svc)
        self.assertEqual([(j["agent"], j["head_sha"][:1], j["status"]) for j in self.jobs(svc)],
                         [("codex", "a", "superseded"), ("agy-neon", "b", "queued")])
        self.assertEqual(self.jobs(svc)[1]["fallback_agent"], "codex")

    def two_opus_prs_for_codex(self, **kwargs):
        """Two Claude-written PRs, both queued for codex, whose week has the most room per day."""
        svc = self.make_smart_svc(smart_reviewer=RANKED_RULES, **kwargs)
        now, day, week = self.clock(), 86400, limits.WEEK
        self.plan_limits[make_agent(svc.config.agents["codex"], self.state).limits_key()] = [
            Limit("weekly", 50.0, now + day, "", week)]
        self.plan_limits["agy"] = [Limit("weekly (Gemini Models)", 45.0, now + 5 * day, "gemini", week)]
        self.github.set_pr(1, "a" * 40, body="From: Claude Opus 5.5\n\nImplements X.")
        self.github.set_pr(2, "b" * 40, body="From: Claude Opus 5.5\n\nImplements Y.")
        poll_mod.poll(svc)
        self.assertEqual([(j["agent"], j["fallback_agent"]) for j in self.jobs(svc)],
                         [("codex", "agy-neon"), ("codex", "agy-neon")])
        return svc

    def claim(self, svc, worker):
        """What the worker is running after a claim: {PR number: agent}. The reviews themselves don't run, but
        the worker counts them until it reaps them."""
        with mock.patch.object(Worker, "_run_job"):
            worker.claim(svc)
            for thread, _token, _agent in worker.threads.values():
                thread.join(5)
        running = {j["id"]: j["number"] for j in self.jobs(svc, "status='running'")}
        return {running[job_id]: agent for job_id, (_t, _c, agent) in worker.threads.items()}

    # Bugs caught: 0, False positives: 0
    def test_a_review_queued_for_a_busy_reviewer_goes_to_a_free_one(self):
        svc = self.two_opus_prs_for_codex()
        reads, read = [], svc.limits
        svc.limits = lambda agent, at: reads.append(agent.limits_key()) or read(agent, at)
        self.assertEqual(self.claim(svc, Worker(lambda c: svc, None)), {1: "codex", 2: "agy-neon"})  # never claude, for Claude's own PR
        self.assertEqual(reads, ["agy"])  # only the free reviewer's limits
        moved = self.jobs(svc, "number=2")[0]
        self.assertEqual((moved["agent"], moved["model"], moved["fallback_agent"]),
                         ("agy-neon", "gemini-4-neon-high", "codex"))  # a used-up limit hands it back

    # Bugs caught: 0, False positives: 0
    def test_a_held_stand_in_passes_the_review_to_the_next_free_reviewer(self):
        svc = self.make_smart_svc(smart_reviewer=RANKED_RULES)
        self.github.set_pr(1, "a" * 40, body="No tag")
        self.github.set_pr(2, "b" * 40, body="No tag")
        poll_mod.poll(svc)  # untagged, nothing known: the fallback, codex, then agy-neon, then claude
        self.assertEqual([j["agent"] for j in self.jobs(svc)], ["codex", "codex"])
        (self.state / "holds").mkdir()
        with open(self.state / "holds" / "test.lock", "w") as hold:
            fcntl.flock(hold, fcntl.LOCK_EX)
            hold.write("agy-neon")
            hold.flush()
            self.assertEqual(self.claim(svc, Worker(lambda c: svc, None)), {1: "codex", 2: "claude"})

    # Bugs caught: 0, False positives: 0
    def test_a_requeued_review_changes_hands_without_its_earlier_run(self):
        svc = self.two_opus_prs_for_codex()
        conn = svc.connect()
        with db.transaction(conn):  # PR 2 ran on codex before a restart put it back in the queue
            conn.execute("UPDATE jobs SET session_id='codex-session', scope_unit='unit-2', usage_json='{}',"
                         " rerun=0 WHERE number=2")
            # agy-neon reviewed this head before, as when a body edit routed it there and back.
            conn.execute("INSERT INTO jobs (repo, number, head_sha, base_ref, agent, source, status, not_before,"
                         " created_at, rerun) SELECT repo, number, head_sha, base_ref, 'agy-neon', source, 'cancelled',"
                         " not_before, created_at, 0 FROM jobs WHERE number=2")
        conn.close()
        self.assertEqual(self.claim(svc, Worker(lambda c: svc, None)), {1: "codex", 2: "agy-neon"})
        moved = self.jobs(svc, "number=2 AND status='running'")[0]
        self.assertEqual((moved["session_id"], moved["scope_unit"], moved["usage_json"], moved["rerun"]),
                         (None, None, None, 1))

    # Bugs caught: 0, False positives: 0
    def test_a_review_whose_findings_are_recorded_stays_with_its_reviewer(self):
        svc = self.two_opus_prs_for_codex()
        conn = svc.connect()
        with db.transaction(conn):
            conn.execute("UPDATE jobs SET review_recorded=1 WHERE number=2")
        conn.close()
        self.assertEqual(self.claim(svc, Worker(lambda c: svc, None)), {1: "codex"})

    # Bugs caught: 0, False positives: 0
    def test_a_free_reviewer_takes_over_as_many_reviews_as_its_max_parallel(self):
        svc = self.two_opus_prs_for_codex(further={"agy-neon": {"model": "gemini-4-neon-high", "max_parallel": 2}})
        self.github.set_pr(3, "c" * 40, body="From: Claude Opus 5.5\n\nImplements Z.")
        poll_mod.poll(svc)
        self.assertEqual(self.claim(svc, Worker(lambda c: svc, None)), {1: "codex", 2: "agy-neon", 3: "agy-neon"})

    # Bugs caught: 0, False positives: 0
    def test_a_reviewer_already_on_the_commit_does_not_take_it_over_again(self):
        svc = self.two_opus_prs_for_codex(further={"agy-neon": {"model": "gemini-4-neon-high", "max_parallel": 2}})
        conn = svc.connect()
        with db.transaction(conn):  # agy-neon asked for PR 2 by name, too
            events.ingest(conn, svc.config, events.PrEvent(
                repo=REPO, number=2, action="opened", head_sha="b" * 40, base_ref="main", is_draft=False,
                author=OWNER, source="manual", agents=("agy-neon",)), now=self.clock(), token_owner=OWNER)
        conn.close()
        self.claim(svc, Worker(lambda c: svc, None))
        self.assertEqual(sorted((j["number"], j["agent"], j["status"]) for j in self.jobs(svc)),
                         [(1, "codex", "running"), (2, "agy-neon", "running"), (2, "codex", "queued")])

    # Bugs caught: 0, False positives: 0
    def test_a_review_stays_queued_when_no_free_reviewer_is_ready_or_it_was_asked_of_one(self):
        svc = self.two_opus_prs_for_codex()
        now = self.clock()
        self.plan_limits["agy"].append(Limit("5-hour", 97.0, now + 3600, "gemini", 5 * 3600))
        worker = Worker(lambda c: svc, None)
        self.assertEqual(self.claim(svc, worker), {1: "codex"})
        self.assertEqual([(j["number"], j["agent"], j["status"]) for j in self.jobs(svc, "status='queued'")],
                         [(2, "codex", "queued")])

        # A review asked of one reviewer by name (`enqueue --agent`) waits for it, however free the others are.
        self.plan_limits["agy"].pop()
        conn = svc.connect()
        with db.transaction(conn):
            conn.execute("UPDATE jobs SET status='cancelled' WHERE number=2")
            events.ingest(conn, svc.config, events.PrEvent(
                repo=REPO, number=2, action="opened", head_sha="b" * 40, base_ref="main", is_draft=False,
                author=OWNER, source="manual", agents=("codex",)), now=now, token_owner=OWNER)
        conn.close()
        self.assertEqual(self.claim(svc, worker), {1: "codex"})  # codex still reviews PR 1
        self.assertEqual([(j["agent"], j["fallback_agent"]) for j in self.jobs(svc, "status='queued'")],
                         [("codex", None)])

    # Bugs caught: 0, False positives: 0
    def test_body_edit_before_push_supersedes_previous_different_agent(self):
        svc = self.make_smart_svc()
        self.github.set_pr(1, "a" * 40, body="No tag yet")
        poll_mod.poll(svc)
        first = self.jobs(svc)
        self.assertEqual([(j["agent"], j["status"]) for j in first], [("codex", "queued")])

        # Author adds From: Neon and pushes a new commit: old codex job must be superseded.
        self.github.set_pr(1, "b" * 40, body="From: Gemini 4 Neon\n\nUpdated.")
        poll_mod.poll(svc)
        rows = self.jobs(svc)
        self.assertEqual([(j["agent"], j["head_sha"][:1], j["status"]) for j in rows],
                         [("codex", "a", "superseded"), ("claude", "b", "queued")])

    # Bugs caught: 0, False positives: 0
    def test_preflight_plan_limit_skip_queues_fallback_and_dedupes(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)
        (primary,) = self.jobs(svc)
        self.assertEqual((primary["agent"], primary["fallback_agent"]), ("claude", "codex"))

        # Claude's plan limit is below min_limit_left (10%).
        claude = make_agent(svc.config.agents["claude"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 95.0, self.clock() + 3600)]
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, primary["id"], status="running", started_at=self.clock())
        conn.close()

        status = pipeline.run_job(svc, primary["id"], pipeline.CancelToken())
        self.assertEqual(status, "skipped")
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 2)
        skipped, fb = rows
        self.assertIn(f"falling back to codex (job {fb['id']})", skipped["reason"])
        self.assertIsNone(skipped["started_at"])  # didn't count towards Claude's daily cap
        self.assertEqual((fb["agent"], fb["status"], fb["fallback_agent"], fb["source"]),
                         ("codex", "queued", None, "poll"))

        # Run the fallback job; it posts the review.
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, fb["id"], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, fb["id"], pipeline.CancelToken()), "posted")
        self.assertEqual(len(self.github.posted), 1)
        self.assertIn("Automated review · Codex", self.github.posted[0]["body"])

        # Re-enqueuing the same commit without --force must NOT re-queue claude now that codex reviewed it.
        event = events.PrEvent(repo=REPO, number=1, action="opened", head_sha=head, base_ref="main",
                               is_draft=False, author=OWNER, source="manual", pr_body="From: Gemini 4 Neon")
        conn = svc.connect()
        with db.transaction(conn):
            created = events.ingest(conn, svc.config, event, now=self.clock(), token_owner=OWNER)
        conn.close()
        self.assertEqual(created, [])

    # Bugs caught: 0, False positives: 0
    def test_runtime_usage_limit_triggers_fallback_and_fallback_limit_does_not_loop(self):
        svc = self.make_smart_svc(agy="ratelimit")
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Claude Opus 5.5\n\nChange.")
        poll_mod.poll(svc)
        (primary,) = self.jobs(svc)
        self.assertEqual((primary["agent"], primary["fallback_agent"]), ("agy-neon", "codex"))

        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, primary["id"], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, primary["id"], pipeline.CancelToken()), "skipped")
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 2)
        fb = rows[1]
        self.assertEqual((fb["agent"], fb["status"], fb["fallback_agent"]), ("codex", "queued", None))

        # Now codex ALSO hits a plan limit: must end skipped without creating a third job.
        codex = make_agent(svc.config.agents["codex"], self.state)
        self.plan_limits[codex.limits_key()] = [Limit("weekly", 99.0, self.clock() + 3600)]
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, fb["id"], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, fb["id"], pipeline.CancelToken()), "skipped")
        self.assertEqual(len(self.jobs(svc)), 2)

    # Bugs caught: 0, False positives: 0
    def test_without_a_reserve_a_used_up_limit_still_hands_off_to_the_fallback(self):
        """min_limit_left = 0 keeps no reserve, but a reviewer whose plan is used up still hands off, and its
        next reviews hand off without starting. The fallback has nothing to hand off to, so it waits."""
        svc = self.make_smart_svc(claude="ratelimit", codex="ratelimit", service={"min_limit_left": 0})
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)

        def run(job_id):
            conn = svc.connect()
            with db.transaction(conn):
                db.update_job(conn, job_id, status="running", started_at=self.clock())
            conn.close()
            return pipeline.run_job(svc, job_id, pipeline.CancelToken())

        (primary,) = self.jobs(svc)
        self.assertEqual(run(primary["id"]), "skipped")
        _, fb = self.jobs(svc)
        self.assertEqual((fb["agent"], fb["status"]), ("codex", "queued"))
        self.assertEqual(len(self.agent_log("claude")), 1)

        # Codex is out too, and has no fallback: deferred, not skipped, so it is reviewed once the plan resets.
        self.assertEqual(run(fb["id"]), "queued")
        fb = self.jobs(svc)[1]
        self.assertEqual((fb["attempts"], fb["not_before"]), (0, self.clock() + pipeline.RATE_LIMIT_BACKOFF))
        self.assertEqual(len(self.jobs(svc)), 2)

        # Another PR for Claude within 10 minutes hands off without starting Claude.
        head2 = self.remote.open_pr(2, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v3\n"})
        self.github.set_pr(2, head2, body="From: GPT-6.2\n\nChange.")
        poll_mod.poll(svc)
        (second,) = self.jobs(svc, "number=? AND agent='claude'", 2)
        self.assertEqual(run(second["id"]), "skipped")
        self.assertIn("in the last 10 minutes", self.jobs(svc, "id=?", second["id"])[0]["reason"])
        self.assertEqual(len(self.agent_log("claude")), 1)
        self.assertEqual([j["agent"] for j in self.jobs(svc, "number=?", 2)], ["claude", "codex"])

    # Bugs caught: 0, False positives: 0
    def test_enqueue_and_review_rank_by_the_plans_limits(self):
        svc = self.make_smart_svc(smart_reviewer=RANKED_RULES)
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        now, week = self.clock(), limits.WEEK
        claude = make_agent(svc.config.agents["claude"], self.state)
        codex = make_agent(svc.config.agents["codex"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 90.0, now + 5 * 86400, "", week)]
        self.plan_limits[codex.limits_key()] = [Limit("weekly", 10.0, now + 5 * 86400, "", week)]
        with mock.patch.object(cli, "load_config", return_value=svc.config), \
                mock.patch.object(cli, "build_services", return_value=svc), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_enqueue(argparse.Namespace(ref=f"{REPO}#1", agent=None, force=False)), 0)
            self.assertEqual([(j["agent"], j["fallback_agent"]) for j in self.jobs(svc)], [("codex", "claude")])
            cli.cmd_review(argparse.Namespace(ref=f"{REPO}#1", agent=None, post=False))
        self.assertEqual((self.jobs(svc)[-1]["agent"], self.jobs(svc)[-1]["source"]), ("codex", db.FOREGROUND))

    # Bugs caught: 0, False positives: 0
    def test_enqueue_and_review_use_smart_choice_and_respect_explicit_agent_override(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")

        # 1. `enqueue` without --agent picks claude with fallback codex.
        out = io.StringIO()
        with mock.patch.object(cli, "load_config", return_value=svc.config), \
                mock.patch.object(cli, "build_services", return_value=svc), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_enqueue(argparse.Namespace(ref=f"{REPO}#1", agent=None, force=False)), 0)
        rows = self.jobs(svc)
        self.assertEqual([(j["agent"], j["fallback_agent"]) for j in rows], [("claude", "codex")])

        # 2. `enqueue --agent agy-neon --force` overrides smart choice and sets no fallback.
        with mock.patch.object(cli, "load_config", return_value=svc.config), \
                mock.patch.object(cli, "build_services", return_value=svc), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_enqueue(argparse.Namespace(ref=f"{REPO}#1", agent=["agy-neon"], force=True)), 0)
        rows = self.jobs(svc)
        self.assertEqual((rows[-1]["agent"], rows[-1]["fallback_agent"]), ("agy-neon", None))

        # Explicit --agent hitting plan limits must NOT fall back.
        claude = make_agent(svc.config.agents["claude"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 95.0, self.clock() + 3600)]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "load_config", return_value=svc.config), \
                mock.patch.object(cli, "build_services", return_value=svc), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.cmd_review(argparse.Namespace(ref=f"{REPO}#1", agent=["claude"], post=False))
        self.assertEqual(rc, 0)
        self.assertNotIn("falling back", err.getvalue())
        self.assertEqual(self.agent_log("codex"), [])

        # 3. `review` without --agent chooses claude, hits plan limit, and automatically falls back to codex.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "load_config", return_value=svc.config), \
                mock.patch.object(cli, "build_services", return_value=svc), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.cmd_review(argparse.Namespace(ref=f"{REPO}#1", agent=None, post=False))
        self.assertEqual(rc, 0)
        self.assertIn("falling back to codex", err.getvalue())
        self.assertEqual(len(self.agent_log("codex")), 1)
        self.assertIn("[codex]: skipped — posting disabled", out.getvalue())

    # Bugs caught: 0, False positives: 0
    def test_requeue_for_service_preserves_smart_fallback(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")

        # Foreground review --post starts first, then poll records the event and skips because FG job covers head.
        conn = svc.connect()
        with db.transaction(conn):
            fg_id = db.insert_job(conn, repo=REPO, number=1, head_sha=head, base_ref="main", agent="claude",
                                  model="opus", source=db.FOREGROUND, not_before=self.clock(), now=self.clock(),
                                  post=True, fallback_agent="codex")
            db.update_job(conn, fg_id, status="running", started_at=self.clock())
        conn.close()
        poll_mod.poll(svc)
        self.assertEqual(len(self.jobs(svc)), 1)

        # Foreground job is abandoned: service requeues claude with fallback_agent="codex" preserved.
        pipeline.abandon(svc, [fg_id], "interrupted")
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[1]["agent"], rows[1]["status"], rows[1]["source"], rows[1]["fallback_agent"]),
                         ("claude", "queued", "poll", "codex"))

    # Bugs caught: 0, False positives: 0
    def test_force_rerun_while_fallback_active_and_after_failed_fallback(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)
        (primary,) = self.jobs(svc)

        # Primary hits plan limit -> fallback codex is queued.
        claude = make_agent(svc.config.agents["claude"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 95.0, self.clock() + 3600)]
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, primary["id"], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, primary["id"], pipeline.CancelToken()), "skipped")
        self.assertEqual(len(self.jobs(svc)), 2)

        # While fallback codex is still active (queued), `enqueue --force` must NOT start a second review.
        force_event = events.PrEvent(repo=REPO, number=1, action="opened", head_sha=head, base_ref="main",
                                     is_draft=False, author=OWNER, source="manual", force=True,
                                     pr_body="From: Gemini 4 Neon")
        conn = svc.connect()
        with db.transaction(conn):
            self.assertEqual(events.ingest(conn, svc.config, force_event, now=self.clock(), token_owner=OWNER), [])
            # Simulate the earlier fallback failing/skipping terminally.
            db.update_job(conn, self.jobs(svc)[1]["id"], status="failed", reason="transient failure")
            created = events.ingest(conn, svc.config, force_event, now=self.clock(), token_owner=OWNER)
        conn.close()
        self.assertEqual(len(created), 1)

        # Running the forced primary while Claude is still over quota must queue a NEW codex fallback.
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, created[0], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, created[0], pipeline.CancelToken()), "skipped")
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[-1]["agent"], rows[-1]["status"], rows[-1]["rerun"]), ("codex", "queued", 1))

    # Bugs caught: 0, False positives: 0
    def test_cancelled_explicit_override_restores_pollers_smart_choice_and_fallback(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")

        # Explicit foreground `--agent opencode` (not in smart_reviewer.all_agents!) suppresses the poll.
        conn = svc.connect()
        with db.transaction(conn):
            fg_id = db.insert_job(conn, repo=REPO, number=1, head_sha=head, base_ref="main", agent="opencode",
                                  model="", source=db.FOREGROUND, not_before=self.clock(), now=self.clock(),
                                  post=True, fallback_agent=None)
            db.update_job(conn, fg_id, status="running", started_at=self.clock())
        conn.close()
        poll_mod.poll(svc)
        self.assertEqual(len(self.jobs(svc)), 1)

        # Abandoning the explicit opencode job hands back the poller's smart-selected claude + fallback codex!
        pipeline.abandon(svc, [fg_id], "interrupted")
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[1]["agent"], rows[1]["status"], rows[1]["source"], rows[1]["fallback_agent"]),
                         ("claude", "queued", "poll", "codex"))

        # A later cancelled job must NOT hide that active claude job during smart dedup.
        conn = svc.connect()
        with db.transaction(conn):
            later_cancelled = db.insert_job(conn, repo=REPO, number=1, head_sha=head, base_ref="main",
                                            agent="opencode", model="", source="manual", not_before=self.clock(),
                                            now=self.clock(), post=True, rerun=1)
            db.update_job(conn, later_cancelled, status="cancelled", reason="cancelled")
            event = events.PrEvent(repo=REPO, number=1, action="opened", head_sha=head, base_ref="main",
                                   is_draft=False, author=OWNER, source="manual", pr_body="From: Gemini 4 Neon")
            self.assertEqual(events.ingest(conn, svc.config, event, now=self.clock(), token_owner=OWNER), [])
        conn.close()

    # Bugs caught: 0, False positives: 0
    def test_foreground_fallback_is_created_and_locked_atomically_on_limit_skip(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        conn = svc.connect()
        with db.transaction(conn):
            fg_id = db.insert_job(conn, repo=REPO, number=1, head_sha=head, base_ref="main", agent="claude",
                                  model="opus", source=db.FOREGROUND, not_before=self.clock(), now=self.clock(),
                                  post=True, fallback_agent="codex")
            db.update_job(conn, fg_id, status="running", started_at=self.clock())
        conn.close()
        claude = make_agent(svc.config.agents["claude"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 95.0, self.clock() + 3600)]
        created = []

        def on_fallback(fb_id, fallback, lock_handle):
            created.append((fb_id, fallback, lock_handle))
            # While lock_handle is held, orphaned_foreground sees it as owned (False).
            with pipeline.orphaned_foreground(self.state, fb_id) as orphaned:
                self.assertFalse(orphaned)

        try:
            self.assertEqual(pipeline.run_foreground(svc, fg_id, on_fallback=on_fallback), "skipped")
            self.assertEqual(len(created), 1)
            fb_id, fallback, lock_handle = created[0]
            self.assertEqual(fallback, "codex")
            rows = self.jobs(svc)
            self.assertEqual(len(rows), 2)
            self.assertIn(f"falling back to codex (job {fb_id})", rows[0]["reason"])
            self.assertEqual((rows[1]["id"], rows[1]["agent"], rows[1]["status"], rows[1]["fallback_agent"]),
                             (fb_id, "codex", "running", None))
            self.assertEqual(rows[0]["handed_to_fallback"], 1)

            # A poll defers to the active foreground fallback; if the fallback is then abandoned,
            # the skipped primary (handed_to_fallback=1) must NOT stop requeue_for_service!
            poll_mod.poll(svc)
            pipeline.abandon(svc, [fb_id], "interrupted")
            rows = self.jobs(svc)
            self.assertEqual(len(rows), 3)
            self.assertEqual((rows[2]["agent"], rows[2]["status"], rows[2]["source"], rows[2]["fallback_agent"]),
                             ("claude", "queued", "poll", "codex"))
        finally:
            for fb_id, _fallback, lock_handle in created:
                pipeline.release_foreground_lock(self.state, fb_id, lock_handle)

    # Bugs caught: 0, False positives: 0
    def test_foreground_without_a_reserve_hands_off_only_when_review_takes_the_fallback(self):
        """`review` hands a used-up limit to the fallback only when it runs the fallback too (on_fallback);
        otherwise it cancels rather than wait, as it did before."""
        svc = self.make_smart_svc(claude="ratelimit", service={"min_limit_left": 0})
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")

        def foreground_job():
            conn = svc.connect()
            with db.transaction(conn):
                job_id = db.insert_job(conn, repo=REPO, number=1, head_sha=head, base_ref="main", agent="claude",
                                       model="opus", source=db.FOREGROUND, not_before=self.clock(),
                                       now=self.clock(), post=True, rerun=len(self.jobs(svc)),
                                       fallback_agent="codex")
                db.update_job(conn, job_id, status="running", started_at=self.clock())
            conn.close()
            return job_id

        self.assertEqual(pipeline.run_foreground(svc, foreground_job(), sleep=self.fail), "cancelled")
        self.assertEqual([j["agent"] for j in self.jobs(svc)], ["claude"])

        created = []
        try:
            self.assertEqual(pipeline.run_foreground(svc, foreground_job(), sleep=self.fail,
                                                     on_fallback=lambda *fb: created.append(fb)), "skipped")
            self.assertEqual([fallback for _id, fallback, _lock in created], ["codex"])
        finally:
            for fb_id, _fallback, lock_handle in created:
                pipeline.release_foreground_lock(self.state, fb_id, lock_handle)

    # Bugs caught: 0, False positives: 0
    def test_cancelled_fallback_allows_reopen_review_on_same_head(self):
        svc = self.make_smart_svc()
        head = self.remote.open_pr(1, {"src/calc.py": "def divide(a, b):\n    return a / b\n# v2\n"})
        self.github.set_pr(1, head, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)
        (primary,) = self.jobs(svc)

        claude = make_agent(svc.config.agents["claude"], self.state)
        self.plan_limits[claude.limits_key()] = [Limit("weekly", 95.0, self.clock() + 3600)]
        conn = svc.connect()
        with db.transaction(conn):
            db.update_job(conn, primary["id"], status="running", started_at=self.clock())
        conn.close()
        self.assertEqual(pipeline.run_job(svc, primary["id"], pipeline.CancelToken()), "skipped")
        self.assertEqual(self.jobs(svc)[0]["handed_to_fallback"], 1)

        # PR converts to draft (cancelling queued fallback codex), then becomes ready_for_review on the same head.
        self.github.set_pr(1, head, draft=True, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)
        self.assertEqual(self.jobs(svc)[1]["status"], "cancelled")
        self.github.set_pr(1, head, draft=False, body="From: Gemini 4 Neon\n\nChange.")
        poll_mod.poll(svc)
        rows = self.jobs(svc)
        self.assertEqual(len(rows), 3)
        self.assertEqual((rows[2]["agent"], rows[2]["status"], rows[2]["fallback_agent"]),
                         ("claude", "queued", "codex"))

    # Bugs caught: 0, False positives: 0
    def test_static_repo_poll_does_not_request_pr_bodies(self):
        cfg = make_config(self.tmp, agents=("claude", "codex"), service={"bootstrap": "review"})
        svc = self.services(cfg)
        self.github.set_pr(1, "a" * 40, body="From: Gemini 4 Neon")
        seen = []
        orig = self.github.list_open_prs

        def spy(repo, limit=500, *, include_body=False):
            seen.append(include_body)
            return orig(repo, limit=limit, include_body=include_body)

        self.github.list_open_prs = spy
        poll_mod.poll(svc)
        self.assertEqual(seen, [False])

    # Bugs caught: 0, False positives: 0
    def test_config_check_displays_smart_reviewer(self):
        svc = self.make_smart_svc()
        out = io.StringIO()
        with mock.patch.object(cli, "load_config", return_value=svc.config), contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_config_check(argparse.Namespace()), 0)
        self.assertIn("smart_reviewer=fallback:codex (3 rules)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
