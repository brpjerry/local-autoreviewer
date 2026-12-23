# SPDX-License-Identifier: GPL-3.0-or-later
"""Long-running worker: claims queued jobs, runs up to each agent's max_parallel at once, honours cancels."""

import collections
import fcntl
import json
import logging
import os
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, paths, pipeline
from .config import agent_type

log = logging.getLogger(__name__)
TICK = 2.0
STATUS_EVERY = 10.0


def held_agents(state):
    """Agents the worker must not start new reviews for: the union of live holds. A hold is a file in
    state/holds that its owner keeps locked (tools/live while it deploys); its content names the agents,
    or is "all" (also if empty). A type's name holds all its reviewers: "codex" holds codex-sol too. A
    file whose owner has exited is no longer locked and doesn't count. Owners remove their own files.

    The worker checks holds inside the write transaction that claims a queued review, and an owner
    waiting for the worker to go idle counts running jobs inside a write transaction of its own, after
    taking the hold. So a claim either sees the hold or is counted. Holds don't stop a post retry or the
    post of a review that waited for another (no agent runs, and a retry is safe to repeat), or a
    foreground `review`, which runs in its own process; the idle count includes them only while they run.
    A review's duplicate check runs before its post, while the job still counts as running."""
    held = set()
    for path in (Path(state) / "holds").glob("*.lock"):
        try:
            with open(path) as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:  # its owner holds it
                    held.update(handle.read().split() or ["all"])
        except OSError:
            continue
    return held


def start_of_local_day(now):
    local = datetime.fromtimestamp(now).astimezone()
    return int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


