# SPDX-License-Identifier: GPL-3.0-or-later
import unittest

from tests.helpers import ROOT  # noqa: F401  (puts src/ on sys.path)
from local_autoreviewer import costs


class TokenTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_each_clis_counts_become_uncached_input_cache_reads_and_output(self):
        # Shapes as each adapter saves them; see docs/agent-cli-notes.md for how each CLI counts.
        for agent_type, usage, expected in (
                # Claude Code: input, cache writes and cache reads are disjoint; thinking is within output.
                ("claude", {"input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 3000,
                            "output_tokens": 40, "output_tokens_details": {"thinking_tokens": 30}},
                 {"input": 210, "cached": 3000, "output": 40}),
                # Codex: input includes the cached tokens; reasoning is within output.
                ("codex", {"input_tokens": 5000, "cached_input_tokens": 4000, "cache_write_input_tokens": 0,
                           "output_tokens": 70, "reasoning_output_tokens": 50},
                 {"input": 1000, "cached": 4000, "output": 70}),
                # Antigravity: cache reads apart from input; thinking within output (total = input + output).
                ("agy", {"input_tokens": 600, "cache_read_tokens": 9000, "output_tokens": 80, "thinking_tokens": 60,
                         "total_tokens": 680},
                 {"input": 600, "cached": 9000, "output": 80}),
                # OpenCode: reasoning apart from output; cache writes are input read without the cache.
                ("opencode", {"input": 300, "output": 20, "reasoning": 90, "cache_read": 7000, "cache_write": 5},
                 {"input": 305, "cached": 7000, "output": 110}),
                # A CLI that leaves out a cache count it had nothing for.
                ("codex", {"input_tokens": 10, "output_tokens": 5}, {"input": 10, "cached": 0, "output": 5}),
                ("claude", {"input_tokens": 10}, {"input": 10, "cached": 0, "output": 0})):
            with self.subTest(agent_type=agent_type, usage=usage):
                self.assertEqual(costs.tokens(agent_type, usage), expected)

    # Bugs caught: 0, False positives: 0
    def test_no_counts_is_none_not_zero(self):
        for agent_type, usage in (("codex", None), ("codex", {}), ("claude", "junk"), ("agy", {"total_tokens": 9}),
                                  ("unknown", {"input_tokens": 5})):
            with self.subTest(agent_type=agent_type, usage=usage):
                self.assertIsNone(costs.tokens(agent_type, usage))
        # A count that isn't a non-negative integer is left out rather than trusted.
        self.assertEqual(costs.tokens("codex", {"input_tokens": "9", "cached_input_tokens": -4, "output_tokens": True}),
                         {"input": 0, "cached": 0, "output": 0})


class CostTests(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_a_reported_cost_wins_over_an_estimate(self):
        record = {"usage": {"input_tokens": 1_000_000, "output_tokens": 0}, "total_cost_usd": 0.25}
        self.assertEqual(costs.cost("claude", "gpt-6.2-astra", record), (0.25, False))
        self.assertEqual(costs.cost("opencode", "opencode/free", {"total_cost_usd": 0}), (0.0, False))

    # Bugs caught: 0, False positives: 0
    def test_an_estimate_prices_uncached_cached_and_output_tokens_apart(self):
        price_in, price_cached, price_out = costs.PRICES["gpt-6.2-astra"]
        record = {"usage": {"input_tokens": 3_000_000, "cached_input_tokens": 2_000_000, "output_tokens": 500_000}}
        usd, estimated = costs.cost("codex", "gpt-6.2-astra", record)
        self.assertTrue(estimated)
        self.assertAlmostEqual(usd, price_in + 2 * price_cached + 0.5 * price_out)

    # Bugs caught: 0, False positives: 0
    def test_antigravitys_thinking_level_is_not_part_of_the_model(self):
        self.assertEqual(costs.price("gemini-4-neon-high"), costs.PRICES["gemini-4-neon"])
        self.assertEqual(costs.price(" GPT-6.1-Sol "), costs.PRICES["gpt-6.1-sol"])
        self.assertIsNone(costs.price("gemini-4-neon-turbo"))

    # Bugs caught: 0, False positives: 0
    def test_no_figure_without_a_price_or_counts(self):
        counted = {"usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}}
        for agent_type, model, record in (("codex", "", counted),  # codex's default model: unknown
                                          ("claude", "opus", {"usage": {"input_tokens": 5}}),  # nothing reported
                                          ("codex", "gpt-6.2-astra", {"usage": {}}),
                                          ("codex", "gpt-6.2-astra", {"total_cost_usd": -1}),
                                          ("codex", "gpt-6.2-astra", {"total_cost_usd": True})):
            with self.subTest(model=model, record=record):
                self.assertEqual(costs.cost(agent_type, model, record), (None, False))

    # Bugs caught: 0, False positives: 0
    def test_every_listed_price_is_whole(self):
        # Guards hand edits of the table: three positive prices, the cache cheapest and output dearest.
        for model, rates in costs.PRICES.items():
            with self.subTest(model=model):
                self.assertEqual(model, model.lower())
                self.assertEqual(len(rates), 3)
                cached, uncached, output = rates[1], rates[0], rates[2]
                self.assertTrue(0 < cached <= uncached <= output)


if __name__ == "__main__":
    unittest.main()
