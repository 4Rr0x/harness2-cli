"""Advisor tokens live in usage.iterations only; the token columns must include them."""

import json
import tempfile
import unittest
from pathlib import Path

from harness2.telemetry.collectors import parse_claude_transcript
from harness2.telemetry.report import usage_report
from harness2.telemetry.store import TelemetryStore
from harness2.telemetry.sync import sync_all


def _usage(inp, read, write, out, **extra):
    return {
        "input_tokens": inp,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
        "output_tokens": out,
        **extra,
    }


def _line(mid, usage):
    msg = {"id": mid, "model": "claude-sonnet-5-5", "usage": usage, "content": []}
    return json.dumps({"type": "assistant", "sessionId": "s1", "message": msg})


class AdvisorIterationTest(unittest.TestCase):
    def test_advisor_iterations_are_counted_once(self):
        # As recorded: top-level equals the sum of the primary's own iterations; the advisor iteration is extra.
        advisor_turn = _usage(
            3,
            150,
            40,
            45,
            iterations=[
                _usage(1, 50, 10, 5, type="message"),
                _usage(9000, 0, 0, 700, type="advisor_message", model="claude-opus-5-5"),
                _usage(2, 100, 30, 40, type="message"),
            ],
        )
        plain_turn = _usage(3, 200, 20, 60)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "s1.jsonl"
        # The repeated line is how Claude Code writes one message across several rows.
        path.write_text(
            "\n".join(
                [_line("m1", advisor_turn), _line("m1", advisor_turn), _line("m2", plain_turn)]
            )
        )

        record, malformed = parse_claude_transcript(path)

        self.assertEqual(malformed, 0)
        self.assertEqual(record.cached_input_tokens, 50 + 100 + 200)
        self.assertEqual(record.cache_creation_tokens, 10 + 30 + 20)
        self.assertEqual(record.uncached_input_tokens, (1 + 9000 + 2 + 3) + (10 + 30 + 20))
        self.assertEqual(record.output_tokens, 5 + 700 + 40 + 60)
        self.assertEqual(record.model_round_trips, 2)

    def test_every_recorded_iterations_shape(self):
        own = _usage(3, 150, 40, 45)
        first, second = _usage(1, 50, 10, 5, type="message"), _usage(2, 100, 30, 40, type="message")
        advisor = _usage(9000, 7, 0, 700, type="advisor_message", model="claude-opus-5-5")
        plain, advised = 3 + 150 + 40 + 45, 3 + 150 + 40 + 45 + 9000 + 7 + 700
        shapes = {
            "absent": ({}, plain),
            "null": ({"iterations": None}, plain),
            "empty": ({"iterations": []}, plain),
            "one request": ({"iterations": [{**own, "type": "message"}]}, plain),
            "two requests": ({"iterations": [first, second]}, plain),
            "advisor between requests": ({"iterations": [first, advisor, second]}, advised),
        }
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, (extra, total) in shapes.items():
            with self.subTest(name):
                path = Path(tmp.name) / "s1.jsonl"
                path.write_text(_line("m1", {**own, **extra}))
                record, _ = parse_claude_transcript(path)
                self.assertEqual(record.gross_total_tokens, total)

    def test_parent_and_subagent_each_count_their_own_advisor(self):
        def advised(advisor_output):
            return _usage(
                1, 0, 0, 1,
                iterations=[
                    _usage(1, 0, 0, 1, type="message"),
                    _usage(0, 0, 0, advisor_output, type="advisor_message", model="claude-opus-5-5"),
                ],
            )  # fmt: skip

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        main = home / ".claude" / "projects" / "p" / "s1.jsonl"
        child = main.parent / "s1" / "subagents" / "agent-a1.jsonl"
        child.parent.mkdir(parents=True)
        main.write_text(_line("m1", advised(100)))
        child.write_text(_line("m2", advised(1000)))
        store = TelemetryStore(home / "telemetry.db")

        for force in (False, False, True):
            sync_all(
                store,
                platforms=("claude",),
                home_dir=home,
                hook_log_path=home / "none",
                force=force,
            )
            rows = store.query("SELECT session_id, gross_total_tokens FROM sessions")
            totals = {r["session_id"]: r["gross_total_tokens"] for r in rows}
            self.assertEqual(totals, {"s1": 102, "a1": 1002})

        # The totals are right, but the row has one model: Advisor tokens are reported under it.
        by_model = usage_report(store, period="all")["by_model"]
        self.assertEqual(list(by_model), ["claude/claude-sonnet-5-5"])
        self.assertEqual(by_model["claude/claude-sonnet-5-5"]["net_compute_tokens"], 1104)


if __name__ == "__main__":
    unittest.main()
