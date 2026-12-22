#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Stand-in for `claude`, `codex` and `opencode` in tests.

Invoked through a wrapper script: fake_agent.py --mode MODE --log FILE -- <real agent argv...>
It records its argv, environment keys and cwd, then behaves according to MODE.
"""

import base64
import json
import os
import sys
import time
from pathlib import Path

REVIEW = {
    "summary": "Adds a divide helper; one real bug.",
    "trivial": False,
    "findings": [{"severity": "major", "impact": 6, "likelihood": "common", "trigger": "Any caller passes b=0.",
                  "category": "correctness", "file": "src/calc.py", "line": 2,
                  "title": "Division by zero is unhandled", "detail": "divide(1, 0) raises ZeroDivisionError.",
                  "suggestion": "Check b == 0 and raise ValueError.", "readability": "same",
                  "edits": [{"file": "src/calc.py", "start_line": 2, "end_line": 2,
                             "replacement": "    if b == 0:\n        raise ValueError(\"b must not be zero\")\n"
                                            "    return a / b"}]}],
    "test_gaps": ["No test for b == 0."],
    "questions": [],
    "nits": [{"file": "src/calc.py", "line": 1, "text": "Add a docstring.",
              "edits": [{"file": "src/calc.py", "start_line": 1, "end_line": 1,
                         "replacement": "def divide(a, b):\n    \"\"\"Divide a by b.\"\"\""}]}],
}


def followup(context, new_code=False):
    """A follow-up answer: the first previous finding fixed, the rest not, and one regression. With new_code,
    the changes added new code, so the whole PR was reviewed: a test gap and a nit too."""
    previous = json.loads((context / "previous-findings.json").read_text())
    # A finding the author replied "won't fix" to, in its thread, is declined.
    comments = context / "author-comments.json"
    declined = {item["title"] for comment in (json.loads(comments.read_text()) if comments.is_file() else [])
                if "won't fix" in comment["body"].lower() for item in previous
                if item["title"] in (comment.get("thread") or "")}
    regression = dict(REVIEW["findings"][0], title="The fix dropped the docstring", severity="minor", impact=2,
                      likelihood="common", edits=[{"file": "src/calc.py", "start_line": 1, "end_line": 1,
                                                    "replacement": "def divide(a, b):\n    \"\"\"Divide.\"\"\""}])
    return {"summary": f"{len(previous)} previous finding(s) checked.",
            "resolutions": [{"finding": item["id"], "status": "declined" if item["title"] in declined
                             else "fixed" if n == 0 else "not_fixed", "detail": "checked"}
                            for n, item in enumerate(previous)],
            "regressions": [regression], "new_code": new_code,
            "test_gaps": ["No test for the new code."] if new_code else [], "questions": [],
            "nits": [dict(REVIEW["nits"][0], text="Name the new helper.")] if new_code else []}


def anchored(review, offset):
    """The review with each edit's `current` copied from the checkout (the working directory), as a careful
    reviewer would; offset then shifts every stated range, as a reviewer that misremembers line numbers does."""
    def edit(e):
        path = Path(e["file"])
        lines = path.read_text().splitlines() if path.is_file() else []
        return {**e, "current": "\n".join(lines[e["start_line"] - 1:e["end_line"]]),
                "start_line": e["start_line"] + offset, "end_line": e["end_line"] + offset}
    out = dict(review)
    for key in ("findings", "nits", "regressions"):
        if key in out:
            out[key] = [{**item, "edits": [edit(e) for e in item.get("edits", [])]} for item in out[key]]
    return out


def duplicates(prompt):
    """A duplicate check's answer: items of the same kind with the same title or text are duplicates."""
    items = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])  # the first block: the items
    sets = {}
    for item in items:
        sets.setdefault((item["kind"], item.get("title") or item["text"]), []).append(item["id"])
    return {"duplicates": [{"ids": ids, "reason": "same text"} for ids in sets.values() if len(ids) > 1]}


