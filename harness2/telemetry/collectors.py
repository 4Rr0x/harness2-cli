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

"""Session-record collectors for Claude Code, Codex CLI, and AGY."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.telemetry import TelemetryNormalizer
from ..substrate.agy import _opt_int
from .privacy import hash_identifier, redact_text, sanitize_project_id, sanitize_repo_id
from .schema import HookEventRecord, SessionRecord, dumps_compact

NESTED_PREFIXES = ("toolu_cc_", "repl_")
_DENIAL_RE = re.compile(r"^\s*([A-Za-z]+)(?::[\w.*|-]+)? hook (?:error|blocked|denied)", re.I)
_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$")
# Known API-equivalent short-context list prices per 1M tokens (never actual subscription spend).
_CODEX_LIST_PRICES: dict[str, dict[str, float]] = {
    "gpt-6.2-sol": {"input": 2.00, "cached": 0.10, "cache_write": 2.50, "output": 10.00},
}


def _parse_iso_ts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / (1000.0 if value > 1e11 else 1.0)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso_from_epoch(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_iso(value: Any) -> str | None:
    ts = _parse_iso_ts(value)
    return _iso_from_epoch(ts)


def _content_chars(content: Any) -> int:
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                total += len(item["text"])
            else:
                total += len(json.dumps(item, ensure_ascii=False))
        return total
    return len(json.dumps(content, ensure_ascii=False))


def _is_nested_id(tool_use_id: Any) -> bool:
    return isinstance(tool_use_id, str) and tool_use_id.startswith(NESTED_PREFIXES)


def _open_ro_sqlite(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=2000")
        return conn
    except sqlite3.Error:
        return None


# ---------------------------------------------------------------------------
# Claude Code collector
# ---------------------------------------------------------------------------


def parse_claude_transcript(
    path: Path,
    *,
    hook_events: list[dict[str, Any]] | None = None,
    config_fingerprint: str | None = None,
) -> tuple[SessionRecord | None, int]:
    """Parse one Claude Code main or subagent JSONL transcript safely."""
    is_subagent = path.parent.name == "subagents" and path.stem.startswith("agent-")
    parent_session_id: str | None = path.parent.parent.name if is_subagent else None
    agent_id: str | None = path.stem.removeprefix("agent-") if is_subagent else None
    meta: dict[str, Any] = {}
    if is_subagent:
        meta_path = path.with_suffix(".meta.json")
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                pass

    session_id = agent_id if is_subagent else path.stem
    cwd: str | None = None
    git_branch: str | None = None
    runtime_version: str | None = None
    permission_mode: str | None = None
    models: Counter[str] = Counter()
    msg_usage: dict[str, tuple[dict[str, Any], str | None]] = {}
    seen_tool_ids: set[str] = set()
    top_tools: Counter[str] = Counter()
    nested_tools: Counter[str] = Counter()
    mcp_tools: Counter[str] = Counter()
    tool_output_chars = 0
    errors_count = 0
    retries_count = 0
    hook_denials: Counter[str] = Counter()
    stream_hook_count = 0
    subagent_spawns = 0
    repl_seen = False
    cost_state: dict[str, Any] | None = None
    result_obj: dict[str, Any] | None = None
    rate_windows: list[dict[str, Any]] = []
    ts_min: float | None = None
    ts_max: float | None = None
    malformed = 0
    has_last_prompt = False
    effort_seen: str | None = None

    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None, 1

    with fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(obj, dict):
                malformed += 1
                continue

            # Main transcripts must skip sidechain rows (subagents have their own JSONL files).
            if not is_subagent and obj.get("isSidechain") is True:
                continue

            if not is_subagent and isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                session_id = obj["sessionId"]
            if cwd is None and isinstance(obj.get("cwd"), str) and obj["cwd"]:
                cwd = obj["cwd"]
            if git_branch is None and isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                git_branch = obj["gitBranch"]
            if runtime_version is None and isinstance(obj.get("version"), str) and obj["version"]:
                runtime_version = obj["version"]
            if (
                permission_mode is None
                and isinstance(obj.get("permissionMode"), str)
                and obj["permissionMode"]
            ):
                permission_mode = obj["permissionMode"]

            ts_val = _parse_iso_ts(obj.get("timestamp") or obj.get("sentAtMs"))
            if ts_val is not None:
                ts_min = ts_val if ts_min is None else min(ts_min, ts_val)
                ts_max = ts_val if ts_max is None else max(ts_max, ts_val)

            ev_type = obj.get("type")
            if ev_type == "last-prompt":
                has_last_prompt = True
            elif ev_type == "cost-state":
                cost_state = obj
                if ts_val is None and obj.get("startTime") is not None:
                    st = _parse_iso_ts(obj.get("startTime"))
                    if st is not None:
                        ts_min = st if ts_min is None else min(ts_min, st)
            elif ev_type == "result":
                result_obj = obj
            elif ev_type == "rate_limit_event":
                windows = (obj.get("rate_limit_info") or {}).get("unifiedWindows") or {}
                if isinstance(windows, dict) and windows:
                    rate_windows.append(
                        {
                            k: (windows.get(k) or {}).get("utilization")
                            for k in ("five_hour", "seven_day")
                            if isinstance(windows.get(k), dict)
                        }
                    )
            elif ev_type == "system":
                subtype = obj.get("subtype")
                if subtype == "api_retry":
                    retries_count += 1
                if isinstance(obj.get("hookCount"), int):
                    stream_hook_count += obj["hookCount"]
                if isinstance(obj.get("hookErrors"), list) and obj["hookErrors"]:
                    errors_count += len(obj["hookErrors"])

            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            is_virtual = bool(obj.get("isVirtual")) or msg.get("model") == "<synthetic>"

            if ev_type == "assistant":
                if not effort_seen:
                    eff = obj.get("perTurnEffort") or obj.get("effort")
                    if isinstance(eff, str) and eff.strip():
                        effort_seen = eff.strip()
                if not is_virtual and isinstance(msg.get("usage"), dict):
                    mid = msg.get("id") or obj.get("uuid")
                    model_name = msg.get("model")
                    if not isinstance(model_name, str) or not model_name.strip():
                        model_name = None
                    if isinstance(mid, str) and mid:
                        previous = msg_usage.get(mid)
                        msg_usage[mid] = (
                            msg["usage"],
                            model_name or (previous[1] if previous else None),
                        )
                    if model_name:
                        models[model_name] += 1

                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        bid = block.get("id")
                        bname = str(block.get("name") or "unknown")
                        if isinstance(bid, str) and bid in seen_tool_ids:
                            continue
                        if isinstance(bid, str):
                            seen_tool_ids.add(bid)
                        if bname == "REPL":
                            repl_seen = True
                        if bname == "Agent":
                            subagent_spawns += 1
                        if _is_nested_id(bid):
                            nested_tools[bname] += 1
                        elif not is_virtual:
                            top_tools[bname] += 1
                        if bname.startswith("mcp__"):
                            mcp_tools[bname] += 1

            elif ev_type == "user":
                content = msg.get("content")
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_result":
                            continue
                        bid = block.get("tool_use_id")
                        if not (is_virtual and not _is_nested_id(bid)):
                            if not _is_nested_id(bid):
                                tool_output_chars += _content_chars(block.get("content"))
                        if block.get("is_error"):
                            errors_count += 1
                            txt = block.get("content")
                            if isinstance(txt, list):
                                txt = " ".join(
                                    x.get("text", "") for x in txt if isinstance(x, dict)
                                )
                            if isinstance(txt, str):
                                m = _DENIAL_RE.match(txt)
                                if m:
                                    hook_denials[m.group(1)] += 1

    # Correlate with hook events for this session/agent
    correlated_hooks = hook_events or []
    hook_code_mode = any(
        h.get("tool_name") == "REPL" or h.get("is_nested") for h in correlated_hooks
    )
    hook_count = len(correlated_hooks) if correlated_hooks else (stream_hook_count or None)

    has_subagents = subagent_spawns > 0
    if (
        not msg_usage
        and not top_tools
        and not nested_tools
        and not correlated_hooks
        and cost_state is None
    ):
        return None, malformed

    # Normalize tokens using Harness2's TelemetryNormalizer without double-counting
    billed_by_actor: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
    transcript_role = "subagent" if is_subagent else "primary"
    for usage, model in msg_usage.values():
        # Iterations replace the top-level counters and include any Advisor requests.
        for request in usage.get("iterations") or [usage]:
            is_advisor = request.get("type") == "advisor_message"
            request_model = request.get("model")
            if not isinstance(request_model, str) or not request_model.strip():
                request_model = None if is_advisor else model
            actor = (
                "advisor" if is_advisor else transcript_role,
                redact_text(request_model, max_len=80),
            )
            billed_by_actor[actor].append(request)
    billed = [request for requests in billed_by_actor.values() for request in requests]
    norm = TelemetryNormalizer.normalize_anthropic(billed if billed else {})
    cache_creation = (
        sum(int(u.get("cache_creation_input_tokens") or 0) for u in billed) if billed else None
    )
    attribution = []
    for (actor_role, actor_model), requests in billed_by_actor.items():
        usage = TelemetryNormalizer.normalize_anthropic(requests)
        attribution.append(
            {
                "role": actor_role,
                "model": actor_model,
                "gross_total_tokens": usage.total_tokens,
                "gross_input_tokens": usage.gross_input_tokens,
                "uncached_input_tokens": usage.uncached_input_tokens,
                "cached_input_tokens": usage.cached_input_tokens,
                "cache_creation_tokens": sum(
                    int(request.get("cache_creation_input_tokens") or 0) for request in requests
                ),
                "output_tokens": usage.output_tokens,
                "net_compute_tokens": usage.net_compute_tokens,
            }
        )

    # Thinking tokens: prefer per-message output_tokens_details when non-zero;
    # fall back to cost-state ONLY when there are no subagents (since cost-state aggregates children).
    turns = [usage for usage, _ in msg_usage.values()]
    msg_thinking = sum(
        int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0) for u in turns
    )
    has_msg_thinking_key = any(
        isinstance(u.get("output_tokens_details"), dict)
        and "thinking_tokens" in u["output_tokens_details"]
        for u in turns
    )
    thinking_tokens: int | None
    if msg_thinking > 0:
        thinking_tokens = msg_thinking
    elif (
        not is_subagent
        and not has_subagents
        and cost_state
        and isinstance(cost_state.get("modelUsage"), dict)
    ):
        cs_think = sum(
            int(v.get("thinkingTokens") or 0)
            for v in cost_state["modelUsage"].values()
            if isinstance(v, dict)
        )
        thinking_tokens = cs_think
    elif has_msg_thinking_key and not is_subagent and not has_subagents:
        thinking_tokens = 0
    else:
        thinking_tokens = None

    # Cost estimate: root cost-state covers the whole tree; never duplicate onto children.
    cost_est: float | None = None
    cost_basis = "unavailable"
    if is_subagent:
        cost_basis = "rolled_up_in_parent"
    elif cost_state and isinstance(cost_state.get("totalCostUSD"), (int, float)):
        cost_est = round(float(cost_state["totalCostUSD"]), 6)
        cost_basis = "reported_tree_api_equivalent" if has_subagents else "reported_api_equivalent"
    elif result_obj and isinstance(result_obj.get("total_cost_usd"), (int, float)):
        cost_est = round(float(result_obj["total_cost_usd"]), 6)
        cost_basis = "reported_api_equivalent"

    # Effective execution mode from runtime evidence only
    if repl_seen or nested_tools or hook_code_mode:
        exec_mode = "code_mode"
        mode_evidence = "runtime_repl_or_nested_tool_id"
    elif top_tools or msg_usage:
        exec_mode = "direct"
        mode_evidence = "direct_tool_calls_only"
    else:
        exec_mode = "unknown"
        mode_evidence = None

    wall_seconds: float | None = None
    api_seconds: float | None = None
    if cost_state and isinstance(cost_state.get("totalDuration"), (int, float)):
        wall_seconds = round(float(cost_state["totalDuration"]) / 1000.0, 3)
    elif result_obj and isinstance(result_obj.get("duration_ms"), (int, float)):
        wall_seconds = round(float(result_obj["duration_ms"]) / 1000.0, 3)
    elif ts_min is not None and ts_max is not None:
        wall_seconds = round(max(0.0, ts_max - ts_min), 3)

    if cost_state and isinstance(cost_state.get("totalAPIDuration"), (int, float)):
        api_seconds = round(float(cost_state["totalAPIDuration"]) / 1000.0, 3)
    elif result_obj and isinstance(result_obj.get("duration_api_ms"), (int, float)):
        api_seconds = round(float(result_obj["duration_api_ms"]) / 1000.0, 3)

    if is_subagent:
        completion = (
            "completed"
            if meta.get("finished") is True or bool(msg_usage)
            else ("incomplete" if meta.get("finished") is False else "unknown")
        )
    else:
        if result_obj is not None:
            completion = "error" if result_obj.get("is_error") else "completed"
        elif (
            cost_state is not None
            or has_last_prompt
            or any(h.get("hook_event_name") == "SessionEnd" for h in correlated_hooks)
        ):
            completion = "completed"
        elif msg_usage or top_tools:
            completion = "incomplete"
        else:
            completion = "unknown"

    role = (
        str(meta.get("agentType") or "subagent")
        if is_subagent
        else ("orchestrator" if has_subagents else "single_agent")
    )
    primary_model = models.most_common(1)[0][0] if models else None
    sub_usage = {"first": rate_windows[0], "last": rate_windows[-1]} if rate_windows else None
    gate_results = {"hook_denials": dict(hook_denials)} if hook_denials else None
    actual_spend = 0.0 if rate_windows else None

    return (
        SessionRecord(
            platform="claude",
            session_id=session_id,
            parent_session_id=parent_session_id,
            agent_id=agent_id,
            role=redact_text(role, max_len=64),
            project_id=sanitize_project_id(cwd),
            repo_id=None,
            cwd_hash=hash_identifier(cwd),
            git_branch=redact_text(git_branch, max_len=80),
            git_revision=None,
            model=redact_text(primary_model, max_len=80),
            reasoning_level=redact_text(effort_seen, max_len=32),
            runtime_version=redact_text(runtime_version, max_len=32),
            execution_mode=exec_mode,
            execution_mode_evidence=mode_evidence,
            config_fingerprint=config_fingerprint,
            started_at=_iso_from_epoch(ts_min),
            ended_at=_iso_from_epoch(ts_max),
            source_path=str(path),
            gross_total_tokens=norm.total_tokens,
            gross_input_tokens=norm.gross_input_tokens,
            uncached_input_tokens=norm.uncached_input_tokens,
            cached_input_tokens=norm.cached_input_tokens,
            cache_creation_tokens=cache_creation,
            output_tokens=norm.output_tokens,
            reasoning_tokens=thinking_tokens,
            net_compute_tokens=norm.net_compute_tokens,
            cache_hit_rate=norm.cache_hit_rate,
            cost_estimate_usd=cost_est,
            cost_basis=cost_basis,
            actual_spend_usd=actual_spend,
            subscription_usage_json=dumps_compact(sub_usage),
            usage_by_model_role_json=dumps_compact(attribution) if attribution else None,
            wall_clock_seconds=wall_seconds,
            api_duration_seconds=api_seconds,
            model_round_trips=len(msg_usage) if msg_usage else None,
            top_level_tool_calls=sum(top_tools.values()),
            nested_tool_calls=sum(nested_tools.values()),
            mcp_calls=sum(mcp_tools.values()),
            tool_output_chars=tool_output_chars,
            errors_count=errors_count,
            retries_count=retries_count,
            subagent_invocations=subagent_spawns if not is_subagent else 0,
            hook_invocations=hook_count,
            tool_breakdown_json=dumps_compact(
                {"top_level": dict(top_tools), "nested": dict(nested_tools)}
            ),
            mcp_breakdown_json=dumps_compact(dict(mcp_tools)) if mcp_tools else None,
            quality_gate_results_json=dumps_compact(gate_results),
            completion_status=completion,
        ),
        malformed,
    )


# ---------------------------------------------------------------------------
# Codex CLI collector
# ---------------------------------------------------------------------------


def load_codex_db_metadata(codex_home: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Read threads and parent-child spawn edges from Codex state_5.sqlite (read-only)."""
    threads: dict[str, dict[str, Any]] = {}
    parent_map: dict[str, str] = {}
    conn = _open_ro_sqlite(codex_home / "state_5.sqlite")
    if conn is None:
        return threads, parent_map
    try:
        for row in conn.execute(
            "SELECT id, rollout_path, created_at_ms, updated_at_ms, cwd, git_sha, git_branch, "
            "git_origin_url, cli_version, model_provider, model, reasoning_effort, "
            "agent_nickname, agent_role, approval_mode, sandbox_policy "
            "FROM threads"
        ):
            threads[row["id"]] = dict(row)
        for row in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"):
            if row["child_thread_id"] and row["parent_thread_id"]:
                parent_map[row["child_thread_id"]] = row["parent_thread_id"]
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return threads, parent_map


