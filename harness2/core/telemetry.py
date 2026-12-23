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

"""Canonical Telemetry Normalization Layer.

Normalizes model-session token telemetry across heterogeneous provider schemas:
- OpenAI / Codex CLI: cumulative turn snapshots, cached_tokens in details, reasoning_tokens subset
- Google / AGY (Gemini): incremental turn deltas, cachedContentTokenCount, thoughtsTokenCount
- Anthropic / Claude Code: incremental turn deltas, cache_read / cache_creation split

Enforces strict telemetry invariants:
1. Cumulative snapshots must NOT be summed across turns (prevents quadratic explosion).
2. Reasoning tokens are a strict subset of output tokens; never added twice.
3. Children tokens already accounted in parent streams are not double-counted.
4. Net compute tokens = (Gross Input - Cached Input) + Output = Uncached Input + Output.
5. Missing measurements are preserved as None, never coerced to 0.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Sequence


@dataclass
class NormalizedTelemetry:
    """Standardized multi-agent execution telemetry."""

    provider: str  # "openai", "google", "anthropic", "unknown"
    model: str = ""
    role: str = "implementer"

    # Session Identity & Graph
    session_id: str = ""
    parent_session_id: str | None = None
    child_session_ids: list[str] = field(default_factory=list)

    # Timing
    session_start: float | None = None
    session_end: float | None = None
    wall_clock_seconds: float | None = None

    # Request & Turn Counts
    request_count: int | None = None
    turn_count: int = 1

    # Token Telemetry (None = unavailable; NOT zero)
    gross_input_tokens: int | None = None
    cached_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    net_compute_tokens: int | None = None
    total_tokens: int | None = None
    cache_hit_rate: float | None = None

    # Tool & Process Metrics
    tool_calls: int = 0
    tool_errors: int = 0

    # Operational Flags
    is_audit: bool = False
    is_remediation: bool = False
    is_rate_limited: bool = False
    is_timeout: bool = False
    is_incomplete: bool = False

    # Original Raw Telemetry
    raw_telemetry: dict[str, Any] = field(default_factory=dict)

    def compute_derived_metrics(self) -> None:
        """Calculate net compute tokens, cache hit rate, and enforce token invariants."""
        # 1. Input Token Normalization
        if self.gross_input_tokens is not None and self.cached_input_tokens is not None:
            if self.uncached_input_tokens is None:
                self.uncached_input_tokens = max(
                    0, self.gross_input_tokens - self.cached_input_tokens
                )
            if self.gross_input_tokens > 0:
                self.cache_hit_rate = round(self.cached_input_tokens / self.gross_input_tokens, 4)
            else:
                self.cache_hit_rate = 0.0
        elif self.uncached_input_tokens is not None and self.cached_input_tokens is not None:
            if self.gross_input_tokens is None:
                self.gross_input_tokens = self.uncached_input_tokens + self.cached_input_tokens
            if self.gross_input_tokens > 0:
                self.cache_hit_rate = round(self.cached_input_tokens / self.gross_input_tokens, 4)

        # 2. Reasoning Token Subset Invariant
        # Reasoning tokens are included within output_tokens; they must never exceed output_tokens
        if self.reasoning_tokens is not None and self.output_tokens is not None:
            if self.reasoning_tokens > self.output_tokens:
                # Sanity adjustment if provider reports reasoning tokens separately
                # Ensure output_tokens reflects full completion tokens
                self.output_tokens = self.output_tokens + self.reasoning_tokens

        # 3. Net Compute Tokens
        # Net Compute = Uncached Input Tokens + Output Tokens
        if self.net_compute_tokens is None:
            if self.uncached_input_tokens is not None and self.output_tokens is not None:
                self.net_compute_tokens = self.uncached_input_tokens + self.output_tokens
            elif (
                self.gross_input_tokens is not None
                and self.output_tokens is not None
                and self.cached_input_tokens is None
            ):
                # Conservative: if caching is unmeasured, compute equals gross
                self.net_compute_tokens = self.gross_input_tokens + self.output_tokens

        # 4. Total Tokens (Gross Context Traffic)
        if (
            self.total_tokens is None
            and self.gross_input_tokens is not None
            and self.output_tokens is not None
        ):
            self.total_tokens = self.gross_input_tokens + self.output_tokens

        # 5. Wall Clock
        if (
            self.wall_clock_seconds is None
            and self.session_start is not None
            and self.session_end is not None
        ):
            self.wall_clock_seconds = max(0.0, round(self.session_end - self.session_start, 3))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TelemetryNormalizer:
    """Normalizes raw provider events and token usage payloads."""

    @staticmethod
    def normalize_openai(
        usage_payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        model: str = "",
        role: str = "implementer",
        session_id: str = "",
        is_cumulative: bool = True,
        wall_clock_seconds: float | None = None,
        tool_calls: int = 0,
        tool_errors: int = 0,
        is_audit: bool = False,
        is_remediation: bool = False,
        is_rate_limited: bool = False,
        is_timeout: bool = False,
    ) -> NormalizedTelemetry:
        """Normalize OpenAI / Codex CLI telemetry.

        Handles cumulative snapshots: if usage_payload is a sequence of turn usages and
        is_cumulative=True, selects the final snapshot to prevent quadratic double-counting.
        """
        if not usage_payload:
            norm = NormalizedTelemetry(
                provider="openai",
                model=model,
                role=role,
                session_id=session_id,
                wall_clock_seconds=wall_clock_seconds,
                tool_calls=tool_calls,
                tool_errors=tool_errors,
                is_audit=is_audit,
                is_remediation=is_remediation,
                is_rate_limited=is_rate_limited,
                is_timeout=is_timeout,
                is_incomplete=is_timeout or is_rate_limited,
            )
            norm.compute_derived_metrics()
            return norm

        # Select representative turn usage
        if isinstance(usage_payload, Sequence) and not isinstance(
            usage_payload, (str, bytes, dict)
        ):
            turn_count = len(usage_payload)
            if is_cumulative:
                # Cumulative: take the final turn record
                final_usage = usage_payload[-1] if turn_count > 0 else {}
            else:
                # Incremental: sum deltas
                final_usage = TelemetryNormalizer._sum_openai_deltas(usage_payload)
        else:
            turn_count = 1
            final_usage = usage_payload

        # Extract fields
        prompt_tokens = final_usage.get("prompt_tokens")
        completion_tokens = final_usage.get("completion_tokens")
        total_tokens = final_usage.get("total_tokens")

        prompt_details = final_usage.get("prompt_tokens_details") or {}
        cached_tokens = (
            prompt_details.get("cached_tokens") if "cached_tokens" in prompt_details else None
        )

        completion_details = final_usage.get("completion_tokens_details") or {}
        reasoning_tokens = completion_details.get("reasoning_tokens")

        gross_input = prompt_tokens
        cached_input = cached_tokens
        if prompt_tokens is not None:
            if cached_tokens is not None:
                uncached_input = max(0, prompt_tokens - cached_tokens)
            else:
                uncached_input = prompt_tokens
        else:
            uncached_input = None
        output = completion_tokens

        norm = NormalizedTelemetry(
            provider="openai",
            model=model,
            role=role,
            session_id=session_id,
            turn_count=turn_count,
            gross_input_tokens=gross_input,
            cached_input_tokens=cached_input,
            uncached_input_tokens=uncached_input,
            output_tokens=output,
            reasoning_tokens=reasoning_tokens,
            total_tokens=total_tokens,
            wall_clock_seconds=wall_clock_seconds,
            tool_calls=tool_calls,
            tool_errors=tool_errors,
            is_audit=is_audit,
            is_remediation=is_remediation,
            is_rate_limited=is_rate_limited,
            is_timeout=is_timeout,
            is_incomplete=is_timeout or is_rate_limited,
            raw_telemetry=dict(final_usage) if isinstance(final_usage, dict) else {},
        )
        norm.compute_derived_metrics()
        return norm

    @staticmethod
    def _sum_openai_deltas(turns: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        prompt_tot = 0
        comp_tot = 0
        cached_tot = 0
        reason_tot = 0
        for t in turns:
            prompt_tot += t.get("prompt_tokens", 0)
            comp_tot += t.get("completion_tokens", 0)
            cached_tot += (t.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            reason_tot += (t.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
        return {
            "prompt_tokens": prompt_tot,
            "completion_tokens": comp_tot,
            "total_tokens": prompt_tot + comp_tot,
            "prompt_tokens_details": {"cached_tokens": cached_tot},
            "completion_tokens_details": {"reasoning_tokens": reason_tot},
        }

    @staticmethod
    def normalize_gemini(
        usage_payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        model: str = "",
        role: str = "implementer",
        session_id: str = "",
        wall_clock_seconds: float | None = None,
        tool_calls: int = 0,
        tool_errors: int = 0,
        is_audit: bool = False,
        is_remediation: bool = False,
        is_rate_limited: bool = False,
        is_timeout: bool = False,
    ) -> NormalizedTelemetry:
        """Normalize Google / Gemini / AGY telemetry.

        In Gemini usageMetadata:
        - promptTokenCount: net fresh uncached tokens
        - cachedContentTokenCount: tokens read from KV cache
        - candidatesTokenCount: total output tokens
        - thoughtsTokenCount: reasoning tokens (subset of candidates)
        """
        if not usage_payload:
            norm = NormalizedTelemetry(
                provider="google",
                model=model,
                role=role,
                session_id=session_id,
                wall_clock_seconds=wall_clock_seconds,
                tool_calls=tool_calls,
                tool_errors=tool_errors,
                is_audit=is_audit,
                is_remediation=is_remediation,
                is_rate_limited=is_rate_limited,
                is_timeout=is_timeout,
                is_incomplete=is_timeout or is_rate_limited,
            )
            norm.compute_derived_metrics()
            return norm

        if isinstance(usage_payload, Sequence) and not isinstance(
            usage_payload, (str, bytes, dict)
        ):
            turn_count = len(usage_payload)
            # Sum incremental turn deltas
            uncached_in = 0
            cached_in = 0
            has_cached = False
            output_tokens = 0
            thoughts_tokens = 0
            for item in usage_payload:
                meta = item.get("usageMetadata") or item
                uncached_in += meta.get("promptTokenCount", 0)
                if "cachedContentTokenCount" in meta:
                    cached_in += meta.get("cachedContentTokenCount", 0)
                    has_cached = True
                output_tokens += meta.get("candidatesTokenCount", 0)
                thoughts_tokens += meta.get("thoughtsTokenCount", 0)
            if not has_cached:
                cached_in = None
            raw = {"turns": list(usage_payload)}
        else:
            turn_count = 1
            meta = usage_payload.get("usageMetadata") or usage_payload
            uncached_in = meta.get("promptTokenCount")
            cached_in = (
                meta.get("cachedContentTokenCount") if "cachedContentTokenCount" in meta else None
            )
            output_tokens = meta.get("candidatesTokenCount")
            thoughts_tokens = meta.get("thoughtsTokenCount")
            raw = dict(usage_payload)

        gross_in = (
            (uncached_in + cached_in)
            if (uncached_in is not None and cached_in is not None)
            else uncached_in
        )

        norm = NormalizedTelemetry(
            provider="google",
            model=model,
            role=role,
            session_id=session_id,
            turn_count=turn_count,
            gross_input_tokens=gross_in,
            cached_input_tokens=cached_in,
            uncached_input_tokens=uncached_in,
            output_tokens=output_tokens,
            reasoning_tokens=thoughts_tokens,
            wall_clock_seconds=wall_clock_seconds,
            tool_calls=tool_calls,
            tool_errors=tool_errors,
            is_audit=is_audit,
            is_remediation=is_remediation,
            is_rate_limited=is_rate_limited,
            is_timeout=is_timeout,
            is_incomplete=is_timeout or is_rate_limited,
            raw_telemetry=raw,
        )
        norm.compute_derived_metrics()
        return norm

    @staticmethod
    def normalize_anthropic(
        usage_payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        model: str = "",
        role: str = "implementer",
        session_id: str = "",
        wall_clock_seconds: float | None = None,
        tool_calls: int = 0,
        tool_errors: int = 0,
        is_audit: bool = False,
        is_remediation: bool = False,
        is_rate_limited: bool = False,
        is_timeout: bool = False,
    ) -> NormalizedTelemetry:
        """Normalize Anthropic / Claude Code telemetry.

        In Anthropic usage:
        - input_tokens: fresh uncached tokens
        - cache_read_input_tokens: cached tokens read
        - cache_creation_input_tokens: fresh tokens written to cache
        - output_tokens: generated output tokens
        """
        if not usage_payload:
            norm = NormalizedTelemetry(
                provider="anthropic",
                model=model,
                role=role,
                session_id=session_id,
                wall_clock_seconds=wall_clock_seconds,
                tool_calls=tool_calls,
                tool_errors=tool_errors,
                is_audit=is_audit,
                is_remediation=is_remediation,
                is_rate_limited=is_rate_limited,
                is_timeout=is_timeout,
                is_incomplete=is_timeout or is_rate_limited,
            )
            norm.compute_derived_metrics()
            return norm

        if isinstance(usage_payload, Sequence) and not isinstance(
            usage_payload, (str, bytes, dict)
        ):
            turn_count = len(usage_payload)
            input_toks = 0
            cache_read = 0
            has_cache_read = False
            cache_create = 0
            output_toks = 0
            for item in usage_payload:
                u = item.get("usage") or item
                input_toks += u.get("input_tokens", 0)
                if "cache_read_input_tokens" in u:
                    cache_read += u.get("cache_read_input_tokens", 0)
                    has_cache_read = True
                cache_create += u.get("cache_creation_input_tokens", 0)
                output_toks += u.get("output_tokens", 0)
            if not has_cache_read:
                cache_read = None
            raw = {"turns": list(usage_payload)}
        else:
            turn_count = 1
            u = usage_payload.get("usage") or usage_payload
            input_toks = u.get("input_tokens")
            cache_read = (
                u.get("cache_read_input_tokens") if "cache_read_input_tokens" in u else None
            )
            cache_create = u.get("cache_creation_input_tokens", 0)
            output_toks = u.get("output_tokens")
            raw = dict(usage_payload)

        # Uncached compute includes standard input + cache creation write compute
        uncached = (input_toks + cache_create) if input_toks is not None else None
        gross = (
            (uncached + cache_read)
            if (uncached is not None and cache_read is not None)
            else uncached
        )

        norm = NormalizedTelemetry(
            provider="anthropic",
            model=model,
            role=role,
            session_id=session_id,
            turn_count=turn_count,
            gross_input_tokens=gross,
            cached_input_tokens=cache_read,
            uncached_input_tokens=uncached,
            output_tokens=output_toks,
            reasoning_tokens=None,
            wall_clock_seconds=wall_clock_seconds,
            tool_calls=tool_calls,
            tool_errors=tool_errors,
            is_audit=is_audit,
            is_remediation=is_remediation,
            is_rate_limited=is_rate_limited,
            is_timeout=is_timeout,
            is_incomplete=is_timeout or is_rate_limited,
            raw_telemetry=raw,
        )
        norm.compute_derived_metrics()
        return norm

    @staticmethod
    def deduplicate_session_tree(sessions: Sequence[NormalizedTelemetry]) -> NormalizedTelemetry:
        """Roll up a multi-agent session graph without double-counting child tokens in parent streams."""
        if not sessions:
            return NormalizedTelemetry(provider="unknown")
        if len(sessions) == 1:
            return sessions[0]

        root_sessions = [s for s in sessions if not s.parent_session_id]
        child_sessions = [s for s in sessions if s.parent_session_id]

        tot_gross = sum(s.gross_input_tokens or 0 for s in root_sessions)
        tot_cached = sum(s.cached_input_tokens or 0 for s in root_sessions)
        tot_uncached = sum(s.uncached_input_tokens or 0 for s in root_sessions)
        tot_out = sum(s.output_tokens or 0 for s in sessions)
        tot_reasoning = sum(s.reasoning_tokens or 0 for s in sessions)
        tot_wall = sum(s.wall_clock_seconds or 0.0 for s in sessions)
        tot_tools = sum(s.tool_calls for s in sessions)
        tot_errors = sum(s.tool_errors for s in sessions)

        primary = root_sessions[0] if root_sessions else sessions[0]
        merged = NormalizedTelemetry(
            provider=primary.provider,
            model=primary.model,
            role=primary.role,
            session_id=primary.session_id,
            child_session_ids=[s.session_id for s in child_sessions],
            turn_count=sum(s.turn_count for s in sessions),
            gross_input_tokens=tot_gross if tot_gross > 0 else None,
            cached_input_tokens=tot_cached if tot_cached > 0 else None,
            uncached_input_tokens=tot_uncached if tot_uncached > 0 else None,
            output_tokens=tot_out if tot_out > 0 else None,
            reasoning_tokens=tot_reasoning if tot_reasoning > 0 else None,
            wall_clock_seconds=round(tot_wall, 3) if tot_wall > 0.0 else None,
            tool_calls=tot_tools,
            tool_errors=tot_errors,
        )
        merged.compute_derived_metrics()
        return merged

    @staticmethod
    def normalize(provider: str, usage_payload: Any, **kwargs: Any) -> NormalizedTelemetry:
        """Route to appropriate provider normalizer."""
        prov = provider.lower()
        if "openai" in prov or "codex" in prov:
            return TelemetryNormalizer.normalize_openai(usage_payload, **kwargs)
        if "google" in prov or "gemini" in prov or "agy" in prov:
            return TelemetryNormalizer.normalize_gemini(usage_payload, **kwargs)
        if "anthropic" in prov or "claude" in prov:
            return TelemetryNormalizer.normalize_anthropic(usage_payload, **kwargs)

        # Fallback unknown
        gross = usage_payload.get("total_tokens") if isinstance(usage_payload, dict) else None
        return NormalizedTelemetry(
            provider="unknown",
            gross_input_tokens=gross,
            raw_telemetry=dict(usage_payload) if isinstance(usage_payload, dict) else {},
            **kwargs,
        )
