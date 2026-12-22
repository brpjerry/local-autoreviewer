# SPDX-License-Identifier: GPL-3.0-or-later
"""local-autoreviewer command line."""

import argparse
import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config as config_mod
from . import db, events, feedback, forges, leakscan, limits, maintenance, paths, pipeline, stats
from .agents import make_agent
from .config import ConfigError, ConfigWatcher
from .github import GitHub, GitHubError, TokenFile, read_token
from .gitops import Git, GitError
from .runner import make_runner
from .triggers import poll as poll_mod
from .worker import Worker, iso

log = logging.getLogger("local_autoreviewer")
# owner/repo#N or a GitHub PR's URL; host/owner/repo#N or a Forgejo PR's URL (https://host/owner/repo/pulls/N).
_REF_RE = re.compile(r"^(?:https://github\.com/)?([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:#|/pull/)(\d+)/?$")
_FORGEJO_REF_RE = re.compile(r"^(?:https://)?([A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9_.-]+/[A-Za-z0-9._-]+?)"
                             r"(?:#|/pulls/)(\d+)/?$")


class CliError(Exception):
    pass


def setup_logging(verbose=False):
    fmt = "%(levelname)s %(message)s" if os.environ.get("JOURNAL_STREAM") else \
        "%(asctime)s %(levelname)s %(message)s"
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format=fmt, datefmt="%H:%M:%S")


def parse_ref(ref):
    match = _REF_RE.match(ref.strip()) or _FORGEJO_REF_RE.match(ref.strip())
    if not match:
        raise CliError(f"expected owner/repo#N, host/owner/repo#N (Forgejo) or a PR URL, got {ref!r}")
    return match.group(1), int(match.group(2))


def auth_files(state):
    """The JSON files the agents keep their logins in. Antigravity's exists only where agy has no system keyring to
    use, which no reviewer can reach (see docs/agent-cli-notes.md)."""
    home = Path.home()
    return [home / ".claude/.credentials.json", home / ".codex/auth.json", Path(state) / "codex-home/auth.json",
            home / ".gemini/antigravity-cli/antigravity-oauth-token"]


def auth_databases(state):
    """opencode's databases, which hold its logins: the operator's own and the reviews'."""
    data = Path("opencode/opencode.db")
    own = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return [own / data, Path(state) / "opencode-home/.local/share" / data]


def local_secrets(state):
    """The local agent credentials a review must never quote."""
    return [*leakscan.collect_secrets(auth_files(state)), *leakscan.collect_db_secrets(auth_databases(state))]


def resolve_token_owner(github, state):
    conn = db.connect(state / "state.sqlite3")
    try:
        try:
            login = github.viewer_login()
        except GitHubError:
            login = db.kv_get(conn, "token_owner")
            if not login:
                raise
            log.warning("GitHub unreachable; using cached token owner %s", login)
            return login
        with db.transaction(conn):
            db.kv_set(conn, "token_owner", login)
        return login
    finally:
        conn.close()


def resolve_forgejo_owners(forges_, cfg, state):
    """Look up each configured Forgejo host's token owner now, as resolve_token_owner does GitHub's, so the
    worker never waits on it while holding the database. If the host can't be reached, the owner last seen
    for the same token is used; a host without a readable token, or with a token never seen, is left to the
    first call that needs it, and only its repos fail."""
    hosts = sorted({forges.host(repo.name) for repo in cfg.repos.values()} - {None})
    if not hosts:
        return
    conn = db.connect(state / "state.sqlite3")
    try:
        for forgejo_host in hosts:
            try:
                client = forges_.forgejo(forgejo_host)  # one client: the login is stored under its own token
            except GitHubError as exc:
                log.warning("%s: %s", forgejo_host, exc)
                continue
            key = f"token_owner:{forgejo_host}:{hashlib.sha256(client.token.encode()).hexdigest()[:16]}"
            try:
                login = forges_.owners[forgejo_host] = client.viewer_login()
            except GitHubError as exc:
                login = db.kv_get(conn, key)
                if login:
                    forges_.owners[forgejo_host] = login
                    log.warning("%s unreachable (%s); using cached token owner %s", forgejo_host, exc, login)
                else:
                    log.warning("%s: %s", forgejo_host, exc)
                continue
            with db.transaction(conn):
                db.kv_set(conn, key, login)
    finally:
        conn.close()


