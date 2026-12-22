# SPDX-License-Identifier: GPL-3.0-or-later
"""Normalized PR events and the single policy path that turns them into jobs."""

import logging
from dataclasses import dataclass

from . import db
from .config import TOKEN_OWNER

log = logging.getLogger(__name__)

REVIEW_ACTIONS = ("opened", "synchronize", "reopened", "ready_for_review", "retargeted")
STOP_ACTIONS = ("closed", "converted_to_draft")


@dataclass(frozen=True)
class PrEvent:
    repo: str
    number: int
    action: str
    head_sha: str
    base_ref: str
    is_draft: bool
    author: str
    source: str  # poll | webhook | manual
    delivery_id: str = None
    head_changed_at: int = None
    force: bool = False           # manual only: review again even if this head was reviewed
    agents: tuple = None          # manual only: subset of the repo's agents
    pr_body: str = ""             # PR description (for smart reviewer choice)


def author_allowed(repo_cfg, author, token_owner):
    allowed = {token_owner.lower() if a == TOKEN_OWNER and token_owner else a for a in repo_cfg.authors}
    return author.lower() in allowed


def record(conn, event, now):
    """Store the raw event; return False for a duplicate webhook delivery."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO events (source, delivery_id, repo, number, action, head_sha, received_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event.source, event.delivery_id, event.repo, event.number, event.action, event.head_sha, now))
    return bool(cursor.rowcount)


def stop_jobs(conn, repo, number, status, reason, *, now, agent=None, keep=None):
    """Supersede/cancel active jobs. Queued ones, and finished reviews still waiting to be posted, end
    now; running and posting ones get a cancel request."""
    stopped = []
    for job in db.active_jobs(conn, repo, number, agent):
        if keep and keep(job):
            continue
        if job["status"] in ("queued", "waiting"):
            db.update_job(conn, job["id"], status=status, reason=reason, finished_at=now)
        else:
            db.update_job(conn, job["id"], cancel_requested=1, reason=reason)
        stopped.append(job["id"])
    return stopped


def requeue_for_service(conn, cfg, job, *, now, token_owner, headroom=None):
    """Queue the review the poller would have queued for a cancelled `review --post` job's head:
    while that job was active it counted as the head's review, so a poll that saw the head skipped
    it. Only when a poll has recorded a review event for the head (a baselined PR has none), only
    under the poller's rules, and only if no other job already covers the head: another active
    `review --post` takes over the obligation, and is handed back in turn if it is cancelled too.
    Nothing else is superseded. Returns the new job id or None."""
    repo_cfg = cfg.repo(job["repo"])
    row = conn.execute("SELECT * FROM prs WHERE repo=? AND number=? AND state='open'",
                       (job["repo"], job["number"])).fetchone()
    if (repo_cfg is None or row is None or row["is_draft"]
            or (row["head_sha"], row["base_ref"]) != (job["head_sha"], job["base_ref"])
            or not author_allowed(repo_cfg, row["author"], token_owner)):
        return None
    if repo_cfg.smart_reviewer is not None:
        # Any non-trial foreground review (even an explicit --agent override) could have suppressed the poll's
        # smart choice; hand back the poller's own smart-selected agent and fallback unless another job covers it.
        covered = conn.execute(
            "SELECT 1 FROM jobs WHERE repo=? AND number=? AND head_sha=? AND base_ref=? AND id!=?"
            f" AND NOT {db.TRIAL_SQL} AND handed_to_fallback=0 AND status NOT IN ('cancelled', 'superseded')",
            (job["repo"], job["number"], job["head_sha"], job["base_ref"], job["id"], db.FOREGROUND)).fetchone()
        agent, fallback, _why = repo_cfg.smart_reviewer.choose(row["body"] or "", headroom)
    else:
        if job["agent"] not in repo_cfg.agents:
            return None
        covered = conn.execute(
            "SELECT 1 FROM jobs WHERE repo=? AND number=? AND head_sha=? AND base_ref=? AND agent=? AND id!=?"
            f" AND NOT {db.TRIAL_SQL} AND status NOT IN ('cancelled', 'superseded')",
            (job["repo"], job["number"], job["head_sha"], job["base_ref"], job["agent"], job["id"],
             db.FOREGROUND)).fetchone()
        agent, fallback = job["agent"], None
    if covered:
        return None
    skipped_by_poll = conn.execute(
        f"SELECT 1 FROM events WHERE source='poll' AND repo=? AND number=? AND head_sha=?"
        f" AND action IN ({','.join('?' * len(REVIEW_ACTIONS))})",
        (job["repo"], job["number"], job["head_sha"], *REVIEW_ACTIONS)).fetchone()
    if not skipped_by_poll:
        return None  # the poll that sees this head next will review it, or it was only baselined
    job_id = db.insert_job(
        conn, repo=job["repo"], number=job["number"], head_sha=job["head_sha"], base_ref=job["base_ref"],
        agent=agent, model=cfg.agents[agent].model, source="poll",
        not_before=max(now, row["head_changed_at"] + cfg.service.settle), now=now, post=repo_cfg.post,
        rerun=db.next_rerun(conn, job["repo"], job["number"], job["head_sha"], job["base_ref"], agent),
        fallback_agent=fallback)
    if job_id:
        log.info("queued job %s: %s#%s @%s %s (in place of cancelled job %s)", job_id, job["repo"], job["number"],
                 job["head_sha"][:12], agent, job["id"])
    return job_id


def ingest(conn, cfg, event, *, now, token_owner, headroom=None):
    """Apply policy to one event inside the caller's transaction. Returns new job ids. headroom: what each smart
    reviewer's plan leaves (pipeline.smart_headroom), read before the transaction."""
    repo_cfg = cfg.repo(event.repo)
    if repo_cfg is None:
        log.debug("ignoring %s#%s: repo not configured", event.repo, event.number)
        return []
    repo = repo_cfg.name

    if event.action in STOP_ACTIONS or (event.is_draft and event.source != "manual"):
        reason = "PR closed" if event.action == "closed" else "PR is a draft"

        def requested_for_this_target(job):
            # `enqueue` and `review` may review a draft on purpose; a close, a new head or a new base stops them.
            return (event.action != "closed" and job["source"] in ("manual", db.FOREGROUND)
                    and job["head_sha"] == event.head_sha and job["base_ref"] == event.base_ref)

        stopped = stop_jobs(conn, repo, event.number, "cancelled", reason, now=now,
                            keep=requested_for_this_target)
        if stopped:
            log.info("%s#%s %s: cancelled jobs %s", repo, event.number, event.action, stopped)
        return []
    if event.action not in REVIEW_ACTIONS:
        return []
    if event.source != "manual" and not author_allowed(repo_cfg, event.author, token_owner):
        log.info("ignoring %s#%s by %s: author not in allowlist", repo, event.number, event.author)
        return []

    smart = event.agents is None and repo_cfg.smart_reviewer is not None
    if smart:
        chosen, fallback, why = repo_cfg.smart_reviewer.choose(event.pr_body, headroom)
        log.info("%s#%s: smart reviewer (%s)", repo, event.number, why)
        agents = (chosen,)
    else:
        agents = event.agents or repo_cfg.agents
        fallback = None
    changed_at = event.head_changed_at if event.head_changed_at is not None else now
    not_before = now if event.source == "manual" else changed_at + cfg.service.settle

    def same_target(job):
        return job["head_sha"] == event.head_sha and job["base_ref"] == event.base_ref

    created = []
    if smart:
        # In smart mode, the chosen reviewer can change between pushes (e.g. PR body edited),
        # so supersede active jobs for older heads/bases regardless of which agent was queued before.
        superseded = stop_jobs(conn, repo, event.number, "superseded",
                               f"superseded by {event.head_sha[:12]}", now=now, keep=same_target)
        if superseded:
            log.info("%s#%s: superseded jobs %s", repo, event.number, superseded)
    for agent in agents:
        if not smart:
            superseded = stop_jobs(conn, repo, event.number, "superseded",
                                   f"superseded by {event.head_sha[:12]}", now=now, agent=agent,
                                   keep=same_target)
            if superseded:
                log.info("%s#%s %s: superseded jobs %s", repo, event.number, agent, superseded)
        rerun = 0
        if event.force:
            if any(same_target(job) and not db.is_trial(job)
                   for job in db.active_jobs(conn, repo, event.number, None if smart else agent)):
                continue  # already in flight for this exact head
            rerun = db.next_rerun(conn, repo, event.number, event.head_sha, event.base_ref, agent)
        else:
            # Dedupe on the head, but a head whose review was cancelled or superseded
            # (closed then reopened, or force-pushed back) gets reviewed again.
            # A no-post `review` trial doesn't count; a foreground `review --post` does.
            # In smart mode, any non-cancelled/non-superseded job covering this head counts (so a newer
            # cancelled job cannot hide an older active/posted review or fallback).
            if smart:
                covered = conn.execute(
                    "SELECT 1 FROM jobs WHERE repo=? AND number=? AND head_sha=? AND base_ref=?"
                    f" AND NOT {db.TRIAL_SQL} AND handed_to_fallback=0 AND status NOT IN ('cancelled', 'superseded')"
                    " LIMIT 1",
                    (repo, event.number, event.head_sha, event.base_ref, db.FOREGROUND)).fetchone()
                if covered is not None:
                    continue
            else:
                latest = conn.execute(
                    "SELECT status, rerun FROM jobs WHERE repo=? AND number=? AND head_sha=? AND base_ref=? AND agent=?"
                    f" AND NOT {db.TRIAL_SQL} ORDER BY rerun DESC LIMIT 1",
                    (repo, event.number, event.head_sha, event.base_ref, agent, db.FOREGROUND)).fetchone()
                if latest is not None and latest["status"] not in ("cancelled", "superseded"):
                    continue  # already reviewed, or in flight
            rerun = db.next_rerun(conn, repo, event.number, event.head_sha, event.base_ref, agent)
        job_id = db.insert_job(
            conn, repo=repo, number=event.number, head_sha=event.head_sha, base_ref=event.base_ref,
            agent=agent, model=cfg.agents[agent].model, source=event.source, not_before=not_before,
            now=now, post=repo_cfg.post, rerun=rerun, fallback_agent=fallback)
        if job_id:
            created.append(job_id)
            log.info("queued job %s: %s#%s @%s %s (%s)", job_id, repo, event.number,
                     event.head_sha[:12], agent, event.action)
    return created
