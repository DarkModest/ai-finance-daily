"""Retry, backoff, circuit breaker, validation, and news normalization policies."""
from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_CAPTCHA_RE = re.compile(
    r"(?i)(captcha|recaptcha|hcaptcha|turnstile|verify you are human|cloudflare|"
    r"验证码|安全验证|访问受限|风控|行为验证|滑块验证)"
)
_NON_RETRY_STATUS_RE = re.compile(r"\b(401|403|409)\b")
_RETRY_STATUS_RE = re.compile(r"\b(429|500|502|503|504)\b")
_NOISE_NEWS_RE = re.compile(r"(转发|扫码|免责声明|开户|加微信|点击关注|广告)")
_STRIP_BRACKETS_RE = re.compile(r"^[【\[]\s*([^】\]]+?)\s*[】\]]\s*")
_WS_RE = re.compile(r"\s+")

POLICY_KW = (
    "央行", "证监会", "国常会", "国务院", "发改委", "财政部", "工信部",
    "国资委", "交易所", "商务部", "金融监管", "银保监", "外汇局", "政策",
    "条例", "办法", "部署", "降准", "降息", "MLF", "LPR", "并购六条",
)
MACRO_KW = (
    "CPI", "PPI", "PMI", "GDP", "社融", "M2", "进出口", "出口", "统计局",
    "海关", "BLS", "美联储", "FOMC", "非农", "通胀", "国债", "收益率", "汇率",
)
COMPANY_KW = (
    "公告", "回购", "增持", "减持", "中标", "签订", "订单", "三期临床",
    "临床", "业绩预告", "业绩快报", "分红", "停牌", "复牌", "收购", "重组",
)


class NonRetryableError(RuntimeError):
    """Error that must degrade immediately without retry."""


class CaptchaError(NonRetryableError):
    """Raised when anti-bot/captcha/block page is detected."""


class RetryableError(RuntimeError):
    """Transient network/5xx/429 error eligible for bounded retry."""


class EmptyDataError(NonRetryableError):
    """Raised when upstream returns an empty dataset."""


def is_captcha_or_block(text: str) -> bool:
    return bool(_CAPTCHA_RE.search(text or ""))


def classify_exception(exc: Exception) -> str:
    """Return 'captcha', 'non_retryable', or 'retryable'."""
    if isinstance(exc, CaptchaError):
        return "captcha"
    if isinstance(exc, NonRetryableError):
        return "non_retryable"
    if isinstance(exc, (RetryableError, TimeoutError, ConnectionError)):
        return "retryable"
    msg = str(exc)
    if is_captcha_or_block(msg):
        return "captcha"
    if _NON_RETRY_STATUS_RE.search(msg):
        return "non_retryable"
    if _RETRY_STATUS_RE.search(msg):
        return "retryable"
    lowered = msg.lower()
    if any(k in lowered for k in ("timed out", "timeout", "connection reset", "connection aborted", "remote disconnected", "temporarily unavailable")):
        return "retryable"
    return "non_retryable"


class ProviderCircuitBreaker:
    """Per-run circuit breaker: trip on N consecutive failures or 1 block/captcha."""

    def __init__(self, failure_threshold: int = 3) -> None:
        self.failure_threshold = failure_threshold
        self._failures: dict[str, int] = {}
        self._open_reasons: dict[str, str] = {}

    def is_open(self, provider: str) -> bool:
        return provider in self._open_reasons

    def reason(self, provider: str) -> str:
        return self._open_reasons.get(provider, "")

    def record_success(self, provider: str) -> None:
        self._failures[provider] = 0

    def record_failure(self, provider: str, reason: str, *, trip_immediately: bool = False) -> None:
        count = self._failures.get(provider, 0) + 1
        self._failures[provider] = count
        if trip_immediately or count >= self.failure_threshold:
            self._open_reasons[provider] = reason