def parse_codex_rollout(
    path: Path,
    *,
    threads_by_id: dict[str, dict[str, Any]] | None = None,
    parent_map: dict[str, str] | None = None,
    config_fingerprint: str | None = None,
) -> tuple[SessionRecord | None, int]:
    """Parse one Codex rollout JSONL file without double-counting cumulative snapshots."""
    session_meta: dict[str, Any] = {}
    context: dict[str, Any] = {}
    last_total_usage: dict[str, Any] | None = None
    snapshots: set[str] = set()
    request_records: dict[str, dict[str, Any]] = {}
    calls: dict[str, tuple[str, str]] = {}
    completions: dict[str, dict[str, Any]] = {}
    top_tools: Counter[str] = Counter()
    nested_counts: Counter[str] = Counter()
    mcp_counts: Counter[str] = Counter()
    rate_limits: list[dict[str, Any]] = []
    tool_output_chars = 0
    errors_count = 0
    subagent_spawns = 0
    task_complete_count = 0
    task_duration_ms = 0
    ts_min: float | None = None
    ts_max: float | None = None
    malformed = 0

    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None, 1

    with fh:
        for idx, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(row, dict):
                malformed += 1
                continue

            ts_val = _parse_iso_ts(row.get("timestamp"))
            if ts_val is not None:
                ts_min = ts_val if ts_min is None else min(ts_min, ts_val)
                ts_max = ts_val if ts_max is None else max(ts_max, ts_val)

            rtype = row.get("type")
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            ptype = payload.get("type")

            if rtype == "session_meta":
                # The first header owns the file; a forked child also carries a copy of its parent's.
                session_meta = session_meta or payload
            elif rtype == "turn_context":
                context = payload
            elif rtype == "token_usage_record":
                rid = payload.get("response_id")
                usage = payload.get("usage")
                if isinstance(rid, str) and isinstance(usage, dict):
                    request_records[rid] = usage
            elif rtype == "response_item":
                if ptype in ("function_call", "custom_tool_call", "tool_search_call"):
                    cid = str(payload.get("call_id") or f"idx-{idx}")
                    name = str(payload.get("name") or ptype)
                    calls[cid] = (ptype, name)
                    top_tools[name] += 1
                    if name == "spawn_agent":
                        subagent_spawns += 1
                elif ptype in (
                    "function_call_output",
                    "custom_tool_call_output",
                    "tool_search_output",
                ):
                    out = payload.get("output", payload.get("tools"))
                    tool_output_chars += _content_chars(out)
            elif rtype == "event_msg":
                if ptype == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                        total = info["total_token_usage"]
                        last_total_usage = total
                        snapshots.add(json.dumps(total, sort_keys=True))
                    if isinstance(payload.get("rate_limits"), dict):
                        rl = payload["rate_limits"]
                        rate_limits.append(
                            {
                                k: (rl.get(k) or {}).get("used_percent")
                                for k in ("primary", "secondary")
                                if isinstance(rl.get(k), dict)
                            }
                        )
                elif ptype == "item_completed":
                    item = payload.get("item")
                    if isinstance(item, dict):
                        iid = str(item.get("id") or f"item-{idx}")
                        completions[iid] = item
                elif ptype == "task_complete":
                    task_complete_count += 1
                    if isinstance(payload.get("duration_ms"), (int, float)):
                        task_duration_ms += int(payload["duration_ms"])
                elif ptype in ("turn_aborted", "error", "stream_error"):
                    errors_count += 1

    session_id = str(session_meta.get("id") or "")
    if not session_id:
        # Fallback to UUID suffix in rollout filename
        m = re.search(r"([0-9a-f]{8}-[0-9a-f-]{27})$", path.stem)
        session_id = m.group(1) if m else path.stem

    db_row = (threads_by_id or {}).get(session_id, {})
    parent_id = (parent_map or {}).get(session_id)
    if not parent_id and isinstance(session_meta.get("source"), dict):
        sub = session_meta["source"].get("subagent")
        if isinstance(sub, dict) and isinstance(sub.get("thread_spawn"), dict):
            parent_id = sub["thread_spawn"].get("parent_thread_id")
    # Guardian reviews name the thread they review only here: no spawn edge, no thread_spawn source.
    parent_id = parent_id or session_meta.get("parent_thread_id")

    cwd = session_meta.get("cwd") or context.get("cwd") or db_row.get("cwd")
    git_info = session_meta.get("git") if isinstance(session_meta.get("git"), dict) else {}
    git_rev = git_info.get("commit_hash") or db_row.get("git_sha")
    git_branch = git_info.get("branch") or db_row.get("git_branch")
    origin_url = git_info.get("repository_url") or db_row.get("git_origin_url")
    model = context.get("model") or db_row.get("model")
    effort = context.get("effort") or db_row.get("reasoning_effort")
    cli_ver = session_meta.get("cli_version") or db_row.get("cli_version")
    role = (
        db_row.get("agent_role")
        or db_row.get("agent_nickname")
        or ("subagent" if parent_id else "orchestrator")
    )

    if not last_total_usage and not calls and not completions and not session_meta:
        return None, malformed

    # Normalize tokens using LAST cumulative total_token_usage snapshot
    openai_payload: dict[str, Any] = {}
    if last_total_usage:
        for theirs, ours in (
            ("input_tokens", "prompt_tokens"),
            ("output_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
        ):
            if theirs in last_total_usage:
                openai_payload[ours] = last_total_usage[theirs]
        if "cached_input_tokens" in last_total_usage:
            openai_payload["prompt_tokens_details"] = {
                "cached_tokens": last_total_usage["cached_input_tokens"]
            }
        if "reasoning_output_tokens" in last_total_usage:
            openai_payload["completion_tokens_details"] = {
                "reasoning_tokens": last_total_usage["reasoning_output_tokens"]
            }
    norm = TelemetryNormalizer.normalize_openai(openai_payload, model=str(model or ""))

    # Effective execution mode from runtime calls
    code_mode = any(kind == "custom_tool_call" and name == "exec" for kind, name in calls.values())
    if code_mode:
        exec_mode = "code_mode"
        mode_evidence = "runtime_custom_tool_call_exec"
    elif calls or last_total_usage:
        exec_mode = "direct"
        mode_evidence = "direct_tool_calls_only"
    else:
        exec_mode = "unknown"
        mode_evidence = None

    for item in completions.values():
        itype = item.get("type")
        if itype == "McpToolCall":
            srv = item.get("server") or "mcp"
            tl = item.get("tool") or "unknown"
            mcp_counts[f"{srv}.{tl}"] += 1
            if item.get("status") in ("failed", "declined"):
                errors_count += 1
            res = item.get("result")
            if isinstance(res, dict) and (res.get("isError") or res.get("is_error")):
                errors_count += 1
        elif itype == "CommandExecution" and item.get("status") in ("failed", "declined"):
            errors_count += 1
        elif itype == "CollabAgentToolCall":
            subagent_spawns += 1
        if code_mode and itype in (
            "CommandExecution",
            "McpToolCall",
            "CollabAgentToolCall",
            "FileChange",
        ):
            nested_counts[itype] += 1

    # Conservative API-equivalent price estimate only when all pricing fields exist
    cost_est: float | None = None
    cost_basis = "unavailable"
    price_tbl = _CODEX_LIST_PRICES.get(str(model or ""))
    if (
        price_tbl
        and last_total_usage
        and all(
            k in last_total_usage
            for k in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
            )
        )
    ):
        inp = int(last_total_usage["input_tokens"])
        cached = int(last_total_usage["cached_input_tokens"])
        cwrite = int(last_total_usage["cache_write_input_tokens"])
        out = int(last_total_usage["output_tokens"])
        cost_est = round(
            (
                max(0, inp - cached - cwrite) * price_tbl["input"]
                + cached * price_tbl["cached"]
                + cwrite * price_tbl["cache_write"]
                + out * price_tbl["output"]
            )
            / 1e6,
            6,
        )
        cost_basis = "list_price_estimate"

    wall_seconds: float | None = None
    if task_duration_ms > 0:
        wall_seconds = round(task_duration_ms / 1000.0, 3)
    elif ts_min is not None and ts_max is not None:
        wall_seconds = round(max(0.0, ts_max - ts_min), 3)

    round_trips = (
        len(request_records) if request_records else (len(snapshots) if snapshots else None)
    )
    completion = (
        "completed"
        if task_complete_count > 0
        else (
            "error" if errors_count > 0 else ("incomplete" if (calls or snapshots) else "unknown")
        )
    )
    provider = session_meta.get("model_provider") or db_row.get("model_provider")
    actual_spend = 0.0 if rate_limits or provider == "openai" else None
    sub_usage = {"first": rate_limits[0], "last": rate_limits[-1]} if rate_limits else None

    return (
        SessionRecord(
            platform="codex",
            session_id=session_id,
            parent_session_id=parent_id,
            agent_id=session_id if parent_id else None,
            role=redact_text(role, max_len=64),
            project_id=sanitize_project_id(cwd),
            repo_id=sanitize_repo_id(origin_url),
            cwd_hash=hash_identifier(cwd),
            git_branch=redact_text(git_branch, max_len=80),
            git_revision=redact_text(git_rev, max_len=64),
            model=redact_text(model, max_len=80),
            reasoning_level=redact_text(effort, max_len=32),
            runtime_version=redact_text(cli_ver, max_len=32),
            execution_mode=exec_mode,
            execution_mode_evidence=mode_evidence,
            config_fingerprint=config_fingerprint,
            started_at=_iso_from_epoch(ts_min),
            ended_at=_iso_from_epoch(ts_max),
            source_path=str(path),
            gross_total_tokens=norm.total_tokens,
            gross_input_tokens=norm.gross_input_tokens,
            uncached_input_tokens=norm.uncached_input_tokens,
            cached_input_tokens=norm.cached_input_tokens,
            cache_creation_tokens=last_total_usage.get("cache_write_input_tokens")
            if last_total_usage
            else None,
            output_tokens=norm.output_tokens,
            reasoning_tokens=norm.reasoning_tokens,
            net_compute_tokens=norm.net_compute_tokens,
            cache_hit_rate=norm.cache_hit_rate,
            cost_estimate_usd=cost_est,
            cost_basis=cost_basis,
            actual_spend_usd=actual_spend,
            subscription_usage_json=dumps_compact(sub_usage),
            wall_clock_seconds=wall_seconds,
            api_duration_seconds=None,
            model_round_trips=round_trips,
            top_level_tool_calls=sum(top_tools.values()),
            nested_tool_calls=sum(nested_counts.values()) if code_mode else 0,
            mcp_calls=sum(mcp_counts.values()),
            tool_output_chars=tool_output_chars,
            errors_count=errors_count,
            retries_count=None,
            subagent_invocations=subagent_spawns,
            hook_invocations=None,
            tool_breakdown_json=dumps_compact(
                {"top_level": dict(top_tools), "completed_items": dict(nested_counts)}
            ),
            mcp_breakdown_json=dumps_compact(dict(mcp_counts)) if mcp_counts else None,
            completion_status=completion,
        ),
        malformed,
    )


