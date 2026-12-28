"""Shared Keep-Alive HTTP helper with bounded retry/backoff and per-source telemetry."""
from __future__ import annotations

import copy
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
_QUERY_RE = re.compile(r"(https?://[^\s?]+)\?[^\s]*")

_SESSION_LOCK = threading.Lock()
_SESSION: requests.Session | None = None
_STATS_LOCK = threading.RLock()
_LAST_GOOD_LOCK = threading.RLock()

# Per-source telemetry: {"status_code", "latency_ms", "ok", "attempts", "error", "updated_at"}.
SOURCE_HTTP_STATS: dict[str, dict[str, Any]] = {}
_LAST_GOOD: dict[str, dict[str, Any]] = {}


def get_session() -> requests.Session:
    """Return the shared Keep-Alive requests Session."""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                sess.headers.update({"User-Agent": DEFAULT_UA, "Connection": "keep-alive"})
                _SESSION = sess
    return _SESSION


def _strip_query(url: str) -> str:
    return str(url or "").split("?", 1)[0][:160]


def _sanitize_error(error: Any) -> str:
    text = str(error or "").splitlines()[0] if str(error or "") else ""
    text = _QUERY_RE.sub(r"\1", text)
    return text[:200]


def _stat_key(source: str | None, url: str) -> str:
    if source:
        return str(source)
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return host or "unknown"


