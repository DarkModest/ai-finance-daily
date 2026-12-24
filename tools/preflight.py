"""Environment, directory, config, calendar, and clock preflight check."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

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
        add("config_valid", True, f"version={cfg.get('version')}, sectors={len(cfg['watchlist']['sectors'])}")
    except ConfigError as exc:
        add("config_valid", False, str(exc))

    cal = load_calendar(refresh=False)
    today = datetime.now(TZ_SHANGHAI).date()
    covers_today = cal.covers(today)
    add("calendar_coverage", covers_today, f"source={cal.source}, covers_{today}={covers_today}")

    now_iso = datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds")
    add("clock_iso", "+08:00" in now_iso, f"Asia/Shanghai {now_iso}")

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
