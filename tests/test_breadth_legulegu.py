from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
import sys

import pytest

from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file
from tools.lib.constants import EXIT_OK, TZ_SHANGHAI
from tools.lib.fetch_policy import CaptchaError, EmptyDataError, NonRetryableError
from tools.sources import adapters

SAMPLE_FULL_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<body>
  <div class="ma-meta-line">
    <span>更新时间：2026-12-25 15:00:00</span>
  </div>
  <div class="ma-kpi-cards">
    <div class="ma-kpi-card">
      <div class="ma-kpi-label">上涨占比</div>
      <div class="ma-kpi-value">13.63%</div>
      <div class="ma-kpi-sub">样本 5225 家</div>
    </div>
    <div class="ma-kpi-card">
      <div class="ma-kpi-label">全A中位数涨幅</div>
      <div class="ma-kpi-value is-down">-3.21%</div>
      <div class="ma-kpi-sub">数据日期 2026-12-25</div>
    </div>
  </div>
  <div class="ma-metric-grid">
    <div class="ma-metric-card"><span class="ma-metric-label">上涨</span><strong class="ma-metric-value is-up">712</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">下跌</span><strong class="ma-metric-value is-down">4450</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">平盘</span><strong class="ma-metric-value is-flat">55</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">停牌</span><strong class="ma-metric-value is-flat">8</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">涨停</span><strong class="ma-metric-value is-up">29</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">跌停</span><strong class="ma-metric-value is-down">94</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">真实涨停</span><strong class="ma-metric-value is-up">23</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">真实跌停</span><strong class="ma-metric-value is-down">76</strong></div>
  </div>
  <script type="application/json" id="marketActivityChartData">{"total":5225,"totalUp":712,"totalDown":4450,"limitUp":29,"realLimitUp":23,"limitDown":94,"realLimitDown":76,"priceStop":55,"pricePaused":8}</script>
  <script type="application/ld+json">{"@type":"Dataset","dateModified":"2026-12-25"}</script>
</body>
</html>
"""

SAMPLE_CARDS_ONLY_COMMAS_HTML = """<!DOCTYPE html>
<html><body>
  <div class="ma-metric-grid">
    <div class="ma-metric-card"><span class="ma-metric-label"> 上涨 </span><strong class="ma-metric-value is-up"> 1,234 </strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">下跌</span><strong class="ma-metric-value is-down">3,900</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">平盘</span><strong class="ma-metric-value is-flat">&nbsp;80&nbsp;</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">停牌</span><strong class="ma-metric-value is-flat">12</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">涨停</span><strong class="ma-metric-value is-up">45</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">跌停</span><strong class="ma-metric-value is-down">6</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">真实涨停</span><strong class="ma-metric-value is-up">38</strong></div>
    <div class="ma-metric-card"><span class="ma-metric-label">真实跌停</span><strong class="ma-metric-value is-down">4</strong></div>
  </div>
  <script type="application/ld+json">{"@type":"Dataset","dateModified":"2026-12-24"}</script>
