# SPDX-License-Identifier: GPL-3.0-or-later
"""Polling trigger: diff `gh pr list` snapshots against the prs table."""

import fcntl
import logging
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .. import db, events, feedback, pipeline
from ..events import PrEvent
from ..github import GitHubError, pr_author

log = logging.getLogger(__name__)


def _action(row, pr):
    """Which event a change between the stored row and the current PR represents, if any."""
    if row is None:
        return "opened"
    if row["state"] != "open":
        return "reopened"
    if row["head_sha"] != pr["headRefOid"]:
        return "synchronize"
    if row["base_ref"] != pr["baseRefName"]:
        return "retargeted"
    if row["is_draft"] and not pr["isDraft"]:
        return "ready_for_review"
    if not row["is_draft"] and pr["isDraft"]:
        return "converted_to_draft"
    return None


@contextmanager
def poll_lock(state):
    """Run polls and manual enqueues one at a time. GitHub is fetched outside the database
    write lock, so without this an older snapshot could be applied over a newer one.
    Unlike the write lock, it doesn't block the worker."""
    path = Path(state) / "poll.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("a poll or enqueue is running; waiting for it to finish")
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def fetch_repo(conn, svc, repo):
    """Everything poll_repo needs from GitHub, fetched before taking the write lock: holding it
    across network calls would stall the worker's writes for as long as GitHub takes.
    Returns the open PRs and, for each known-open PR missing from them, its current state. A few
    reviewed PRs the poller has never seen are looked up too: an open one joins the open PRs, a closed
    one the others, so its close is recorded and its feedback collected."""
    repo_cfg = svc.config.repo(repo)
    if repo_cfg is not None and repo_cfg.smart_reviewer is not None:
        prs = svc.github.list_open_prs(repo, include_body=True)
    else:
        prs = svc.github.list_open_prs(repo)
    listed = {pr["number"] for pr in prs}
    known_open = [row["number"] for row in conn.execute("SELECT number FROM prs WHERE repo=? AND state='open'",
                                                        (repo,))]
    # Gone from the open list: confirm each one, in case the list was truncated.
    gone = {number: svc.github.pr_view(repo, number) for number in known_open if number not in listed}
    # Reviewed by hand (`review --post`, `enqueue`) and closed before any poll saw them open.
    unseen = [row["number"] for row in conn.execute(
        "SELECT DISTINCT number FROM jobs j WHERE repo=? AND review_id IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM prs p WHERE p.repo=j.repo AND p.number=j.number) ORDER BY number",
        (repo,)) if row["number"] not in listed][:feedback.PER_POLL]
    for number in unseen:
        try:
            pr = svc.github.pr_view(repo, number)
        except GitHubError as exc:
            log.warning("%s#%s: cannot look up this reviewed PR: %s", repo, number, exc)
            continue
        if pr["state"] == "OPEN":  # missing from a truncated list: an open PR like any other
            prs.append(pr)
        else:
            gone[number] = pr
    return prs, gone


def _bootstrapped_key(repo):
    return f"bootstrapped:{repo.lower()}"


def _added_key(repo):
    return f"added:{repo.lower()}"


# A config change at most this long before a repo's first poll is taken as the edit that added it. An older
# one, such as a config kept while the state was started afresh, is not: every PR opened since would count.
ADDED_LOOKBACK = 15 * 60


def _added_time(svc, now):
    """When a repo polled for the first time now was added: the config file's last change if that was
    recent, which the edit adding it made, else now."""
    try:
        changed = int(Path(svc.config.path).stat().st_mtime)
    except (OSError, TypeError):  # no config file: a config parsed in memory
        return now
    return changed if now - ADDED_LOOKBACK <= changed < now else now


def note_added(conn, svc, repo, now):
    """Record, before its first poll can fail, when the repo was added (_added_time). A baseline then
    reviews the PRs opened after that, such as one opened while the repo's first polls failed or
    before the timer fired."""
    if db.kv_get(conn, _bootstrapped_key(repo)) is not None or db.kv_get(conn, _added_key(repo)) is not None:
        return  # checked first so that most polls don't take the write lock
    added = _added_time(svc, now)
    with db.transaction(conn):
        conn.execute("INSERT OR IGNORE INTO kv (key, value) VALUES (?, ?)", (_added_key(repo), str(added)))


def _created(pr):
    """When the PR was opened, as a Unix time; 0 if the forge didn't say."""
    try:
        return datetime.fromisoformat(pr.get("createdAt") or "").timestamp()
    except ValueError:
        return 0


def may_queue(conn, repo, prs):
    """The PRs in prs a poll may queue a review for: not drafts, and new to it, reopened, or with a new head, base
    or draft state. Cheap, and errs towards more; it only decides whose smart-reviewer limits are read."""
    known = {row["number"]: tuple(row) for row in conn.execute(
        "SELECT number, state, is_draft, head_sha, base_ref FROM prs WHERE repo=?", (repo,))}
    return [pr for pr in prs if not pr["isDraft"]
            and known.get(pr["number"]) != (pr["number"], "open", 0, pr["headRefOid"], pr["baseRefName"])]


