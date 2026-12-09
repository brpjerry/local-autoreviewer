# SPDX-License-Identifier: GPL-3.0-or-later
"""Tokens and cost of one review run, from the usage block its agent CLI reported (`jobs.usage_json`).

Claude Code and OpenCode report a cost themselves. Codex and Antigravity report only tokens, so their cost is
estimated from PRICES. Either way it is what the tokens would cost at API list prices: a review run on a
subscription plan is paid for out of the plan's usage limits, not per token."""

PRICES_AS_OF = "2026-12-08"
# USD per million tokens at the Standard tier: (input, cached input, output). Output includes reasoning tokens.
# OpenAI, https://developers.openai.com/api/docs/pricing: the short-context price (up to 272K input tokens in a
# request). A review's counts add up many requests, so the long-context price, double, can't be told apart.
# Google, https://aistudio.google.com/docs/pricing: thinking tokens are billed as output.
PRICES = {
    "gpt-6.2-astra": (8.00, 0.40, 40.00),
    "gpt-6-astra": (10.00, 1.00, 50.00),
    "gpt-6.1-sol": (2.00, 0.10, 10.00),
    "gpt-6.2-sol": (2.00, 0.10, 10.00),
    "gemini-4-neon": (3.00, 0.15, 15.00),
}
# Antigravity's model IDs name a thinking level after the model, as in gemini-4-neon-high.
_LEVELS = ("-minimal", "-low", "-medium", "-high", "-xhigh")


def price(model):
    """(input, cached, output) USD per million tokens for a model, or None if it has no listed price."""
    model = (model or "").strip().lower()
    if model in PRICES:
        return PRICES[model]
    for level in _LEVELS:
        if model.endswith(level) and model.removesuffix(level) in PRICES:
            return PRICES[model.removesuffix(level)]
    return None


# The token counts each type's usage block may carry; a block with none of them has no counts.
_KEYS = {
    "claude": ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"),
    "codex": ("input_tokens", "cached_input_tokens", "output_tokens"),
    "agy": ("input_tokens", "cache_read_tokens", "output_tokens"),
    "opencode": ("input", "cache_read", "cache_write", "output", "reasoning"),
}


def _count(usage, *keys):
    total = 0
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            total += value
    return total


def tokens(agent_type, usage):
    """{input, cached, output} from the usage block of an agent of a type (config.agent_type), or None when it
    has no counts. input is what was read without the cache, cache writes included; cached is cache reads;
    output includes reasoning. Each CLI counts these differently: see docs/agent-cli-notes.md."""
    if not isinstance(usage, dict) or not any(key in usage for key in _KEYS.get(agent_type, ())):
        return None
    if agent_type == "claude":  # three disjoint input counts; thinking within output
        return {"input": _count(usage, "input_tokens", "cache_creation_input_tokens"),
                "cached": _count(usage, "cache_read_input_tokens"), "output": _count(usage, "output_tokens")}
    if agent_type == "codex":  # input includes the cached tokens, output the reasoning
        cached = _count(usage, "cached_input_tokens")
        return {"input": max(_count(usage, "input_tokens") - cached, 0), "cached": cached,
                "output": _count(usage, "output_tokens")}
    if agent_type == "agy":  # cache reads apart from input; thinking within output
        return {"input": _count(usage, "input_tokens"), "cached": _count(usage, "cache_read_tokens"),
                "output": _count(usage, "output_tokens")}
    # opencode, summed over its steps by the adapter: reasoning apart from output
    return {"input": _count(usage, "input", "cache_write"), "cached": _count(usage, "cache_read"),
            "output": _count(usage, "output", "reasoning")}


def cost(agent_type, model, record):
    """(USD, estimated) for one run's usage record, or (None, False) when there is no figure: the CLI reported
    none and the model has no listed price, or there are no token counts."""
    reported = record.get("total_cost_usd")
    if isinstance(reported, (int, float)) and not isinstance(reported, bool) and reported >= 0:
        return float(reported), False
    counts, rates = tokens(agent_type, record.get("usage")), price(model)
    if counts is None or rates is None:
        return None, False
    return sum(counts[key] * rate for key, rate in zip(("input", "cached", "output"), rates)) / 1_000_000, True
