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

"""Local reporting and health-status queries for passive telemetry."""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from .schema import ATTRIBUTION_TOKEN_COLUMNS
from .store import TelemetryStore
from .sync import default_hook_events_path

PLATFORM_CAPABILITIES: dict[str, dict[str, list[str]]] = {
    "claude": {
        "supported": [
            "session_id",
            "parent_session_id",
            "agent_id",
            "role",
            "project_id",
            "git_branch",
            "model",
            "reasoning_level",
            "runtime_version",
            "execution_mode (runtime REPL/nested detection)",
            "gross_input_tokens",
            "uncached_input_tokens",
            "cached_input_tokens",
            "cache_creation_tokens",
            "output_tokens",
            "reasoning_tokens (single-session / per-message when reported)",
            "cost_estimate_usd (API-equivalent)",
            "subscription_usage (rate_limit_event windows)",
            "wall_clock_seconds",
            "api_duration_seconds",
            "model_round_trips",
            "top_level_tool_calls",
            "nested_tool_calls",
            "mcp_calls",
            "tool_output_chars",
            "errors_count",
            "retries_count",
            "hook_invocations",
            "hook_denials",
        ],
        "unavailable": [
            "per_subagent_cost_usd (rolled up in parent cost-state)",
            "per_subagent_thinking_tokens when output_tokens_details omits them",
            "git_revision (unless provided externally; only gitBranch in transcript)",
        ],
    },
    "codex": {
        "supported": [
            "session_id",
            "parent_session_id (thread_spawn_edges)",
            "role",
            "project_id",
            "repo_id",
            "git_branch",
            "git_revision",
            "model",
            "reasoning_level",
            "runtime_version",
            "execution_mode (runtime custom_tool_call exec detection)",
            "gross_input_tokens",
            "uncached_input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "subscription_usage (rate_limits primary/secondary)",
            "wall_clock_seconds",
            "model_round_trips",
            "top_level_tool_calls",
            "nested_tool_calls (item_completed under exec)",
            "mcp_calls",
            "tool_output_chars",
            "errors_count",
            "subagent_invocations",
        ],
        "unavailable": [
            "cache_creation_tokens (not emitted in token_count snapshots)",
            "cost_estimate_usd when cache_write_input_tokens is absent",
            "api_duration_seconds",
            "hook_invocations",
        ],
    },
    "agy": {
        "supported": [
            "session_id",
            "parent_session_id (conversation_summaries.db + hook events)",
            "role (agent_name, swarm roster or hook agent_type)",
            "project_id",
            "model (transcript_full.jsonl; requested model from the swarm roster)",
            "reasoning_level (parsed from model suffix when present)",
            "execution_mode (direct)",
            "gross_input_tokens (v1.5.17+ transcript_full.jsonl)",
            "uncached_input_tokens (v1.5.17+)",
            "cached_input_tokens (v1.5.17+)",
            "output_tokens (v1.5.17+)",
            "wall_clock_seconds",
            "model_round_trips",
            "top_level_tool_calls",
            "mcp_calls (call_mcp_tool)",
            "errors_count",
            "subagent_invocations",
            "hook_invocations (when a hook log is written)",
            "delegation/escalation/quota counts (hook events that state them in reason_code)",
        ],
        "unavailable": [
            "reasoning_tokens (absent on Gemini/Hydrogen transcript_full.jsonl)",
            "cache_creation_tokens",
            "cost_estimate_usd",
            "subscription_usage",
            "tool_output_chars",
            "pre-Nov 2026 AGY historical token counters",
        ],
    },
}


def _pct_or_none(num: float, den: float) -> float | None:
    return round(num / den, 4) if den > 0 else None


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return round(s[idx], 3)


