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

"""Unified passive telemetry schema, dataclasses, and SQLite DDL."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

# Version 2 was used by builds with the optional AGY delegation table.
SCHEMA_VERSION = 3

ATTRIBUTION_TOKEN_COLUMNS = (
    "gross_total_tokens",
    "gross_input_tokens",
    "uncached_input_tokens",
    "cached_input_tokens",
    "cache_creation_tokens",
    "output_tokens",
    "net_compute_tokens",
)

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    platform TEXT NOT NULL,
    session_id TEXT NOT NULL,
    parent_session_id TEXT,
    agent_id TEXT,
    role TEXT,
    project_id TEXT,
    repo_id TEXT,
    cwd_hash TEXT,
    git_branch TEXT,
    git_revision TEXT,
    model TEXT,
    reasoning_level TEXT,
    runtime_version TEXT,
    execution_mode TEXT NOT NULL DEFAULT 'unknown',
    execution_mode_evidence TEXT,
    config_fingerprint TEXT,
    started_at TEXT,
    ended_at TEXT,
    source_path TEXT,

    gross_total_tokens INTEGER,
    gross_input_tokens INTEGER,
    uncached_input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_creation_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    net_compute_tokens INTEGER,
    cache_hit_rate REAL,
    cost_estimate_usd REAL,
    cost_basis TEXT,
    actual_spend_usd REAL,
    subscription_usage_json TEXT,
    usage_by_model_role_json TEXT,

    wall_clock_seconds REAL,
    api_duration_seconds REAL,
    model_round_trips INTEGER,
    top_level_tool_calls INTEGER,
    nested_tool_calls INTEGER,
    mcp_calls INTEGER,
    tool_output_chars INTEGER,
    errors_count INTEGER,
    retries_count INTEGER,
    subagent_invocations INTEGER,
    hook_invocations INTEGER,
    tool_breakdown_json TEXT,
    mcp_breakdown_json TEXT,

    test_outcomes_json TEXT,
    audit_verdict TEXT,
    remediation_cycles INTEGER,
    quality_gate_results_json TEXT,
    completion_status TEXT NOT NULL DEFAULT 'unknown',

    workload_category TEXT,
    experiment_id TEXT,
    treatment_group TEXT,
    baseline_config TEXT,
    paired_task_id TEXT,

    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (platform, session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_started_at ON sessions(started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_platform_started ON sessions(platform, started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(platform, parent_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_model ON sessions(model);
CREATE INDEX IF NOT EXISTS idx_sessions_mode ON sessions(execution_mode);

CREATE TABLE IF NOT EXISTS hook_events (
    event_uid TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    platform TEXT NOT NULL,
    hook_event_name TEXT NOT NULL,
    session_id TEXT,
    parent_session_id TEXT,
    agent_id TEXT,
    agent_type TEXT,
    tool_name TEXT,
    tool_use_id TEXT,
    is_nested INTEGER NOT NULL DEFAULT 0,
    permission_mode TEXT,
    project_id TEXT,
    cwd_hash TEXT,
    decision TEXT,
    outcome TEXT,
    reason_code TEXT,
    stop_hook_active INTEGER,
    latency_ms REAL
);

CREATE INDEX IF NOT EXISTS idx_hook_events_session ON hook_events(platform, session_id);
CREATE INDEX IF NOT EXISTS idx_hook_events_ts ON hook_events(ts);

CREATE TABLE IF NOT EXISTS ingestion_watermarks (
    source_path TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    head_hash TEXT NOT NULL,
    last_byte_offset INTEGER NOT NULL DEFAULT 0,
    malformed_lines INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    platform TEXT NOT NULL,
    source_path TEXT NOT NULL,
    error_type TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ingest_errors_ts ON ingest_errors(ts);

CREATE TABLE IF NOT EXISTS config_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL,
    platform TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_config_snapshots_platform ON config_snapshots(platform, captured_at);

CREATE TABLE IF NOT EXISTS retention_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at TEXT NOT NULL,
    cutoff_ts TEXT NOT NULL,
    sessions_deleted INTEGER NOT NULL,
    hook_events_deleted INTEGER NOT NULL,
    errors_deleted INTEGER NOT NULL,
    db_bytes_before INTEGER NOT NULL,
    db_bytes_after INTEGER NOT NULL
);
"""


@dataclass
class SessionRecord:
    """Unified cross-platform session telemetry row (missing fields remain None)."""

    platform: str
    session_id: str
    parent_session_id: str | None = None
    agent_id: str | None = None
    role: str | None = None
    project_id: str | None = None
    repo_id: str | None = None
    cwd_hash: str | None = None
    git_branch: str | None = None
    git_revision: str | None = None
    model: str | None = None
    reasoning_level: str | None = None
    runtime_version: str | None = None
    execution_mode: str = "unknown"
    execution_mode_evidence: str | None = None
    config_fingerprint: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    source_path: str | None = None

    gross_total_tokens: int | None = None
    gross_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    net_compute_tokens: int | None = None
    cache_hit_rate: float | None = None
    cost_estimate_usd: float | None = None
    cost_basis: str | None = None
    actual_spend_usd: float | None = None
    subscription_usage_json: str | None = None
    usage_by_model_role_json: str | None = None

    wall_clock_seconds: float | None = None
    api_duration_seconds: float | None = None
    model_round_trips: int | None = None
    top_level_tool_calls: int | None = None
    nested_tool_calls: int | None = None
    mcp_calls: int | None = None
    tool_output_chars: int | None = None
    errors_count: int | None = None
    retries_count: int | None = None
    subagent_invocations: int | None = None
    hook_invocations: int | None = None
    tool_breakdown_json: str | None = None
    mcp_breakdown_json: str | None = None

    test_outcomes_json: str | None = None
    audit_verdict: str | None = None
    remediation_cycles: int | None = None
    quality_gate_results_json: str | None = None
    completion_status: str = "unknown"

    workload_category: str | None = None
    experiment_id: str | None = None
    treatment_group: str | None = None
    baseline_config: str | None = None
    paired_task_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def dumps_compact(obj: Any) -> str | None:
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass
class HookEventRecord:
    """Normalized allowlisted lifecycle hook event."""

    event_uid: str
    ts: str
    platform: str
    hook_event_name: str
    session_id: str | None = None
    parent_session_id: str | None = None
    agent_id: str | None = None
    agent_type: str | None = None
    tool_name: str | None = None
    tool_use_id: str | None = None
    is_nested: int = 0
    permission_mode: str | None = None
    project_id: str | None = None
    cwd_hash: str | None = None
    decision: str | None = None
    outcome: str | None = None
    reason_code: str | None = None
    stop_hook_active: int | None = None
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SESSION_COLUMNS: tuple[str, ...] = tuple(SessionRecord("claude", "id").to_dict().keys())
HOOK_EVENT_COLUMNS: tuple[str, ...] = tuple(
    HookEventRecord("uid", "ts", "claude", "SessionStart").to_dict().keys()
)
