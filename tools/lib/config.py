"""Configuration loader and validator for config.yaml."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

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


def validate_config(cfg: dict[str, Any]) -> None:
    if cfg.get("version") != 1:
        raise ConfigError(f"unsupported config version: {cfg.get('version')!r}")

    a_share = (cfg.get("sources") or {}).get("a_share") or {}
    primary = a_share.get("primary") or []
    if not isinstance(primary, list) or len(primary) < 1:
        raise ConfigError("sources.a_share.primary must contain at least 1 provider")

    watchlist = cfg.get("watchlist") or {}
    sectors = watchlist.get("sectors") or []
    if not isinstance(sectors, list) or len(sectors) < 1:
        raise ConfigError("watchlist.sectors must be non-empty")

    schedule = cfg.get("schedule") or {}
    for key in ("morning", "evening", "weekend"):
        entry = schedule.get(key)
        if not isinstance(entry, dict) or not HHMM_RE.match(str(entry.get("at", ""))):
            raise ConfigError(f"schedule.{key}.at must be valid HH:MM")

    archive = cfg.get("archive") or {}
    retention = archive.get("retention_days")
    if not isinstance(retention, int) or isinstance(retention, bool) or not (30 <= retention <= 730):
        raise ConfigError("archive.retention_days must be an int in [30, 730]")

    mainlines = cfg.get("mainlines") or {}
    allow = mainlines.get("allow") or []
    pin_top = mainlines.get("pin_top") or []
    if not isinstance(allow, list) or len(allow) < 1:
        raise ConfigError("mainlines.allow must be non-empty")
    if not set(pin_top).issubset(set(allow)):
        extra = sorted(set(pin_top) - set(allow))
        raise ConfigError(f"mainlines.pin_top must be subset of allow, got extra: {extra}")

    card_lines = (cfg.get("notify") or {}).get("card_lines")
    if card_lines is not None:
        if (
            not isinstance(card_lines, list)
            or len(card_lines) != 2
            or not (1 <= card_lines[0] <= card_lines[1] <= 12)
        ):
            raise ConfigError("notify.card_lines must be [min, max] with 1 <= min <= max <= 12")