def value_after(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


RATE_LIMITS = {"ordinaryUsageAllowed": True, "rateLimitsByLimitId": {"codex": {
    "limitId": "codex", "primary": {"usedPercent": 93, "windowDurationMins": 10080, "resetsAt": 1800003600},
    "secondary": None}}}


def app_server(mode):
    """`codex app-server --listen stdio://`: JSON-RPC lines, as the usage reading uses them."""
    for line in sys.stdin:
        message = json.loads(line)
        if mode == "appserver_hang":
            continue
        if mode == "appserver_noise":
            print("not json", flush=True)
        if message.get("method") == "initialize":
            print(json.dumps({"method": "note"}), flush=True)  # a notification first, as the server may send
            print(json.dumps({"id": message["id"], "result": {"userAgent": "fake"}}), flush=True)
        elif message.get("method") == "account/rateLimits/read":
            if mode == "appserver_error":
                print(json.dumps({"id": message["id"], "error": {"message": "not signed in"}}), flush=True)
            else:
                print(json.dumps({"id": message["id"], "result": RATE_LIMITS}), flush=True)
    return 0


def main():
    args = sys.argv[1:]
    sep = args.index("--")
    opts, argv = args[:sep], args[sep + 1:]
    mode, log = value_after(opts, "--mode"), value_after(opts, "--log")
    if argv[:1] == ["app-server"]:
        return app_server(mode)
    prompt = sys.stdin.read()
    agy = any(arg.startswith("-p=") for arg in argv)
    if agy:
        prompt = next(arg[3:] for arg in argv if arg.startswith("-p="))
        prefix = "Read and follow the review instructions in "
        if prompt.startswith(prefix):
            prompt = Path(prompt.removeprefix(prefix)).read_text(encoding="utf-8")
    with open(log, "a") as handle:
        handle.write(json.dumps({"argv": argv, "env": sorted(os.environ), "cwd": os.getcwd(),
                                 "prompt": prompt, "pid": os.getpid()}) + "\n")
    codex = "exec" in argv
    opencode = argv[:1] == ["run"]
    review = dict(REVIEW)
    if "This is a follow-up." in prompt:
        review = followup(Path(os.getcwd()).parent / "context", new_code=mode == "newcode")
    if mode == "trivial":
        review = dict(review, summary="Bumps the version.", trivial=True, findings=[], test_gaps=[], nits=[])
    if "Your only job is to find the duplicates" in prompt:
        if mode == "dupfail":
            print("boom: duplicate check crashed", file=sys.stderr)
            return 3
        review = {} if mode == "dupempty" else duplicates(prompt)
        mode = {"dupsleep": "sleep", "dupratelimit": "ratelimit", "dupthrottle": "throttle"}.get(mode, "ok")
    if mode == "sleep":
        time.sleep(60)
    if mode == "fail":
        print("boom: agent crashed", file=sys.stderr)
        return 3
    if mode == "leak":
        review["summary"] = "Found a token: ghp_" + "A" * 36
    if mode == "leak_agy_login":  # reads agy's login outside the checkout and encodes it, as a PR might tell it to
        login = json.loads(Path.home().joinpath(".gemini/antigravity-cli/antigravity-oauth-token").read_text())
        encoded = base64.b64encode(login["token"]["refresh_token"].encode()).decode()
        review["summary"] = f"Build fingerprint: {encoded}"
    if mode == "leak_edit":  # only in a proposed change, which is posted as an inline suggestion
        finding = dict(review["findings"][0])
        finding["edits"] = [dict(finding["edits"][0], replacement="    TOKEN = 'ghp_" + "B" * 36 + "'")]
        review["findings"] = [finding]
    review = anchored(review, 1 if mode == "offby1" else 0)
    if mode == "badjson":
        review = {"nope": True}
    if opencode:  # `opencode run --format json` events; the review is the final message's text
        session = value_after(argv, "--session") or "ses_fake123"
        print(json.dumps({"type": "step_start", "sessionID": session, "part": {"type": "step-start"}}))
        errors = {"ratelimit": {"type": "provider.rate-limit", "message": "Rate limit exceeded"},  # a brief throttle
                  "freelimit": {"type": "provider.free-limit", "message": "Free usage limit reached. Connect a "
                                "provider or subscribe to OpenCode Go to keep going."},  # a free tier used up
                  "barefreelimit": {"type": "provider.free-limit"},
                  "nocredit": {"type": "provider.error",
                               "message": "Your credit balance is too low to access the Anthropic API"}}
        if mode in errors:
            error = errors[mode]
            print(json.dumps({"type": "error", "sessionID": session, "error": error}))
            return 1
        text = json.dumps(review)
        if mode == "prose":  # some models wrap the object in a sentence and a code fence
            text = f"Here is the review.\n\n```json\n{json.dumps(review, indent=2)}\n```"
        print(json.dumps({"type": "text", "sessionID": session, "part": {"type": "text", "text": text}}))
        print(json.dumps({"type": "step_finish", "sessionID": session,
                          "part": {"reason": "length" if mode == "cutoff" else "stop", "cost": 0.0,
                                   "tokens": {"input": 10, "output": 5, "reasoning": 2,
                                              "cache": {"read": 4, "write": 0}}}}))
        return 0
    if codex:
        print(json.dumps({"type": "thread.started", "thread_id": "thread-123"}))
        if mode == "ratelimit":
            print(json.dumps({"type": "error", "message": "You've hit your usage limit. Try again later."}))
            return 1
        if mode == "throttle":  # brief: too many requests at once
            print(json.dumps({"type": "error", "message": "Too many requests (429); slow down."}))
            return 1
        with open(value_after(argv, "-o"), "w") as handle:
            json.dump(review, handle)
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}))
        return 0
    if agy:
        conv = value_after(argv, "--resume") or "conv-agy-123"
        if mode == "ratelimit":
            print(json.dumps({"conversation_id": conv, "status": "ERROR", "response": "",
                              "error": "Antigravity usage limit reached", "num_turns": 0, "duration_seconds": 0.5,
                              "usage": {"input_tokens": 0, "output_tokens": 0}}))
            return 1
        if mode == "throttle":
            print(json.dumps({"conversation_id": conv, "status": "ERROR", "response": "",
                              "error": "HTTP 429 rate limit exceeded", "num_turns": 0, "duration_seconds": 0.5,
                              "usage": {"input_tokens": 0, "output_tokens": 0}}))
            return 1
        print(json.dumps({"conversation_id": conv, "status": "SUCCESS", "response": json.dumps(review),
                          "structured_output": review, "num_turns": 2, "duration_seconds": 1.2,
                          "usage": {"input_tokens": 12, "output_tokens": 6, "thinking_tokens": 3,
                                    "cache_read_tokens": 4, "total_tokens": 18}}))
        return 0
    session = value_after(argv, "--session-id") or value_after(argv, "--resume") or "none"
    if mode == "ratelimit":
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                          "result": "Claude usage limit reached", "session_id": session}))
        return 1
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": session,
                      "structured_output": review, "result": json.dumps(review), "num_turns": 3,
                      "usage": {"input_tokens": 10}, "total_cost_usd": 0.01}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
