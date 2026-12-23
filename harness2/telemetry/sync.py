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

"""Incremental multi-platform synchronization engine with watermarks and config tracking."""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .collectors import (
    load_agy_db_metadata,
    load_agy_swarm_metadata,
    load_codex_db_metadata,
    parse_agy_transcript,
    parse_claude_transcript,
    parse_codex_rollout,
    parse_hook_events_file,
)
from .privacy import ensure_private_dir
from .store import TelemetryStore, default_state_dir


def _head_hash(path: Path, size: int = 4096) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        h.update(fh.read(size))
    return h.hexdigest()[:32]


def _file_fingerprint(path: Path) -> str | None:
    """Hash a file, or the names and contents of the files directly inside a directory."""
    try:
        if path.is_dir():
            files = {p.name: _file_fingerprint(p) for p in path.iterdir() if p.is_file()}
            return hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def capture_config_fingerprints(
    store: TelemetryStore,
    *,
    claude_dir: Path,
    codex_dir: Path,
    gemini_dir: Path,
) -> dict[str, str]:
    """Hash non-secret runtime configuration files (settings, hooks, instructions)."""
    targets: dict[str, list[Path]] = {
        "claude": [
            claude_dir / "settings.json",
            claude_dir / "CLAUDE.md",
            claude_dir / "hooks",
        ],
        "codex": [
            codex_dir / "config.toml",
            codex_dir / "hooks.json",
            codex_dir / "AGENTS.md",
            codex_dir / "hooks",
        ],
        "agy": [
            gemini_dir / "config" / "hooks.json",
            gemini_dir / "config" / "hooks",
            gemini_dir / "config" / "mcp_config.json",
            gemini_dir / "antigravity-cli" / "settings.json",
        ],
    }
    fingerprints: dict[str, str] = {}
    for platform, paths in targets.items():
        summary: dict[str, str | None] = {}
        for p in paths:
            summary[p.name] = _file_fingerprint(p)
        # Special non-secret flags only (never dump raw config)
        if platform == "claude" and (claude_dir / "settings.json").is_file():
            try:
                cfg = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
                summary["model"] = str(cfg.get("model") or "")
                summary["enabledPlugins"] = ",".join(
                    sorted(k for k, v in (cfg.get("enabledPlugins") or {}).items() if v)
                )
            except (OSError, ValueError):
                pass
        fp = hashlib.sha256(json.dumps(summary, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        fingerprints[platform] = fp
        store.record_config_snapshot(platform, fp, summary)
    return fingerprints


def default_hook_events_path() -> Path:
    env_p = os.environ.get("HARNESS2_TELEMETRY_HOOK_LOG", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return default_state_dir() / "hook_events.jsonl"


def _needs_sync(store: TelemetryStore, path: Path, *, force: bool) -> tuple[bool, int, int, str]:
    st = path.stat()
    h = _head_hash(path)
    if force:
        return True, st.st_size, st.st_mtime_ns, h
    wm = store.get_watermark(str(path))
    if (
        wm
        and wm["file_size"] == st.st_size
        and wm["mtime_ns"] == st.st_mtime_ns
        and wm["head_hash"] == h
    ):
        return False, st.st_size, st.st_mtime_ns, h
    return True, st.st_size, st.st_mtime_ns, h


def sync_all(
    store: TelemetryStore | None = None,
    *,
    platforms: tuple[str, ...] = ("claude", "codex", "agy"),
    session_id: str | None = None,
    force: bool = False,
    home_dir: Path | None = None,
    hook_log_path: Path | None = None,
    agy_homes: Sequence[Path | str] = (),
) -> dict[str, Any]:
    """Incrementally import sessions and hook events across selected platforms.

    agy_homes adds AGY profile homes (directories containing `.gemini`) to the user's own.
    """
    store = store or TelemetryStore()
    home = home_dir or Path.home()
    claude_dir = home / ".claude"
    codex_dir = home / ".codex"
    gemini_dir = home / ".gemini"
    agy_dirs = [gemini_dir / "antigravity-cli"]
    for extra in agy_homes:
        agy_dir = Path(extra).expanduser() / ".gemini" / "antigravity-cli"
        if not agy_dir.is_dir():
            raise ValueError(f"no AGY data in {extra}: expected .gemini/antigravity-cli there")
        if agy_dir not in agy_dirs:
            agy_dirs.append(agy_dir)
    ensure_private_dir(store.db_path.parent)

    fingerprints = capture_config_fingerprints(
        store, claude_dir=claude_dir, codex_dir=codex_dir, gemini_dir=gemini_dir
    )

    stats: dict[str, Any] = {
        "db_path": str(store.db_path),
        "platforms": {},
        "hook_events_imported": 0,
        "malformed_lines": 0,
        "errors": 0,
    }

    # 1. Ingest hook_events.jsonl (and rotated .1 if present) incrementally
    hpath = hook_log_path or default_hook_events_path()
    for candidate in (hpath.with_name(hpath.name + ".1"), hpath):
        if not candidate.is_file():
            continue
        st = candidate.stat()
        h_head = _head_hash(candidate)
        wm = store.get_watermark(str(candidate))
        offset = 0
        if wm and not force and wm["head_hash"] == h_head and st.st_size >= wm["last_byte_offset"]:
            offset = int(wm["last_byte_offset"])
        if (
            not wm
            or force
            or st.st_size != wm["file_size"]
            or st.st_mtime_ns != wm["mtime_ns"]
            or wm["head_hash"] != h_head
        ):
            evs, new_offset, bad = parse_hook_events_file(candidate, offset=offset)
            imported = store.upsert_hook_events(evs)
            stats["hook_events_imported"] += imported
            stats["malformed_lines"] += bad
            if bad:
                store.record_ingest_error(
                    "hooks", str(candidate), "malformed_lines", f"{bad} malformed lines"
                )
                stats["errors"] += 1
            store.set_watermark(
                source_path=str(candidate),
                platform="hooks",
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                head_hash=h_head,
                last_byte_offset=new_offset,
                malformed_lines=bad,
                status="ok",
            )

    # Index hook events by (session_id, agent_id) for Claude correlation
    claude_hooks_by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "claude" in platforms:
        for row in store.query(
            "SELECT * FROM hook_events WHERE platform = 'claude' AND session_id IS NOT NULL"
        ):
            claude_hooks_by_session[row["session_id"]].append(row)
            if row.get("agent_id"):
                claude_hooks_by_session[row["agent_id"]].append(row)

    # 2. Claude Code transcripts
    if "claude" in platforms:
        pstat = {"scanned": 0, "skipped_unchanged": 0, "imported": 0, "malformed_lines": 0}
        projects_dir = claude_dir / "projects"
        files: list[Path] = []
        if projects_dir.is_dir():
            for f in sorted(projects_dir.glob("*/*.jsonl")):
                if session_id and f.stem != session_id:
                    continue
                files.append(f)
                sub_dir = f.parent / f.stem / "subagents"
                if sub_dir.is_dir():
                    files.extend(sorted(sub_dir.glob("agent-*.jsonl")))
            if not session_id:
                # Also catch subagents whose parent JSONL might match or stand alone
                seen = set(files)
                for sf in sorted(projects_dir.glob("*/*/subagents/agent-*.jsonl")):
                    if sf not in seen:
                        files.append(sf)

        batch = []
        watermarks = []
        for path in files:
            pstat["scanned"] += 1
            try:
                changed, fsize, mtime_ns, hhash = _needs_sync(store, path, force=force)
            except OSError:
                continue
            if not changed:
                pstat["skipped_unchanged"] += 1
                continue
            lookup_id = (
                path.stem.removeprefix("agent-") if path.parent.name == "subagents" else path.stem
            )
            rec, bad = parse_claude_transcript(
                path,
                hook_events=claude_hooks_by_session.get(lookup_id),
                config_fingerprint=fingerprints.get("claude"),
            )
            pstat["malformed_lines"] += bad
            stats["malformed_lines"] += bad
            if bad:
                store.record_ingest_error(
                    "claude", str(path), "malformed_lines", f"{bad} malformed lines"
                )
                stats["errors"] += 1
            if rec is not None:
                batch.append(rec)
            watermarks.append(
                dict(
                    source_path=str(path),
                    platform="claude",
                    file_size=fsize,
                    mtime_ns=mtime_ns,
                    head_hash=hhash,
                    last_byte_offset=fsize,
                    malformed_lines=bad,
                    status="ok" if rec else "empty",
                )
            )
        # A failed session write must leave its input eligible for an ordinary retry.
        pstat["imported"] = store.upsert_sessions(batch)
        for watermark in watermarks:
            store.set_watermark(**watermark)
        stats["platforms"]["claude"] = pstat

    # 3. Codex CLI rollouts
    if "codex" in platforms:
        pstat = {"scanned": 0, "skipped_unchanged": 0, "imported": 0, "malformed_lines": 0}
        threads_by_id, parent_map = load_codex_db_metadata(codex_dir)
        sessions_dir = codex_dir / "sessions"
        files = sorted(sessions_dir.rglob("*.jsonl")) if sessions_dir.is_dir() else []
        if session_id:
            files = [f for f in files if session_id in f.name]

        batch = []
        watermarks = []
        for path in files:
            pstat["scanned"] += 1
            try:
                changed, fsize, mtime_ns, hhash = _needs_sync(store, path, force=force)
            except OSError:
                continue
            if not changed:
                pstat["skipped_unchanged"] += 1
                continue
            rec, bad = parse_codex_rollout(
                path,
                threads_by_id=threads_by_id,
                parent_map=parent_map,
                config_fingerprint=fingerprints.get("codex"),
            )
            pstat["malformed_lines"] += bad
            stats["malformed_lines"] += bad
            if bad:
                store.record_ingest_error(
                    "codex", str(path), "malformed_lines", f"{bad} malformed lines"
                )
                stats["errors"] += 1
            if rec is not None:
                batch.append(rec)
            watermarks.append(
                dict(
                    source_path=str(path),
                    platform="codex",
                    file_size=fsize,
                    mtime_ns=mtime_ns,
                    head_hash=hhash,
                    last_byte_offset=fsize,
                    malformed_lines=bad,
                    status="ok" if rec else "empty",
                )
            )
        pstat["imported"] = store.upsert_sessions(batch)
        for watermark in watermarks:
            store.set_watermark(**watermark)
        stats["platforms"]["codex"] = pstat

    # 4. AGY transcripts & conversation summaries (the user's home + agy_homes)
    if "agy" in platforms:
        pstat = {"scanned": 0, "skipped_unchanged": 0, "imported": 0, "malformed_lines": 0}
        agy_hooks_by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in store.query(
            "SELECT * FROM hook_events WHERE platform = 'agy' AND session_id IS NOT NULL"
        ):
            agy_hooks_by_session[row["session_id"]].append(row)

        batch = []
        watermarks = []
        for agy_home in agy_dirs:
            summaries, child_counts = load_agy_db_metadata(agy_home)
            swarm_by_cid = load_agy_swarm_metadata(agy_home)
            brain_dir = agy_home / "brain"
            conv_dirs = (
                sorted(p for p in brain_dir.iterdir() if p.is_dir()) if brain_dir.is_dir() else []
            )
            if session_id:
                conv_dirs = [p for p in conv_dirs if p.name == session_id]

            for cdir in conv_dirs:
                cid = cdir.name
                logs_dir = cdir / ".system_generated" / "logs"
                tpath = logs_dir / "transcript_full.jsonl"
                if not tpath.is_file():
                    tpath = logs_dir / "transcript.jsonl"
                if not tpath.is_file():
                    continue
                pstat["scanned"] += 1
                try:
                    changed, fsize, mtime_ns, hhash = _needs_sync(store, tpath, force=force)
                except OSError:
                    continue
                if not changed:
                    pstat["skipped_unchanged"] += 1
                    continue
                rec, bad = parse_agy_transcript(
                    tpath,
                    conversation_id=cid,
                    summary_row=summaries.get(cid),
                    child_count=child_counts.get(cid, 0),
                    config_fingerprint=fingerprints.get("agy"),
                    hook_events=agy_hooks_by_session.get(cid),
                    swarm_meta=swarm_by_cid.get(cid),
                )
                pstat["malformed_lines"] += bad
                stats["malformed_lines"] += bad
                if bad:
                    store.record_ingest_error(
                        "agy", str(tpath), "malformed_lines", f"{bad} malformed lines"
                    )
                    stats["errors"] += 1
                if rec is not None:
                    batch.append(rec)
                watermarks.append(
                    dict(
                        source_path=str(tpath),
                        platform="agy",
                        file_size=fsize,
                        mtime_ns=mtime_ns,
                        head_hash=hhash,
                        last_byte_offset=fsize,
                        malformed_lines=bad,
                        status="ok" if rec else "empty",
                    )
                )
        pstat["imported"] = store.upsert_sessions(batch)
        for watermark in watermarks:
            store.set_watermark(**watermark)
        stats["platforms"]["agy"] = pstat

    return stats
