"""CLI validator for data.json, report.json, and rendered public/ site."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.constants import EXIT_OK, EXIT_VALIDATE_FAIL
from tools.lib.validate_core import validate_data, validate_report, validate_site


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate AI Finance Daily artifacts")
    parser.add_argument("--data", default=None, help="Path to data.json")
    parser.add_argument("--report", default=None, help="Path to report.json")
    parser.add_argument("--site", default=None, help="Path to rendered public/ directory")
    parser.add_argument("--kind", choices=["fetch", "data", "report", "site"], default=None)
    parser.add_argument("--path", default=None)
    args = parser.parse_args(argv)

    data_path = args.data
    report_path = args.report
    site_path = args.site
    if args.kind and args.path:
        if args.kind in ("fetch", "data"):
            data_path = args.path
        elif args.kind == "report":
            report_path = args.path
        elif args.kind == "site":
            site_path = args.path

    all_errors: list[str] = []
    loaded_data = None

    if data_path:
        loaded_data = json.loads(Path(data_path).read_text(encoding="utf-8"))
        all_errors.extend(validate_data(loaded_data))

    if report_path:
        loaded_report = json.loads(Path(report_path).read_text(encoding="utf-8"))
        all_errors.extend(validate_report(loaded_report, loaded_data))

    if site_path:
        all_errors.extend(validate_site(site_path))

    if all_errors:
        for err in all_errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        return EXIT_VALIDATE_FAIL

    print("[PASS] validation passed")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