def status_report(store: TelemetryStore) -> dict[str, Any]:
    """Return telemetry health, freshness, DB size, coverage, and errors."""
    counts = store.query(
        """
        SELECT platform,
               COUNT(*) AS sessions,
               SUM(CASE WHEN completion_status = 'incomplete' THEN 1 ELSE 0 END) AS incomplete,
               SUM(CASE WHEN gross_input_tokens IS NOT NULL THEN 1 ELSE 0 END) AS with_tokens,
               MAX(updated_at) AS last_updated
        FROM sessions
        GROUP BY platform
        ORDER BY platform
        """
    )
    last_sync_rows = store.query(
        "SELECT MAX(last_synced_at) AS last_sync FROM ingestion_watermarks"
    )
    err_rows = store.query("SELECT COUNT(*) AS cnt FROM ingest_errors")
    recent_errs = store.query(
        "SELECT ts, platform, error_type, detail FROM ingest_errors ORDER BY id DESC LIMIT 5"
    )
    hook_rows = store.query("SELECT COUNT(*) AS cnt, MAX(ts) AS last_ts FROM hook_events")
    cfg_rows = store.query(
        """
        SELECT c.platform, c.fingerprint, c.captured_at
        FROM config_snapshots c
        INNER JOIN (
            SELECT platform, MAX(captured_at) AS max_ts
            FROM config_snapshots GROUP BY platform
        ) latest ON c.platform = latest.platform AND c.captured_at = latest.max_ts
        ORDER BY c.platform
        """
    )
    hook_log = default_hook_events_path()
    return {
        "status": "ok",
        "schema_version": store.schema_version(),
        "db_path": str(store.db_path),
        "db_size_bytes": store.db_size_bytes(),
        "hook_log_path": str(hook_log),
        "hook_log_exists": hook_log.is_file(),
        "hook_log_bytes": hook_log.stat().st_size if hook_log.is_file() else 0,
        "last_successful_import": last_sync_rows[0]["last_sync"] if last_sync_rows else None,
        "hook_events_total": int(hook_rows[0]["cnt"]) if hook_rows else 0,
        "last_hook_event": hook_rows[0]["last_ts"] if hook_rows else None,
        "ingest_errors_total": int(err_rows[0]["cnt"]) if err_rows else 0,
        "recent_errors": recent_errs,
        "platforms": counts,
        "pending_reconciliation": sum(int(r["incomplete"] or 0) for r in counts),
        "capabilities": PLATFORM_CAPABILITIES,
        "latest_config_fingerprints": cfg_rows,
    }