def call_with_retry(
    provider: str,
    fn: Callable[[], T],
    *,
    retries: int = 2,
    backoff: tuple[float, ...] = (0.8, 2.4),
    breaker: ProviderCircuitBreaker | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[T, int, int]:
    """Execute fn with bounded retries and circuit breaker. Returns (result, attempts, latency_ms)."""
    if breaker and breaker.is_open(provider):
        raise NonRetryableError(f"circuit_open:{provider}:{breaker.reason(provider)}")

    start = time.monotonic()
    last_exc: Exception | None = None
    max_attempts = max(1, 1 + retries)

    for attempt in range(1, max_attempts + 1):
        try:
            result = fn()
            if breaker:
                breaker.record_success(provider)
            latency_ms = int((time.monotonic() - start) * 1000)
            return result, attempt, latency_ms
        except Exception as exc:
            last_exc = exc
            kind = classify_exception(exc)
            if kind == "captcha":
                if breaker:
                    breaker.record_failure(provider, f"captcha_or_block:{exc}", trip_immediately=True)
                raise CaptchaError(f"{provider} blocked/captcha: {exc}") from exc
            if kind == "non_retryable" or attempt >= max_attempts:
                if breaker:
                    breaker.record_failure(provider, f"{type(exc).__name__}:{exc}")
                raise
            delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0.0
            if delay > 0:
                sleep_fn(delay)

    assert last_exc is not None
    raise last_exc


def validate_index_row(row: dict[str, Any]) -> bool:
    """Validate a normalized A-share or global index record."""
    try:
        value = row.get("value")
        chg_pct = row.get("chg_pct")
        prev_close = row.get("prev_close")
        if value is None or float(value) <= 0:
            return False
        if chg_pct is not None and not (-25.0 <= float(chg_pct) <= 25.0):
            return False
        if prev_close is not None and float(prev_close) > 0 and chg_pct is not None:
            expected = (float(value) / float(prev_close) - 1.0) * 100.0
            if abs(float(chg_pct) - expected) > 0.15:
                return False
        return True
    except (TypeError, ValueError):
        return False


def normalize_title(title: str) -> str:
    text = (title or "").replace("\u3000", " ").strip()
    text = _WS_RE.sub(" ", text)
    text = _STRIP_BRACKETS_RE.sub("", text).strip()
    if len(text) > 120:
        text = text[:120]
    return text


def classify_news(title: str, raw: str = "") -> str:
    blob = f"{title} {raw[:120]}"
    if any(k in blob for k in POLICY_KW):
        return "policy"
    if any(k in blob for k in MACRO_KW):
        return "macro"
    if any(k in blob for k in COMPANY_KW):
        return "company"
    return "flash"


def dedupe_and_clean_news(items: list[dict[str, Any]], max_items: int = 300) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate by normalized title + minute and drop noisy short rows."""
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        title = normalize_title(str(item.get("title", "")))
        if len(title) < 8 or _NOISE_NEWS_RE.search(title):
            dropped += 1
            continue
        published_at = str(item.get("published_at", ""))
        minute_key = published_at[:16]
        # Announcements share a date-only minute (00:00) and often a generic title, so include
        # code + url in the key to keep distinct company filings instead of collapsing them.
        disc = f"{item.get('code') or ''}|{item.get('url') or ''}"
        dedupe_key = hashlib.sha1(f"{title}|{minute_key}|{disc}".encode("utf-8")).hexdigest()
        if dedupe_key in seen:
            dropped += 1
            continue
        seen.add(dedupe_key)
        clean = dict(item)
        clean["title"] = title
        clean["id"] = f"n_{dedupe_key[:10]}"
        if clean.get("raw"):
            clean["raw"] = str(clean["raw"])[:400]
        kept.append(clean)
        if len(kept) >= max_items:
            break
    return kept, dropped


def match_watchlist_tags(text: str, watchlist_cfg: dict[str, Any]) -> list[str]:
    sectors = list(watchlist_cfg.get("sectors") or [])
    alias_map = watchlist_cfg.get("alias") or {}
    matched: list[str] = []
    for sector in sectors:
        if sector in text:
            matched.append(sector)
            continue
        for alias in alias_map.get(sector) or []:
            if alias and alias in text:
                matched.append(sector)
                break
    return matched
