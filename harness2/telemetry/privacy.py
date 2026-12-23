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

"""Privacy, redaction, metadata allowlisting, and restrictive file permissions."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bya29\.[0-9A-Za-z._-]{16,}\b"), "[REDACTED_OAUTH_TOKEN]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b"), "Bearer [REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|password|passwd|auth[_-]?token|access[_-]?token|"
            r"refresh[_-]?token|private[_-]?key)\b\s*[:=]\s*['\"]?[^\s'\",;}{]{6,}['\"]?"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(prompt|response|assistant|message|content|code|stdout|stderr|"
    r"secret|token|password|credential|auth|cookie|env|payload|arguments|input|output)"
)

ALLOWED_HOOK_KEYS = frozenset(
    {
        "event_uid",
        "ts",
        "platform",
        "hook_event_name",
        "session_id",
        "parent_session_id",
        "agent_id",
        "agent_type",
        "tool_name",
        "tool_use_id",
        "is_nested",
        "permission_mode",
        "project_id",
        "cwd_hash",
        "decision",
        "outcome",
        "reason_code",
        "stop_hook_active",
        "latency_ms",
    }
)


def redact_text(value: Any, *, max_len: int = 240) -> str | None:
    """Redact credentials/PII from a short metadata string and cap its length."""
    if value is None:
        return None
    text = str(value).replace("\x00", " ").strip()
    if not text:
        return None
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    if len(text) > max_len:
        text = text[:max_len] + "..."
    return text


def redact_mapping(obj: Any, *, allow_keys: frozenset[str] | None = None) -> dict[str, Any]:
    """Return a shallow sanitized dict keeping only allowlisted/non-sensitive fields."""
    if not isinstance(obj, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, val in obj.items():
        if not isinstance(key, str):
            continue
        if allow_keys is not None:
            if key not in allow_keys:
                continue
        elif _SENSITIVE_KEY_RE.search(key):
            continue
        if isinstance(val, (int, float, bool)) or val is None:
            cleaned[key] = val
        elif isinstance(val, str):
            cleaned[key] = redact_text(val)
        elif isinstance(val, list):
            cleaned[key] = [
                redact_text(item) if isinstance(item, str) else item
                for item in val[:32]
                if isinstance(item, (str, int, float, bool))
            ]
        elif isinstance(val, dict):
            cleaned[key] = redact_mapping(val)
    return cleaned


def hash_identifier(value: str | None) -> str | None:
    """Return a stable short SHA-256 digest for paths or identifiers."""
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


def sanitize_project_id(cwd: str | None) -> str | None:
    """Derive a non-secret project label from a working directory path."""
    if not cwd or not isinstance(cwd, str):
        return None
    text = cwd.strip().rstrip("/")
    if not text:
        return None
    if text.startswith("file://"):
        text = text[len("file://") :]
    name = Path(text).name
    if not name or name in ("/", ".", ".."):
        return "root"
    return redact_text(name, max_len=80)


def sanitize_repo_id(origin_url: str | None) -> str | None:
    """Strip embedded credentials or query strings from a Git remote URL."""
    if not origin_url or not isinstance(origin_url, str):
        return None
    raw = origin_url.strip()
    if not raw:
        return None
    if "://" in raw:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        netloc = f"{host}{port}"
        clean = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
        return redact_text(clean, max_len=160)
    if "@" in raw and ":" in raw:
        # git@github.com:org/repo.git -> strip any username/token before @
        _, rest = raw.split("@", 1)
        return redact_text(rest, max_len=160)
    return redact_text(raw, max_len=160)


def ensure_private_dir(path: Path) -> Path:
    """Create directory with 0700 permissions if newly created or permissive."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def ensure_private_file(path: Path) -> None:
    """Restrict file permissions to owner read/write (0600)."""
    if path.exists() and not path.is_symlink():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
