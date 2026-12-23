"""A forked Codex child repeats its parent's header; each rollout must stay its own session."""

import json
import tempfile
import unittest
from pathlib import Path

from harness2.telemetry.collectors import parse_codex_rollout
from harness2.telemetry.store import TelemetryStore
from harness2.telemetry.sync import sync_all

PARENT = "01a30000-0000-7000-8000-000000000001"
CHILD = "01a30000-0000-7000-8000-000000000002"
GUARDIAN = "01a30000-0000-7000-8000-000000000003"

PARENT_META = {"id": PARENT, "source": "vscode", "thread_source": "user"}
CHILD_META = {
    "id": CHILD,
    "forked_from_id": PARENT,
    "parent_thread_id": PARENT,
    "source": {"subagent": {"thread_spawn": {"parent_thread_id": PARENT, "depth": 1}}},
    "thread_source": "subagent",
}
GUARDIAN_META = {
    "id": GUARDIAN,
    "parent_thread_id": CHILD,
    "source": {"subagent": {"other": "guardian"}},
    "thread_source": "guardian_review",
}


def _meta(payload):
    return {"type": "session_meta", "payload": payload}


def _context(model):
    return {"type": "turn_context", "payload": {"model": model}}


def _tokens(total):
    usage = {"input_tokens": total - 10, "output_tokens": 10, "total_tokens": total}
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
    }


# As recorded: own header, the parent's header and turn context, then the child's own turn.
ROLLOUTS = {
    PARENT: [_meta(PARENT_META), _context("gpt-6.2-sol"), _tokens(9000)],
    CHILD: [
        _meta(CHILD_META),
        _meta(PARENT_META),
        _context("gpt-6.2-sol"),
        _context("gpt-6-luna"),
        _tokens(700),
    ],
    GUARDIAN: [_meta(GUARDIAN_META), _context("codex-auto-review"), _tokens(50)],
}
# session id -> (parent, model, total tokens)
EXPECTED = {
    PARENT: (None, "gpt-6.2-sol", 9000),
    CHILD: (PARENT, "gpt-6-luna", 700),
    GUARDIAN: (CHILD, "codex-auto-review", 50),
}


class CodexLineageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _write(self, home, sid, prefix):
        path = home / ".codex" / "sessions" / f"rollout-{prefix}-{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(row) for row in ROLLOUTS[sid]))
        return path

    def _rows(self, store):
        rows = store.query("SELECT * FROM sessions WHERE platform='codex'")
        return {
            r["session_id"]: (
                r["parent_session_id"],
                r["model"],
                r["gross_total_tokens"],
                r["source_path"],
            )
            for r in rows
        }

    def test_each_rollout_keeps_its_own_row_in_either_scan_order(self):
        for name, order in (
            ("parent-first", [PARENT, CHILD, GUARDIAN]),
            ("child-first", [GUARDIAN, CHILD, PARENT]),
        ):
            with self.subTest(name):
                home = self.root / name
                # sync_all scans in file name order, so the prefix decides which row is written last.
                paths = {sid: self._write(home, sid, i) for i, sid in enumerate(order)}
                expected = {sid: (*EXPECTED[sid], str(paths[sid])) for sid in order}
                store = TelemetryStore(home / "telemetry.db")
                hooks = home / "hook_events.jsonl"

                first = sync_all(store, platforms=("codex",), home_dir=home, hook_log_path=hooks)
                self.assertEqual(first["platforms"]["codex"]["imported"], 3)
                self.assertEqual(self._rows(store), expected)

                again = sync_all(store, platforms=("codex",), home_dir=home, hook_log_path=hooks)
                self.assertEqual(again["platforms"]["codex"]["skipped_unchanged"], 3)
                forced = sync_all(
                    store, platforms=("codex",), home_dir=home, hook_log_path=hooks, force=True
                )
                self.assertEqual(forced["platforms"]["codex"]["imported"], 3)
                self.assertEqual(self._rows(store), expected)

    def test_spawn_edge_wins_over_the_header(self):
        path = self._write(self.root, GUARDIAN, 0)
        record, _ = parse_codex_rollout(path, parent_map={GUARDIAN: PARENT})
        self.assertEqual(record.parent_session_id, PARENT)


if __name__ == "__main__":
    unittest.main()