class Worker:
    def __init__(self, make_services, watcher, tick=TICK):
        self.make_services = make_services  # cfg -> pipeline.Services
        self.watcher = watcher
        self.tick = tick
        self.stop = threading.Event()
        self.threads = {}  # job_id -> (thread, CancelToken, agent)
        self.version = paths.read_version()
        self.cap_logged = set()
        self.last_status = 0.0

    def install_signals(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.stop.set())

    # Startup -------------------------------------------------------------------

    def recover(self, svc):
        conn = svc.connect()
        try:
            # Foreground jobs belong to their `review` process; see release_orphaned_foreground().
            for job in conn.execute("SELECT * FROM jobs WHERE status='running' AND source!=?",
                                    (db.FOREGROUND,)).fetchall():
                if job["scope_unit"]:
                    svc.runner.cleanup(job["scope_unit"])
                with db.transaction(conn):
                    db.update_job(conn, job["id"], status="queued", reason="requeued after worker restart",
                                  cancel_requested=0, not_before=svc.now())
                log.info("job %s requeued after restart", job["id"])
        finally:
            conn.close()
        self.run_guarded(svc, self.release_orphaned_foreground)
        # Interrupted posts are finished from the main loop by recover_posts().

    @staticmethod
    def run_guarded(svc, *steps):
        for step in steps:
            try:
                step(svc)
            except Exception:  # housekeeping must never take the worker down
                log.exception("%s failed", getattr(step, "__name__", step))

    def release_orphaned_foreground(self, svc):
        """Clean up after `review` commands that died without finishing their jobs: a queued or
        running job whose lock nobody holds is cancelled and its scope stopped. One caught
        mid-post is finished by recover_posts()."""
        conn = svc.connect()
        try:
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM jobs WHERE source=? AND status IN ('queued','running')", (db.FOREGROUND,))]
            for job_id in ids:
                with pipeline.orphaned_foreground(svc.state, job_id) as orphaned:
                    if not orphaned:
                        continue
                    # abandon() re-reads the job under the lock: the owner may have just finished it.
                    pipeline.abandon(svc, [job_id], "foreground review exited before finishing")
        finally:
            conn.close()

    def recover_posts(self, svc):
        """Finish posts that failed and are due for a retry, or were interrupted by a crash (the
        worker's own, or a dead `review`'s). Each runs in a thread like a job, so a slow GitHub can't
        stall the loop, and occupies its agent's slot."""
        conn = svc.connect()
        try:
            # A job whose review another job's post carries (posted_with) is finished with that post.
            rows = conn.execute("SELECT id, source, agent FROM jobs WHERE status='posting' AND not_before<=?"
                                " AND (posted_with IS NULL OR posted_with=id)", (svc.now(),)).fetchall()
        finally:
            conn.close()
        self._start_posts(svc, rows, self._recover_post, "recover")

    def post_waiting(self, svc):
        """Post finished reviews that waited for the other reviews of their commit, once none of those is
        left to finish or the wait is over (see pipeline.post_waiting). Like post recovery, each runs in a
        thread and occupies its agent's slot."""
        conn = svc.connect()
        try:
            rows = [row for row in conn.execute("SELECT * FROM jobs WHERE status='waiting' ORDER BY id").fetchall()
                    if pipeline.due(conn, svc, row)]
        finally:
            conn.close()
        self._start_posts(svc, rows, self._post_waiting, "post")

    def _start_posts(self, svc, rows, target, name):
        cap = svc.config.service.max_running
        for row in rows:
            if cap and len(self.threads) >= cap:
                return  # the rest stay due for a later tick
            if row["id"] in self.threads:
                continue  # one of our job threads is posting it right now
            if row["source"] == db.FOREGROUND:
                with pipeline.orphaned_foreground(svc.state, row["id"]) as orphaned:
                    if not orphaned:
                        continue  # its `review` is still posting it
            thread = threading.Thread(target=target, args=(svc, row["id"]), name=f"{name}-{row['id']}")
            self.threads[row["id"]] = (thread, pipeline.CancelToken(), row["agent"])
            thread.start()

    def _post_waiting(self, svc, job_id):
        conn = svc.connect()
        try:
            pipeline.post_waiting(conn, svc, job_id)
        except Exception as exc:
            log.exception("job %s: posting a waiting review failed", job_id)
            try:  # once claimed it is posting: a failed attempt, retried like any post
                pipeline.fail_post_attempt(conn, svc, job_id, exc)
            except Exception:
                log.exception("job %s: cannot schedule the retry", job_id)
        finally:
            conn.close()

    def _recover_post(self, svc, job_id):
        conn = svc.connect()
        try:
            job = db.get_job(conn, job_id)
            if job["status"] == "posting":
                pipeline.recover_post(conn, svc, job)
        except Exception as exc:
            log.exception("job %s: post recovery failed", job_id)
            try:  # counts as a failed attempt, so a persistent error ends the job eventually
                pipeline.fail_post_attempt(conn, svc, job_id, exc)
            except Exception:
                log.exception("job %s: cannot schedule the retry", job_id)
        finally:
            conn.close()

    # Main loop ------------------------------------------------------------------

    def run(self):
        svc = self.make_services(self.watcher.get())
        self.recover(svc)
        log.info("worker started (version %s)", self.version)
        while not self.stop.is_set():
            svc = self.make_services(self.watcher.get())
            self.reap()
            self.sync_cancels(svc)
            self.run_guarded(svc, self.release_orphaned_foreground, pipeline.cancel_unconfigured, self.recover_posts,
                             self.post_waiting)
            if self.upgrade_pending():
                if not self.threads:
                    log.info("package version changed to %s; exiting to restart on new code", paths.read_version())
                    break
            elif not svc.config.service.paused:
                self.claim(svc)
            if time.monotonic() - self.last_status > STATUS_EVERY:
                self.write_status(svc)
            self.stop.wait(self.tick)
        self.shutdown()
        self.write_status(self.make_services(self.watcher.get()))
        return 0

    def upgrade_pending(self):
        return self.version != "dev" and paths.read_version() != self.version

    def reap(self):
        for job_id, (thread, _token, _agent) in list(self.threads.items()):
            if not thread.is_alive():
                thread.join()
                del self.threads[job_id]

    def sync_cancels(self, svc):
        if not self.threads:
            return
        conn = svc.connect()
        try:
            ids = list(self.threads)
            rows = conn.execute(
                f"SELECT id, reason FROM jobs WHERE cancel_requested=1 AND id IN ({','.join('?' * len(ids))})",
                ids).fetchall()
        finally:
            conn.close()
        for row in rows:
            self.threads[row["id"]][1].cancel(row["reason"] or "cancelled")

    def _capped(self, conn, svc, agent, day):
        if db.started_since(conn, agent, day) < svc.config.service.max_reviews_per_day:
            return False
        if (agent, day) not in self.cap_logged:
            log.warning("%s: daily cap of %d reviews reached; waiting until tomorrow",
                        agent, svc.config.service.max_reviews_per_day)
            self.cap_logged.add((agent, day))
        return True

    def slots(self, svc):
        """The reviews each agent may still start, {agent: count} for those with room (its max_parallel less the
        jobs it runs, posts included), and how many in all (service.max_running less every job; None: no limit)."""
        running = collections.Counter(agent for (_t, _c, agent) in self.threads.values())
        free = {name: agent.max_parallel - running[name] for name, agent in svc.config.agents.items()
                if agent.max_parallel > running[name]}
        cap = svc.config.service.max_running
        return free, (max(0, cap - len(self.threads)) if cap else None)

    def claim(self, svc):
        free, total = self.slots(svc)
        if not free or total == 0:
            return
        now = svc.now()
        day = start_of_local_day(now)
        conn = svc.connect()
        try:
            # The oldest due review of any reviewer with room first, so under max_running no reviewer starves another.
            while free and total != 0:
                with db.transaction(conn):
                    job = conn.execute(
                        f"SELECT id, agent FROM jobs WHERE status='queued' AND agent IN ({','.join('?' * len(free))})"
                        " AND not_before<=? AND source!=? ORDER BY not_before, id LIMIT 1",
                        (*free, now, db.FOREGROUND)).fetchone()
                    if job is None:
                        break
                    agent = job["agent"]
                    held = held_agents(svc.state)  # under the write lock: see held_agents
                    if {agent, agent_type(agent), "all"} & held or self._capped(conn, svc, agent, day):
                        del free[agent]
                        continue
                    db.update_job(conn, job["id"], status="running", started_at=now, cancel_requested=0)
                self._start(svc, job["id"], agent)
                free[agent] -= 1
                if not free[agent]:
                    del free[agent]
                total = None if total is None else total - 1
            self.stand_in(svc, conn, now, day)
        finally:
            conn.close()

    def _start(self, svc, job_id, agent):
        token = pipeline.CancelToken()
        thread = threading.Thread(target=self._run_job, args=(svc, job_id, token), name=f"job-{job_id}")
        self.threads[job_id] = (thread, token, agent)
        thread.start()

    def stand_in(self, svc, conn, now, day):
        """Hand reviews the smart reviewer queued for a reviewer that runs as many reviews as it may to a free one:
        the best-ranked of the PR's reviewers whose plan is ready (SmartReviewerConfig.stand_in), and if that one
        is held or at its daily cap, the next. The reviewer it was queued for becomes its fallback. Only reviews
        with a fallback are handed over: not ones queued for a reviewer named on purpose (`--agent`), nor ones a
        fallback already took over. Nor is one whose findings are recorded (a post's recovery reruns it), which
        belong to its reviewer; one requeued after it started leaves its earlier run's session and usage behind."""
        free, total = self.slots(svc)
        busy = {agent for (_t, _c, agent) in self.threads.values()} - set(free)
        if not free or not busy or total == 0:
            return
        rows = conn.execute(
            "SELECT jobs.*, prs.body AS pr_body FROM jobs JOIN prs USING (repo, number)"
            " WHERE jobs.status='queued' AND jobs.not_before<=? AND jobs.source!=?"
            " AND jobs.fallback_agent IS NOT NULL AND jobs.review_recorded=0"
            f" AND jobs.agent IN ({','.join('?' * len(busy))}) ORDER BY jobs.not_before, jobs.id",
            (now, db.FOREGROUND, *sorted(busy))).fetchall()
        for row in rows:
            if not free or total == 0:
                return
            repo_cfg = svc.config.repo(row["repo"])
            if repo_cfg is None or repo_cfg.smart_reviewer is None:
                continue
            smart, body = repo_cfg.smart_reviewer, row["pr_body"] or ""
            candidates = smart.stand_ins(body, row["agent"], free)
            if not candidates:
                continue  # don't read limits for nothing
            # Read before the write lock (see smart_headroom); per process, readings are kept for minutes.
            headroom = pipeline.smart_headroom(svc, repo_cfg, now, agents=candidates)
            eligible = set(candidates)
            while (agent := smart.stand_in(body, row["agent"], eligible, headroom)) is not None:
                eligible.remove(agent)
                with db.transaction(conn):
                    held = held_agents(svc.state)  # under the write lock: see held_agents
                    if {agent, agent_type(agent), "all"} & held or self._capped(conn, svc, agent, day):
                        del free[agent]
                        continue  # the next-best, if any
                    job = conn.execute("SELECT * FROM jobs WHERE id=? AND status='queued' AND agent=?",
                                       (row["id"], row["agent"])).fetchone()
                    if job is None:
                        break  # cancelled or superseded meanwhile
                    if any(other["head_sha"] == job["head_sha"] and other["base_ref"] == job["base_ref"]
                           and not db.is_trial(other)
                           for other in db.active_jobs(conn, job["repo"], job["number"], agent)):
                        continue  # it already reviews this commit (asked by name): the next-best, if any
                    db.update_job(conn, job["id"], agent=agent, model=svc.config.agents[agent].model,
                                  fallback_agent=job["agent"], status="running", started_at=now, cancel_requested=0,
                                  session_id=None, scope_unit=None, usage_json=None,
                                  rerun=db.next_rerun(conn, job["repo"], job["number"], job["head_sha"],
                                                      job["base_ref"], agent))
                log.info("job %s: %s is busy; %s takes over %s#%s", job["id"], job["agent"], agent, job["repo"],
                         job["number"])
                self._start(svc, job["id"], agent)
                free[agent] -= 1
                if not free[agent]:
                    del free[agent]
                total = None if total is None else total - 1
                break

    def _run_job(self, svc, job_id, token):
        try:
            pipeline.run_job(svc, job_id, token)
        except Exception:
            log.exception("job %s: unhandled error", job_id)

    def shutdown(self):
        if not self.threads:
            return
        log.info("stopping %d running job(s); they will be requeued", len(self.threads))
        for _thread, token, _agent in self.threads.values():
            token.cancel("shutdown")
        # One deadline for all threads, inside TimeoutStopSec. Best effort: a post recovery can make
        # several gh calls of up to 120 s each, but being killed mid-post is safe, because the next
        # recovery checks for the review's marker.
        deadline = time.monotonic() + 130
        for job_id, (thread, _token, _agent) in list(self.threads.items()):
            thread.join(timeout=max(0, deadline - time.monotonic()))
            if thread.is_alive():
                log.warning("job %s did not stop in time", job_id)

    # Status ---------------------------------------------------------------------

    def write_status(self, svc):
        self.last_status = time.monotonic()
        try:
            write_status(svc, version=self.version)
        except Exception as exc:  # status is informational; never take the worker down
            log.warning("could not write status.json: %s", exc)


def write_status(svc, *, version):
    conn = svc.connect()
    try:
        counts = {row["status"]: row["n"] for row in
                  conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}
        running = [dict(row) for row in conn.execute(
            "SELECT id, repo, number, agent, head_sha, started_at FROM jobs WHERE status IN ('running','posting')")]
        recent = [dict(row) for row in conn.execute(
            "SELECT id, repo, number, agent, head_sha, status, reason, review_url, finished_at FROM jobs "
            "ORDER BY id DESC LIMIT 20")]
        last_poll = db.kv_get(conn, "last_poll")
    finally:
        conn.close()
    for row in running + recent:
        for key in ("started_at", "finished_at"):
            if key in row:
                row[key] = iso(row[key])
    status = {
        "updated": iso(svc.now()), "version": version, "paused": svc.config.service.paused,
        "last_poll": iso(int(last_poll)) if last_poll else None,
        "counts": counts, "running": running, "recent": recent,
    }
    target = svc.state / "status.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(status, indent=2) + "\n")
    os.replace(temp, target)