def build_services(cfg):
    state = paths.state_dir()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The token files are read again whenever they change, so the worker picks up a replaced token by itself.
    tokens = TokenFile(paths.token_file())
    tokens.get()  # a missing or unusable token fails here, before anything starts
    github = GitHub(tokens, state / "gh")
    forges_ = forges.Forges(github, paths.forgejo_token_dir())
    # gh's credential helper finds GitHub's token in GH_TOKEN; git gets it as it is at each run.
    git = Git(os.environ.get("LOCAL_AUTOREVIEWER_GIT_BASE", "https://github.com"), github.env(),
              auth_env=lambda: {**forges_.git_env(), "GH_TOKEN": github.token})
    owner = resolve_token_owner(github, state)
    resolve_forgejo_owners(forges_, cfg, state)

    def secrets():
        tokens.get()  # reads a replaced file, so tokens.seen holds the token in use
        return [*tokens.seen, *forges_.secrets(), *local_secrets(state)]
    return pipeline.Services(
        config=cfg, state=state, github=forges_, git=git, runner=make_runner(), token_owner=owner, secrets=secrets)


def load_config():
    return config_mod.load(paths.config_file())


# Commands ----------------------------------------------------------------------

def cmd_poll(args):
    svc = build_services(load_config())
    results, failures = poll_mod.poll(svc, dry_run=args.dry_run)
    for repo, produced in results.items():
        for event in produced:
            print(f"{'would ingest' if args.dry_run else 'ingested'}: {repo}#{event.number} {event.action} "
                  f"@{event.head_sha[:12]}")
    if not args.dry_run:
        conn = svc.connect()
        try:
            run_housekeeping = maintenance.due(conn, svc.now())
        finally:
            conn.close()
        if run_housekeeping:
            maintenance.housekeeping(svc)
    return 1 if failures else 0


def cmd_worker(args):
    watcher = ConfigWatcher(paths.config_file(), log)
    base = build_services(watcher.get())
    worker = Worker(lambda cfg: dataclasses.replace(base, config=cfg), watcher)
    worker.install_signals()
    return worker.run()


def _repo_cfg(cfg, repo):
    repo_cfg = cfg.repo(repo)
    if repo_cfg is None:
        raise CliError(f"{repo} is not in {cfg.path}; add a [[repo]] entry first")
    return repo_cfg


def _agents_arg(cfg, agents):
    """The --agent values, checked against the configured agents (each type's own and any further reviewers)."""
    for agent in agents or ():
        if agent not in cfg.agents:
            raise CliError(f"unknown agent {agent!r}; configured: {', '.join(cfg.agents)}")
    return list(dict.fromkeys(agents)) if agents else None


def cmd_review(args):
    cfg = load_config()
    repo, number = parse_ref(args.ref)
    repo_cfg = _repo_cfg(cfg, repo)
    explicit_agents = _agents_arg(cfg, args.agent)
    svc = build_services(cfg)
    locks = {}  # job_id -> held lock file; while it is held the worker leaves the job alone
    owned = []  # job ids whose rows committed (a rolled-back id may be reused by another process)
    worst = 0
    try:
        # Like enqueue, read the head and create the jobs under the poll lock, so a poll applying
        # an older snapshot can't supersede them.
        with poll_mod.poll_lock(svc.state):
            pr = svc.github.pr_view(repo_cfg.name, number)
            if explicit_agents is not None:
                plan = [(agent, None) for agent in explicit_agents]
            elif repo_cfg.smart_reviewer is not None:
                body = pr.get("body") or ""
                chosen, fallback, why = repo_cfg.smart_reviewer.choose(
                    body, pipeline.smart_headroom(svc, repo_cfg, svc.now(), [body]))
                log.info("%s#%s: smart reviewer (%s)", repo_cfg.name, number, why)
                plan = [(chosen, fallback)]
            else:
                plan = [(agent, None) for agent in repo_cfg.agents]
            conn = svc.connect()
            try:
                for agent, fallback in plan:
                    with db.transaction(conn):
                        rerun = db.next_rerun(conn, repo_cfg.name, number, pr["headRefOid"], pr["baseRefName"],
                                              agent)
                        job_id = db.insert_job(conn, repo=repo_cfg.name, number=number, head_sha=pr["headRefOid"],
                                               base_ref=pr["baseRefName"], agent=agent,
                                               model=cfg.agents[agent].model, source=db.FOREGROUND,
                                               not_before=svc.now(), now=svc.now(), post=args.post, rerun=rerun,
                                               fallback_agent=fallback)
                        db.update_job(conn, job_id, status="running", started_at=svc.now())
                        locks[job_id] = pipeline.hold_foreground_lock(svc.state, job_id)
                    owned.append(job_id)
            finally:
                conn.close()
        def notify(message):
            print(message, file=sys.stderr)

        index = 0
        while index < len(owned):
            job_id = owned[index]
            index += 1

            def on_fallback(fb_id, fallback, lock_handle, *, skipped_id=job_id):
                locks[fb_id] = lock_handle
                owned.append(fb_id)
                notify(f"job {skipped_id}: skipped due to usage limits; falling back to {fallback} (job {fb_id})")

            pipeline.run_foreground(svc, job_id, notify=notify, on_fallback=on_fallback)
        for job_id in owned:  # a review that waited for one of the others, which then failed or was cancelled
            pipeline.finish_waiting(svc, job_id, notify=notify)
        merged = pipeline.preview_round(svc, owned, title=pr.get("title", "")) if not args.post else None
        conn = svc.connect()
        try:
            jobs = [db.get_job(conn, job_id) for job_id in owned]
        finally:
            conn.close()
        for job in jobs:
            out = Path(pipeline.job_paths(svc.state, job["id"]).out, "review.md")
            print(f"job {job['id']} [{job['agent']}]: {job['status']} — {job['reason']}")
            if job["review_url"]:
                print(f"  posted: {job['review_url']}")
            elif out.is_file():
                print(f"  review: {out}")
            if job["status"] not in ("posted", "skipped", "waiting"):  # a waiting review is posted by the worker
                worst = 1
        if merged:
            print(f"reviews merged as they would be posted: {merged}")
    finally:
        # Never leave this command's jobs for the worker, even after Ctrl-C or an error.
        pipeline.abandon(svc, owned, "foreground review ended before the job finished")
        if owned:
            conn = svc.connect()
            left = [(job_id, db.get_job(conn, job_id)["status"]) for job_id in owned]
            conn.close()
            for job_id, status in left:
                if status == "posting":
                    print(f"job {job_id}'s post didn't complete; the worker, when it runs, will check whether it "
                          "reached GitHub and finish posting it if not", file=sys.stderr)
                elif status == "waiting":
                    print(f"job {job_id}'s review is ready and waits for another review of this commit; the worker, "
                          "when it runs, will post it", file=sys.stderr)
        for job_id, handle in locks.items():
            pipeline.release_foreground_lock(svc.state, job_id, handle)
    return worst


