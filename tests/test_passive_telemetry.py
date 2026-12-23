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

"""Offline validation suite (HT-2) for Harness2 passive telemetry."""

from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness2.cli import main as cli_main
from harness2.telemetry import TelemetryStore, sync_all
from harness2.telemetry.privacy import redact_text, sanitize_repo_id
from harness2.telemetry.report import coverage_report, status_report, usage_report
from harness2.telemetry.schema import HookEventRecord, SessionRecord


def _write_jsonl(path: Path, rows: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write((row if isinstance(row, str) else json.dumps(row)) + "\n")


class PassiveTelemetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.db_path = self.root / "state" / "telemetry.db"
        self.hook_log = self.root / "state" / "hook_events.jsonl"
        self.store = TelemetryStore(self.db_path)

    def test_failed_session_write_leaves_transcript_eligible_for_retry(self):
        transcript = self.home / ".claude" / "projects" / "example" / "retry.jsonl"
        _write_jsonl(
            transcript,
            [
                {
                    "type": "assistant",
                    "message": {
                        "id": "message",
                        "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 10, "output_tokens": 7},
                    },
                }
            ],
        )
        kwargs = dict(platforms=("claude",), home_dir=self.home, hook_log_path=self.hook_log)
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "CREATE TRIGGER reject_insert BEFORE INSERT ON sessions "
                "BEGIN SELECT RAISE(ABORT, 'test write failure'); END"
            )

        with self.assertRaisesRegex(sqlite3.IntegrityError, "test write failure"):
            sync_all(self.store, **kwargs)
        self.assertIsNone(self.store.get_watermark(str(transcript)))

        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("DROP TRIGGER reject_insert")
        self.assertEqual(sync_all(self.store, **kwargs)["platforms"]["claude"]["imported"], 1)
        self.assertEqual(
            sync_all(self.store, **kwargs)["platforms"]["claude"]["skipped_unchanged"], 1
        )
        self.assertEqual(
            self.store.query("SELECT gross_total_tokens FROM sessions"),
            [{"gross_total_tokens": 17}],
        )

    # 1, 2, 3, 4, 12: Accurate accounting, idempotency, dedup, parent/subagent, mode detection
    def test_claude_codex_agy_accuracy_dedup_correlation_and_mode(self):
        # --- Claude main + subagent + Code Mode ---
        c_proj = self.home / ".claude" / "projects" / "-proj-alpha"
        main_tx = c_proj / "sess-c1.jsonl"
        _write_jsonl(
            main_tx,
            [
                {
                    "type": "assistant",
                    "sessionId": "sess-c1",
                    "cwd": "/work/alpha",
                    "gitBranch": "main",
                    "version": "2.1.332",
                    "permissionMode": "dontAsk",
                    "timestamp": "2026-11-25T10:00:00Z",
                    "isSidechain": False,
                    "message": {
                        "id": "msg_1",
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 500,
                            "cache_read_input_tokens": 1000,
                            "output_tokens": 200,
                            "output_tokens_details": {"thinking_tokens": 50},
                        },
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "REPL",
                                "input": {"code": "SECRET_PROMPT_LEAK"},
                            }
                        ],
                    },
                },
                # Streamed duplicate message.id (should NOT double-count!)
                {
                    "type": "assistant",
                    "sessionId": "sess-c1",
                    "timestamp": "2026-11-25T10:00:05Z",
                    "isSidechain": False,
                    "message": {
                        "id": "msg_1",
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 100,
                            "cache_creation_input_tokens": 500,
                            "cache_read_input_tokens": 1000,
                            "output_tokens": 200,
                            "output_tokens_details": {"thinking_tokens": 50},
                        },
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_1",
                                "name": "REPL",
                                "input": {"code": "x"},
                            },
                            {
                                "type": "tool_use",
                                "id": "toolu_cc_1",
                                "name": "mcp__serena__find_symbol",
                                "input": {"name": "Foo"},
                            },
                        ],
                    },
                },
                # Virtual synthetic record (must be ignored for API usage)
                {
                    "type": "assistant",
                    "sessionId": "sess-c1",
                    "isVirtual": True,
                    "timestamp": "2026-11-25T10:00:06Z",
                    "message": {
                        "id": "msg_virt",
                        "model": "<synthetic>",
                        "usage": {"input_tokens": 999999, "output_tokens": 999999},
                        "content": [],
                    },
                },
                {
                    "type": "user",
                    "sessionId": "sess-c1",
                    "timestamp": "2026-11-25T10:00:10Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_1",
                                "content": "RAW_TOOL_OUTPUT_SECRET_sk-1234567890abcdef",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_cc_1",
                                "is_error": True,
                                "content": "PreToolUse:mcp__serena hook blocked",
                            },
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "sessionId": "sess-c1",
                    "timestamp": "2026-11-25T10:00:12Z",
                    "message": {
                        "id": "msg_2",
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 1800,
                            "output_tokens": 50,
                        },
                        "content": [
                            {"type": "tool_use", "id": "toolu_2", "name": "Agent", "input": {}}
                        ],
                    },
                },
                {
                    "type": "cost-state",
                    "sessionId": "sess-c1",
                    "totalCostUSD": 0.42,
                    "totalDuration": 12000,
                    "totalAPIDuration": 9000,
                    "modelUsage": {
                        "claude-sonnet-5-5": {
                            "inputTokens": 999,  # Tree-wide aggregate; must NOT overwrite main's own tokens!
                            "outputTokens": 999,
                            "thinkingTokens": 300,
                            "cacheReadInputTokens": 9999,
                            "cacheCreationInputTokens": 999,
                            "costUSD": 0.42,
                        }
                    },
                },
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.12}}},
                },
            ],
        )
        sub_tx = c_proj / "sess-c1" / "subagents" / "agent-sub1.jsonl"
        _write_jsonl(
            sub_tx,
            [
                {
                    "type": "assistant",
                    "sessionId": "sess-c1",
                    "isSidechain": True,
                    "timestamp": "2026-11-25T10:00:08Z",
                    "message": {
                        "id": "msg_sub_1",
                        "model": "claude-haiku-5-5",
                        "usage": {
                            "input_tokens": 20,
                            "cache_creation_input_tokens": 100,
                            "cache_read_input_tokens": 400,
                            "output_tokens": 40,
                        },
                        "content": [
                            {"type": "tool_use", "id": "toolu_s1", "name": "Read", "input": {}}
                        ],
                    },
                }
            ],
        )
        (sub_tx.with_suffix(".meta.json")).write_text(
            json.dumps({"agentType": "researcher", "finished": True}), encoding="utf-8"
        )

        # --- Codex rollout (cumulative snapshots must NOT sum!) + parent edge ---
        codex_dir = self.home / ".codex"
        codex_sess = codex_dir / "sessions" / "2026" / "11" / "25"
        codex_rollout = (
            codex_sess / "rollout-2026-11-25T10-00-00-01a20000-0000-0000-0000-000000000001.jsonl"
        )
        _write_jsonl(
            codex_rollout,
            [
                {
                    "timestamp": "2026-11-25T10:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": "01a20000-0000-0000-0000-000000000001",
                        "cwd": "/work/beta",
                        "cli_version": "0.172.0",
                        "model_provider": "openai",
                        "git": {
                            "commit_hash": "abc1234",
                            "branch": "feat/x",
                            "repository_url": "https://user:ghp_secret1234567890abcdef@github.com/org/beta.git",
                        },
                    },
                },
                {
                    "timestamp": "2026-11-25T10:00:01Z",
                    "type": "turn_context",
                    "payload": {"model": "gpt-6.2-sol", "effort": "high"},
                },
                {
                    "timestamp": "2026-11-25T10:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "call_id": "c1",
                        "name": "exec",
                        "input": "tools.read_file()",
                    },
                },
                {
                    "timestamp": "2026-11-25T10:00:03Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 500,
                                "output_tokens": 100,
                                "reasoning_output_tokens": 40,
                                "total_tokens": 1100,
                            }
                        },
                        "rate_limits": {"primary": {"used_percent": 15}},
                    },
                },
                {
                    "timestamp": "2026-11-25T10:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 2500,
                                "cached_input_tokens": 1800,
                                "output_tokens": 300,
                                "reasoning_output_tokens": 120,
                                "total_tokens": 2800,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2026-11-25T10:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "id": "it1",
                            "type": "McpToolCall",
                            "server": "serena",
                            "tool": "find_symbol",
                            "status": "completed",
                            "result": {"isError": False},
                        },
                    },
                },
                {
                    "timestamp": "2026-11-25T10:00:08Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "duration_ms": 8000,
                        "last_agent_message": "DO NOT PERSIST RESPONSE",
                    },
                },
            ],
        )
        # Codex state_5.sqlite with parent-child edge
        codex_db = sqlite3.connect(codex_dir / "state_5.sqlite")
        codex_db.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at_ms INT, updated_at_ms INT, cwd TEXT, git_sha TEXT, git_branch TEXT, git_origin_url TEXT, cli_version TEXT, model_provider TEXT, model TEXT, reasoning_effort TEXT, agent_nickname TEXT, agent_role TEXT, approval_mode TEXT, sandbox_policy TEXT)"
        )
        codex_db.execute(
            "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT)"
        )
        codex_db.execute(
            "INSERT INTO thread_spawn_edges VALUES (?, ?, 'closed')",
            ("parent-codex-0", "01a20000-0000-0000-0000-000000000001"),
        )
        codex_db.commit()
        codex_db.close()

        # --- AGY transcript_full.jsonl with step_index dedup & unavailable thinking_tokens ---
        agy_home = self.home / ".gemini" / "antigravity-cli"
        agy_home.mkdir(parents=True)
        agy_db = sqlite3.connect(agy_home / "conversation_summaries.db")
        agy_db.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, status TEXT, project_id TEXT, agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT, last_user_input_time TEXT)"
        )
        agy_db.execute(
            "INSERT INTO conversation_summaries VALUES (?, 4, ?, ?, 'CASCADE_RUN_STATUS_IDLE', 'default', 'implementer', 'parent-agy-0', 1, ?)",
            (
                "conv-agy-1",
                "2026-11-25T10:01:10Z",
                '["file:///work/gamma"]',
                "2026-11-25T10:01:00Z",
            ),
        )
        agy_db.commit()
        agy_db.close()
        agy_tx = (
            agy_home
            / "brain"
            / "conv-agy-1"
            / ".system_generated"
            / "logs"
            / "transcript_full.jsonl"
        )
        _write_jsonl(
            agy_tx,
            [
                {
                    "source": "USER_EXPLICIT",
                    "step_index": 0,
                    "created_at": "2026-11-25T10:01:00Z",
                    "content": "SECRET_USER_PROMPT",
                },
                # Streaming update for step 1, superseded by final update at step 1
                {
                    "source": "MODEL",
                    "step_index": 1,
                    "model": "gemini-4-hydrogen-high",
                    "created_at": "2026-11-25T10:01:02Z",
                    "input_tokens": 1000,
                    "cache_read_tokens": 0,
                    "output_tokens": 50,
                },
                {
                    "source": "MODEL",
                    "step_index": 1,
                    "model": "gemini-4-hydrogen-high",
                    "created_at": "2026-11-25T10:01:04Z",
                    "input_tokens": 1000,
                    "cache_read_tokens": 0,
                    "output_tokens": 150,
                    "tool_calls": [{"name": "call_mcp_tool"}],
                },
                {
                    "source": "MODEL",
                    "step_index": 2,
                    "model": "gemini-4-hydrogen-high",
                    "created_at": "2026-11-25T10:01:10Z",
                    "input_tokens": 500,
                    "cache_read_tokens": 1100,
                    "output_tokens": 80,
                },
            ],
        )

        res1 = sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        self.assertEqual(res1["platforms"]["claude"]["imported"], 2)
        self.assertEqual(res1["platforms"]["codex"]["imported"], 1)
        self.assertEqual(res1["platforms"]["agy"]["imported"], 1)

        # Idempotent re-sync skips unchanged files
        res2 = sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        self.assertEqual(res2["platforms"]["claude"]["skipped_unchanged"], 2)
        self.assertEqual(res2["platforms"]["claude"]["imported"], 0)
        self.assertEqual(res2["platforms"]["codex"]["skipped_unchanged"], 1)
        self.assertEqual(res2["platforms"]["agy"]["skipped_unchanged"], 1)

        # Verify Claude root accuracy (100+10 uncached + 500 cc = 610 uncached, 2800 cached, 250 out)
        c_root = self.store.query(
            "SELECT * FROM sessions WHERE platform='claude' AND session_id='sess-c1'"
        )[0]
        self.assertEqual(c_root["uncached_input_tokens"], 610)
        self.assertEqual(c_root["cached_input_tokens"], 2800)
        self.assertEqual(c_root["gross_input_tokens"], 3410)
        self.assertEqual(c_root["output_tokens"], 250)
        self.assertEqual(c_root["reasoning_tokens"], 50)  # from msg_1, NOT tree cost-state 300!
        self.assertEqual(c_root["cost_estimate_usd"], 0.42)
        self.assertEqual(c_root["execution_mode"], "code_mode")
        self.assertEqual(c_root["nested_tool_calls"], 1)
        self.assertEqual(c_root["mcp_calls"], 1)
        self.assertEqual(c_root["completion_status"], "completed")

        c_sub = self.store.query(
            "SELECT * FROM sessions WHERE platform='claude' AND session_id='sub1'"
        )[0]
        self.assertEqual(c_sub["parent_session_id"], "sess-c1")
        self.assertEqual(c_sub["role"], "researcher")
        self.assertIsNone(c_sub["cost_estimate_usd"])  # never double-counted

        # Verify Codex accuracy (LAST snapshot 2500 input, 1800 cached -> 700 uncached, 300 output, 120 reasoning)
        cdx = self.store.query("SELECT * FROM sessions WHERE platform='codex'")[0]
        self.assertEqual(cdx["parent_session_id"], "parent-codex-0")
        self.assertEqual(cdx["gross_input_tokens"], 2500)
        self.assertEqual(cdx["cached_input_tokens"], 1800)
        self.assertEqual(cdx["uncached_input_tokens"], 700)
        self.assertEqual(cdx["output_tokens"], 300)
        self.assertEqual(cdx["reasoning_tokens"], 120)
        self.assertEqual(cdx["net_compute_tokens"], 1000)
        self.assertEqual(cdx["execution_mode"], "code_mode")
        self.assertEqual(cdx["mcp_calls"], 1)
        self.assertEqual(cdx["repo_id"], "https://github.com/org/beta.git")
        self.assertNotIn("ghp_secret", cdx["repo_id"])

        # Verify AGY step_index dedup & unavailable thinking_tokens
        agy_row = self.store.query("SELECT * FROM sessions WHERE platform='agy'")[0]
        self.assertEqual(agy_row["parent_session_id"], "parent-agy-0")
        self.assertEqual(agy_row["uncached_input_tokens"], 1500)
        self.assertEqual(agy_row["cached_input_tokens"], 1100)
        self.assertEqual(agy_row["output_tokens"], 230)  # 150 + 80 (not 50+150+80!)
        self.assertIsNone(agy_row["reasoning_tokens"])
        self.assertIsNone(agy_row["cost_estimate_usd"])
        self.assertEqual(agy_row["reasoning_level"], "high")
        self.assertEqual(agy_row["execution_mode"], "direct")

        # Ensure zero sensitive prompt/response/tool strings persisted anywhere in DB
        raw_dump = json.dumps(self.store.query("SELECT * FROM sessions"))
        for leaked in (
            "SECRET_PROMPT_LEAK",
            "RAW_TOOL_OUTPUT_SECRET",
            "DO NOT PERSIST RESPONSE",
            "SECRET_USER_PROMPT",
            "sk-1234567890",
            "ghp_secret",
        ):
            self.assertNotIn(leaked, raw_dump)

    # 5: Concurrent imports
    def test_concurrent_imports_are_safe(self):
        c_proj = self.home / ".claude" / "projects" / "-proj-conc"
        for i in range(5):
            _write_jsonl(
                c_proj / f"sess-{i}.jsonl",
                [
                    {
                        "type": "assistant",
                        "sessionId": f"sess-{i}",
                        "timestamp": "2026-11-25T11:00:00Z",
                        "message": {
                            "id": f"m-{i}",
                            "model": "claude-sonnet-5-5",
                            "usage": {"input_tokens": 10, "output_tokens": 5},
                            "content": [],
                        },
                    }
                ],
            )
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(
                    sync_all,
                    TelemetryStore(self.db_path),
                    home_dir=self.home,
                    hook_log_path=self.hook_log,
                )
                for _ in range(4)
            ]
            for fut in futs:
                res = fut.result()
                self.assertEqual(res["errors"], 0)
        rows = self.store.query("SELECT COUNT(*) AS c FROM sessions WHERE platform='claude'")
        self.assertEqual(rows[0]["c"], 5)

    # 6 & 7: Interrupted session recovery + malformed & partial records
    def test_interrupted_recovery_and_malformed_lines(self):
        c_proj = self.home / ".claude" / "projects" / "-proj-rec"
        tx = c_proj / "sess-rec.jsonl"
        _write_jsonl(
            tx,
            [
                "{broken json line",
                {
                    "type": "assistant",
                    "sessionId": "sess-rec",
                    "timestamp": "2026-11-25T12:00:00Z",
                    "message": {
                        "id": "m1",
                        "model": "claude-sonnet-5-5",
                        "usage": {"input_tokens": 50, "output_tokens": 20},
                        "content": [],
                    },
                },
            ],
        )
        res1 = sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        self.assertEqual(res1["malformed_lines"], 1)
        row1 = self.store.query("SELECT * FROM sessions WHERE session_id='sess-rec'")[0]
        self.assertEqual(row1["completion_status"], "incomplete")

        # Now session completes and appends cost-state
        with tx.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "cost-state",
                        "sessionId": "sess-rec",
                        "totalCostUSD": 0.05,
                        "totalDuration": 3000,
                    }
                )
                + "\n"
            )
        sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        row2 = self.store.query("SELECT * FROM sessions WHERE session_id='sess-rec'")[0]
        self.assertEqual(row2["completion_status"], "completed")
        self.assertEqual(row2["cost_estimate_usd"], 0.05)

        # Partial trailing line in hook_events.jsonl must wait until newline arrives
        self.hook_log.parent.mkdir(parents=True, exist_ok=True)
        ev1 = {
            "event_uid": "u1",
            "ts": "2026-11-25T12:00:00Z",
            "platform": "claude",
            "hook_event_name": "SessionStart",
            "session_id": "sess-rec",
        }
        self.hook_log.write_text(
            json.dumps(ev1) + "\n" + '{"event_uid":"u2","hook_event_name":"St', encoding="utf-8"
        )
        sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        self.assertEqual(len(self.store.query("SELECT * FROM hook_events")), 1)
        with self.hook_log.open("a", encoding="utf-8") as fh:
            fh.write(
                'op","ts":"2026-11-25T12:00:05Z","platform":"claude","session_id":"sess-rec"}\n'
            )
        sync_all(self.store, home_dir=self.home, hook_log_path=self.hook_log)
        self.assertEqual(len(self.store.query("SELECT * FROM hook_events")), 2)

    # 8: Privacy, permissions, and secret redaction
    def test_privacy_redaction_and_permissions(self):
        mode_dir = stat.S_IMODE(os.stat(self.db_path.parent).st_mode)
        mode_db = stat.S_IMODE(os.stat(self.db_path).st_mode)
        self.assertEqual(mode_dir, 0o700)
        self.assertEqual(mode_db, 0o600)

        s = "key=sk-ant-1234567890abcdef token=AIzaSyDummyGoogleKey12345678901 email=dev@example.com"
        red = redact_text(s)
        assert red is not None
        self.assertNotIn("sk-ant-", red)
        self.assertNotIn("AIzaSy", red)
        self.assertNotIn("dev@example.com", red)
        self.assertEqual(
            sanitize_repo_id("https://token:ghp_1234567890abcdef1234@github.com/org/repo.git?x=1"),
            "https://github.com/org/repo.git",
        )

    # 15: Retention and cleanup + CLI status/report/coverage/prune
    def test_retention_and_cli_commands(self):
        old_ts = (
            (datetime.now(timezone.utc) - timedelta(days=120)).isoformat().replace("+00:00", "Z")
        )
        new_ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.store.upsert_sessions(
            [
                SessionRecord(
                    platform="claude",
                    session_id="old-s",
                    started_at=old_ts,
                    ended_at=old_ts,
                    gross_input_tokens=100,
                    output_tokens=10,
                ),
                SessionRecord(
                    platform="claude",
                    session_id="new-s",
                    started_at=new_ts,
                    ended_at=new_ts,
                    gross_input_tokens=200,
                    output_tokens=20,
                ),
            ]
        )
        self.store.upsert_hook_events(
            [
                HookEventRecord(
                    event_uid="old-h", ts=old_ts, platform="claude", hook_event_name="Stop"
                )
            ]
        )

        dry = self.store.apply_retention(max_age_days=90, dry_run=True)
        self.assertEqual(dry["sessions_deleted"], 1)
        self.assertEqual(len(self.store.query("SELECT * FROM sessions")), 2)

        real = self.store.apply_retention(max_age_days=90, dry_run=False)
        self.assertEqual(real["sessions_deleted"], 1)
        self.assertEqual(real["hook_events_deleted"], 1)
        self.assertEqual(len(self.store.query("SELECT * FROM sessions")), 1)

        # CLI reporting commands
        for argv in (
            ["--json", "telemetry", "--db", str(self.db_path), "status", "--no-sync"],
            ["--json", "telemetry", "--db", str(self.db_path), "report", "--no-sync"],
            ["--json", "telemetry", "--db", str(self.db_path), "coverage", "--no-sync"],
            ["--json", "telemetry", "--db", str(self.db_path), "config-history"],
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli_main.main(argv)
            self.assertEqual(rc, 0, argv)
            parsed = json.loads(out.getvalue())
            self.assertIsNotNone(parsed)

        st = status_report(self.store)
        self.assertEqual(st["schema_version"], 3)
        rep = usage_report(self.store, period="all")
        self.assertIn("OBSERVATIONAL ONLY", rep["note"])
        cov = coverage_report(self.store)
        self.assertIn("claude", cov["platforms"])

    # 16: Explicit AGY homes, and hook events that are stored but never guessed at
    def test_agy_homes_and_hook_correlation(self):
        def transcript(home, cid, model):
            logs = home / ".gemini/antigravity-cli/brain" / cid / ".system_generated/logs"
            row = {"step_index": 1, "source": "MODEL", "model": model, "input_tokens": 200}
            _write_jsonl(logs / "transcript_full.jsonl", [row])

        other = self.root / "other-home"
        transcript(self.home, "conv-own", "gemini-4-hydrogen-high")
        transcript(other, "conv-other", "gemini-4-carbon-high")
        base = {"platform": "agy", "session_id": "conv-other", "ts": "2026-11-25T16:00:00Z"}
        events = [
            {"hook_event_name": "SessionStart", "agent_type": "my-escalation-role"},
            {"hook_event_name": "PreToolUse", "decision": "deny", "outcome": "blocked"},
            {"hook_event_name": "PostToolUse", "parent_session_id": "conv-own", "outcome": "fail"},
            {"hook_event_name": "PostToolUse", "reason_code": "delegation"},
            {"hook_event_name": "SomethingNew", "reason_code": "never-seen", "outcome": "pass"},
        ]
        _write_jsonl(
            self.hook_log, [{**base, **e, "event_uid": str(i)} for i, e in enumerate(events)]
        )

        def sync(**kw):
            return sync_all(
                self.store,
                platforms=("agy",),
                home_dir=self.home,
                hook_log_path=self.hook_log,
                **kw,
            )

        self.assertEqual(sync()["platforms"]["agy"]["imported"], 1)
        self.assertEqual(sync(agy_homes=[other, self.home])["platforms"]["agy"]["imported"], 1)
        with self.assertRaisesRegex(ValueError, "no AGY data"):
            sync(agy_homes=[self.root / "missing"])

        rows = {r["session_id"]: r for r in self.store.query("SELECT * FROM sessions")}
        self.assertEqual(set(rows), {"conv-own", "conv-other"})
        self.assertIsNone(rows["conv-own"]["agent_id"])
        row = rows["conv-other"]
        self.assertEqual(
            (row["role"], row["parent_session_id"]), ("my-escalation-role", "conv-own")
        )
        self.assertEqual(row["hook_invocations"], len(events))
        self.assertIsNone(row["audit_verdict"])
        meta = json.loads(row["quality_gate_results_json"])
        self.assertEqual(meta["delegation_events"], 1)
        for guessed in ("requested_model", "escalation_events", "audit_verdict"):
            self.assertNotIn(guessed, meta)

        # Every event is kept exactly as written, including the ones nothing here recognises.
        stored = self.store.query("SELECT * FROM hook_events ORDER BY event_uid")
        for event, saved in zip(events, stored, strict=True):
            self.assertEqual({k: saved[k] for k in event}, event)

    def test_config_fingerprint_follows_any_hook_file_without_naming_it(self):
        def snapshot():
            sync_all(
                self.store, platforms=("claude",), home_dir=self.home, hook_log_path=self.hook_log
            )
            return self.store.query(
                "SELECT * FROM config_snapshots WHERE platform = 'claude' ORDER BY captured_at"
            )

        hook = self.home / ".claude" / "hooks" / "my-private-hook.sh"
        hook.parent.mkdir(parents=True)
        hook.write_text("one")
        self.assertEqual(len(snapshot()), 1)
        self.assertEqual(len(snapshot()), 1)
        hook.write_text("two")
        after = snapshot()
        self.assertEqual(len(after), 2)
        self.assertNotIn("my-private-hook", json.dumps(after))

    def test_newer_schema_database_keeps_its_version_and_extra_tables(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT INTO schema_migrations VALUES (99, 'later', 'newer release')")
            conn.execute("CREATE TABLE later_feature (id INTEGER PRIMARY KEY, note TEXT)")
            conn.execute("INSERT INTO later_feature VALUES (1, 'keep me')")
        conn.close()

        store = TelemetryStore(self.db_path)
        store.upsert_sessions([SessionRecord("codex", "s1", model="m", started_at="2020-01-01")])
        self.assertEqual(store.query("SELECT model FROM sessions"), [{"model": "m"}])
        self.assertEqual(store.apply_retention(max_age_days=1)["sessions_deleted"], 1)
        self.assertEqual(store.schema_version(), 99)
        self.assertEqual(store.query("SELECT * FROM later_feature"), [{"id": 1, "note": "keep me"}])

    # 17: Native AGY Swarm roster metadata ingestion (measured vs inferred provenance)
    def test_agy_native_swarm_metadata_ingestion(self):
        agy_home = self.home / ".gemini" / "antigravity-cli"
        coord_id = "swarm-coord-1"
        wa_id = "swarm-wa-1"
        wb_id = "swarm-wb-1"

        swarm_dir = agy_home / "brain" / coord_id / ".system_generated" / "swarm"
        swarm_dir.mkdir(parents=True, exist_ok=True)
        (swarm_dir / "members.json").write_text(
            json.dumps(
                {
                    "title": "Smoke Swarm",
                    "members": {
                        "coordinator": {
                            "conversation_id": coord_id,
                            "role": "coordinator",
                            "desired_model": "gemini-4-neon-high",
                            "applied_model": "gemini-4-neon-high",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                        "worker-a": {
                            "conversation_id": wa_id,
                            "role": "worker",
                            "desired_model": "gemini-4-hydrogen-medium",
                            "applied_model": "gemini-4-hydrogen-medium",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                        "worker-b": {
                            "conversation_id": wb_id,
                            "role": "worker",
                            "desired_model": "gemini-4-carbon-high",
                            "applied_model": "gemini-4-carbon-high",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                        "monitor": {
                            "conversation_id": "swarm-mon-1",
                            "role": "worker",
                            "desired_model": "gemini-4-neon-high",
                            "applied_model": "gemini-4-neon-high",
                            "workspace_mode": "inherit",
                            "killed": False,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        for cid, model in (
            (coord_id, "gemini-4-neon-high"),
            (wa_id, "gemini-4-hydrogen-medium"),
            (wb_id, "gemini-4-carbon-high"),
        ):
            tx = agy_home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_jsonl(
                tx,
                [
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "model": model,
                        "input_tokens": 300,
                        "cache_read_tokens": 100,
                        "output_tokens": 50,
                        "created_at": "2026-11-25T23:37:30Z",
                    }
                ],
            )

        sync_all(self.store, platforms=("agy",), home_dir=self.home, hook_log_path=self.hook_log)
        rows = {
            r["session_id"]: r
            for r in self.store.query("SELECT * FROM sessions WHERE platform = 'agy'")
        }
        self.assertEqual(rows[coord_id]["execution_mode"], "swarm")
        self.assertEqual(rows[wa_id]["execution_mode"], "swarm")
        self.assertEqual(rows[wb_id]["execution_mode"], "swarm")
        self.assertEqual(rows[wa_id]["role"], "worker-a")
        self.assertEqual(rows[wb_id]["role"], "worker-b")
        cmeta = json.loads(rows[coord_id]["quality_gate_results_json"])
        self.assertEqual(cmeta["swarm_id"], coord_id)
        self.assertEqual(cmeta["task_worker_count"], 2)
        self.assertEqual(cmeta["platform_agent_count"], 1)
        self.assertFalse(cmeta["model_substituted"])
        self.assertIn("actual_model", cmeta["metric_provenance"]["measured"])
        self.assertIn("reasoning_level_from_model_suffix", cmeta["metric_provenance"]["inferred"])


if __name__ == "__main__":
    unittest.main()
