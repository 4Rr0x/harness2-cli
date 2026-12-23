"""Advisor tokens live in usage.iterations only; the token columns must include them."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from harness2.telemetry.collectors import parse_claude_transcript
from harness2.telemetry.report import render_usage, usage_report
from harness2.telemetry.schema import SessionRecord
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


def _line(mid, usage, model="claude-sonnet-5-5"):
    msg = {"id": mid, "model": model, "usage": usage, "content": []}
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

        report = usage_report(store, period="all")
        # Preserve summaries grouped by the session's representative model.
        by_model = report["by_model"]
        self.assertEqual(list(by_model), ["claude/claude-sonnet-5-5"])
        self.assertEqual(by_model["claude/claude-sonnet-5-5"]["net_compute_tokens"], 1104)
        breakdown = report["claude_usage_by_model_role"]
        self.assertEqual(breakdown["sessions_with_breakdown"], 2)
        self.assertEqual(
            {(row["role"], row["model"]): row["gross_total_tokens"] for row in breakdown["usage"]},
            {
                ("primary", "claude-sonnet-5-5"): 2,
                ("subagent", "claude-sonnet-5-5"): 2,
                ("advisor", "claude-opus-5-5"): 1100,
            },
        )

    def test_mixed_models_unknown_advisor_and_legacy_coverage(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        transcript = home / ".claude" / "projects" / "example" / "s1.jsonl"
        transcript.parent.mkdir(parents=True)
        turn = _usage(
            3,
            4,
            5,
            6,
            iterations=[
                _usage(3, 4, 5, 6, type="message"),
                _usage(7, 0, 0, 8, type="advisor_message"),
            ],
        )
        transcript.write_text(
            "\n".join(
                [
                    _line("m1", turn),
                    _line("m1", turn, model=None),  # streamed repeat keeps the observed model
                    _line("m2", _usage(1, 0, 0, 2), model="claude-opus-5-6"),
                ]
            )
        )
        store = TelemetryStore(home / "telemetry.db")
        store.upsert_sessions(
            [SessionRecord("claude", "legacy", model="claude-sonnet-5-5", gross_total_tokens=100)]
        )
        sync_all(store, platforms=("claude",), home_dir=home, hook_log_path=home / "none")
        report = usage_report(store, period="all", platform="claude")
        attribution = report["claude_usage_by_model_role"]
        self.assertEqual(attribution["sessions_with_breakdown"], 1)
        self.assertEqual(attribution["sessions_without_breakdown"], 1)
        self.assertEqual(attribution["tokens_without_breakdown"]["gross_total_tokens"], 100)
        buckets = {(row["role"], row["model"]): row for row in attribution["usage"]}
        self.assertEqual(buckets[("advisor", None)]["gross_total_tokens"], 15)
        self.assertEqual(buckets[("primary", "claude-sonnet-5-5")]["cache_creation_tokens"], 5)
        self.assertEqual(buckets[("primary", "claude-opus-5-6")]["output_tokens"], 2)
        self.assertEqual(sum(row["gross_total_tokens"] for row in buckets.values()), 36)
        self.assertIn("unknown total=15", render_usage(report))

        # Simulate an older binary refreshing totals without refreshing the attribution column.
        with closing(sqlite3.connect(store.db_path)) as conn, conn:
            conn.execute("UPDATE sessions SET gross_total_tokens = 41 WHERE session_id = 's1'")
        stale = usage_report(store, period="all")["claude_usage_by_model_role"]
        self.assertEqual(stale["usage"], [])
        self.assertEqual(stale["tokens_without_breakdown"]["gross_total_tokens"], 141)

    def test_schema_upgrade_preserves_existing_rows_and_optional_tables(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for version in (1, 2):
            with self.subTest(version=version):
                db_path = Path(tmp.name) / f"version-{version}" / "telemetry.db"
                store = TelemetryStore(db_path)
                store.upsert_sessions(
                    [
                        SessionRecord(
                            "claude", "legacy", config_fingerprint="original", gross_total_tokens=17
                        )
                    ]
                )
                with closing(sqlite3.connect(db_path)) as conn, conn:
                    conn.execute("ALTER TABLE sessions DROP COLUMN usage_by_model_role_json")
                    conn.execute("DELETE FROM schema_migrations WHERE version > 1")
                    if version == 2:
                        conn.execute(
                            "INSERT INTO schema_migrations VALUES (2, '2026-01-01', 'private')"
                        )
                        conn.execute("CREATE TABLE delegation_events (event_id TEXT PRIMARY KEY)")
                        conn.execute("INSERT INTO delegation_events VALUES ('preserve-me')")
                store = TelemetryStore(db_path)
                self.assertEqual(store.schema_version(), 3)
                self.assertEqual(
                    store.query(
                        "SELECT config_fingerprint, gross_total_tokens, usage_by_model_role_json FROM sessions"
                    ),
                    [
                        {
                            "config_fingerprint": "original",
                            "gross_total_tokens": 17,
                            "usage_by_model_role_json": None,
                        }
                    ],
                )
                if version == 2:
                    self.assertEqual(
                        store.query("SELECT * FROM delegation_events"),
                        [{"event_id": "preserve-me"}],
                    )


if __name__ == "__main__":
    unittest.main()
