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

"""Local passive telemetry CLI: sync, status, report, coverage, config-history, prune."""

from __future__ import annotations

import os
from pathlib import Path

from ..telemetry.report import (
    config_history_report,
    coverage_report,
    render_status,
    render_usage,
    status_report,
    usage_report,
)
from ..telemetry.store import TelemetryStore
from ..telemetry.sync import sync_all


def add_parser(subparsers):
    p = subparsers.add_parser(
        "telemetry",
        help="passive local telemetry sync, health status, and observational reports",
        description="Inspect and synchronize local passive telemetry across Claude Code, Codex, and AGY.",
    )
    p.add_argument("--db", metavar="PATH", help="override telemetry SQLite DB path")
    sub = p.add_subparsers(dest="action", required=True)

    sync_p = sub.add_parser("sync", help="incrementally import local session records")
    sync_p.add_argument(
        "--platform",
        choices=("claude", "codex", "agy"),
        action="append",
        help="limit sync to one or more platforms",
    )
    sync_p.add_argument("--session-id", help="sync only matching session ID")
    sync_p.add_argument("--force", action="store_true", help="re-parse files ignoring watermarks")
    sync_p.add_argument(
        "--agy-home",
        action="append",
        default=[],
        metavar="DIR",
        help="also read the AGY profile whose home is DIR (contains .gemini); repeatable",
    )

    status_p = sub.add_parser("status", help="show collector health and supported/missing metrics")
    status_p.add_argument("--no-sync", action="store_true", help="skip automatic incremental sync")

    rep_p = sub.add_parser("report", help="show observational usage summary")
    rep_p.add_argument("--period", choices=("daily", "weekly", "all"), default="weekly")
    rep_p.add_argument("--days", type=int, help="override lookback window in days")
    rep_p.add_argument("--platform", choices=("claude", "codex", "agy"))
    rep_p.add_argument("--project", help="filter by project_id")
    rep_p.add_argument("--no-sync", action="store_true", help="skip automatic incremental sync")

    cov_p = sub.add_parser("coverage", help="show telemetry field coverage and missing metrics")
    cov_p.add_argument("--no-sync", action="store_true", help="skip automatic incremental sync")

    sub.add_parser("config-history", help="show observed configuration fingerprint changes")

    prune_p = sub.add_parser("prune", help="apply age/size retention limits to the telemetry DB")
    prune_p.add_argument("--days", type=int, default=90, help="delete rows older than N days")
    prune_p.add_argument("--max-mb", type=int, default=100, help="soft cap on DB size in MiB")
    prune_p.add_argument("--dry-run", action="store_true", help="preview deletions without writing")
    return p


def _store(args) -> TelemetryStore:
    return TelemetryStore(Path(args.db) if getattr(args, "db", None) else None)


def _auto_sync_if_enabled(store: TelemetryStore, args) -> None:
    if getattr(args, "no_sync", False) or os.environ.get("HARNESS2_TELEMETRY_ENABLED") == "0":
        return
    sync_all(store)


def run(args, ctx) -> int:
    store = _store(args)
    if args.action == "sync":
        platforms = tuple(args.platform) if args.platform else ("claude", "codex", "agy")
        res = sync_all(
            store,
            platforms=platforms,
            session_id=args.session_id,
            force=args.force,
            agy_homes=args.agy_home,
        )
        ctx.out(
            res,
            lambda d: "\n".join(
                [
                    f"Synced telemetry DB: {d['db_path']} (hooks={d['hook_events_imported']}, errors={d['errors']})",
                    *[
                        f"  {p}: scanned={s['scanned']} unchanged={s['skipped_unchanged']} imported={s['imported']} bad_lines={s['malformed_lines']}"
                        for p, s in d["platforms"].items()
                    ],
                ]
            ),
        )
        return 0

    if args.action == "status":
        _auto_sync_if_enabled(store, args)
        ctx.out(status_report(store), render_status)
        return 0

    if args.action == "report":
        _auto_sync_if_enabled(store, args)
        ctx.out(
            usage_report(
                store,
                period=args.period,
                days=args.days,
                platform=args.platform,
                project=args.project,
            ),
            render_usage,
        )
        return 0

    if args.action == "coverage":
        _auto_sync_if_enabled(store, args)
        cov = coverage_report(store)
        ctx.out(
            cov,
            lambda d: "\n".join(
                [
                    f"{plat}: sessions={info['sessions']} "
                    + ", ".join(
                        f"{f}={v['present']}/{info['sessions']}"
                        for f, v in info["field_coverage"].items()
                    )
                    for plat, info in d["platforms"].items()
                ]
                or ["No telemetry sessions stored yet."]
            ),
        )
        return 0

    if args.action == "config-history":
        rows = config_history_report(store)
        ctx.out(
            rows,
            lambda d: (
                "\n".join(f"{r['captured_at']}  {r['platform']:<8}  {r['fingerprint']}" for r in d)
                or "No config snapshots recorded yet."
            ),
        )
        return 0

    if args.action == "prune":
        res = store.apply_retention(
            max_age_days=args.days,
            max_db_bytes=args.max_mb * 1024 * 1024,
            dry_run=args.dry_run,
        )
        ctx.out(
            res,
            lambda d: (
                f"{'DRY-RUN ' if d['dry_run'] else ''}Pruned sessions={d['sessions_deleted']} "
                f"hook_events={d['hook_events_deleted']} errors={d['errors_deleted']} "
                f"({d['db_bytes_before']} -> {d['db_bytes_after']} B)"
            ),
        )
        return 0

    return 1
