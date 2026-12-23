# SPDX-License-Identifier: GPL-3.0-or-later
"""TOML configuration with strict validation.

The config selects repos, agents and review policy only. Agent flags, the
process limits' existence and the token handling are fixed in code, so no
config value can widen what an agent may do.
"""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import limits
from .suggestions import DEFAULT_TEST_PATHS

AGENTS = ("claude", "codex", "opencode", "agy")  # the agent types: each has a fixed adapter in agents/
# An agent is one of the types, or a further reviewer of a type named "<type>-<name>" (e.g. "codex-sol"),
# with its own model and effort. Its type alone picks the adapter, so the locked flags still apply.
_AGENT_NAME_RE = re.compile(rf"({'|'.join(AGENTS)})(-[a-z0-9]+)*")  # fullmatch
_FROM_LINE_RE = re.compile(r"^\s*(\*{1,2}|_{1,2}|`{1,2})?from\s*:", re.IGNORECASE)
TOKEN_OWNER = "@token-owner"
_REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")  # on GitHub: owner/name
_FORGEJO_REPO_RE = re.compile(r"^([A-Za-z0-9.-]+(?::\d+)?)/[A-Za-z0-9_.-]+/[A-Za-z0-9._-]+$")  # host/owner/name
_DURATION_RE = re.compile(r"^(\d+)\s*([smhd])$")
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_MEMORY_RE = re.compile(r"^\d+[KMG]$")


class ConfigError(ValueError):
    pass


def agent_type(name):
    """The type of an agent, by its name: "codex" for "codex" and "codex-sol"."""
    return name.split("-", 1)[0]


def parse_duration(value, key):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    match = _DURATION_RE.match(str(value).strip())
    if not match:
        raise ConfigError(f"{key}: expected a duration like '90s', '20m', '14d', got {value!r}")
    return int(match.group(1)) * _DURATION_UNITS[match.group(2)]


@dataclass(frozen=True)
class AgentConfig:
    name: str
    command: str
    model: str = ""
    effort: str = ""
    memory_max: str = "3G"
    tasks_max: int = 512
    mode: str = "shell"  # codex only: "shell" | "inline"
    max_parallel: int = 1  # reviews this reviewer may run at once

    @property
    def type(self):
        return agent_type(self.name)


def extract_from_tag(body):
    """Return the sender name from a leading `From: <name>` line in a PR body, or None.

    Only the first non-empty line is inspected; simple Markdown emphasis (e.g. `**From:**`) is tolerated.
    """
    for line in (body or "").splitlines():
        if not line.strip():
            continue
        match = _FROM_LINE_RE.match(line)
        if not match:
            return None
        sender = line[match.end():].strip()
        marker = match.group(1)
        if marker:
            if sender.startswith(marker):
                sender = sender.removeprefix(marker).lstrip()
            else:
                sender = sender.removesuffix(marker).rstrip()
        return sender or None
    return None


@dataclass(frozen=True)
class ReviewerRule:
    match: tuple  # non-empty strings matched case-insensitively as substrings of the From: value
    agents: tuple  # the reviewers to choose from, best first among equals


@dataclass(frozen=True)
class SmartReviewerConfig:
    rules: tuple  # ordered ReviewerRule entries; first match wins
    fallback: str

    @property
    def agents(self):
        return tuple(dict.fromkeys([*(agent for rule in self.rules for agent in rule.agents), self.fallback]))

    def _match(self, body):
        """The reviewers a PR body may go to, best first among equals, and why."""
        sender = extract_from_tag(body)
        lowered = (sender or "").lower()
        rule = next((rule for rule in self.rules if sender is not None
                     and any(pattern.lower() in lowered for pattern in rule.match)), None)
        if rule is not None:
            return rule.agents, f"From: {sender!r}"
        candidates = tuple(dict.fromkeys([self.fallback, *self.agents]))  # all of them; the fallback first
        return candidates, (f"From: {sender!r} unmatched" if sender is not None else "no leading From: tag")

    def competing(self, bodies):
        """The reviewers a choice for one of these PR bodies ranks: those of a choice between several."""
        return tuple(dict.fromkeys(agent for body in bodies for group in (self._match(body)[0],) if len(group) > 1
                                   for agent in group))

    def choose(self, body, headroom=None):
        """Select (agent, fallback_agent_or_None, reason) from a PR body: the reviewers of the first rule its
        From: line matches, or every reviewer, ranked by what their plans leave (headroom: agent ->
        limits.Headroom; one missing is unknown, and among equals the first listed comes first). The runner-up is
        the fallback; a rule with one reviewer falls back to the fallback."""
        candidates, why = self._match(body)
        headroom, unknown = headroom or {}, limits.Headroom()
        ranked = sorted(candidates, key=lambda agent: headroom.get(agent, unknown).rank())
        chosen = ranked[0]
        fallback = ranked[1] if len(ranked) > 1 else (self.fallback if self.fallback != chosen else None)
        if len(ranked) > 1:
            why += " -> " + ", ".join(f"{agent} ({headroom.get(agent, unknown).note})" for agent in ranked)
        return chosen, fallback, f"{why} -> {chosen}" + (f", then {fallback}" if fallback else "")

    def stand_ins(self, body, busy, free):
        """The PR body's reviewers that may take over a review queued for `busy` while it reviews something else:
        those that are free (an iterable of names), best first among equals."""
        free = set(free)
        return tuple(agent for agent in self._match(body)[0] if agent != busy and agent in free)

    def stand_in(self, body, busy, free, headroom=None):
        """The best-ranked of stand_ins whose plan is ready (headroom as for choose; an unknown one counts as
        ready), or None."""
        headroom, unknown = headroom or {}, limits.Headroom()
        ready = [agent for agent in self.stand_ins(body, busy, free) if headroom.get(agent, unknown).ready]
        return min(ready, key=lambda agent: headroom.get(agent, unknown).rank(), default=None)


