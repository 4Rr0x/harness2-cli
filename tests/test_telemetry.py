# Copyright 2026 The Harness2 Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for Canonical Telemetry Normalization Layer."""

import unittest

from harness2.core.telemetry import NormalizedTelemetry, TelemetryNormalizer


class TestTelemetryNormalization(unittest.TestCase):
    def test_openai_cumulative_snapshots_not_summed(self):
        # Codex CLI emits cumulative usage at every turn
        turn_1 = {
            "prompt_tokens": 100_000,
            "completion_tokens": 1_000,
            "total_tokens": 101_000,
            "prompt_tokens_details": {"cached_tokens": 90_000},
            "completion_tokens_details": {"reasoning_tokens": 500},
        }
        turn_2 = {
            "prompt_tokens": 120_000,
            "completion_tokens": 2_500,
            "total_tokens": 122_500,
            "prompt_tokens_details": {"cached_tokens": 110_000},
            "completion_tokens_details": {"reasoning_tokens": 1_200},
        }
        turns = [turn_1, turn_2]

        norm = TelemetryNormalizer.normalize_openai(turns, is_cumulative=True)
        # Should pick the final snapshot (turn_2), NOT sum turn_1 + turn_2
        self.assertEqual(norm.gross_input_tokens, 120_000)
        self.assertEqual(norm.cached_input_tokens, 110_000)
        self.assertEqual(norm.uncached_input_tokens, 10_000)
        self.assertEqual(norm.output_tokens, 2_500)
        self.assertEqual(norm.reasoning_tokens, 1_200)

        # Net compute = uncached (10k) + output (2.5k) = 12.5k
        self.assertEqual(norm.net_compute_tokens, 12_500)
        self.assertAlmostEqual(norm.cache_hit_rate, 110_000 / 120_000, places=3)

    def test_reasoning_tokens_never_added_twice(self):
        # Verify reasoning tokens do not double-count in net compute or total
        usage = {
            "prompt_tokens": 50_000,
            "completion_tokens": 5_000,
            "total_tokens": 55_000,
            "prompt_tokens_details": {"cached_tokens": 40_000},
            "completion_tokens_details": {"reasoning_tokens": 2_000},
        }
        norm = TelemetryNormalizer.normalize_openai(usage)
        # Uncached input = 10,000; Output = 5,000 (which contains 2,000 reasoning)
        # Net compute MUST be 10,000 + 5,000 = 15,000 (NOT 17,000!)
        self.assertEqual(norm.net_compute_tokens, 15_000)
        self.assertEqual(norm.output_tokens, 5_000)
        self.assertEqual(norm.reasoning_tokens, 2_000)

    def test_gemini_incremental_turn_deltas(self):
        # Gemini / AGY emits per-turn usageMetadata
        turn_1 = {
            "usageMetadata": {
                "promptTokenCount": 5_000,
                "cachedContentTokenCount": 20_000,
                "candidatesTokenCount": 800,
                "thoughtsTokenCount": 300,
            }
        }
        turn_2 = {
            "usageMetadata": {
                "promptTokenCount": 6_000,
                "cachedContentTokenCount": 25_000,
                "candidatesTokenCount": 1_200,
                "thoughtsTokenCount": 500,
            }
        }
        norm = TelemetryNormalizer.normalize_gemini([turn_1, turn_2])
        # Uncached input: 5k + 6k = 11k
        self.assertEqual(norm.uncached_input_tokens, 11_000)
        # Cached input: 20k + 25k = 45k
        self.assertEqual(norm.cached_input_tokens, 45_000)
        # Gross input: 11k + 45k = 56k
        self.assertEqual(norm.gross_input_tokens, 56_000)
        # Output: 800 + 1200 = 2000
        self.assertEqual(norm.output_tokens, 2_000)
        # Thoughts / Reasoning: 300 + 500 = 800
        self.assertEqual(norm.reasoning_tokens, 800)
        # Net compute: 11k + 2k = 13k
        self.assertEqual(norm.net_compute_tokens, 13_000)

    def test_anthropic_cache_read_and_creation(self):
        # Claude Code emits cache_read and cache_creation tokens
        usage = {
            "usage": {
                "input_tokens": 8_000,
                "cache_read_input_tokens": 30_000,
                "cache_creation_input_tokens": 2_000,
                "output_tokens": 1_500,
            }
        }
        norm = TelemetryNormalizer.normalize_anthropic(usage)
        # Fresh uncached compute includes fresh input (8k) + cache write (2k) = 10k
        self.assertEqual(norm.uncached_input_tokens, 10_000)
        self.assertEqual(norm.cached_input_tokens, 30_000)
        self.assertEqual(norm.gross_input_tokens, 40_000)
        self.assertEqual(norm.output_tokens, 1_500)
        # Net compute: 10k + 1.5k = 11.5k
        self.assertEqual(norm.net_compute_tokens, 11_500)

    def test_missing_values_preserved_as_none(self):
        norm = TelemetryNormalizer.normalize("unknown", {})
        self.assertIsNone(norm.uncached_input_tokens)
        self.assertIsNone(norm.cached_input_tokens)
        self.assertIsNone(norm.output_tokens)
        self.assertIsNone(norm.net_compute_tokens)

    def test_reasoning_tokens_exceeding_output_adjusts_output(self):
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 500,
            "completion_tokens_details": {"reasoning_tokens": 800},
        }
        norm = TelemetryNormalizer.normalize_openai(usage)
        # Output should be adjusted: 500 + 800 = 1300
        self.assertEqual(norm.output_tokens, 1300)
        self.assertEqual(norm.reasoning_tokens, 800)

    def test_deduplicate_session_tree(self):
        parent = NormalizedTelemetry(
            provider="openai",
            model="o3-mini",
            role="sol_coordinator",
            session_id="sess_parent",
            gross_input_tokens=10_000,
            cached_input_tokens=2_000,
            uncached_input_tokens=8_000,
            output_tokens=1_000,
            reasoning_tokens=500,
            wall_clock_seconds=12.0,
            tool_calls=2,
        )
        child = NormalizedTelemetry(
            provider="openai",
            model="o3-mini",
            role="luna_implementer",
            session_id="sess_child",
            parent_session_id="sess_parent",
            gross_input_tokens=5_000,
            cached_input_tokens=1_000,
            uncached_input_tokens=4_000,
            output_tokens=2_000,
            reasoning_tokens=1_000,
            wall_clock_seconds=18.0,
            tool_calls=4,
        )
        merged = TelemetryNormalizer.deduplicate_session_tree([parent, child])
        self.assertEqual(merged.session_id, "sess_parent")
        self.assertIn("sess_child", merged.child_session_ids)
        # Parent gross (10k) is kept to avoid double-counting child prompt input already in parent stream
        self.assertEqual(merged.gross_input_tokens, 10_000)
        # Outputs and tools are summed
        self.assertEqual(merged.output_tokens, 3_000)
        self.assertEqual(merged.tool_calls, 6)
        self.assertEqual(merged.wall_clock_seconds, 30.0)


if __name__ == "__main__":
    unittest.main()
