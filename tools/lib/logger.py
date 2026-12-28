"""Structured JSONL logger with secret/token/cookie/query-param redaction."""
from __future__ import annotations

import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from tools.lib.constants import TZ_SHANGHAI

_SENSITIVE_WORDS = (
    r"api[_\-]?key|token|secret|password|passwd|pwd|authorization|cookie|session|credential|private[_\-]?key"
)
_KEY_LB = r"(?<![A-Za-z0-9_\-])"
_KV_KEY = rf"""{_KEY_LB}(?:\\?["'])?[A-Za-z0-9_\-]{{0,64}}(?:{_SENSITIVE_WORDS})[A-Za-z0-9_\-]{{0,64}}(?:\\?["'])?"""
_COOKIE_KEY = rf"""{_KEY_LB}(?:\\?["'])?[A-Za-z0-9_\-]{{0,64}}cookie[A-Za-z0-9_\-]{{0,64}}(?:\\?["'])?"""
_AUTH_KEY = rf"""{_KEY_LB}(?:\\?["'])?[A-Za-z0-9_\-]{{0,64}}authorization[A-Za-z0-9_\-]{{0,64}}(?:\\?["'])?"""
_JSON_STR_DQ = r'"(?:\\.|[^"\\\r\n])*"'
_JSON_STR_SQ = r"'(?:\\.|[^'\\\r\n])*'"
_ESC_STR_DQ = r'\\"(?:\\.|[^"\\])*?\\"'
_ESC_STR_SQ = r"\\'(?:\\.|[^'\\])*?\\'"
_UNTERM_ESC_DQ = r'\\"[^\r\n]*'
_UNTERM_ESC_SQ = r"\\'[^\r\n]*"
# Continuation lines are non-blank lines that do not start a new `Header:` field.
_CONT_LINE = r"(?:\r?\n(?![ \t]*+[A-Za-z][A-Za-z0-9\-]{0,63}[ \t]*+:)[ \t]*+\S[^\r\n]*)*"


def _sub_kv_keep_quotes(m: re.Match[str]) -> str:
    val = m.group(2)
    if val.startswith('\\"'):
        return f'{m.group(1)}\\"[REDACTED]\\"'
    if val.startswith("\\'"):
        return f"{m.group(1)}\\'[REDACTED]\\'"
    q = val[0] if val[:1] in ('"', "'") else ""
    return f"{m.group(1)}{q}[REDACTED]{q}"


# Order matters: URL userinfo and whole-header/whole-cookie values run before the
# generic key=value rule; query strings run last and never eat userinfo.
_SENSITIVE_RULES: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(r"((?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*+://)([^\s/?#\"']*@)"), r"\1[REDACTED]@"),
    (
        re.compile(
            rf"(?i)((?:{_AUTH_KEY})\s*+[:=]\s*+)"
            rf"(({_ESC_STR_DQ}|{_ESC_STR_SQ}|{_JSON_STR_DQ}|{_JSON_STR_SQ}|[^\r\n]++{_CONT_LINE}))"
        ),
        _sub_kv_keep_quotes,
    ),
    (
        re.compile(
            rf"(?i)((?:{_COOKIE_KEY})\s*+[:=]\s*+)"
            rf"(({_ESC_STR_DQ}|{_ESC_STR_SQ}|{_JSON_STR_DQ}|{_JSON_STR_SQ}|[^\r\n]++{_CONT_LINE}))"
        ),
        _sub_kv_keep_quotes,
    ),
    (re.compile(r"(?i)(\bbearer\s+)[^\s,;\"']+"), r"\1[REDACTED]"),
    (
        re.compile(
            rf"(?i)({_KV_KEY}\s*+[:=]\s*+)"
            rf"(({_ESC_STR_DQ}|{_ESC_STR_SQ}|{_JSON_STR_DQ}|{_JSON_STR_SQ}|{_UNTERM_ESC_DQ}|{_UNTERM_ESC_SQ}|[^\s&,;\"'}}]+))"
        ),
        _sub_kv_keep_quotes,
    ),
    (re.compile(r"((?:https?|wss?)://[^\s?\"']+)\?[^\s\"']+"), r"\1?[REDACTED]"),
]

# Substrings for dict keys; matching normalizes hyphens/underscores away first.
_SENSITIVE_KEY_PARTS = (
    "token", "secret", "cookie", "authorization", "password",
    "apikey", "api_key", "api-key", "passwd", "pwd", "credential", "session", "privatekey",
)


def redact_text(value: str, max_len: int | None = 500) -> str:
    text = str(value)
    for pat, repl in _SENSITIVE_RULES:
        text = pat.sub(repl, text)
    if max_len is not None and len(text) > max_len:
        if max_len <= 0:
            return ""
        if max_len < 3:
            return text[:max_len]
        text = text[: max_len - 3] + "..."
    return text


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = re.sub(r"[-_\s]+", "", str(k).lower())
            if any(part in kl for part in _SENSITIVE_KEY_PARTS):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, (set, frozenset)):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, bytes):
        return redact_text(obj.decode("utf-8", errors="replace"))
    if isinstance(obj, BaseException):
        return redact_text(f"{type(obj).__name__}: {obj}")
    return obj


class JsonlLogger:
    """Writes one JSON object per line to log file and optionally stdout."""

    def __init__(
        self,
        log_path: str | Path | None,
        run_id: str,
        issue_date: str,
        slot: str,
        echo_stdout: bool = False,
    ) -> None:
        self.log_path = Path(log_path) if log_path else None
        self.run_id = run_id
        self.issue_date = issue_date
        self.slot = slot
        self.echo_stdout = echo_stdout
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def emit(
        self,
        *,
        level: str = "INFO",
        stage: str,
        event: str,
        provider: str = "",
        attempt: int = 0,
        outcome: str = "ok",
        duration_ms: int = 0,
        error_code: str = "",
        message: str = "",
        counts: dict[str, Any] | None = None,
        quality: str = "",
    ) -> dict[str, Any]:
        record = {
            "ts": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
            "level": level,
            "run_id": self.run_id,
            "issue_date": self.issue_date,
            "slot": self.slot,
            "stage": stage,
            "event": event,
            "provider": provider,
            "attempt": attempt,
            "outcome": outcome,
            "duration_ms": int(duration_ms),
            "error_code": error_code,
            "message": redact_text(message),
            "counts": redact_obj(counts or {}),
            "quality": quality,
        }
        line = json.dumps(record, ensure_ascii=False, allow_nan=False)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        if self.echo_stdout:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        return record