@dataclass(frozen=True)
class RepoConfig:
    name: str
    agents: tuple
    authors: tuple
    project_docs: bool
    max_changed_files: int
    max_diff_bytes: int
    diff_exclude: tuple
    test_paths: tuple
    post: bool
    extra_instructions: str
    smart_reviewer: SmartReviewerConfig = None

    @property
    def owner(self):
        return self.name.split("/")[-2]

    @property
    def all_agents(self):
        return self.smart_reviewer.agents if self.smart_reviewer is not None else self.agents


@dataclass(frozen=True)
class ServiceConfig:
    paused: bool = False
    review_timeout: int = 40 * 60
    settle: int = 3 * 60
    max_reviews_per_day: int = 30
    bootstrap: str = "baseline"
    retain_jobs: int = 14 * 86400
    max_attempts: int = 3
    combine_wait: int = 30 * 60  # how long a finished review waits for a queued review of its commit (see pipeline.due)
    min_limit_left: int = 10  # percent of each plan usage limit reviews leave you; 0: don't check
    max_running: int = 0  # reviews the worker may run at once, of all reviewers together; 0: no limit


@dataclass(frozen=True)
class Config:
    service: ServiceConfig
    agents: dict
    repos: dict = field(default_factory=dict)
    path: Path = None

    def repo(self, name):
        return self.repos.get(name.lower())


_SERVICE_KEYS = {"paused", "review_timeout", "settle", "max_reviews_per_day", "bootstrap", "retain_jobs", "max_attempts",
                 "combine_wait", "min_limit_left", "max_running"}
_REPO_KEYS = {"agents", "smart_reviewer", "authors", "project_docs", "max_changed_files", "max_diff_bytes",
              "diff_exclude", "test_paths", "post", "extra_instructions"}
_AGENT_KEYS = {"command", "model", "effort", "memory_max", "tasks_max", "mode", "max_parallel"}
_DEFAULTS = {
    "agents": ["claude", "codex"],
    "smart_reviewer": None,
    "authors": [TOKEN_OWNER],
    "project_docs": True,
    "max_changed_files": 300,
    "max_diff_bytes": 1_500_000,
    "diff_exclude": [
        "**/*.lock", "**/package-lock.json", "**/pnpm-lock.yaml", "**/yarn.lock",
        "**/Cargo.lock", "**/go.sum", "**/dist/**", "**/*.min.js",
    ],
    "test_paths": list(DEFAULT_TEST_PATHS),
    "post": True,
    "extra_instructions": "",
}


def _check_keys(table, allowed, where):
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}")


def _typed(value, kind, key):
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{key}: expected an integer")
    if not isinstance(value, kind):
        raise ConfigError(f"{key}: expected {kind.__name__}, got {type(value).__name__}")
    return value


def _str_list(value, key):
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{key}: expected a list of strings")
    return tuple(value)


def _check_agent_name(agent, key, agents_defined):
    _typed(agent, str, key)
    if agent not in agents_defined:
        hint = f" (add an [agents.{agent}] table)" if _AGENT_NAME_RE.fullmatch(agent) else ""
        raise ConfigError(f"{key}: unknown agent {agent!r}{hint}")
    return agent


