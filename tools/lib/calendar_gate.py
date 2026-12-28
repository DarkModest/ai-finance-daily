"""Trading calendar loader and three-slot scheduling gate."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from tools.lib.constants import (
    EDITION_SLOTS,
    EXIT_CLOCK_WINDOW,
    EXIT_GATE_SKIP,
    EXIT_HARD_FAIL,
    EXIT_OK,
    TZ_SHANGHAI,
)
from tools.lib.io_utils import atomic_write_json

DEFAULT_HOLIDAYS_PATH = Path(__file__).resolve().parents[2] / "config" / "holidays_cn.json"
DEFAULT_CALENDAR_CACHE = Path(__file__).resolve().parents[2] / "cache" / "calendar" / "trade_dates.json"


@dataclass(frozen=True)
class TradingCalendar:
    trading_days: frozenset[date]
    half_days: frozenset[date]
    covered_years: frozenset[int]
    source: str
    min_date: date | None = None
    max_date: date | None = None

    holiday_full_years: frozenset[int] = frozenset()

    def covers(self, d: date) -> bool:
        """Return True only when the calendar reliably knows trading status for ``d``."""
        if d.year in self.holiday_full_years:
            return date(d.year, 1, 1) <= d <= date(d.year, 12, 31)
        if d.year in self.covered_years:
            days = sorted(td for td in self.trading_days if td.year == d.year)
            if not days:
                return False
            lo, hi = days[0], days[-1]
            pad = timedelta(days=7)
            if not ((lo - pad) <= d <= (hi + pad) and date(d.year, 1, 1) <= d <= date(d.year, 12, 31)):
                return False
            # Reject internal holes: unexplained missing weekdays (when offline holiday
            # config covers this year) or abnormally long gaps between cached sessions.
            off_weekdays = _holiday_off_weekdays()
            day_set = set(days)
            known_off = bool(off_weekdays) and any(
                off.year == d.year for off in off_weekdays
            )
            for a, b in zip(days, days[1:]):
                if (b - a).days > 21:
                    return False
            if known_off:
                cur = lo
                while cur <= hi:
                    if cur.weekday() < 5 and cur not in day_set and cur not in off_weekdays:
                        return False
                    cur += timedelta(days=1)
            return True
        return False

    def is_trading_day(self, d: date) -> bool:
        return d in self.trading_days

    def prev_trading_day(self, d: date) -> date | None:
        cur = d - timedelta(days=1)
        for _ in range(30):
            if cur in self.trading_days:
                return cur
            cur -= timedelta(days=1)
        return None

    def consecutive_closed_days(self, d: date) -> int:
        if self.is_trading_day(d):
            return 0
        count = 0
        cur = d
        for _ in range(30):
            if self.is_trading_day(cur):
                break
            count += 1
            cur -= timedelta(days=1)
        return count


@dataclass(frozen=True)
class GateResult:
    exit_code: int
    allowed: bool
    reason: str
    wait_seconds: int = 0
    late: bool = False
    is_trading_day: bool = False
    calendar_source: str = ""
    consecutive_closed_days: int = 0
    window_from: str = ""
    window_to: str = ""


_HOLIDAY_OFF_WEEKDAYS_CACHE: frozenset[date] | None = None


def _holiday_off_weekdays() -> frozenset[date]:
    """Load configured holiday off-weekdays once (empty set if file unreadable)."""
    global _HOLIDAY_OFF_WEEKDAYS_CACHE
    if _HOLIDAY_OFF_WEEKDAYS_CACHE is not None:
        return _HOLIDAY_OFF_WEEKDAYS_CACHE
    offs: set[date] = set()
    try:
        raw = json.loads(DEFAULT_HOLIDAYS_PATH.read_text(encoding="utf-8"))
        years_cfg = raw.get("years") or {}
        if not years_cfg and "year" in raw:
            years_cfg = {str(raw["year"]): raw}
        for spec in years_cfg.values():
            for s in spec.get("off_weekdays") or []:
                offs.add(date.fromisoformat(s))
    except (OSError, ValueError, TypeError):
        offs = set()
    _HOLIDAY_OFF_WEEKDAYS_CACHE = frozenset(offs)
    return _HOLIDAY_OFF_WEEKDAYS_CACHE


def calendar_from_trade_dates(dates: list[str], source: str = "akshare", half_days: list[str] | None = None) -> TradingCalendar:
    parsed = sorted(date.fromisoformat(s) for s in dates)
    years = frozenset(d.year for d in parsed)
    half = frozenset(date.fromisoformat(s) for s in (half_days or []))
    return TradingCalendar(
        trading_days=frozenset(parsed),
        half_days=half,
        covered_years=years,
        source=source,
        min_date=parsed[0] if parsed else None,
        max_date=parsed[-1] if parsed else None,
    )


def calendar_from_holidays_file(path: str | Path = DEFAULT_HOLIDAYS_PATH, source: str = "calendar_fallback") -> TradingCalendar:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    years_cfg = raw.get("years") or {}
    if not years_cfg and "year" in raw:
        years_cfg = {str(raw["year"]): raw}

    trading: set[date] = set()
    half: set[date] = set()
    covered: set[int] = set()
    for year_str, spec in years_cfg.items():
        year = int(year_str)
        covered.add(year)
        off = {date.fromisoformat(s) for s in (spec.get("off_weekdays") or [])}
        makeup = {date.fromisoformat(s) for s in (spec.get("makeup_workdays") or [])}
        half.update(date.fromisoformat(s) for s in (spec.get("half_days") or []))
        cur = date(year, 1, 1)
        end = date(year, 12, 31)
        while cur <= end:
            if cur in makeup:
                trading.add(cur)
            elif cur not in off and cur.weekday() < 5:
                trading.add(cur)
            cur += timedelta(days=1)
    ordered = sorted(trading)
    return TradingCalendar(
        trading_days=frozenset(ordered),
        half_days=frozenset(half),
        covered_years=frozenset(covered),
        source=source,
        min_date=ordered[0] if ordered else None,
        max_date=ordered[-1] if ordered else None,
        holiday_full_years=frozenset(covered),
    )


def _merge_holidays_fallback(cal: TradingCalendar, holidays_path: str | Path) -> TradingCalendar:
    """Fill calendar years missing from primary cache using offline holidays_cn.json."""
    hp = Path(holidays_path)
    if not hp.is_file():
        return cal
    try:
        fb = calendar_from_holidays_file(hp, source="calendar_fallback")
    except Exception:
        return cal
    merged_days = set(cal.trading_days)
    merged_half = set(cal.half_days)
    merged_years = set(cal.covered_years)
    full_holiday_years = set(cal.holiday_full_years)
    changed = False
    for y in sorted(fb.covered_years):
        if y in full_holiday_years:
            continue
        ys = sorted(d for d in cal.trading_days if d.year == y)
        is_full_primary = bool(ys) and ys[0] <= date(y, 1, 20) and ys[-1] >= date(y, 12, 15)
        if is_full_primary:
            continue
        if ys:
            extra = {d for d in fb.trading_days if d.year == y and (d < ys[0] or d > ys[-1])}
        else:
            extra = {d for d in fb.trading_days if d.year == y}
        merged_days.update(extra)
        merged_half.update(d for d in fb.half_days if d.year == y)
        merged_years.add(y)
        full_holiday_years.add(y)
        changed = True
    if not changed:
        return cal
    ordered = sorted(merged_days)
    return TradingCalendar(
        trading_days=frozenset(merged_days),
        half_days=frozenset(merged_half),
        covered_years=frozenset(merged_years),
        source=f"{cal.source}+calendar_fallback",
        min_date=ordered[0] if ordered else cal.min_date,
        max_date=ordered[-1] if ordered else cal.max_date,
        holiday_full_years=frozenset(full_holiday_years),
    )


def load_calendar(
    cache_path: str | Path = DEFAULT_CALENDAR_CACHE,
    holidays_path: str | Path = DEFAULT_HOLIDAYS_PATH,
    refresh: bool = False,
    fetch_fn=None,
) -> TradingCalendar:
    cache_file = Path(cache_path)
    if not refresh and cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            dates = payload.get("dates") or []
            if dates:
                cal = calendar_from_trade_dates(
                    dates,
                    source=payload.get("source", "akshare"),
                    half_days=payload.get("half_days") or [],
                )
                return _merge_holidays_fallback(cal, holidays_path)
        except Exception:
            pass

    if refresh or fetch_fn is not None:
        try:
            if fetch_fn is None:
                import akshare as ak

                df = (getattr(ak, "calendar_trade_date_hist_sina", None) or ak.tool_trade_date_hist_sina)()
                dates = [str(v)[:10] for v in df["trade_date"].tolist()]
            else:
                dates = fetch_fn()
            if dates:
                atomic_write_json(
                    cache_file,
                    {
                        "source": "akshare",
                        "fetched_at": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
                        "dates": sorted(set(dates)),
                    },
                )
                cal = calendar_from_trade_dates(sorted(set(dates)), source="akshare")
                return _merge_holidays_fallback(cal, holidays_path)
        except Exception:
            pass

    if Path(holidays_path).is_file():
        return calendar_from_holidays_file(holidays_path, source="calendar_fallback")
    return TradingCalendar(frozenset(), frozenset(), frozenset(), source="missing")


def compute_window(issue_date: date, edition: str, cal: TradingCalendar) -> tuple[str, str]:
    prev_td = cal.prev_trading_day(issue_date) or (issue_date - timedelta(days=1))
    if edition == "morning":
        start = datetime.combine(prev_td, time(15, 0), tzinfo=TZ_SHANGHAI)
        end = datetime.combine(issue_date, time(8, 15), tzinfo=TZ_SHANGHAI)
    elif edition == "evening":
        start = datetime.combine(issue_date, time(8, 15), tzinfo=TZ_SHANGHAI)
        end = datetime.combine(issue_date, time(17, 30), tzinfo=TZ_SHANGHAI)
    else:
        start = datetime.combine(prev_td, time(15, 0), tzinfo=TZ_SHANGHAI)
        end = datetime.combine(issue_date, time(18, 0), tzinfo=TZ_SHANGHAI)
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


def resolve_gate(
    *,
    issue_date: date,
    edition: str,
    now: datetime,
    cal: TradingCalendar,
    schedule_cfg: dict[str, Any] | None = None,
    allow_late: bool = False,
) -> GateResult:
    if edition not in EDITION_SLOTS:
        return GateResult(EXIT_HARD_FAIL, False, f"invalid edition: {edition}")

    tomorrow = issue_date + timedelta(days=1)
    if not cal.covers(issue_date) or not cal.covers(tomorrow):
        return GateResult(
            EXIT_HARD_FAIL,
            False,
            f"calendar missing coverage for {issue_date} or {tomorrow}",
            calendar_source=cal.source,
        )

    is_td = cal.is_trading_day(issue_date)
    next_is_td = cal.is_trading_day(tomorrow)
    closed_days = cal.consecutive_closed_days(issue_date)
    win_from, win_to = compute_window(issue_date, edition, cal)

    if edition in ("morning", "evening"):
        if not is_td:
            return GateResult(
                EXIT_GATE_SKIP, False, "non-trading day skip for morning/evening",
                is_trading_day=is_td, calendar_source=cal.source,
                consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
            )
    else:
        if is_td or not next_is_td:
            return GateResult(
                EXIT_GATE_SKIP, False, "single only runs on final closed day before trading day",
                is_trading_day=is_td, calendar_source=cal.source,
                consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
            )

    sched = schedule_cfg or {}
    early_wait_sec = int(sched.get("early_wait_sec", 120))
    late_grace_min = int(sched.get("late_grace_min", 15))
    slot_str = EDITION_SLOTS[edition]
    hh, mm = (int(x) for x in slot_str.split(":"))
    target_dt = datetime.combine(issue_date, time(hh, mm), tzinfo=TZ_SHANGHAI)
    now_sh = now.astimezone(TZ_SHANGHAI) if now.tzinfo else now.replace(tzinfo=TZ_SHANGHAI)
    delta_sec = (now_sh - target_dt).total_seconds()

    if delta_sec < 0:
        early = abs(delta_sec)
        if early <= early_wait_sec:
            return GateResult(
                EXIT_OK, True, f"early wake within {early_wait_sec}s; wait {int(early)}s",
                wait_seconds=int(round(early)), is_trading_day=is_td,
                calendar_source=cal.source, consecutive_closed_days=closed_days,
                window_from=win_from, window_to=win_to,
            )
        return GateResult(
            EXIT_CLOCK_WINDOW, False, f"early wake exceeded {early_wait_sec}s ({int(early)}s early)",
            is_trading_day=is_td, calendar_source=cal.source,
            consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
        )

    if delta_sec > late_grace_min * 60:
        if allow_late:
            return GateResult(
                EXIT_OK, True, f"late run permitted via --allow-late ({int(delta_sec // 60)}m late)",
                late=True, is_trading_day=is_td, calendar_source=cal.source,
                consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
            )
        return GateResult(
            EXIT_CLOCK_WINDOW, False, f"past window by {int(delta_sec // 60)}m (limit {late_grace_min}m)",
            late=True, is_trading_day=is_td, calendar_source=cal.source,
            consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
        )

    return GateResult(
        EXIT_OK, True, "gate passed",
        is_trading_day=is_td, calendar_source=cal.source,
        consecutive_closed_days=closed_days, window_from=win_from, window_to=win_to,
    )