def poll_repo(conn, svc, repo_cfg, now, prs, gone, headroom=None):
    """Apply one repo's fetched state inside the caller's transaction; return the events produced. headroom: what
    each smart reviewer's plan leaves, read before the transaction (pipeline.smart_headroom)."""
    repo = repo_cfg.name
    for number, pr in gone.items():  # a closed PR seen for the first time: record it as open, then close it
        conn.execute(
            "INSERT OR IGNORE INTO prs (repo, number, state, is_draft, head_sha, base_ref, author, title,"
            " head_changed_at, last_seen_at) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)",
            (repo, number, int(pr["isDraft"]), pr["headRefOid"], pr["baseRefName"], pr_author(pr),
             pr.get("title") or "", now, now))
    known = {row["number"]: row for row in conn.execute(
        "SELECT number, state, is_draft, head_sha, base_ref, head_changed_at FROM prs WHERE repo=?", (repo,))}
    bootstrap_key = _bootstrapped_key(repo)
    review_existing = db.kv_get(conn, bootstrap_key) is not None or svc.config.service.bootstrap == "review"
    # The baseline still reviews PRs opened since the repo was added (see note_added).
    added = None
    if not review_existing:  # a dry run records nothing, so a repo it polls first has no time recorded
        recorded = db.kv_get(conn, _added_key(repo))
        added = _added_time(svc, now) if recorded is None else int(recorded)
    produced = []
    open_numbers = set()
    baselined = 0
    for pr in prs:
        number = pr["number"]
        open_numbers.add(number)
        row = known.get(number)
        action = _action(row, pr)
        head_changed_at = now if row is None or row["head_sha"] != pr["headRefOid"] else row["head_changed_at"]
        conn.execute(
            """INSERT INTO prs (repo, number, state, is_draft, head_sha, base_ref, author, title, body,
                   head_changed_at, last_seen_at)
               VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(repo, number) DO UPDATE SET state='open', is_draft=excluded.is_draft,
                   head_sha=excluded.head_sha, base_ref=excluded.base_ref, author=excluded.author,
                   title=excluded.title, body=excluded.body, head_changed_at=excluded.head_changed_at,
                   last_seen_at=excluded.last_seen_at, merged=NULL""",
            (repo, number, int(pr["isDraft"]), pr["headRefOid"], pr["baseRefName"], pr_author(pr),
             pr.get("title") or "", pr.get("body") or "", head_changed_at, now))
        if action and not review_existing and _created(pr) < added:
            baselined += 1
        elif action:
            produced.append(PrEvent(repo=repo, number=number, action=action, head_sha=pr["headRefOid"],
                                    base_ref=pr["baseRefName"], is_draft=pr["isDraft"], author=pr_author(pr),
                                    source="poll", head_changed_at=head_changed_at, pr_body=pr.get("body") or ""))
    for number, row in known.items():
        if row["state"] != "open" or number in open_numbers:
            continue
        pr = gone.get(number)
        if pr is None or pr["state"] == "OPEN":
            continue  # still open; or, defensively, became known as open after fetch_repo ran
        # Each close (again, after a reopen) has its review feedback collected; see feedback.collect_pending.
        conn.execute("UPDATE prs SET state='closed', last_seen_at=?, feedback_collected_at=NULL, feedback_attempts=0"
                     " WHERE repo=? AND number=?", (now, repo, number))
        produced.append(PrEvent(repo=repo, number=number, action="closed", head_sha=pr["headRefOid"],
                                base_ref=pr["baseRefName"], is_draft=pr["isDraft"], author=pr_author(pr),
                                source="poll"))
    if not review_existing:
        db.kv_set(conn, bootstrap_key, now)
        log.info("%s: baseline recorded for %d open PR(s); future updates will be reviewed", repo, baselined)
    for event in produced:
        events.record(conn, event, now)
        events.ingest(conn, svc.config, event, now=now, token_owner=svc.owner(repo), headroom=headroom)
    return produced


def poll(svc, *, dry_run=False):
    """Poll every configured repo. Each repo commits separately so one failure doesn't block others."""
    with poll_lock(svc.state):
        return _poll(svc, dry_run)


def _poll(svc, dry_run):
    conn = svc.connect()
    results, failures = {}, 0
    try:
        for repo_cfg in svc.config.repos.values():
            now = svc.now()
            try:
                if not dry_run:
                    note_added(conn, svc, repo_cfg.name, now)
                prs, gone = fetch_repo(conn, svc, repo_cfg.name)
                svc.owner(repo_cfg.name)  # a Forgejo host's is looked up once: not while holding the write lock
                # Likewise the smart reviewer's limits, only when a review may be queued: the endpoints are rate
                # limited, and each poll is a new process.
                pending = may_queue(conn, repo_cfg.name, prs) if repo_cfg.smart_reviewer is not None else []
                headroom = pipeline.smart_headroom(svc, repo_cfg, now, [pr.get("body") or "" for pr in pending]) \
                    if pending else None
                conn.execute("BEGIN IMMEDIATE")
                produced = poll_repo(conn, svc, repo_cfg, now, prs, gone, headroom)
                conn.execute("ROLLBACK" if dry_run else "COMMIT")
                results[repo_cfg.name] = produced
            except Exception as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                failures += 1
                log.error("poll %s failed: %s", repo_cfg.name, exc)
                continue
            if not dry_run:
                try:  # not a failed poll: a PR whose collection fails is retried by later polls
                    feedback.collect_pending(conn, svc, repo_cfg.name)
                except Exception as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    log.error("collecting review feedback for %s failed: %s", repo_cfg.name, exc)
        if not dry_run:
            with db.transaction(conn):
                db.kv_set(conn, "last_poll", svc.now())
    finally:
        conn.close()
    return results, failures
