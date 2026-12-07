# SPDX-License-Identifier: GPL-3.0-or-later
"""The job list and review statistics for `status --all` and `stats`, from the state database.

Fit to publish on a trusted LAN: a job's outcome is a short code the service derives from its own wording, and
no agent error text, review text, file path or session ID is included."""

import json
import statistics

from . import db, review
from .pipeline import TOO_LARGE
from .worker import iso, start_of_local_day

SCHEMA_VERSION = 1
SEVERITIES = ("blocker", "major", "minor", "nit")
FINDING_KEYS = (*SEVERITIES, "question", "test_gap")


def outcome(status, reason):
    """A short code for why a job ended as it did, or why a queued one waits. Matches the service's own reasons,
    never the agent's text that some of them quote."""
    reason = reason or ""
    if status == "skipped":
        if "usage limit used up" in reason or "(min_limit_left)" in reason:
            return "limit"
        if reason.startswith(TOO_LARGE):
            return "too_large"
        if reason.startswith("posting disabled"):
            return "not_posted"
        return "other"
    if status == "cancelled":
        if "PR is merged" in reason:
            return "merged"
        if "PR closed" in reason or "PR is closed" in reason:
            return "closed"
        if "PR is a draft" in reason:
            return "draft"
        return "other"
    if status in ("queued", "waiting") and reason.startswith("retry: "):
        return "retry_limit" if reason.startswith("retry: usage limit") else "retry"
    return None


def _findings(conn):
    """{job_id: {severity or kind: count}} for every job with findings."""
    counts = {}
    for row in conn.execute("SELECT job_id, COALESCE(severity, kind) AS key, COUNT(*) AS n FROM findings "
                            "GROUP BY job_id, key"):
        if row["key"] in FINDING_KEYS:
            counts.setdefault(row["job_id"], dict.fromkeys(FINDING_KEYS, 0))[row["key"]] = row["n"]
    return counts


def _seconds(usage_json):
    try:
        seconds = json.loads(usage_json or "{}").get("seconds")
    except (ValueError, AttributeError):
        return None
    return seconds if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None


def jobs(conn):
    """Every job, newest first, in the published shape."""
    findings = _findings(conn)
    rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC")
    return [{
        "id": row["id"], "repo": row["repo"], "number": row["number"], "head_sha": row["head_sha"],
        "base_ref": row["base_ref"], "agent": row["agent"], "model": row["model"], "effort": row["effort"],
        "source": row["source"], "trial": db.is_trial(row), "posted_to_pr": bool(row["post"]),
        "rerun": row["rerun"], "status": row["status"],
        "outcome": outcome(row["status"], row["reason"]), "kind": row["review_kind"],
        "trivial": bool(row["trivial"]), "attempts": row["attempts"],
        "fallback_agent": row["fallback_agent"], "handed_to_fallback": bool(row["handed_to_fallback"]),
        "posted_with": row["posted_with"], "review_url": row["review_url"],
        "created_at": iso(row["created_at"]), "started_at": iso(row["started_at"]),
        "finished_at": iso(row["finished_at"]), "posted_at": iso(row["posted_at"]),
        "not_before": iso(row["not_before"]) if row["status"] in db.ACTIVE else None,
        "seconds": _seconds(row["usage_json"]),
        "findings": findings.get(row["id"], dict.fromkeys(FINDING_KEYS, 0)),
    } for row in rows]


def _counts(rows, key):
    counts = {}
    for row in rows:
        counts[row[key]] = counts.get(row[key], 0) + 1
    return dict(sorted(counts.items()))


def _reviewers(cfg, all_jobs, day):
    day = iso(day)  # every time here is UTC ISO 8601 of one format, so strings compare as times do
    # Configured reviewers, then any others that once ran a review that wasn't a trial.
    names = list(cfg.agents) + sorted({j["agent"] for j in all_jobs if not j["trial"]} - set(cfg.agents))
    reviewers = []
    for name in names:
        mine = [j for j in all_jobs if j["agent"] == name and not j["trial"]]
        posted = [j for j in mine if j["status"] == "posted"]
        full = [j for j in posted if j["kind"] == "full"]
        limited = [j for j in mine if j["outcome"] == "limit"]
        seconds = [j["seconds"] for j in posted if j["seconds"] is not None]
        agent_cfg = cfg.agents.get(name)
        reviewers.append({
            "agent": name, "label": review.agent_label(name), "configured": agent_cfg is not None,
            "model": agent_cfg.model if agent_cfg else None, "effort": agent_cfg.effort if agent_cfg else None,
            "jobs": len(mine), "by_status": _counts(mine, "status"),
            "posted": len(posted), "full_reviews": len(full), "follow_ups": len(posted) - len(full),
            # Counted as the daily cap counts: reviews started since local midnight.
            "started_today": sum(1 for j in mine if j["started_at"] and j["started_at"] >= day),
            "posted_today": sum(1 for j in posted if j["posted_at"] and j["posted_at"] >= day),
            "limit_skips": len(limited),
            "last_limit_skip": max((j["finished_at"] for j in limited if j["finished_at"]), default=None),
            "waiting_on_limit": sum(1 for j in mine if j["outcome"] == "retry_limit"),
            "handed_to_fallback": sum(1 for j in mine if j["handed_to_fallback"]),
            "median_seconds": round(statistics.median(seconds)) if seconds else None,
            "findings": _sum_findings(posted),
            "findings_per_full_review": ({k: round(v / len(full), 2) for k, v in _sum_findings(full).items()}
                                         if full else None),
        })
    return reviewers


def _repos(all_jobs):
    repos = {}
    for j in all_jobs:
        if not j["trial"]:
            repos.setdefault(j["repo"], []).append(j)
    return [{
        "repo": repo, "jobs": len(mine), "by_status": _counts(mine, "status"),
        "prs": len({j["number"] for j in mine}),
        "posted": sum(1 for j in mine if j["status"] == "posted"),
        "last_posted": max((j["posted_at"] for j in mine if j["posted_at"]), default=None),
        "findings": _sum_findings([j for j in mine if j["status"] == "posted"]),
    } for repo, mine in sorted(repos.items())]


def _sum_findings(rows):
    total = dict.fromkeys(FINDING_KEYS, 0)
    for row in rows:
        for key, n in row["findings"].items():
            total[key] += n
    return total


def summary(conn, cfg, now, *, version, worker_updated=None, limit=None):
    """The whole `stats --json` document: service state, reviewer and repo statistics, and every job (or the
    newest `limit`; the statistics always cover every job)."""
    all_jobs = jobs(conn)
    last_poll = db.kv_get(conn, "last_poll")
    feedback = conn.execute("SELECT COUNT(*) AS items, COUNT(DISTINCT repo || '#' || number) AS prs "
                            "FROM feedback").fetchone()
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": iso(now), "version": version,
        "worker_updated": worker_updated, "paused": cfg.service.paused,
        "last_poll": iso(int(last_poll)) if last_poll else None,
        "daily_cap": cfg.service.max_reviews_per_day, "min_limit_left": cfg.service.min_limit_left,
        "by_status": _counts(all_jobs, "status"),
        "reviewers": _reviewers(cfg, all_jobs, start_of_local_day(now)),
        "repos": _repos(all_jobs),
        "feedback": {"items": feedback["items"], "prs": feedback["prs"]},
        "jobs": all_jobs if limit is None else all_jobs[:limit],
    }