def cmd_enqueue(args):
    cfg = load_config()
    repo, number = parse_ref(args.ref)
    repo_cfg = _repo_cfg(cfg, repo)
    agents = _agents_arg(cfg, args.agent)
    svc = build_services(cfg)
    # Like a poll, fetch and ingest under the poll lock: a poll applying an older snapshot
    # after this commits would otherwise supersede the newer job queued here.
    with poll_mod.poll_lock(svc.state):
        pr = svc.github.pr_view(repo_cfg.name, number)
        if pr["state"] != "OPEN":
            raise CliError(f"{repo}#{number} is {pr['state'].lower()}")
        owner = svc.owner(repo_cfg.name)
        headroom = pipeline.smart_headroom(svc, repo_cfg, svc.now(), [pr.get("body") or ""]) \
            if agents is None else None
        event = events.PrEvent(repo=repo_cfg.name, number=number, action="opened", head_sha=pr["headRefOid"],
                               base_ref=pr["baseRefName"], is_draft=pr["isDraft"],
                               author=(pr.get("author") or {}).get("login", ""), source="manual",
                               force=args.force, agents=tuple(agents) if agents else None,
                               pr_body=pr.get("body") or "")
        conn = svc.connect()
        try:
            with db.transaction(conn):
                events.record(conn, event, svc.now())
                created = events.ingest(conn, cfg, event, now=svc.now(), token_owner=owner, headroom=headroom)
        finally:
            conn.close()
    if created:
        print("queued job(s): " + ", ".join(map(str, created)))
    else:
        print("nothing queued: this head was already reviewed or is in flight (use --force to review again)")
    return 0


def cmd_status(args):
    state = paths.state_dir()
    conn = db.connect(state / "state.sqlite3")
    try:
        active = [dict(r) for r in conn.execute(
            f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(db.ACTIVE))}) ORDER BY id",
            db.ACTIVE)]
        recent = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?",
                                                 (-1 if args.all else args.limit,))]
        last_poll = db.kv_get(conn, "last_poll")
    finally:
        conn.close()
    if args.json:
        print(json.dumps({"active": active, "recent": recent, "last_poll": last_poll}, indent=2, default=str))
        return 0
    print(f"last poll: {iso(int(last_poll)) if last_poll else 'never'}")
    print(f"active: {len(active)}")
    for job in recent:
        when = iso(job["finished_at"] or job["started_at"] or job["created_at"])
        line = (f"{job['id']:>5}  {job['status']:<10} {job['agent']:<6} {job['repo']}#{job['number']} "
                f"@{job['head_sha'][:7]}  {when}")
        print(line)
        detail = job["review_url"] or job["reason"]
        if detail:
            print(f"       {detail[:160]}")
    return 0


def _local_date(text):
    return datetime.fromisoformat(text).strftime("%b %-d, %Y")


