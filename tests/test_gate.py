from __future__ import annotations

from datetime import date, datetime

from tools.lib.calendar_gate import TradingCalendar, calendar_from_holidays_file, load_calendar, resolve_gate
from tools.lib.constants import EXIT_CLOCK_WINDOW, EXIT_GATE_SKIP, EXIT_HARD_FAIL, EXIT_OK, TZ_SHANGHAI


def _cal():
    return calendar_from_holidays_file()


def _dt(y, m, d, hh, mm, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ_SHANGHAI)


def test_trading_day_morning_and_evening_pass(cfg):
    cal = _cal()
    g1 = resolve_gate(issue_date=date(2025, 6, 13), edition="morning", now=_dt(2025, 6, 13, 8, 16), cal=cal, schedule_cfg=cfg["schedule"])
    g2 = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 32), cal=cal, schedule_cfg=cfg["schedule"])
    assert g1.exit_code == EXIT_OK and g1.allowed
    assert g2.exit_code == EXIT_OK and g2.allowed


def test_weekend_saturday_skipped_sunday_runs(cfg):
    cal = _cal()
    sat = resolve_gate(issue_date=date(2025, 6, 14), edition="single", now=_dt(2025, 6, 14, 18, 0), cal=cal, schedule_cfg=cfg["schedule"])
    sun = resolve_gate(issue_date=date(2025, 6, 15), edition="single", now=_dt(2025, 6, 15, 18, 2), cal=cal, schedule_cfg=cfg["schedule"])
    assert sat.exit_code == EXIT_GATE_SKIP and not sat.allowed
    assert sun.exit_code == EXIT_OK and sun.allowed


def test_holiday_first_day_skip_last_day_runs(cfg):
    cal = _cal()
    # 2025-10-01 is holiday start; next day 10-02 is also closed -> skip
    h_start = resolve_gate(issue_date=date(2025, 10, 1), edition="single", now=_dt(2025, 10, 1, 18, 0), cal=cal, schedule_cfg=cfg["schedule"])
    # 2025-10-08 is last holiday day; 10-09 is trading day -> run single
    h_last = resolve_gate(issue_date=date(2025, 10, 8), edition="single", now=_dt(2025, 10, 8, 18, 1), cal=cal, schedule_cfg=cfg["schedule"])
    # Evening on holiday -> skip
    h_eve = resolve_gate(issue_date=date(2025, 10, 1), edition="evening", now=_dt(2025, 10, 1, 17, 30), cal=cal, schedule_cfg=cfg["schedule"])
    assert h_start.exit_code == EXIT_GATE_SKIP
    assert h_last.exit_code == EXIT_OK
    assert h_eve.exit_code == EXIT_GATE_SKIP


def test_missing_calendar_fails_closed_with_30(cfg):
    empty_cal = TradingCalendar(frozenset(), frozenset(), frozenset(), source="missing")
    res = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 30), cal=empty_cal, schedule_cfg=cfg["schedule"])
    assert res.exit_code == EXIT_HARD_FAIL and not res.allowed


def test_load_calendar_merges_2027_fallback_for_year_end(cfg):
    cal = load_calendar(refresh=False)
    res = resolve_gate(issue_date=date(2026, 12, 31), edition="evening", now=_dt(2026, 12, 31, 17, 30), cal=cal, schedule_cfg=cfg["schedule"])
    assert res.exit_code == EXIT_OK and res.allowed
    assert "calendar_fallback" in res.calendar_source


def test_2027_official_holidays_and_makeup_weekends_closed(cfg):
    cal = _cal()
    td_2027 = [d for d in cal.trading_days if d.year == 2027]
    assert len(td_2027) == 243
    # 国务院调休上班周末 A 股仍休市
    for d in (date(2027, 1, 31), date(2027, 2, 14), date(2027, 5, 8), date(2027, 9, 26), date(2027, 10, 9)):
        assert not cal.is_trading_day(d)
    # 2027-02-04 节前最后交易日 -> 正常开市；2027-02-05 除夕休市；2027-02-14 复市前最后休市日 -> single 出刊
    assert resolve_gate(issue_date=date(2027, 2, 4), edition="evening", now=_dt(2027, 2, 4, 17, 30), cal=cal, schedule_cfg=cfg["schedule"]).exit_code == EXIT_OK
    assert resolve_gate(issue_date=date(2027, 2, 5), edition="morning", now=_dt(2027, 2, 5, 8, 15), cal=cal, schedule_cfg=cfg["schedule"]).exit_code == EXIT_GATE_SKIP
    assert resolve_gate(issue_date=date(2027, 2, 14), edition="single", now=_dt(2027, 2, 14, 18, 0), cal=cal, schedule_cfg=cfg["schedule"]).exit_code == EXIT_OK


def test_early_and_late_windows(cfg):
    cal = _cal()
    early_ok = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 29, 0), cal=cal, schedule_cfg=cfg["schedule"])
    early_bad = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 20, 0), cal=cal, schedule_cfg=cfg["schedule"])
    late_bad = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 50, 0), cal=cal, schedule_cfg=cfg["schedule"])
    late_ok = resolve_gate(issue_date=date(2025, 6, 13), edition="evening", now=_dt(2025, 6, 13, 17, 50, 0), cal=cal, schedule_cfg=cfg["schedule"], allow_late=True)
    assert early_ok.exit_code == EXIT_OK and early_ok.wait_seconds == 60
    assert early_bad.exit_code == EXIT_CLOCK_WINDOW
    assert late_bad.exit_code == EXIT_CLOCK_WINDOW
    assert late_ok.exit_code == EXIT_OK and late_ok.late is True
