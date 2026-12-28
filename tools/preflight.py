"""Environment, directory, config, calendar, and clock preflight check."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.calendar_gate import load_calendar
from tools.lib.config import ConfigError, load_config
from tools.lib.constants import EXIT_ENV_FAIL, EXIT_OK, TZ_SHANGHAI

REQUIRED_DIRS = (
    "config",
    "schemas",
    "prompts",
    "templates",
    "assets",
    "tools",
    "tools/lib",
    "tools/sources",
    "public",
)

REQUIRED_FILES = (
    "config.yaml",
    "config/holidays_cn.json",
    "schemas/data.schema.json",
    "schemas/report.schema.json",
    "LICENSE",
    "public/.nojekyll",
)


def _read_dotenv(path: Path) -> dict[str, str]:
    """Read .env key names/values locally for presence checks only; never print values."""
    entries: dict[str, str] = {}
    try:
        if not path.is_file():
            return entries
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip("\"'")
        if key:
            entries[key] = val
    return entries


def _env_or_dotenv(key: str, dotenv: dict[str, str]) -> tuple[str | None, str]:
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        return env_val.strip(), "env"
    dv = dotenv.get(key)
    if dv is not None and dv.strip():
        return dv.strip(), ".env"
    return None, "missing"


def run_preflight(offline: bool = True) -> dict:
    checks: list[dict] = []
    ok = True

    def add(name: str, passed: bool, detail: str, fatal: bool = True) -> None:
        nonlocal ok
        checks.append({"check": name, "ok": passed, "detail": detail, "fatal": fatal})
        if fatal and not passed:
            ok = False

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    add("python_version", (sys.version_info.major, sys.version_info.minor) >= (3, 12), f"Python {py_ver} (recommended 3.12.x)")

    for rel in REQUIRED_DIRS:
        add(f"dir:{rel}", (ROOT / rel).is_dir(), rel)

    for rel in REQUIRED_FILES:
        add(f"file:{rel}", (ROOT / rel).is_file(), rel)

    try:
        cfg = load_config(ROOT / "config.yaml")
        watchlist = cfg.get("watchlist") if isinstance(cfg, dict) else None
        watchlist = watchlist if isinstance(watchlist, dict) else {}
        sectors = watchlist.get("sectors") or []
        sector_count = len(sectors) if isinstance(sectors, (list, tuple)) else 0
        add("config_valid", True, f"version={cfg.get('version') if isinstance(cfg, dict) else None}, sectors={sector_count}")
    except (ConfigError, KeyError, TypeError) as exc:
        add("config_valid", False, str(exc))

    cal = load_calendar(refresh=False)
    today = datetime.now(TZ_SHANGHAI).date()
    covers_today = cal.covers(today)
    add("calendar_coverage", covers_today, f"source={cal.source}, covers_{today}={covers_today}")

    sh_tz = ZoneInfo("Asia/Shanghai")
    now_sh = datetime.now(sh_tz)
    offset = now_sh.utcoffset()
    from_utc = datetime.now(timezone.utc).astimezone(sh_tz)
    clock_ok = (
        now_sh.tzinfo is not None
        and offset == timedelta(hours=8)
        and from_utc.utcoffset() == timedelta(hours=8)
        and getattr(sh_tz, "key", "Asia/Shanghai") == "Asia/Shanghai"
        and TZ_SHANGHAI.utcoffset(now_sh) == timedelta(hours=8)
    )
    add("clock_iso", clock_ok, f"Asia/Shanghai {now_sh.isoformat(timespec='seconds')} offset={offset}")

    dotenv = _read_dotenv(ROOT / ".env")
    sn_val, sn_src = _env_or_dotenv("SENSENOVA_API_KEY", dotenv)
    sn_detail = (
        f"SENSENOVA_API_KEY present via {sn_src} (len={len(sn_val)})"
        if sn_val is not None
        else "SENSENOVA_API_KEY missing (set in env or .env before fetch/rank)"
    )
    add("sensenova_api_key", sn_val is not None, sn_detail, fatal=False)

    legacy_key, legacy_src = _env_or_dotenv("LLM_API_KEY", dotenv)
    a6api_hit = False
    for src_map in (os.environ, dotenv):
        for k, v in src_map.items():
            kl = str(k).upper()
            if "a6api" in str(k).lower() or (kl in ("LLM_BASE_URL", "OPENAI_BASE_URL", "SENSENOVA_BASE_URL", "LLM_API_BASE") and "a6api" in str(v).lower()):
                a6api_hit = True
    legacy_found = legacy_key is not None or a6api_hit
    legacy_parts = []
    if legacy_key is not None:
        legacy_parts.append(f"LLM_API_KEY present via {legacy_src}")
    if a6api_hit:
        legacy_parts.append("a6api remnant in LLM endpoint config")
    add(
        "legacy_llm_credentials",
        not legacy_found,
        "; ".join(legacy_parts) if legacy_parts else "no legacy LLM_API_KEY / a6api remnants",
        fatal=False,
    )

    if not offline:
        add("egress_check", True, "online egress check deferred to fetch/publish", fatal=False)

    return {"ok": ok, "offline": offline, "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preflight checks for AI Finance Daily")
    parser.add_argument("--offline", action="store_true", help="Skip network checks")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    result = run_preflight(offline=args.offline)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for item in result["checks"]:
            mark = "PASS" if item["ok"] else ("WARN" if not item["fatal"] else "FAIL")
            print(f"[{mark}] {item['check']}: {item['detail']}")
    return EXIT_OK if result["ok"] else EXIT_ENV_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
