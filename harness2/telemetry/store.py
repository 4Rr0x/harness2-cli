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

"""SQLite telemetry persistence with locking, migrations, deduplication, and retention."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from .privacy import ensure_private_dir, ensure_private_file, redact_text
from .schema import (
    HOOK_EVENT_COLUMNS,
    SCHEMA_DDL,
    SCHEMA_VERSION,
    SESSION_COLUMNS,
    HookEventRecord,
    SessionRecord,
)

MAX_INGEST_ERRORS = 1000


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "harness2"


def default_db_path() -> Path:
    env_db = os.environ.get("HARNESS2_TELEMETRY_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    return default_state_dir() / "telemetry.db"


class TelemetryStore:
    """Thread- and multi-process-safe SQLite store for passive telemetry."""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path).expanduser() if db_path else default_db_path()
        self.lock_path = self.db_path.with_suffix(".db.lock")
        ensure_private_dir(self.db_path.parent)
        self._init_schema()

    @contextmanager
    def _file_lock(self, *, exclusive: bool = True) -> Iterator[None]:
        ensure_private_dir(self.lock_path.parent)
        fh = self.lock_path.open("a+", encoding="utf-8")
        ensure_private_file(self.lock_path)
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    @contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if readonly:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if not readonly:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            if not readonly:
                conn.commit()
        except Exception:
            if not readonly:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._file_lock(exclusive=True):
            with self._connect() as conn:
                conn.executescript(SCHEMA_DDL)
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
                current = int(row["v"]) if row and row["v"] is not None else 0
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
                if "usage_by_model_role_json" not in columns:
                    conn.execute("ALTER TABLE sessions ADD COLUMN usage_by_model_role_json TEXT")
                if current < 1:
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at, description) "
                        "VALUES (?, ?, ?)",
                        (1, utc_now_iso(), "Initial unified passive telemetry schema"),
                    )
                if current < SCHEMA_VERSION:
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at, description) "
                        "VALUES (?, ?, ?)",
                        (
                            SCHEMA_VERSION,
                            utc_now_iso(),
                            "Session token attribution by model and role",
                        ),
                    )
            ensure_private_file(self.db_path)

    def schema_version(self) -> int:
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row and row["v"] is not None else 0

    def get_watermark(self, source_path: str) -> dict[str, Any] | None:
        with self._connect(readonly=True) as conn:
            row = conn.execute(
                "SELECT * FROM ingestion_watermarks WHERE source_path = ?", (source_path,)
            ).fetchone()
            return dict(row) if row else None

    def set_watermark(
        self,
        *,
        source_path: str,
        platform: str,
        file_size: int,
        mtime_ns: int,
        head_hash: str,
        last_byte_offset: int,
        malformed_lines: int,
        status: str,
    ) -> None:
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ingestion_watermarks (
                    source_path, platform, file_size, mtime_ns, head_hash,
                    last_byte_offset, malformed_lines, last_synced_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_path) DO UPDATE SET
                    platform = excluded.platform,
                    file_size = excluded.file_size,
                    mtime_ns = excluded.mtime_ns,
                    head_hash = excluded.head_hash,
                    last_byte_offset = excluded.last_byte_offset,
                    malformed_lines = excluded.malformed_lines,
                    last_synced_at = excluded.last_synced_at,
                    status = excluded.status
                """,
                (
                    source_path,
                    platform,
                    int(file_size),
                    int(mtime_ns),
                    head_hash,
                    int(last_byte_offset),
                    int(malformed_lines),
                    utc_now_iso(),
                    status,
                ),
            )

    def upsert_sessions(self, records: Sequence[SessionRecord]) -> int:
        if not records:
            return 0
        now = utc_now_iso()
        cols = SESSION_COLUMNS + ("ingested_at", "updated_at")
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(
            f"{c} = CASE "
            + (
                "WHEN excluded.execution_mode != 'unknown' THEN excluded.execution_mode ELSE sessions.execution_mode END"
                if c == "execution_mode"
                else "WHEN excluded.completion_status != 'unknown' THEN excluded.completion_status ELSE sessions.completion_status END"
                if c == "completion_status"
                else f"WHEN excluded.{c} IS NOT NULL THEN excluded.{c} ELSE sessions.{c} END"
            )
            for c in SESSION_COLUMNS
            if c not in ("platform", "session_id")
        )
        sql = (
            f"INSERT INTO sessions ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(platform, session_id) DO UPDATE SET {updates}, updated_at = excluded.updated_at"
        )
        rows = []
        for rec in records:
            data = rec.to_dict()
            rows.append(tuple(data[c] for c in SESSION_COLUMNS) + (now, now))
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.executemany(sql, rows)
        return len(rows)

    def upsert_hook_events(self, events: Sequence[HookEventRecord]) -> int:
        if not events:
            return 0
        placeholders = ", ".join("?" for _ in HOOK_EVENT_COLUMNS)
        sql = (
            f"INSERT OR IGNORE INTO hook_events ({', '.join(HOOK_EVENT_COLUMNS)}) "
            f"VALUES ({placeholders})"
        )
        rows = [tuple(ev.to_dict()[c] for c in HOOK_EVENT_COLUMNS) for ev in events]
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.executemany(sql, rows)
        return len(rows)

    def record_ingest_error(
        self, platform: str, source_path: str, error_type: str, detail: str
    ) -> None:
        safe_detail = redact_text(detail, max_len=240) or "error"
        safe_src = redact_text(source_path, max_len=240) or "unknown"
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.execute(
                "INSERT INTO ingest_errors (ts, platform, source_path, error_type, detail) "
                "VALUES (?, ?, ?, ?, ?)",
                (utc_now_iso(), platform, safe_src, error_type[:64], safe_detail),
            )
            # Keep ingest_errors bounded
            conn.execute(
                "DELETE FROM ingest_errors WHERE id NOT IN "
                "(SELECT id FROM ingest_errors ORDER BY id DESC LIMIT ?)",
                (MAX_INGEST_ERRORS,),
            )

    def record_config_snapshot(
        self, platform: str, fingerprint: str, summary: dict[str, Any]
    ) -> bool:
        """Record a new config snapshot only when the latest snapshot for platform changed."""
        summary_json = json.dumps(summary, sort_keys=True, separators=(",", ":"))
        snapshot_id = f"{platform}:{fingerprint}"
        with self._file_lock(exclusive=True), self._connect() as conn:
            latest = conn.execute(
                "SELECT fingerprint FROM config_snapshots "
                "WHERE platform = ? ORDER BY captured_at DESC LIMIT 1",
                (platform,),
            ).fetchone()
            if latest and latest["fingerprint"] == fingerprint:
                return False
            conn.execute(
                "INSERT OR IGNORE INTO config_snapshots "
                "(snapshot_id, captured_at, platform, fingerprint, summary_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (snapshot_id, utc_now_iso(), platform, fingerprint, summary_json),
            )
            return True

    def db_size_bytes(self) -> int:
        total = 0
        for p in (
            self.db_path,
            Path(str(self.db_path) + "-wal"),
            Path(str(self.db_path) + "-shm"),
        ):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def apply_retention(
        self,
        *,
        max_age_days: int = 90,
        max_db_bytes: int = 100 * 1024 * 1024,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Enforce age- and size-bounded retention safely under lock."""
        if max_age_days < 1:
            raise ValueError("max_age_days must be >= 1")
        cutoff = (
            (datetime.now(timezone.utc) - timedelta(days=max_age_days))
            .isoformat()
            .replace("+00:00", "Z")
        )
        size_before = self.db_size_bytes()
        with self._file_lock(exclusive=True), self._connect() as conn:
            s_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM sessions "
                    "WHERE COALESCE(ended_at, started_at, updated_at) < ?",
                    (cutoff,),
                ).fetchone()[0]
            )
            h_count = int(
                conn.execute("SELECT COUNT(*) FROM hook_events WHERE ts < ?", (cutoff,)).fetchone()[
                    0
                ]
            )
            e_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ingest_errors WHERE ts < ?", (cutoff,)
                ).fetchone()[0]
            )
            if dry_run:
                return {
                    "dry_run": True,
                    "cutoff_ts": cutoff,
                    "sessions_deleted": s_count,
                    "hook_events_deleted": h_count,
                    "errors_deleted": e_count,
                    "db_bytes_before": size_before,
                    "db_bytes_after": size_before,
                }
            conn.execute(
                "DELETE FROM sessions WHERE COALESCE(ended_at, started_at, updated_at) < ?",
                (cutoff,),
            )
            conn.execute("DELETE FROM hook_events WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM ingest_errors WHERE ts < ?", (cutoff,))
            # If still above size cap, trim oldest hook_events first, then oldest sessions
            if self.db_size_bytes() > max_db_bytes:
                conn.execute(
                    "DELETE FROM hook_events WHERE event_uid IN "
                    "(SELECT event_uid FROM hook_events ORDER BY ts ASC LIMIT 5000)"
                )
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size_after = self.db_size_bytes()
        with self._file_lock(exclusive=True), self._connect() as conn:
            conn.execute(
                "INSERT INTO retention_runs "
                "(ran_at, cutoff_ts, sessions_deleted, hook_events_deleted, errors_deleted, "
                "db_bytes_before, db_bytes_after) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (utc_now_iso(), cutoff, s_count, h_count, e_count, size_before, size_after),
            )
        return {
            "dry_run": False,
            "cutoff_ts": cutoff,
            "sessions_deleted": s_count,
            "hook_events_deleted": h_count,
            "errors_deleted": e_count,
            "db_bytes_before": size_before,
            "db_bytes_after": size_after,
        }

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._connect(readonly=True) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
