"""Offline notification card formatter (6/7/8 lines) with redaction and line-count gate."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.constants import EDITION_LABELS, EDITION_SLOTS, EXIT_OK, EXIT_VALIDATE_FAIL, INLINE_DISCLAIMER
from tools.lib.logger import redact_text


_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\s]+")


def _clean_field(value: Any, max_len: int = 120) -> str:
    """Collapse control/whitespace to single spaces, redact secrets, and bound length."""
    collapsed = _CONTROL_WS_RE.sub(" ", str(value)).strip()
    return redact_text(collapsed, max_len=max_len)


def _fmt_num(val: float | int | None, digits: int = 2) -> str:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return "—"
    fval = float(val)
    if not math.isfinite(fval):
        return "—"
    return f"{fval:.{digits}f}"


def _fmt_pct(val: float | None) -> str:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return "—"
    fval = float(val)
    if not math.isfinite(fval):
        return "—"
    return f"{fval:+.2f}%"


def _fmt_yi_or_trillion(val: float | None) -> str:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return "—"
    fval = float(val)
    if not math.isfinite(fval):
        return "—"
    if abs(fval) >= 10000:
        return f"{fval / 10000.0:.2f} 万亿"
    return f"{fval:.1f} 亿"


def make_idempotency_key(issue_date: str, edition: str, event: str, revision: str) -> str:
    return f"fin-daily:{issue_date}:{edition}:{event}:{revision[:12]}"


def format_success_card(
    data: dict[str, Any],
    *,
    base_url: str = "https://darkmodest.github.io/ai-finance-daily/",
    degraded_hint: str | None = None,
) -> str:
    """Format 6-line OK card (or 7-line degraded card with 数据提示 row)."""
    meta = data["meta"]
    dstr = _clean_field(meta["issue_date"], 20)
    wd = _clean_field(meta["weekday"], 8)
    ed = meta["edition"]
    ed_label = EDITION_LABELS[ed]
    slot = EDITION_SLOTS[ed]
    url = f"{base_url.rstrip('/')}/issues/{dstr.replace('-', '/')}/{ed}/"

    a_share = data.get("a_share") if isinstance(data.get("a_share"), dict) else {}
    raw_indices = a_share.get("indices") if isinstance(a_share.get("indices"), list) else []
    indices = {i["code"]: i for i in raw_indices if isinstance(i, dict) and "code" in i}
    sh = indices.get("000001") or {}
    kc = indices.get("000680") or {}
    cy = indices.get("399006") or {}
    line2 = f"上证 {_fmt_num(sh.get('value'))} {_fmt_pct(sh.get('chg_pct'))} ｜ 科创综指 {_fmt_num(kc.get('value'))} {_fmt_pct(kc.get('chg_pct'))} ｜ 创业板 {_fmt_num(cy.get('value'))} {_fmt_pct(cy.get('chg_pct'))}"

    ov = data.get("overview") or {}
    t_yi = ov.get("turnover_total_yi")
    t_chg = f"（较前日 {_fmt_pct(ov.get('turnover_chg_pct'))}）" if ov.get("turnover_chg_pct") is not None else ""
    br = ov.get("breadth") or {}
    lu = br.get("limit_up")
    lu_str = str(lu) if lu is not None else "—"
    line3 = f"两市成交 {_fmt_yi_or_trillion(t_yi)}{t_chg} ｜ 涨 {br.get('up') if br.get('up') is not None else '—'} / 跌 {br.get('down') if br.get('down') is not None else '—'} ｜ 涨停 {lu_str}"

    raw_mls = data.get("mainlines")
    mls = [m for m in raw_mls[:3] if isinstance(m, dict)] if isinstance(raw_mls, list) else []
    ml_parts = [f"{_clean_field(m.get('name', ''), 20)} {_fmt_pct(m.get('chg_pct'))}" for m in mls]
    line4 = f"主线：{'、'.join(ml_parts) if ml_parts else '暂无主线数据'}"

    policy = (data.get("news") or {}).get("policy") or []
    policy_items = policy if isinstance(policy, list) else []
    first_policy = next((p for p in policy_items if isinstance(p, dict) and p.get("title")), None)
    line5 = f"政策：{_clean_field(first_policy['title'], 36)}" if first_policy else "政策：今日暂无入栏政策（来源已核对）"

    lines = [
        f"【AI 财经日报】{dstr} {wd} · {ed_label} {slot}",
        line2,
        line3,
        line4,
        line5,
    ]
    if degraded_hint or meta.get("data_status") != "ok":
        hint = degraded_hint or "部分源降级，缺失项已标 —"
        lines.append(f"数据提示：{_clean_field(hint, 48)}｜{INLINE_DISCLAIMER}")
    lines.append(f"阅读：{url}")
    return "\n".join(lines)


def format_failure_card(
    *,
    issue_date: str,
    edition: str,
    stage: str,
    error: str,
    completed: str = "无",
    pending: str = "report.json 与站点未生成",
    log_ref: str = "见本地 .runtime/logs/",
    status_line: str | None = None,
) -> str:
    """Format 8-line redacted failure alert card (all fields single-line sanitized)."""
    status = status_line or "状态：已停止发布，未推送，未覆盖历史期次"
    ed_label = EDITION_LABELS.get(edition, edition)
    lines = [
        f"AI 财经日报 · {_clean_field(issue_date, 20)} · {_clean_field(ed_label, 12)} 发布失败",
        f"失败环节：{_clean_field(stage, 44)}",
        f"错误摘要：{_clean_field(error, 120)}",
        f"已完成：{_clean_field(completed, 80)}",
        f"未完成：{_clean_field(pending, 80)}",
        _clean_field(status, 80),
        f"排查：{_clean_field(log_ref, 80)}",
        "请 owner 确认是否手动补跑。",
    ]
    return "\n".join(lines)


def check_card_lines(card: str, min_lines: int = 5, max_lines: int = 8) -> bool:
    lines = [ln for ln in card.split("\n") if ln.strip()]
    return min_lines <= len(lines) <= max_lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline card formatter (never sends real messages in M0-M2)")
    parser.add_argument("--data", default=None)
    parser.add_argument("--event", choices=["success", "failure"], default="success")
    parser.add_argument("--stage", default="fetch")
    parser.add_argument("--error", default="unknown")
    parser.add_argument("--dry-run", action="store_true", default=True)
    args = parser.parse_args(argv)

    if args.event == "failure":
        card = format_failure_card(issue_date="2026-12-24", edition="evening", stage=args.stage, error=args.error)
    else:
        if not args.data:
            print("ERROR --data required for success card", file=sys.stderr)
            return EXIT_VALIDATE_FAIL
        data = json.loads(Path(args.data).read_text(encoding="utf-8"))
        card = format_success_card(data)

    print(card)
    if not check_card_lines(card):
        print("ERROR card line count out of [5, 8]", file=sys.stderr)
        return EXIT_VALIDATE_FAIL
    print(f"[OFFLINE DRY-RUN] lines={len(card.splitlines())} (not sent)")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