def _parse_smart_reviewer(table, where, agents_defined):
    if isinstance(table, SmartReviewerConfig):
        return table
    if not isinstance(table, dict):
        raise ConfigError(f"{where}: expected a table")
    _check_keys(table, {"fallback", "rules"}, where)
    if "fallback" not in table:
        raise ConfigError(f"{where}: missing fallback")
    fallback = _check_agent_name(table["fallback"], f"{where}.fallback", agents_defined)
    if "rules" not in table:
        raise ConfigError(f"{where}: missing rules")
    raw_rules = table["rules"]
    if not isinstance(raw_rules, list) or not raw_rules:
        raise ConfigError(f"{where}.rules: expected a non-empty list of rule tables")
    rules = []
    for index, item in enumerate(raw_rules):
        item_where = f"{where}.rules[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{item_where}: expected a table")
        _check_keys(item, {"match", "agent", "agents"}, item_where)
        if "match" not in item:
            raise ConfigError(f"{item_where}: missing match")
        if ("agent" in item) == ("agents" in item):
            raise ConfigError(f"{item_where}: set either agent or agents")
        raw_match = item["match"]
        if isinstance(raw_match, str):
            patterns = (raw_match.strip(),)
        elif isinstance(raw_match, list) and all(isinstance(p, str) for p in raw_match):
            patterns = tuple(p.strip() for p in raw_match)
        else:
            raise ConfigError(f"{item_where}.match: expected a string or list of strings")
        if not patterns or any(not p for p in patterns):
            raise ConfigError(f"{item_where}.match: expected non-empty pattern(s)")
        if "agent" in item:
            agents = (_check_agent_name(item["agent"], f"{item_where}.agent", agents_defined),)
        else:
            agents = _str_list(item["agents"], f"{item_where}.agents")
            if not agents:
                raise ConfigError(f"{item_where}.agents: expected at least one agent")
            if len(set(agents)) != len(agents):
                raise ConfigError(f"{item_where}.agents: duplicate agent")
            for agent in agents:
                _check_agent_name(agent, f"{item_where}.agents", agents_defined)
        rules.append(ReviewerRule(match=patterns, agents=agents))
    return SmartReviewerConfig(rules=tuple(rules), fallback=fallback)


def _repo_settings(table, base, where, agents_defined):
    _check_keys(table, _REPO_KEYS, where)
    if "agents" in table and "smart_reviewer" in table:
        raise ConfigError(f"{where}: smart_reviewer is not compatible with setting agents (single-reviewer mode only)")
    merged = dict(base)
    merged.update(table)
    if "smart_reviewer" in table:
        smart_reviewer = _parse_smart_reviewer(table["smart_reviewer"], f"{where}.smart_reviewer", agents_defined)
        agents = ()
    elif "agents" in table:
        smart_reviewer = None
        agents = _str_list(table["agents"], f"{where}.agents")
        for agent in agents:
            _check_agent_name(agent, f"{where}.agents", agents_defined)
        if len(set(agents)) != len(agents):
            raise ConfigError(f"{where}.agents: duplicate agent")
    elif base.get("smart_reviewer") is not None:
        smart_reviewer = _parse_smart_reviewer(base["smart_reviewer"], f"{where}.smart_reviewer", agents_defined)
        agents = ()
    else:
        smart_reviewer = None
        agents = _str_list(merged["agents"], f"{where}.agents")
        for agent in agents:
            _check_agent_name(agent, f"{where}.agents", agents_defined)
        if len(set(agents)) != len(agents):
            raise ConfigError(f"{where}.agents: duplicate agent")
    authors = tuple(a.lower() for a in _str_list(merged["authors"], f"{where}.authors"))
    return {
        "agents": agents,
        "smart_reviewer": smart_reviewer,
        "authors": authors,
        "project_docs": _typed(merged["project_docs"], bool, f"{where}.project_docs"),
        "max_changed_files": _typed(merged["max_changed_files"], int, f"{where}.max_changed_files"),
        "max_diff_bytes": _typed(merged["max_diff_bytes"], int, f"{where}.max_diff_bytes"),
        "diff_exclude": _str_list(merged["diff_exclude"], f"{where}.diff_exclude"),
        "test_paths": _str_list(merged["test_paths"], f"{where}.test_paths"),
        "post": _typed(merged["post"], bool, f"{where}.post"),
        "extra_instructions": _typed(merged["extra_instructions"], str, f"{where}.extra_instructions"),
    }


def _agent(name, table):
    where = f"agents.{name}"
    _check_keys(table, _AGENT_KEYS, where)
    values = {"command": agent_type(name)}
    values.update(table)
    for key in ("command", "model", "effort", "memory_max", "mode"):
        if key in values:
            _typed(values[key], str, f"{where}.{key}")
    for key in ("tasks_max", "max_parallel"):
        if key in values:
            _typed(values[key], int, f"{where}.{key}")
    if values.get("max_parallel", 1) < 1:
        raise ConfigError(f"{where}.max_parallel: expected 1 or more")
    if "memory_max" in values and not _MEMORY_RE.match(values["memory_max"]):
        raise ConfigError(f"{where}.memory_max: expected e.g. '3G' or '512M'")
    if values.get("mode", "shell") not in ("shell", "inline"):
        raise ConfigError(f"{where}.mode: expected 'shell' or 'inline'")
    if agent_type(name) != "codex" and values.get("mode", "shell") != "shell":
        raise ConfigError(f"{where}.mode: only codex supports 'inline'")
    return AgentConfig(name=name, **values)


