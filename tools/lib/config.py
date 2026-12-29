"""Configuration loader and validator for config.yaml."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yaml"


class ConfigError(ValueError):
    """Raised when config.yaml is missing or fails validation."""


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.is_file():
        raise ConfigError(f"config file not found: {cfg_path}")
    try:
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"failed to parse config YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    validate_config(data)
    return data


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a mapping")
    return value


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _valid_http_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("https", "http") and bool(parts.netloc)


def _check_urls(node: Any, path: str = "") -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            sub = f"{path}.{k}" if path else str(k)
            if (str(k) == "base_url" or str(k) == "url" or str(k).endswith("_url")) and v is not None:
                if not _valid_http_url(v):
                    raise ConfigError(f"{sub} must use http:// or https://")
            _check_urls(v, sub)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _check_urls(item, f"{path}[{i}]")


def _check_positive_timeout(section: dict[str, Any], key: str, label: str) -> None:
    if key in section and section[key] is not None:
        val = section[key]
        if not _is_number(val) or val <= 0:
            raise ConfigError(f"{label}.{key} must be a positive finite number")


def validate_config(cfg: dict[str, Any]) -> None:
    if not isinstance(cfg, dict):
        raise ConfigError("config root must be a mapping")
    if cfg.get("version") != 1:
        raise ConfigError(f"unsupported config version: {cfg.get('version')!r}")

    _check_urls(cfg)

    sources = _mapping(cfg.get("sources"), "sources")
    a_share = _mapping(sources.get("a_share"), "sources.a_share")
    primary = a_share.get("primary") or []
    if not isinstance(primary, list) or len(primary) < 1 or not all(isinstance(x, str) and x.strip() for x in primary):
        raise ConfigError("sources.a_share.primary must contain at least 1 provider")
    for key in ("timeout_sec", "http_timeout_sec"):
        _check_positive_timeout(a_share, key, "sources.a_share")
    news_src = _mapping(sources.get("news"), "sources.news")
    _check_positive_timeout(news_src, "per_source_timeout_sec", "sources.news")
    if news_src.get("max_total") is not None and (
        not _is_strict_int(news_src["max_total"]) or news_src["max_total"] <= 0
    ):
        raise ConfigError("sources.news.max_total must be a positive int")

    watchlist = _mapping(cfg.get("watchlist"), "watchlist")
    sectors = watchlist.get("sectors") or []
    if (
        not isinstance(sectors, list)
        or len(sectors) < 1
        or not all(isinstance(s, str) and s.strip() for s in sectors)
    ):
        raise ConfigError("watchlist.sectors must be a non-empty list of non-empty strings")

    schedule = _mapping(cfg.get("schedule"), "schedule")
    for key in ("morning", "evening", "weekend"):
        entry = schedule.get(key)
        if not isinstance(entry, dict) or not HHMM_RE.match(str(entry.get("at", ""))):
            raise ConfigError(f"schedule.{key}.at must be valid HH:MM")

    archive = _mapping(cfg.get("archive"), "archive")
    retention = archive.get("retention_days")
    if not _is_strict_int(retention) or not (30 <= retention <= 730):
        raise ConfigError("archive.retention_days must be an int in [30, 730]")
    min_keep = archive.get("min_keep_issues")
    if min_keep is not None:
        if isinstance(min_keep, bool):
            raise ConfigError("archive.min_keep_issues must be a positive integer")
        if isinstance(min_keep, str):
            if not re.fullmatch(r"[0-9]+", min_keep.strip()):
                raise ConfigError("archive.min_keep_issues must be a positive integer")
            min_keep = int(min_keep.strip())
        if not _is_strict_int(min_keep) or min_keep < 1:
            raise ConfigError("archive.min_keep_issues must be a positive integer")

    mainlines = _mapping(cfg.get("mainlines"), "mainlines")
    allow = mainlines.get("allow") or []
    pin_top = mainlines.get("pin_top") or []
    if not isinstance(allow, list) or len(allow) < 1 or not all(isinstance(x, str) for x in allow):
        raise ConfigError("mainlines.allow must be non-empty")
    if not isinstance(pin_top, list) or not all(isinstance(x, str) for x in pin_top):
        raise ConfigError("mainlines.pin_top must be a list of strings")
    if not set(pin_top).issubset(set(allow)):
        extra = sorted(set(pin_top) - set(allow))
        raise ConfigError(f"mainlines.pin_top must be subset of allow, got extra: {extra}")

    notify = _mapping(cfg.get("notify"), "notify")
    card_lines = notify.get("card_lines")
    if card_lines is not None:
        if (
            not isinstance(card_lines, list)
            or len(card_lines) != 2
            or not all(_is_strict_int(x) for x in card_lines)
            or not (1 <= card_lines[0] <= card_lines[1] <= 12)
        ):
            raise ConfigError("notify.card_lines must be [min, max] with 1 <= min <= max <= 12")

    # Optional: global LLM + news_rank blocks (backward compatible when absent).
    llm = cfg.get("llm")
    if llm is not None:
        if not isinstance(llm, dict):
            raise ConfigError("llm must be a mapping")
        for key in ("base_url", "model", "api_key_env"):
            if not isinstance(llm.get(key), str) or not llm.get(key, "").strip():
                raise ConfigError(f"llm.{key} is required")
        _check_positive_timeout(llm, "timeout_sec", "llm")
        _check_positive_timeout(llm, "connect_timeout_sec", "llm")
        _check_positive_timeout(llm, "total_budget_sec", "llm")
        if "temperature" in llm and not (_is_number(llm["temperature"]) and 0.0 <= llm["temperature"] <= 2.0):
            raise ConfigError("llm.temperature must be a number in [0, 2]")

    news_rank = cfg.get("news_rank")
    if news_rank is not None:
        if not isinstance(news_rank, dict):
            raise ConfigError("news_rank must be a mapping")
        if "enabled" in news_rank and not isinstance(news_rank["enabled"], bool):
            raise ConfigError("news_rank.enabled must be a bool")
        lo = news_rank.get("min_items", 0)
        hi = news_rank.get("max_items", 10)
        if not (_is_strict_int(lo) and _is_strict_int(hi) and 0 <= lo <= hi <= 20):
            raise ConfigError("news_rank.min_items/max_items must satisfy 0 <= min <= max <= 20")
        thr = news_rank.get("score_threshold", 50)
        if not (_is_number(thr) and 0 <= thr <= 100):
            raise ConfigError("news_rank.score_threshold must be in [0, 100]")
        if news_rank.get("weights") is not None and not isinstance(news_rank["weights"], dict):
            raise ConfigError("news_rank.weights must be a mapping")
        if isinstance(news_rank.get("weights"), dict):
            for wk, wv in news_rank["weights"].items():
                if not _is_number(wv) or wv < 0:
                    raise ConfigError(f"news_rank.weights.{wk} must be a non-negative number")
        if news_rank.get("llm_max_candidates") is not None:
            lmc = news_rank["llm_max_candidates"]
            if not _is_strict_int(lmc) or lmc <= 0:
                raise ConfigError("news_rank.llm_max_candidates must be a positive int")
        if news_rank.get("quota") is not None and not isinstance(news_rank["quota"], dict):
            raise ConfigError("news_rank.quota must be a mapping")
        if isinstance(news_rank.get("quota"), dict):
            for qk, qv in news_rank["quota"].items():
                if not _is_strict_int(qv) or qv <= 0:
                    raise ConfigError(f"news_rank.quota.{qk} must be a positive int")