def _local(text):
    """An ISO 8601 time from stats as the operator's local date and time."""
    if not text:
        return "never"
    return datetime.fromisoformat(text).astimezone().strftime("%b %-d, %-I:%M %p")


def _usd(value, estimated):
    return f"{'~' if estimated else ''}${value:,.2f}"


def _count(n):
    """A token count, short: 950, 13.9k, 1.65M, 1,250M. Three significant digits; a count that rounds up to 1000k
    is 1M, and one of 1000M or more is shown whole."""
    if n >= 999_500:
        return f"{n / 1_000_000:.3g}M" if n < 999_500_000 else f"{n / 1_000_000:,.0f}M"
    return f"{n / 1000:.3g}k" if n >= 1000 else str(n)


def _cost_line(cost):
    """One window's cost: the total and its runs, as in "~$9.40 (12 runs, 1 unpriced)"."""
    unpriced = f", {cost['unpriced_runs']} unpriced" if cost["unpriced_runs"] else ""
    return f"{_usd(cost['usd'], cost['estimated'])} ({cost['runs']:,} run{'s' * (cost['runs'] != 1)}{unpriced})"


def _per_review(cost):
    parts = [f"{_usd(cost[key], cost['estimated'])} per {what}"
             for key, what in (("per_full_review", "full review"), ("per_follow_up", "follow-up"))
             if cost[key] is not None]
    return ", ".join(parts) or "no posted review priced"


def _model_lines(entry):
    """A model's lines: its runs and average tokens per run, then its cost per review, all time and in the last
    30 days when that differs."""
    every, recent = entry["all_time"], entry["last_30_days"]
    t, n = every["tokens"], every["token_runs"]
    line = f"{entry['model'] or 'default model'}: {every['runs']:,} run{'s' * (every['runs'] != 1)}"
    if n:
        read = t["input"] + t["cached"]
        cached = f" ({round(100 * t['cached'] / read)}% cached)" if read else ""
        line += f", avg {_count(read // n)} in{cached}, {_count(t['output'] // n)} out"
    if every["runs"] == every["unpriced_runs"]:
        return [f"{line}; no price"]
    cost = _per_review(every)
    if recent["runs"] and recent["runs"] != every["runs"]:
        cost += f"; last 30 days {_per_review(recent)}"
    return [line, f"  {cost}"]


def cmd_stats(args):
    if args.limit is not None and args.limit < 0:
        raise CliError("--limit must be 0 or more")
    cfg = load_config()
    state = paths.state_dir()
    try:
        worker_updated = json.loads((state / "status.json").read_text()).get("updated")
    except (OSError, ValueError, AttributeError):
        worker_updated = None
    conn = db.connect(state / "state.sqlite3")
    try:
        doc = stats.summary(conn, cfg, time.time(), version=paths.read_version(),
                            worker_updated=worker_updated, limit=args.limit)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(doc, indent=2))
        return 0
    counts = ", ".join(f"{n} {status}" for status, n in doc["by_status"].items())
    print(f"local-autoreviewer {doc['version']}{' (paused)' if doc['paused'] else ''}; "
          f"last poll {_local(doc['last_poll'])}; worker updated {_local(doc['worker_updated'])}")
    print(f"jobs: {counts or 'none'}")
    print(f"feedback: {doc['feedback']['items']} items on {doc['feedback']['prs']} PRs")
    cost = doc["cost"]
    print(f"cost: {_cost_line(cost['all_time'])} all time, {_cost_line(cost['last_30_days'])} in the last 30 days")
    print(f"  at API list prices; ~ marks estimates from prices of {_local_date(cost['prices_as_of'])}")
    print(f"\nreviewers (daily cap {doc['daily_cap']}):")
    for r in doc["reviewers"]:
        model = (" ".join(part for part in (r["model"] or "default model", r["effort"]) if part)
                 if r["configured"] else "not configured")
        print(f"  {r['label']} [{r['agent']}] ({model})")
        median = f"{r['median_seconds'] // 60}m{r['median_seconds'] % 60:02d}s" if r["median_seconds"] is not None else "-"
        print(f"    posted {r['posted']} ({r['full_reviews']} full, {r['follow_ups']} follow-ups); "
              f"today {r['started_today']} started, {r['posted_today']} posted; median {median}")
        limit = f"; last {_local(r['last_limit_skip'])}" if r["last_limit_skip"] else ""
        print(f"    limit skips {r['limit_skips']}{limit}; handed to fallback {r['handed_to_fallback']}; "
              f"waiting on a limit {r['waiting_on_limit']}")
        if r["cost"]["all_time"]["runs"]:
            print(f"    cost {_cost_line(r['cost']['all_time'])} all time, "
                  f"{_cost_line(r['cost']['last_30_days'])} in the last 30 days")
            for entry in r["cost"]["by_model"]:
                for line in _model_lines(entry):
                    print(f"      {line}")
        if r["findings_per_full_review"]:
            per = ", ".join(f"{n} {key.replace('_', ' ')}" for key, n in r["findings_per_full_review"].items())
            print(f"    per full review: {per}")
    print("\nrepos:")
    for r in doc["repos"]:
        found = r["findings"]
        print(f"  {r['repo']}: {r['prs']} PRs, {r['posted']} posted, last {_local(r['last_posted'])}; "
              f"findings {found['blocker']} blocker, {found['major']} major, {found['minor']} minor")
    return 0