def _record_stat(
    key: str,
    *,
    status_code: int | None,
    latency_ms: int,
    ok: bool,
    attempts: int,
    error: str | None = None,
) -> None:
    entry = {
        "status_code": status_code,
        "latency_ms": max(0, int(latency_ms)),
        "ok": bool(ok),
        "attempts": max(1, int(attempts)),
        "error": _sanitize_error(error) if error else None,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with _STATS_LOCK:
        SOURCE_HTTP_STATS[key] = entry


def reset_http_stats() -> None:
    """Clear all recorded per-source HTTP telemetry in place."""
    with _STATS_LOCK:
        SOURCE_HTTP_STATS.clear()


def get_source_http_stats() -> dict[str, dict[str, Any]]:
    """Return a snapshot copy of the per-source HTTP telemetry."""
    with _STATS_LOCK:
        return copy.deepcopy(SOURCE_HTTP_STATS)


def set_last_good(key: str, value: Any) -> None:
    """Store a successful snapshot for ``key`` with its Unix timestamp."""
    with _LAST_GOOD_LOCK:
        _LAST_GOOD[key] = {"value": copy.deepcopy(value), "ts": time.time()}


def get_last_good_entry(key: str) -> dict[str, Any] | None:
    """Return ``{"value": ..., "ts": <unix seconds>}`` for ``key`` or None."""
    with _LAST_GOOD_LOCK:
        entry = _LAST_GOOD.get(key)
        return copy.deepcopy(entry) if entry is not None else None


def get_last_good(key: str) -> Any:
    """Return the stored snapshot value for ``key`` or None."""
    entry = get_last_good_entry(key)
    return entry["value"] if entry is not None else None


def clear_last_good(key: str | None = None) -> None:
    """Clear one or all last-good snapshots."""
    with _LAST_GOOD_LOCK:
        if key is None:
            _LAST_GOOD.clear()
        else:
            _LAST_GOOD.pop(key, None)


def _close_response(resp: Any) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _http_error_message(resp: Any, url: str) -> str:
    code = getattr(resp, "status_code", None)
    reason = str(getattr(resp, "reason", "") or "").strip()
    head = f"HTTP {code}" + (f" {reason}" if reason else "")
    return _sanitize_error(f"{head} for {_strip_query(url)}")


def _send(sess: Any, method: str, url: str, kwargs: dict[str, Any]) -> Any:
    if method == "POST":
        return sess.post(url, **kwargs)
    return sess.get(url, **kwargs)


def _request_with_retries(
    method: str,
    url: str,
    request_kwargs: dict[str, Any],
    *,
    source: str | None,
    max_retries: int,
    backoff_base: float,
    sleep_fn: Callable[[float], None] | None,
    session: Any | None,
) -> requests.Response:
    sess = session if session is not None else get_session()
    sleep = sleep_fn or time.sleep
    key = _stat_key(source, url)
    total_attempts = max(0, int(max_retries)) + 1
    attempt = 0

    while True:
        attempt += 1
        start = time.monotonic()
        try:
            resp = _send(sess, method, url, request_kwargs)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            error = _sanitize_error(exc)
            _record_stat(
                key,
                status_code=None,
                latency_ms=latency_ms,
                ok=False,
                attempts=attempt,
                error=error,
            )
            if attempt < total_attempts:
                delay = backoff_base * (2 ** (attempt - 1))
                if delay > 0:
                    sleep(delay)
                continue
            raise
        except requests.exceptions.RequestException as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            _record_stat(
                key,
                status_code=None,
                latency_ms=latency_ms,
                ok=False,
                attempts=attempt,
                error=_sanitize_error(exc),
            )
            raise

        latency_ms = int((time.monotonic() - start) * 1000)
        status_code = int(getattr(resp, "status_code", 0) or 0)
        if 200 <= status_code < 300:
            _record_stat(
                key,
                status_code=status_code,
                latency_ms=latency_ms,
                ok=True,
                attempts=attempt,
                error=None,
            )
            return resp

        error = _http_error_message(resp, url)
        _record_stat(
            key,
            status_code=status_code,
            latency_ms=latency_ms,
            ok=False,
            attempts=attempt,
            error=error,
        )
        if status_code in _RETRYABLE_STATUS and attempt < total_attempts:
            _close_response(resp)
            delay = backoff_base * (2 ** (attempt - 1))
            if delay > 0:
                sleep(delay)
            continue
        _close_response(resp)
        raise requests.HTTPError(error, response=resp)


def http_get(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    referer: str | None = None,
    timeout: float = 8.0,
    source: str | None = None,
    max_retries: int = 2,
    backoff_base: float = 0.5,
    sleep_fn: Callable[[float], None] | None = None,
    session: Any | None = None,
) -> requests.Response:
    """GET with Keep-Alive session, bounded 429/502/503/504/timeout retries, and stats."""
    merged = {"User-Agent": DEFAULT_UA, "Connection": "keep-alive"}
    if headers:
        merged.update(headers)
    if referer:
        merged["Referer"] = referer
    kwargs = {"params": params, "headers": merged, "timeout": timeout}
    return _request_with_retries(
        "GET",
        url,
        kwargs,
        source=source,
        max_retries=max_retries,
        backoff_base=backoff_base,
        sleep_fn=sleep_fn,
        session=session,
    )


def http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    referer: str | None = None,
    timeout: float = 8.0,
    source: str | None = None,
    max_retries: int = 2,
    backoff_base: float = 0.5,
    sleep_fn: Callable[[float], None] | None = None,
    session: Any | None = None,
    cache_key: str | None = None,
    allow_stale: bool = False,
) -> tuple[Any, bool]:
    """GET JSON, recording last-good snapshots; optionally return stale data on failure.

    Returns ``(data, is_stale)``. A failure with ``allow_stale=True`` and a stored
    snapshot returns that snapshot with ``is_stale=True`` without overwriting it.
    """
    try:
        resp = http_get(
            url,
            params=params,
            headers=headers,
            referer=referer,
            timeout=timeout,
            source=source,
            max_retries=max_retries,
            backoff_base=backoff_base,
            sleep_fn=sleep_fn,
            session=session,
        )
        data = resp.json()
    except (requests.RequestException, ValueError):
        if allow_stale and cache_key:
            entry = get_last_good_entry(cache_key)
            if entry is not None:
                return entry["value"], True
        raise
    if cache_key:
        set_last_good(cache_key, data)
    return data, False


def http_post_form(
    url: str,
    *,
    data: dict[str, Any],
    headers: dict[str, str] | None = None,
    referer: str | None = None,
    origin: str | None = None,
    timeout: float = 10.0,
    source: str | None = None,
    max_retries: int = 1,
    backoff_base: float = 0.5,
    sleep_fn: Callable[[float], None] | None = None,
    session: Any | None = None,
) -> requests.Response:
    """POST an application/x-www-form-urlencoded form body with retries and stats."""
    merged = {
        "User-Agent": DEFAULT_UA,
        "Connection": "keep-alive",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if headers:
        merged.update(headers)
    if referer:
        merged["Referer"] = referer
    if origin:
        merged["Origin"] = origin
    kwargs = {"data": data, "headers": merged, "timeout": timeout}
    return _request_with_retries(
        "POST",
        url,
        kwargs,
        source=source,
        max_retries=max_retries,
        backoff_base=backoff_base,
        sleep_fn=sleep_fn,
        session=session,
    )