</body></html>
"""


def test_parse_full_html_matches_legu_contract():
    res = adapters.parse_legulegu_market_activity_html(SAMPLE_FULL_HTML)
    assert res == {
        "up": 712,
        "down": 4450,
        "flat": 55,
        "limit_up": 29,
        "limit_down": 94,
        "limit_broken": None,
        "limit_up_estimated": False,
        "total_stocks": 5217,  # up + down + flat (excludes paused=8)
        "paused": 8,
        "real_limit_up": 23,
        "real_limit_down": 76,
        "stat_date": "2026-12-25",
        "source": "legulegu.html",
    }


def test_parse_cards_only_handles_commas_and_whitespace():
    res = adapters.parse_legulegu_market_activity_html(SAMPLE_CARDS_ONLY_COMMAS_HTML)
    assert res["up"] == 1234
    assert res["down"] == 3900
    assert res["flat"] == 80
    assert res["total_stocks"] == 5214
    assert res["paused"] == 12
    assert res["limit_up"] == 45
    assert res["limit_down"] == 6
    assert res["real_limit_up"] == 38
    assert res["real_limit_down"] == 4
    assert res["stat_date"] == "2026-12-24"
    assert res["source"] == "legulegu.html"


def test_parse_corrupted_json_falls_back_to_cards():
    broken = SAMPLE_FULL_HTML.replace(
        '{"total":5225,"totalUp":712,"totalDown":4450,"limitUp":29,"realLimitUp":23,"limitDown":94,"realLimitDown":76,"priceStop":55,"pricePaused":8}',
        "{not-valid-json",
    )
    res = adapters.parse_legulegu_market_activity_html(broken)
    assert res["up"] == 712 and res["down"] == 4450 and res["flat"] == 55
    assert res["total_stocks"] == 5217


def test_parse_json_only_without_cards():
    html_only_json = (
        '<html><body><script type="application/json" id="marketActivityChartData">'
        '{"total":5005,"totalUp":2000,"totalDown":2800,"priceStop":200,"pricePaused":5,"limitUp":40,"limitDown":10}'
        "</script></body></html>"
    )
    res = adapters.parse_legulegu_market_activity_html(html_only_json)
    assert res["up"] == 2000 and res["down"] == 2800 and res["flat"] == 200
    assert res["total_stocks"] == 5000
    assert res["limit_up"] == 40 and res["limit_down"] == 10
    assert res["paused"] == 5
    assert "stat_date" not in res


def test_parse_invalid_pages_raise():
    with pytest.raises(EmptyDataError):
        adapters.parse_legulegu_market_activity_html("   ")
    with pytest.raises(NonRetryableError):
        adapters.parse_legulegu_market_activity_html("<html><body><div>redesigned</div></body></html>")
    with pytest.raises(NonRetryableError):
        adapters.parse_legulegu_market_activity_html(
            '<html><body><script type="application/json" id="marketActivityChartData">'
            '{"totalUp":100,"totalDown":200}'
            "</script></body></html>"
        )
    with pytest.raises(NonRetryableError):
        adapters.parse_legulegu_market_activity_html(
            '<html><body><script type="application/json" id="marketActivityChartData">'
            '{"totalUp":0,"totalDown":0,"priceStop":0}'
            "</script></body></html>"
        )
    with pytest.raises(CaptchaError):
        adapters.parse_legulegu_market_activity_html("<html><body>请完成验证码安全验证</body></html>")


def test_fetch_breadth_akshare_falls_back_to_html(monkeypatch):
    def fake_legu():
        raise ValueError("No tables found")

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_market_activity_legu=fake_legu))
    monkeypatch.setattr(
        adapters,
        "fetch_breadth_legulegu_html",
        lambda timeout=15.0: adapters.parse_legulegu_market_activity_html(SAMPLE_FULL_HTML),
    )

    res = adapters.fetch_breadth_akshare()
    assert res["source"] == "legulegu.html"
    assert res["up"] == 712 and res["down"] == 4450 and res["flat"] == 55
    assert res["total_stocks"] == 5217


def test_fetch_breadth_akshare_does_not_bypass_captcha(monkeypatch):
    called = {"fallback": False}

    def fake_legu():
        raise RuntimeError("验证码 intercept")

    def fake_fb(timeout=15.0):
        called["fallback"] = True
        return {}

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_market_activity_legu=fake_legu))
    monkeypatch.setattr(adapters, "fetch_breadth_legulegu_html", fake_fb)

    with pytest.raises(CaptchaError):
        adapters.fetch_breadth_akshare()
    assert called["fallback"] is False


def test_fetch_records_fallback_provenance_and_money_effect(tmp_path, cfg):
    cal = calendar_from_holidays_file()
    good_indices = [
        {"code": "000001", "name": "上证指数", "value": 3400.0, "chg": 10.0, "chg_pct": 0.29, "prev_close": 3390.0, "amount_yi": 5000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000680", "name": "科创综指", "value": 1450.0, "chg": 3.0, "chg_pct": 0.21, "prev_close": 1447.0, "amount_yi": 6000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "399006", "name": "创业板指", "value": 2200.0, "chg": 20.0, "chg_pct": 0.92, "prev_close": 2180.0, "amount_yi": 2500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000688", "name": "科创50", "value": 1000.0, "chg": 5.0, "chg_pct": 0.50, "prev_close": 995.0, "amount_yi": 500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "899050", "name": "北证50", "value": 1100.0, "chg": -2.0, "chg_pct": -0.18, "prev_close": 1102.0, "amount_yi": 150.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
    ]
    fake = SimpleNamespace(
        fetch_indices_akshare=lambda d: good_indices,
        fetch_indices_easyquotation=lambda d: [],
        fetch_indices_akshare_daily=lambda d: [],
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_akshare=lambda: [{"code": "BK1", "name": "半导体", "chg_pct": 2.1, "leader_name": "北方华创", "leader_chg_pct": 4.0}],
        fetch_breadth_akshare=lambda: adapters.parse_legulegu_market_activity_html(SAMPLE_FULL_HTML),
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": None, "seal_rate_pct": 65.9, "max_streak": 4, "limit_up_count": 29, "limit_broken": 15},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_cls=lambda: [{"title": "央行开展中期借贷便利操作净投放资金", "source": "财联社", "published_at": "2025-06-13T10:00:00+08:00", "time": "10:00", "url": None, "raw": "流动性保持充裕"}],
        fetch_news_em=lambda: [],
        fetch_overseas_yfinance=lambda syms=None: (
            {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0, "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12", "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {"us10y_pct": 4.2, "us10y_bp": -1, "dxy": 104.0, "dxy_chg_pct": -0.1, "asof": "2025-06-13T04:00:00+08:00"}},
            {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "nikkei_session_date": "2025-06-13", "usdjpy": 156.0, "usdjpy_chg_pct": 0.1, "kospi": 2700.0, "kospi_chg_pct": 0.3, "kospi_session_date": "2025-06-13", "usdkrw": 1370.0, "asof": "2025-06-13T17:30:00+08:00"},
        ),
    )
    out = tmp_path / "out.json"
    code, data = run_fetch(
        issue_date=date(2025, 6, 13),
        edition="evening",
        cfg=cfg,
        cal=cal,
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out,
        log_dir=tmp_path / "logs",
        lock_dir=tmp_path / "locks",
        adapters=fake,
        backoff=(0.0,),
        sleep_fn=lambda _: None,
    )
    assert code == EXIT_OK
    assert data["meta"]["provenance"]["a_share.breadth"]["source"] == "legulegu.html"
    assert data["meta"]["provenance"]["a_share.breadth"]["status"] == "fallback"
    assert data["a_share"]["breadth"]["total_stocks"] == 5217
    assert data["a_share"]["sentiment"]["money_effect_pct"] == round(712 / 5217 * 100.0, 1)
    assert data["overview"]["sentiment"]["money_effect_pct"] == round(712 / 5217 * 100.0, 1)