# ---------------------------------------------------------------------------
# AGY collector
# ---------------------------------------------------------------------------


def load_agy_db_metadata(
    agy_home: Path,
) -> tuple[dict[str, dict[str, Any]], Counter[str]]:
    """Read conversation metadata and child counts from AGY conversation_summaries.db."""
    summaries: dict[str, dict[str, Any]] = {}
    child_counts: Counter[str] = Counter()
    conn = _open_ro_sqlite(agy_home / "conversation_summaries.db")
    if conn is None:
        return summaries, child_counts
    try:
        for row in conn.execute(
            "SELECT conversation_id, step_count, last_modified_time, workspace_uris, "
            "status, project_id, agent_name, parent_conversation_id, nesting_depth, "
            "last_user_input_time FROM conversation_summaries"
        ):
            rec = dict(row)
            cid = rec.get("conversation_id")
            if cid:
                summaries[cid] = rec
            pid = rec.get("parent_conversation_id")
            if pid:
                child_counts[pid] += 1
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return summaries, child_counts


def load_agy_swarm_metadata(agy_home: Path) -> dict[str, dict[str, Any]]:
    """Index native AGY Swarm metadata (.system_generated/swarm/members.json) by conversation_id."""
    by_cid: dict[str, dict[str, Any]] = {}
    brain_dir = agy_home / "brain"
    if not brain_dir.is_dir():
        return by_cid
    for mpath in brain_dir.glob("*/.system_generated/swarm/members.json"):
        swarm_id = mpath.parents[2].name
        try:
            data = json.loads(mpath.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        members = data.get("members")
        if not isinstance(members, dict):
            continue
        title = str(data.get("title") or "").strip()[:120] or None
        task_workers = 0
        platform_agents = 0
        for mname, mdata in members.items():
            if not isinstance(mdata, dict):
                continue
            mrole = str(mdata.get("role") or "")
            if mrole == "coordinator":
                continue
            if (
                mname == "monitor"
                or mname.startswith("monitor-")
                or mname == "narrator"
                or mname.startswith("narrator-")
            ):
                platform_agents += 1
            else:
                task_workers += 1
        for mname, mdata in members.items():
            if not isinstance(mdata, dict):
                continue
            mcid = str(mdata.get("conversation_id") or "").strip()
            if not mcid:
                continue
            by_cid[mcid] = {
                "swarm_id": swarm_id,
                "swarm_title": title,
                "worker_name": str(mname)[:64],
                "swarm_role": str(mdata.get("role") or "worker")[:32],
                "desired_model": str(mdata.get("desired_model") or "").strip()[:80] or None,
                "applied_model": str(
                    mdata.get("applied_model") or mdata.get("model") or ""
                ).strip()[:80]
                or None,
                "workspace_mode": str(mdata.get("workspace_mode") or "").strip()[:32] or None,
                "killed": bool(mdata.get("killed")),
                "task_worker_count": task_workers,
                "platform_agent_count": platform_agents,
                "total_member_count": len(members),
            }
    return by_cid


def parse_agy_transcript(
    path: Path,
    *,
    conversation_id: str,
    summary_row: dict[str, Any] | None = None,
    child_count: int = 0,
    config_fingerprint: str | None = None,
    hook_events: list[dict[str, Any]] | None = None,
    swarm_meta: dict[str, Any] | None = None,
) -> tuple[SessionRecord | None, int]:
    """Parse AGY brain/<cid>/.system_generated/logs/transcript_full.jsonl safely."""
    dedup_model: dict[tuple[Any, str], dict[str, Any]] = {}
    ordered_model: list[dict[str, Any]] = []
    ts_min: float | None = None
    ts_max: float | None = None
    malformed = 0
    total_lines = 0

    try:
        fh = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None, 1

    with fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if not isinstance(rec, dict):
                malformed += 1
                continue
            ts_val = _parse_iso_ts(rec.get("created_at"))
            if ts_val is not None:
                ts_min = ts_val if ts_min is None else min(ts_min, ts_val)
                ts_max = ts_val if ts_max is None else max(ts_max, ts_val)
            if rec.get("source") != "MODEL":
                continue
            s_idx = rec.get("step_index")
            if s_idx is not None:
                dedup_model[(s_idx, "MODEL")] = rec
            else:
                ordered_model.append(rec)

    final_records = list(dedup_model.values()) + ordered_model
    if not final_records and total_lines == 0:
        return None, malformed

    models: Counter[str] = Counter()
    tools: Counter[str] = Counter()
    mcp_calls = 0
    errors_count = 0
    subagent_calls = 0
    turns_with_tokens: list[dict[str, Any]] = []

    for rec in final_records:
        if rec.get("model"):
            models[str(rec["model"])] += 1
        if rec.get("error"):
            errors_count += 1
        calls = rec.get("tool_calls")
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    continue
                tname = str(call.get("name") or "tool")
                tools[tname] += 1
                if tname == "call_mcp_tool":
                    mcp_calls += 1
                elif tname == "invoke_subagent":
                    subagent_calls += 1

        v_in = _opt_int(rec.get("input_tokens"))
        v_out = _opt_int(rec.get("output_tokens"))
        v_cache = _opt_int(
            rec.get("cache_read_tokens")
            if "cache_read_tokens" in rec
            else rec.get("cached_input_tokens")
        )
        v_think = _opt_int(
            rec.get("thinking_tokens") if "thinking_tokens" in rec else rec.get("reasoning_tokens")
        )
        if v_in is not None or v_out is not None:
            meta: dict[str, Any] = {}
            if v_in is not None:
                meta["promptTokenCount"] = v_in
            if v_cache is not None:
                meta["cachedContentTokenCount"] = v_cache
            if v_out is not None:
                meta["candidatesTokenCount"] = v_out
            if v_think is not None:
                meta["thoughtsTokenCount"] = v_think
            turns_with_tokens.append({"usageMetadata": meta})

    primary_model = models.most_common(1)[0][0] if models else None
    norm = TelemetryNormalizer.normalize_gemini(
        turns_with_tokens if turns_with_tokens else {},
        model=primary_model or "",
    )
    has_reasoning = any("thoughtsTokenCount" in t["usageMetadata"] for t in turns_with_tokens)

    srow = summary_row or {}
    parent_id = (srow.get("parent_conversation_id") or "").strip() or None
    agent_name = (srow.get("agent_name") or "").strip() or None
    role = agent_name or ("subagent" if parent_id else "orchestrator")
    workspace_cwd: str | None = None
    raw_uris = srow.get("workspace_uris")
    if isinstance(raw_uris, str) and raw_uris.strip():
        try:
            uris = json.loads(raw_uris)
            if isinstance(uris, list) and uris and isinstance(uris[0], str):
                workspace_cwd = uris[0]
        except ValueError:
            pass

    reasoning_level: str | None = None
    if primary_model:
        m = _EFFORT_SUFFIX_RE.search(primary_model.strip())
        if m:
            reasoning_level = m.group(1)

    db_status = str(srow.get("status") or "").upper()
    if "ERROR" in db_status or "FAILED" in db_status:
        completion = "error"
    elif db_status == "CASCADE_RUN_STATUS_IDLE" and (
        final_records or (srow.get("step_count") or 0) > 0
    ):
        completion = "completed"
    elif "RUNNING" in db_status:
        completion = "incomplete"
    elif final_records:
        completion = "completed"
    else:
        completion = "unknown"

    wall_seconds: float | None = None
    if ts_min is not None and ts_max is not None:
        wall_seconds = round(max(0.0, ts_max - ts_min), 3)

    correlated_hooks = hook_events or []
    escalation_events = 0
    delegation_events = 0
    quota_exhausted_events = 0
    # Count only what an event states outright. Every event stays in hook_events as written, so
    # an unfamiliar role, decision or outcome is kept there and never classified here.
    for hev in correlated_hooks:
        reason = hev.get("reason_code")
        escalation_events += reason == "escalation"
        delegation_events += reason == "delegation"
        quota_exhausted_events += "quota_exhausted" in (reason, hev.get("outcome"))
        if not role or role == "orchestrator":
            if hev.get("agent_type"):
                role = str(hev["agent_type"])
        if not parent_id and hev.get("parent_session_id"):
            parent_id = str(hev["parent_session_id"])

    # Prefer authoritative Swarm members.json metadata when present (never fabricate).
    smeta = swarm_meta or {}
    is_swarm = bool(smeta) or any(
        t in tools for t in ("swarm", "post_message", "read_board", "swarm_wait")
    )
    if smeta:
        if smeta.get("swarm_role") == "coordinator":
            role = "swarm-coordinator"
        elif smeta.get("worker_name"):
            role = str(smeta["worker_name"])

    req_model = smeta.get("desired_model")
    actual_model = primary_model or smeta.get("applied_model")
    model_substituted = bool(
        req_model
        and actual_model
        and actual_model.lower() != "auto"
        and req_model.strip().lower() != actual_model.strip().lower()
    )

    exec_mode = "swarm" if is_swarm else ("direct" if (final_records or tools) else "unknown")
    exec_mode_ev = (
        "agy_native_swarm_metadata"
        if smeta
        else (
            "agy_swarm_tools"
            if is_swarm
            else ("agy_native_tools" if (final_records or tools) else None)
        )
    )

    measured_fields = [
        k
        for k, v in (
            ("actual_model", primary_model),
            ("requested_model", req_model),
            ("gross_input_tokens", norm.gross_input_tokens),
            ("cached_input_tokens", norm.cached_input_tokens),
            ("output_tokens", norm.output_tokens),
            ("wall_clock_seconds", wall_seconds),
            ("swarm_roster", smeta.get("swarm_id")),
        )
        if v is not None
    ]
    inferred_fields = [
        k for k, v in (("reasoning_level_from_model_suffix", reasoning_level),) if v is not None
    ]

    gate_meta: dict[str, Any] = {}
    if req_model:
        gate_meta["requested_model"] = req_model
    if actual_model:
        gate_meta["actual_model"] = actual_model
    if req_model and actual_model:
        gate_meta["model_substituted"] = model_substituted
    if smeta:
        gate_meta["swarm_id"] = smeta.get("swarm_id")
        gate_meta["worker_name"] = smeta.get("worker_name")
        gate_meta["swarm_role"] = smeta.get("swarm_role")
        gate_meta["workspace_mode"] = smeta.get("workspace_mode")
        gate_meta["task_worker_count"] = smeta.get("task_worker_count")
        gate_meta["platform_agent_count"] = smeta.get("platform_agent_count")
    if delegation_events:
        gate_meta["delegation_events"] = delegation_events
    if escalation_events:
        gate_meta["escalation_events"] = escalation_events
    if quota_exhausted_events:
        gate_meta["quota_exhausted_events"] = quota_exhausted_events
    gate_meta["metric_provenance"] = {
        "measured": measured_fields,
        "inferred": inferred_fields,
    }

    return (
        SessionRecord(
            platform="agy",
            session_id=conversation_id,
            parent_session_id=parent_id,
            agent_id=conversation_id if parent_id else None,
            role=redact_text(role, max_len=64),
            project_id=sanitize_project_id(workspace_cwd)
            or redact_text(srow.get("project_id"), max_len=80),
            repo_id=None,
            cwd_hash=hash_identifier(workspace_cwd),
            model=redact_text(actual_model, max_len=80),
            reasoning_level=reasoning_level,
            runtime_version=None,
            execution_mode=exec_mode,
            execution_mode_evidence=exec_mode_ev,
            config_fingerprint=config_fingerprint,
            started_at=_iso_from_epoch(ts_min) or _normalize_iso(srow.get("last_user_input_time")),
            ended_at=_iso_from_epoch(ts_max) or _normalize_iso(srow.get("last_modified_time")),
            source_path=str(path),
            gross_total_tokens=norm.total_tokens,
            gross_input_tokens=norm.gross_input_tokens,
            uncached_input_tokens=norm.uncached_input_tokens,
            cached_input_tokens=norm.cached_input_tokens,
            cache_creation_tokens=None,
            output_tokens=norm.output_tokens,
            reasoning_tokens=norm.reasoning_tokens if has_reasoning else None,
            net_compute_tokens=norm.net_compute_tokens,
            cache_hit_rate=norm.cache_hit_rate,
            cost_estimate_usd=None,
            cost_basis="unavailable",
            actual_spend_usd=None,
            subscription_usage_json=None,
            wall_clock_seconds=wall_seconds,
            api_duration_seconds=None,
            model_round_trips=len(turns_with_tokens)
            if turns_with_tokens
            else (len(final_records) if final_records else None),
            top_level_tool_calls=sum(tools.values()),
            nested_tool_calls=0,
            mcp_calls=mcp_calls,
            tool_output_chars=None,
            errors_count=errors_count,
            retries_count=None,
            subagent_invocations=max(
                child_count,
                subagent_calls,
                smeta.get("task_worker_count", 0)
                if smeta.get("swarm_role") == "coordinator"
                else 0,
            ),
            hook_invocations=len(correlated_hooks) if correlated_hooks else None,
            tool_breakdown_json=dumps_compact({"top_level": dict(tools)}) if tools else None,
            quality_gate_results_json=dumps_compact(gate_meta) if gate_meta else None,
            completion_status=completion,
        ),
        malformed,
    )


def parse_hook_events_file(
    path: Path, *, offset: int = 0
) -> tuple[list[HookEventRecord], int, int]:
    """Incrementally parse allowlisted hook events from hook_events.jsonl starting at offset."""
    if not path.is_file():
        return [], 0, 0
    events: list[HookEventRecord] = []
    malformed = 0
    try:
        size = path.stat().st_size
        start = 0 if offset > size else offset
        with path.open("rb") as fh:
            fh.seek(start)
            while True:
                line_bytes = fh.readline()
                if not line_bytes:
                    break
                # Handle partial trailing line (no newline yet) by stopping before it
                if not line_bytes.endswith(b"\n"):
                    break
                start = fh.tell()
                text = line_bytes.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    raw = json.loads(text)
                except ValueError:
                    malformed += 1
                    continue
                if (
                    not isinstance(raw, dict)
                    or not raw.get("event_uid")
                    or not raw.get("hook_event_name")
                ):
                    malformed += 1
                    continue
                events.append(
                    HookEventRecord(
                        event_uid=str(raw["event_uid"])[:64],
                        ts=str(raw.get("ts") or ""),
                        platform=str(raw.get("platform") or "claude")[:32],
                        hook_event_name=str(raw["hook_event_name"])[:64],
                        session_id=redact_text(raw.get("session_id"), max_len=128),
                        parent_session_id=redact_text(raw.get("parent_session_id"), max_len=128),
                        agent_id=redact_text(raw.get("agent_id"), max_len=128),
                        agent_type=redact_text(raw.get("agent_type"), max_len=64),
                        tool_name=redact_text(raw.get("tool_name"), max_len=80),
                        tool_use_id=redact_text(raw.get("tool_use_id"), max_len=128),
                        is_nested=1 if raw.get("is_nested") else 0,
                        permission_mode=redact_text(raw.get("permission_mode"), max_len=32),
                        project_id=redact_text(raw.get("project_id"), max_len=80),
                        cwd_hash=redact_text(raw.get("cwd_hash"), max_len=32),
                        decision=redact_text(raw.get("decision"), max_len=32),
                        outcome=redact_text(raw.get("outcome"), max_len=32),
                        reason_code=redact_text(raw.get("reason_code"), max_len=64),
                        stop_hook_active=1
                        if raw.get("stop_hook_active") is True
                        else (0 if raw.get("stop_hook_active") is False else None),
                        latency_ms=float(raw["latency_ms"])
                        if isinstance(raw.get("latency_ms"), (int, float))
                        else None,
                    )
                )
        return events, start, malformed
    except OSError:
        return [], offset, 1