def parse(data, path=None):
    _check_keys(data, {"service", "defaults", "agents", "repo"}, "config")
    service_table = data.get("service", {})
    _check_keys(service_table, _SERVICE_KEYS, "service")
    service = ServiceConfig(
        paused=_typed(service_table.get("paused", False), bool, "service.paused"),
        review_timeout=parse_duration(service_table.get("review_timeout", "40m"), "service.review_timeout"),
        settle=parse_duration(service_table.get("settle", "3m"), "service.settle"),
        max_reviews_per_day=_typed(service_table.get("max_reviews_per_day", 30), int, "service.max_reviews_per_day"),
        bootstrap=service_table.get("bootstrap", "baseline"),
        retain_jobs=parse_duration(service_table.get("retain_jobs", "14d"), "service.retain_jobs"),
        max_attempts=_typed(service_table.get("max_attempts", 3), int, "service.max_attempts"),
        combine_wait=parse_duration(service_table.get("combine_wait", "30m"), "service.combine_wait"),
        min_limit_left=_typed(service_table.get("min_limit_left", 10), int, "service.min_limit_left"),
        max_running=_typed(service_table.get("max_running", 0), int, "service.max_running"),
    )
    if service.max_running < 0:
        raise ConfigError("service.max_running: expected 0 (no limit) or more")
    if not 0 <= service.min_limit_left <= 100:
        raise ConfigError("service.min_limit_left: expected a percentage from 0 to 100")
    if service.bootstrap not in ("baseline", "review"):
        raise ConfigError("service.bootstrap: expected 'baseline' or 'review'")

    agents_table = data.get("agents", {})
    if not isinstance(agents_table, dict):
        raise ConfigError("agents: use [agents.<name>] tables")
    for name in agents_table:
        if not _AGENT_NAME_RE.fullmatch(name):
            raise ConfigError(f"agents: unknown agent {name!r}: expected {', '.join(AGENTS)}, or a further "
                              "reviewer named <type>-<name>, such as codex-sol")
        if not isinstance(agents_table[name], dict):
            raise ConfigError(f"agents.{name}: expected a table")
    # Every type's own agent always exists; further reviewers follow in the order the config lists them.
    agents = {name: _agent(name, agents_table.get(name, {}))
              for name in dict.fromkeys([*AGENTS, *agents_table])}

    # Validate [defaults] on its own so errors there are reported even with no repos.
    base = _repo_settings(data.get("defaults", {}), _DEFAULTS, "defaults", agents)
    repos = {}
    repo_tables = data.get("repo", [])
    if not isinstance(repo_tables, list):
        raise ConfigError("repo: use [[repo]] tables")
    for index, table in enumerate(repo_tables):
        where = f"repo[{index}]"
        if "name" not in table:
            raise ConfigError(f"{where}: missing name")
        name = table["name"]
        forgejo = _FORGEJO_REPO_RE.match(name) if isinstance(name, str) else None
        if not isinstance(name, str) or not (_REPO_RE.match(name) or forgejo):
            raise ConfigError(f"{where}.name: expected 'owner/repo' (GitHub) or 'host/owner/repo' (Forgejo), "
                              f"got {name!r}")
        if forgejo and forgejo.group(1).lower() in ("github.com", "www.github.com"):
            raise ConfigError(f"{where}.name: a GitHub repo is named 'owner/repo', got {name!r}")
        if name.lower() in repos:
            raise ConfigError(f"{where}.name: duplicate repo {name}")
        settings = _repo_settings({k: v for k, v in table.items() if k != "name"}, base, where, agents)
        repos[name.lower()] = RepoConfig(name=name, **settings)
    return Config(service=service, agents=agents, repos=repos, path=path)


def load(path):
    path = Path(path)
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"config not found: {path} (copy config.example.toml there)") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return parse(data, path)


class ConfigWatcher:
    """Reload the config when its mtime changes; keep the last good one on errors."""

    def __init__(self, path, log):
        self.path = Path(path)
        self.log = log
        self.mtime = None
        self.current = None

    def get(self):
        try:
            mtime = self.path.stat().st_mtime_ns
        except OSError:
            mtime = None
        if self.current is None or mtime != self.mtime:
            try:
                self.current = load(self.path)
                if self.mtime is not None:
                    self.log.info("config reloaded from %s", self.path)
            except ConfigError as exc:
                if self.current is None:
                    raise
                self.log.error("config reload failed, keeping previous config: %s", exc)
            self.mtime = mtime
        return self.current