FINDING_COLUMNS = ("f.*, j.repo, j.number, j.head_sha, j.base_ref, j.agent, j.model, j.effort, j.prompt_version, "
                   "j.source, j.status AS job_status, j.created_at AS job_created_at, j.review_url, j.usage_json, "
                   "j.review_kind, j.followup_of, j.trivial, j.new_code, j.posted_with, (SELECT json_group_array(json_object('job_id', r.job_id, 'status', "
                   "r.status, 'detail', r.detail)) FROM resolutions r WHERE r.finding_id=f.id) AS resolutions")


def cmd_findings(args):
    where, params = [], []
    if args.ref:
        repo, number = parse_ref(args.ref)
        where.append("j.repo=? COLLATE NOCASE AND j.number=?")
        params += [repo, number]
    if args.job is not None:
        where.append("f.job_id=?")
        params.append(args.job)
    if args.kind:
        where.append(f"f.kind IN ({','.join('?' * len(args.kind))})")
        params += args.kind
    if args.untriaged:
        where.append("f.disposition IS NULL")
    sql = (f"SELECT {FINDING_COLUMNS} FROM findings f JOIN jobs j ON j.id=f.job_id"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY f.job_id, f.kind, f.position")
    conn = db.connect(paths.state_dir() / "state.sqlite3")
    try:
        rows = [dict(r) for r in conn.execute(sql, params)]
        for row in rows:  # each follow-up's status for this finding
            row["resolutions"] = json.loads(row["resolutions"] or "[]")
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        rating = row["severity"] or row["kind"].replace("_", " ")
        if row["impact"] is not None:
            rating += f" {row['impact']}/10"
        if row["disposition"] or row["rated_impact"] is not None:
            rated = "" if row["rated_impact"] is None else f" {row['rated_impact']}/10"
            rating += f"  [{row['disposition'] or 'rated'}{rated}]"
        if row["duplicate_of"]:
            rating += f"  (duplicate of {row['duplicate_of']})"
        location = f"  {row['file']}:{row['line']}" if row["file"] else ""
        print(f"{row['id']:>5}  job {row['job_id']:<4} {row['agent']:<6} {row['repo']}#{row['number']} "
              f"@{row['head_sha'][:7]}  {rating}")
        print(f"       {row['title'][:150]}{location}")
    return 0


def cmd_feedback(args):
    repo = number = None
    if args.ref:
        repo, number = parse_ref(args.ref)
    failures = 0
    if args.collect:
        cfg = load_config()
        svc = build_services(cfg)
        conn = svc.connect()
        try:
            # One collection at a time, as polls (which collect too) run: a collection replaces the PR's
            # previous one, so an older fetch committed last would drop what a newer one saved.
            with poll_mod.poll_lock(svc.state):
                if repo is not None:
                    repo = feedback.canonical_repo(conn, cfg, repo, number)
                    failures = int(feedback.collect(conn, svc, repo, number) is None)
                else:
                    for repo_cfg in cfg.repos.values():
                        failures += feedback.collect_pending(conn, svc, repo_cfg.name, limit=-1)
        finally:
            conn.close()
    state = paths.state_dir()
    conn = db.connect(state / "state.sqlite3")
    try:
        rows = feedback.export(conn, state, repo, number)
    finally:
        conn.close()
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        _print_feedback(rows)
    if failures:
        print(f"local-autoreviewer: cannot collect the feedback on {failures} PR(s); see the log above",
              file=sys.stderr)
        return 1
    return 0


def _print_feedback(rows):
    for row in rows:
        merged = {None: "", True: " (merged)", False: " (closed)"}[row["merged"]]
        print(f"{row['id']:>5}  {row['repo']}#{row['number']}{merged}  {row['source']} by {row['author']}  "
              f"{iso(row['created_at'])}")
        answered = row["review"]
        if answered:
            jobs = ", ".join(f"{job['id']} {job['agent']}" for job in answered["jobs"]) or "no recorded jobs"
            print(f"       on {answered['url'] or 'review ' + str(answered['id'])} ({jobs})")
        if row["context"]:
            print(f"       in reply to {row['context'][:150]}")
        for line in row["body"].strip().splitlines()[:40]:
            print(f"       | {line}")


def _impact_arg(value):
    impact = int(value)
    if not 0 <= impact <= 10:
        raise argparse.ArgumentTypeError("impact must be between 0 and 10")
    return impact


def cmd_triage(args):
    if all(value is None for value in (args.impact, args.disposition, args.commit, args.note)):
        raise CliError("give at least one of --impact, --disposition, --commit or --note")
    conn = db.connect(paths.state_dir() / "state.sqlite3")
    try:
        with db.transaction(conn):  # all or nothing
            for finding_id in args.ids:
                try:
                    db.triage(conn, finding_id, now=int(time.time()), rated_impact=args.impact,
                              disposition=args.disposition, fixed_in=args.commit, note=args.note, by=args.by)
                except KeyError:
                    raise CliError(f"no finding {finding_id}") from None
    finally:
        conn.close()
    print(f"triaged {len(args.ids)} finding(s)")
    return 0


def _job_and_agent(job_id):
    cfg = load_config()
    state = paths.state_dir()
    conn = db.connect(state / "state.sqlite3")
    try:
        job = db.get_job(conn, job_id)
    finally:
        conn.close()
    if job is None:
        raise CliError(f"no job {job_id}")
    if not job["session_id"]:
        raise CliError(f"job {job_id} has no agent session (status {job['status']})")
    if job["agent"] not in cfg.agents:
        raise CliError(f"job {job_id}'s agent {job['agent']} is no longer configured; add [agents.{job['agent']}] "
                       "back to use its session")
    return cfg, state, job, make_agent(cfg.agents[job["agent"]], state)


def _ensure_worktree(cfg, job):
    """Recreate a pruned review checkout at the same path, so the agent session's project matches."""
    svc = build_services(cfg)
    job_paths = pipeline.job_paths(svc.state, job["id"])
    if Path(job_paths.worktree).is_dir():
        return job_paths
    with pipeline.repo_lock(svc.git.mirror_path(svc.state, job["repo"])):
        mirror = svc.git.ensure_mirror(svc.state, job["repo"])
        try:
            svc.git.add_worktree(mirror, job["head_sha"], job_paths.worktree)
        except GitError:
            if forges.host(job["repo"]):  # its token, for git: a repo since removed from the config wasn't loaded
                try:
                    svc.github.forgejo(forges.host(job["repo"]))
                except GitHubError as exc:  # a public repo still fetches without one
                    log.warning("fetching %s without a Forgejo token: %s", job["repo"], exc)
            svc.git.run(["-C", str(mirror), "fetch", "--quiet", "--no-tags", "origin",
                         f"+refs/pull/{job['number']}/head:refs/autoreview/pr/{job['number']}/head"])
            svc.git.add_worktree(mirror, job["head_sha"], job_paths.worktree)
    Path(job_paths.out).mkdir(parents=True, exist_ok=True)
    print(f"recreated checkout at {job_paths.worktree}", file=sys.stderr)
    return job_paths


def cmd_resume(args):
    cfg, _state, job, agent = _job_and_agent(args.job)
    job_paths = _ensure_worktree(cfg, job)
    argv, env = agent.resume_interactive(paths=job_paths, session_id=job["session_id"])  # its whole environment
    os.chdir(job_paths.worktree)
    print(f"resuming job {job['id']} ({job['agent']} session {job['session_id']}) in {job_paths.worktree}",
          file=sys.stderr)
    os.execvpe(argv[0], argv, env)


def cmd_ask(args):
    cfg, _state, job, agent = _job_and_agent(args.job)
    job_paths = _ensure_worktree(cfg, job)
    returncode, answer = agent.ask(paths=job_paths, session_id=job["session_id"], question=args.question)
    print(answer.strip())
    return 0 if returncode == 0 else 1


def cmd_codex_login(args):
    cfg = load_config()
    agent = make_agent(cfg.agents["codex"], paths.state_dir())
    env = agent.ensure_home()
    print(f"Logging Codex in for reviews (CODEX_HOME={agent.home}); this is separate from ~/.codex.",
          file=sys.stderr)
    os.execvpe(cfg.agents["codex"].command, [cfg.agents["codex"].command, "login", "--device-auth"],
               {**os.environ, **env})


def cmd_opencode_login(args):
    cfg = load_config()
    agent = make_agent(cfg.agents["opencode"], paths.state_dir())
    env = agent.tool_env()
    env["TERM"] = os.environ.get("TERM", "dumb")  # an interactive prompt
    argv = agent.login_argv(args.integration)
    print(f"Logging opencode in to {argv[-1]} for reviews (HOME={agent.home}); this is separate from your own "
          "opencode.", file=sys.stderr)
    os.execvpe(argv[0], argv, env)


def cmd_config_check(args):
    cfg = load_config()
    print(f"config OK: {cfg.path}")
    for repo in cfg.repos.values():
        if repo.smart_reviewer is not None:
            who = f"smart_reviewer=fallback:{repo.smart_reviewer.fallback} ({len(repo.smart_reviewer.rules)} rules)"
        else:
            who = f"agents={','.join(repo.agents)}"
        print(f"  {repo.name}: {who} authors={','.join(repo.authors)} post={repo.post}")
    if not cfg.repos:
        print("  (no [[repo]] entries yet)")
    return 0


def cmd_housekeeping(args):
    maintenance.housekeeping(build_services(load_config()))
    return 0


def cmd_doctor(args):
    failures = 0

    def report(ok, message, warn=False):
        nonlocal failures
        mark = "ok  " if ok else ("warn" if warn else "FAIL")
        if not ok and not warn:
            failures += 1
        print(f"[{mark}] {message}")

    try:
        cfg = load_config()
        report(True, f"config {cfg.path}: {len(cfg.repos)} repo(s)")
    except ConfigError as exc:
        report(False, str(exc))
        return 1
    state = paths.state_dir()
    try:
        conn = db.connect(state / "state.sqlite3")
        conn.close()
        report(True, f"state {state} (schema {db.SCHEMA_VERSION})")
    except db.SchemaTooNew as exc:
        report(False, str(exc))
    try:
        token = read_token(paths.token_file())
        github = GitHub(token, state / "gh")
        report(True, f"GitHub token: authenticated as {github.viewer_login()}")
        expiry = github.token_expiry()
        if expiry:
            days = (expiry - datetime.now(timezone.utc)).days
            report(days > 30, f"GitHub token expires {expiry:%Y-%m-%d} ({days} days)", warn=days > 0)
    except GitHubError as exc:
        report(False, str(exc))
        github = None
    forges_ = forges.Forges(github, paths.forgejo_token_dir())
    usable = {None} if github else set()
    for forgejo_host in sorted({forges.host(repo.name) for repo in cfg.repos.values()} - {None}):
        try:
            report(True, f"Forgejo token for {forgejo_host}: authenticated as {forges_.host_owner(forgejo_host)}")
            usable.add(forgejo_host)
        except GitHubError as exc:
            report(False, str(exc))
    for repo in cfg.repos.values():
        if forges.host(repo.name) not in usable:
            continue
        try:
            forges_.list_open_prs(repo.name, limit=1)
            report(True, f"{repo.name}: pull requests readable")
        except GitHubError as exc:
            report(False, f"{repo.name}: {exc}")
    used = {agent for repo in cfg.repos.values() for agent in repo.all_agents} or set(cfg.agents)
    for name in sorted(used):
        agent_cfg = cfg.agents[name]
        if not shutil.which(agent_cfg.command):
            report(False, f"{name}: command {agent_cfg.command!r} not found")
            continue
        agent = make_agent(agent_cfg, state)
        ok, message = agent.doctor()
        if name != agent_cfg.type:  # a further reviewer: its login is its type's, so name the model it runs
            message = f"{name} ({agent_cfg.model or 'default model'}): {message}"
        report(ok, message)
        if ok:
            report(*_limits_line(cfg, name, agent))
    try:
        proc = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                              timeout=30)
        manager = proc.stdout.strip()
        report(manager in ("running", "degraded"), f"systemd user manager: {manager or proc.stderr.strip()}",
               warn=manager == "degraded")
        for unit in ("local-autoreviewer-worker.service", "local-autoreviewer-poll.timer"):
            enabled = subprocess.run(["systemctl", "--user", "is-enabled", unit], capture_output=True,
                                     text=True, timeout=30).stdout.strip() or "not installed"
            active = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True,
                                    text=True, timeout=30).stdout.strip()
            report(True, f"{unit}: {enabled}, {active}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        report(False, f"systemctl --user unavailable: {exc}")
    print(f"version {paths.read_version()}")
    return 1 if failures else 0


def _limits_line(cfg, name, agent):
    """doctor's line on a reviewer's plan usage limits: a warning when one is under the reserve."""
    now = int(time.time())
    reading = limits.read(agent, now)
    if isinstance(reading, limits.Unavailable):
        return True, f"{name}: usage limits unknown ({reading}); its reviews run unchecked"
    shown = [limit for limit in reading if limit.applies_to(cfg.agents[name].model)]
    if not reading:
        return True, f"{name}: no usage limits reported"
    if not shown:
        return True, f"{name}: none of its plan's usage limits are on its model"
    reserve = cfg.service.min_limit_left
    low = limits.low(shown, cfg.agents[name].model, reserve, now)
    text = "; ".join(limits.describe(limit, now) for limit in shown)
    if low:
        return False, f"{name}: {text}. Under {reserve}%: its reviews are skipped", True
    return True, f"{name}: {text}"


def build_parser():
    parser = argparse.ArgumentParser(prog="local-autoreviewer",
                                     description="Review your GitHub and Forgejo PRs with local Claude Code, "
                                                 "Codex, OpenCode and Antigravity sessions.")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {paths.read_version()}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("poll", help="poll configured repos once and queue reviews")
    p.add_argument("--dry-run", action="store_true", help="show the events without recording anything")
    p.set_defaults(func=cmd_poll)

    sub.add_parser("worker", help="run the queue worker (systemd service)").set_defaults(func=cmd_worker)

    p = sub.add_parser("review", help="review one PR now, in the foreground")
    p.add_argument("ref", help="owner/repo#N or PR URL")
    p.add_argument("--agent", action="append",
                   help="agent to run, such as claude, codex, codex-sol, opencode or agy; repeatable (default: the "
                        "repo's)")
    p.add_argument("--post", action="store_true", help="post the review (default: save it locally only)")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("enqueue", help="queue a review for the worker (any author)")
    p.add_argument("ref")
    p.add_argument("--agent", action="append",
                   help="agent to run, such as claude, codex, codex-sol, opencode or agy; repeatable (default: the "
                        "repo's)")
    p.add_argument("--force", action="store_true", help="review again even if this head was reviewed")
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("status", help="show recent jobs")
    p.add_argument("--json", action="store_true")
    p.add_argument("-n", "--limit", type=int, default=15)
    p.add_argument("--all", action="store_true", help="show every job")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stats", help="review statistics per reviewer and repo (--json adds every job)")
    p.add_argument("--json", action="store_true",
                   help="the statistics and every job, without agent error or review text")
    p.add_argument("-n", "--limit", type=int, help="with --json: only the newest N jobs (statistics cover all)")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("resume", help="continue a review's agent session interactively")
    p.add_argument("job", type=int)
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("ask", help="ask a review's agent session a follow-up question")
    p.add_argument("job", type=int)
    p.add_argument("question")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("findings", help="list recorded review findings (--json exports them for analysis)")
    p.add_argument("ref", nargs="?", help="owner/repo#N: only this PR")
    p.add_argument("--job", type=int, help="only this job")
    p.add_argument("--kind", action="append", choices=db.FINDING_KINDS)
    p.add_argument("--untriaged", action="store_true", help="only items with no disposition yet")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_findings)

    p = sub.add_parser("triage", help="record what was done about findings")
    p.add_argument("ids", type=int, nargs="+", metavar="ID", help="finding ids, as `findings` lists them")
    p.add_argument("--impact", type=_impact_arg,
                   help="your rating, 0-10: 0 = matters only for a cosmic-ray bit flip, 10 = the app would not work")
    p.add_argument("--disposition", choices=db.DISPOSITIONS)
    p.add_argument("--commit", help="the commit that fixed it")
    p.add_argument("--note")
    p.add_argument("--by", default=os.environ.get("USER", ""), help="who triaged (default: $USER)")
    p.set_defaults(func=cmd_triage)

    p = sub.add_parser("feedback", help="list feedback on posted reviews, collected when PRs close (--json exports it)")
    p.add_argument("ref", nargs="?", help="owner/repo#N: only this PR")
    p.add_argument("--collect", action="store_true",
                   help="collect from GitHub first: this PR now, open or not; without a PR, every closed PR not "
                        "collected yet")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_feedback)

    sub.add_parser("doctor", help="check config, credentials, agents and units").set_defaults(func=cmd_doctor)
    sub.add_parser("codex-login", help="log Codex in for reviews (separate CODEX_HOME)").set_defaults(
        func=cmd_codex_login)
    p = sub.add_parser("opencode-login", help="log opencode in for reviews (separate home), such as to OpenCode Go")
    p.add_argument("integration", nargs="?", default="opencode-go",
                   help="the integration to log in to (default: opencode-go, the OpenCode Go subscription)")
    p.set_defaults(func=cmd_opencode_login)
    sub.add_parser("config-check", help="validate the config file").set_defaults(func=cmd_config_check)
    sub.add_parser("housekeeping", help="expire old job dirs and prune mirrors").set_defaults(
        func=cmd_housekeeping)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        return args.func(args) or 0
    except (CliError, ConfigError, GitHubError, GitError, db.SchemaTooNew) as exc:
        print(f"local-autoreviewer: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