def _build_where(
    *,
    days: int | None = None,
    platform: str | None = None,
    project: str | None = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if days is not None:
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
        )
        clauses.append("COALESCE(started_at, ended_at, ingested_at) >= ?")
        params.append(cutoff)
    if platform:
        clauses.append("platform = ?")
        params.append(platform)
    if project:
        clauses.append("project_id = ?")
        params.append(project)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def _aggregate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"sessions": 0}
    has_tok = [r for r in rows if r.get("gross_input_tokens") is not None]
    gross_in = sum(int(r["gross_input_tokens"] or 0) for r in has_tok) if has_tok else None
    cached_in = (
        sum(
            int(r["cached_input_tokens"] or 0)
            for r in has_tok
            if r.get("cached_input_tokens") is not None
        )
        if any(r.get("cached_input_tokens") is not None for r in has_tok)
        else None
    )
    uncached_in = (
        sum(
            int(r["uncached_input_tokens"] or 0)
            for r in has_tok
            if r.get("uncached_input_tokens") is not None
        )
        if any(r.get("uncached_input_tokens") is not None for r in has_tok)
        else None
    )
    output_tok = (
        sum(int(r["output_tokens"] or 0) for r in rows if r.get("output_tokens") is not None)
        if any(r.get("output_tokens") is not None for r in rows)
        else None
    )
    reason_tok = (
        sum(int(r["reasoning_tokens"] or 0) for r in rows if r.get("reasoning_tokens") is not None)
        if any(r.get("reasoning_tokens") is not None for r in rows)
        else None
    )
    net_compute = (
        sum(
            int(r["net_compute_tokens"] or 0)
            for r in rows
            if r.get("net_compute_tokens") is not None
        )
        if any(r.get("net_compute_tokens") is not None for r in rows)
        else None
    )
    cost_rows = [r for r in rows if r.get("cost_estimate_usd") is not None]
    cost_est = (
        round(sum(float(r["cost_estimate_usd"]) for r in cost_rows), 4) if cost_rows else None
    )
    durations = [
        float(r["wall_clock_seconds"]) for r in rows if r.get("wall_clock_seconds") is not None
    ]
    cache_rate = (
        _pct_or_none(float(cached_in), float(gross_in))
        if (cached_in is not None and gross_in is not None)
        else None
    )
    return {
        "sessions": n,
        "sessions_with_tokens": len(has_tok),
        "gross_input_tokens": gross_in,
        "uncached_input_tokens": uncached_in,
        "cached_input_tokens": cached_in,
        "output_tokens": output_tok,
        "reasoning_tokens": reason_tok,
        "net_compute_tokens": net_compute,
        "cache_hit_rate": cache_rate,
        "cost_estimate_usd": cost_est,
        "wall_clock_avg_s": round(statistics.mean(durations), 2) if durations else None,
        "wall_clock_p50_s": _percentile(durations, 0.5),
        "wall_clock_p95_s": _percentile(durations, 0.95),
        "top_level_tool_calls": sum(int(r["top_level_tool_calls"] or 0) for r in rows),
        "nested_tool_calls": sum(int(r["nested_tool_calls"] or 0) for r in rows),
        "mcp_calls": sum(int(r["mcp_calls"] or 0) for r in rows),
        "errors_count": sum(int(r["errors_count"] or 0) for r in rows),
        "retries_count": sum(int(r["retries_count"] or 0) for r in rows),
    }


def _sum_attribution(rows: list[dict[str, Any]]) -> dict[str, int | None]:
    totals = {}
    for column in ATTRIBUTION_TOKEN_COLUMNS:
        counts = [row[column] for row in rows if row[column] is not None]
        totals[column] = sum(counts) if counts else None
    return totals


def _claude_usage_by_model_role(rows: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
    with_breakdown = 0
    without_breakdown = []
    for row in rows:
        if row["gross_total_tokens"] is None:
            continue
        try:
            entries = json.loads(row.get("usage_by_model_role_json") or "null")
        except (TypeError, ValueError):
            entries = None
        valid = (
            isinstance(entries, list)
            and entries
            and all(
                isinstance(entry, dict)
                and entry.get("role") in ("primary", "subagent", "advisor")
                and "model" in entry
                and (entry["model"] is None or isinstance(entry["model"], str))
                and all(
                    column in entry and (entry[column] is None or type(entry[column]) is int)
                    for column in ATTRIBUTION_TOKEN_COLUMNS
                )
                for entry in entries
            )
        )
        # Older binaries may refresh session totals without updating the new column.
        if not valid or _sum_attribution(entries) != {
            column: row[column] for column in ATTRIBUTION_TOKEN_COLUMNS
        }:
            without_breakdown.append(row)
            continue
        with_breakdown += 1
        for entry in entries:
            grouped[(entry["role"], entry["model"])].append(entry)

    return {
        "sessions_with_breakdown": with_breakdown,
        "sessions_without_breakdown": len(without_breakdown),
        "tokens_without_breakdown": _sum_attribution(without_breakdown),
        "usage": [
            {"role": role, "model": model, **_sum_attribution(entries)}
            for (role, model), entries in sorted(
                grouped.items(), key=lambda item: (item[0][0], item[0][1] or "")
            )
        ],
    }


def usage_report(
    store: TelemetryStore,
    *,
    period: str = "weekly",
    days: int | None = None,
    platform: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Generate comprehensive observational summary report."""
    effective_days = (
        days
        if days is not None
        else (1 if period == "daily" else (7 if period == "weekly" else None))
    )
    where, params = _build_where(days=effective_days, platform=platform, project=project)
    rows = store.query(f"SELECT * FROM sessions {where} ORDER BY started_at DESC", params)

    by_platform: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_effort: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_hierarchy: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_mode: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    tool_totals: Counter[str] = Counter()
    mcp_totals: Counter[str] = Counter()

    for r in rows:
        by_platform[r["platform"]].append(r)
        by_model[f"{r['platform']}/{r.get('model') or 'unknown'}"].append(r)
        by_project[r.get("project_id") or "unknown"].append(r)
        by_effort[r.get("reasoning_level") or "unspecified"].append(r)
        by_hierarchy["subagent" if r.get("parent_session_id") else "root_or_orchestrator"].append(r)
        by_mode[(r["platform"], r.get("execution_mode") or "unknown")].append(r)
        if r.get("tool_breakdown_json"):
            try:
                tb = json.loads(r["tool_breakdown_json"])
                for k, v in (tb.get("top_level") or {}).items():
                    tool_totals[k] += int(v)
            except (ValueError, TypeError):
                pass
        if r.get("mcp_breakdown_json"):
            try:
                mb = json.loads(r["mcp_breakdown_json"])
                for k, v in mb.items():
                    mcp_totals[k] += int(v)
            except (ValueError, TypeError):
                pass

    return {
        "note": "OBSERVATIONAL ONLY — NOT A CONTROLLED EXPERIMENT. Do not infer causal effects across unrelated tasks or models.",
        "filter": {
            "period": period,
            "days": effective_days,
            "platform": platform,
            "project": project,
        },
        "overall": _aggregate_rows(rows),
        "by_platform": {k: _aggregate_rows(v) for k, v in sorted(by_platform.items())},
        "by_model": {k: _aggregate_rows(v) for k, v in sorted(by_model.items())},
        "claude_usage_by_model_role": _claude_usage_by_model_role(by_platform.get("claude", [])),
        "by_project": {k: _aggregate_rows(v) for k, v in sorted(by_project.items())},
        "by_reasoning_level": {k: _aggregate_rows(v) for k, v in sorted(by_effort.items())},
        "orchestrator_vs_subagent": {
            k: _aggregate_rows(v) for k, v in sorted(by_hierarchy.items())
        },
        "observational_mode_comparison": {
            f"{plat}:{mode}": _aggregate_rows(v) for (plat, mode), v in sorted(by_mode.items())
        },
        "top_tools": dict(tool_totals.most_common(15)),
        "top_mcp_tools": dict(mcp_totals.most_common(15)),
    }


def coverage_report(store: TelemetryStore) -> dict[str, Any]:
    """Report metric completeness and missing-data counts per platform."""
    rows = store.query("SELECT * FROM sessions")
    by_plat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_plat[r["platform"]].append(r)

    fields = (
        "gross_input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cost_estimate_usd",
        "wall_clock_seconds",
        "model",
        "reasoning_level",
        "git_revision",
    )
    out: dict[str, Any] = {}
    for plat, items in sorted(by_plat.items()):
        total = len(items)
        out[plat] = {
            "sessions": total,
            "field_coverage": {
                f: {
                    "present": sum(1 for r in items if r.get(f) is not None),
                    "missing": sum(1 for r in items if r.get(f) is None),
                }
                for f in fields
            },
        }
    return {"platforms": out, "capabilities": PLATFORM_CAPABILITIES}


def config_history_report(store: TelemetryStore) -> list[dict[str, Any]]:
    return store.query(
        "SELECT snapshot_id, captured_at, platform, fingerprint, summary_json "
        "FROM config_snapshots ORDER BY captured_at DESC LIMIT 100"
    )


def render_status(data: dict[str, Any]) -> str:
    lines = [
        f"Harness2 Passive Telemetry Status ({data['status'].upper()})",
        f"  DB: {data['db_path']} ({data['db_size_bytes'] / 1024:.1f} KiB, schema v{data['schema_version']})",
        f"  Hook log: {data['hook_log_path']} ({'present' if data['hook_log_exists'] else 'absent'}, {data['hook_log_bytes']} B)",
        f"  Last import: {data['last_successful_import'] or 'never'}",
        f"  Hook events: {data['hook_events_total']} | Ingest errors: {data['ingest_errors_total']} | Incomplete sessions: {data['pending_reconciliation']}",
        "",
        "  PLATFORMS:",
    ]
    if not data["platforms"]:
        lines.append("    (no sessions ingested yet)")
    for row in data["platforms"]:
        lines.append(
            f"    {row['platform']:<8} sessions={row['sessions']:<5} with_tokens={row['with_tokens']:<5} incomplete={row['incomplete']}"
        )
    return "\n".join(lines)


def render_usage(data: dict[str, Any]) -> str:
    ov = data["overall"]
    lines = [
        f"Harness2 Observational Telemetry Summary ({data['filter']['period']})",
        f"  {data['note']}",
        f"  Sessions: {ov.get('sessions', 0)} (with tokens: {ov.get('sessions_with_tokens', 0)})",
    ]
    if ov.get("sessions", 0) == 0:
        return "\n".join(lines)
    lines += [
        f"  Tokens: uncached_in={ov.get('uncached_input_tokens')} cached_in={ov.get('cached_input_tokens')} "
        f"out={ov.get('output_tokens')} reasoning={ov.get('reasoning_tokens')} net_compute={ov.get('net_compute_tokens')}",
        f"  Cache hit rate: {ov.get('cache_hit_rate')} | API-equiv cost est: {ov.get('cost_estimate_usd')}",
        f"  Latency (s): avg={ov.get('wall_clock_avg_s')} p50={ov.get('wall_clock_p50_s')} p95={ov.get('wall_clock_p95_s')}",
        f"  Tools: top={ov.get('top_level_tool_calls')} nested={ov.get('nested_tool_calls')} mcp={ov.get('mcp_calls')} errors={ov.get('errors_count')}",
        "",
        "  BY PLATFORM:",
    ]
    for plat, m in data["by_platform"].items():
        lines.append(
            f"    {plat:<8} n={m['sessions']:<4} net={m.get('net_compute_tokens')} cache={m.get('cache_hit_rate')} "
            f"avg_s={m.get('wall_clock_avg_s')} mcp={m.get('mcp_calls')} err={m.get('errors_count')}"
        )
    attribution = data.get("claude_usage_by_model_role")
    if attribution and (
        attribution["sessions_with_breakdown"] or attribution["sessions_without_breakdown"]
    ):
        lines += [
            "",
            "  CLAUDE TOKEN USAGE BY MODEL AND ROLE:",
            f"    Sessions with breakdown: {attribution['sessions_with_breakdown']}"
            f" | without: {attribution['sessions_without_breakdown']}",
        ]
        for entry in attribution["usage"]:
            lines.append(
                f"    {entry['role']:<8} {entry['model'] or 'unknown'} "
                f"total={entry['gross_total_tokens']} net={entry['net_compute_tokens']}"
            )
    lines.append("")
    lines.append("  ORCHESTRATOR VS SUBAGENT:")
    for k, m in data["orchestrator_vs_subagent"].items():
        lines.append(
            f"    {k:<22} n={m['sessions']:<4} net={m.get('net_compute_tokens')} out={m.get('output_tokens')}"
        )
    lines.append("")
    lines.append("  OBSERVATIONAL MODE (direct vs code_mode):")
    for k, m in data["observational_mode_comparison"].items():
        lines.append(
            f"    {k:<18} n={m['sessions']:<4} net={m.get('net_compute_tokens')} top={m.get('top_level_tool_calls')} nested={m.get('nested_tool_calls')}"
        )
    return "\n".join(lines)
