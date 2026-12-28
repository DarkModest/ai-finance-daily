"""全离线单测：全市场主力净流入 + 北向资金多源降级链（tools/sources/adapters.py）。

不联网：push2 / datacenter 的 HTTP 全部用假响应替换，akshare 汇总用假 DataFrame 替换。
覆盖：
  1. push2 daykline 解析 f52/f57，且标注来源；
  2. push2 被限流时降级到 akshare 兜底；
  3. 主力全失败但北向成交额可用时不报错、主力保持 None、北向净买入保持 unavailable；
  4. 全部来源失败 -> EmptyDataError；
  5. 北向成交额（RPT_MUTUAL_DEAL_HISTORY, MUTUAL_TYPE=005, 百万元）解析；
  6. 北向净买入=0 视为未披露，不补 0、不置 ok。
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from tools.sources import adapters as A
from tools.lib.fetch_policy import EmptyDataError


class _FakeResp:
    def __init__(self, obj):
        self._payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_hsgt(**over):
    base = {
        "south_net_yi": None,
        "north_net_yi": None,
        "north_available": False,
        "north_status": "unavailable",
        "north_reason": "北向净买入停披露",
    }
    base.update(over)
    return base


# --------------------------------------------------------------------------- #
# 1. push2 解析
# --------------------------------------------------------------------------- #
def test_push2_parse_main_net(monkeypatch):
    payload = {
        "data": {
            "klines": [
                "2026-12-24,-5051234567.0,1,2,3,4,-2.35,0,0,0,0,3500,0.5,10800,0.47",
            ]
        }
    }
    monkeypatch.setattr(A.urllib.request, "urlopen", lambda url, timeout=0: _FakeResp(payload))
    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: None)
    monkeypatch.setattr(A, "_hsgt_summary", lambda: _fake_hsgt(south_net_yi=6.6))
    monkeypatch.setattr(
        A, "_north_turnover",
        lambda: {"north_turnover_yi": 1249.1, "north_turnover_source": "t", "north_turnover_date": "2026-12-24"},
    )

    out = A.fetch_fund_flow_akshare()

    assert out["main_net_yi"] == -50.5           # -5051234567 元 -> -50.5 亿
    assert out["main_net_pct"] == -2.35          # f57 主力净占比
    assert out["main_net_date"] == "2026-12-24"
    assert out["main_source"] == "eastmoney.push2his.fflow"
    assert out["main_net_source"] == "eastmoney"
    assert out["main_degrade_chain"][0]["status"] == "empty"
    assert out["main_degrade_chain"][1]["status"] == "ok"
    # 北向净买入停披露 -> 保持 None/unavailable，成交额另存；资金卡不放南向
    assert out["south_net_yi"] is None
    assert out["north_net_yi"] is None
    assert out["north_status"] == "unavailable"
    assert out["north_turnover_yi"] == 1249.1


# --------------------------------------------------------------------------- #
# 2. push2 限流 -> akshare 兜底
# --------------------------------------------------------------------------- #
def test_push2_blocked_falls_back_to_akshare(monkeypatch):
    def blocked():
        raise A.Push2RateLimited("push2 断开连接")

    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: None)
    monkeypatch.setattr(A, "_main_flow_push2", blocked)
    monkeypatch.setattr(
        A, "_main_flow_akshare",
        lambda: {"main_net_yi": -123.4, "main_net_pct": -1.1, "main_net_date": "2026-12-24"},
    )
    monkeypatch.setattr(A, "_hsgt_summary", lambda: _fake_hsgt())
    monkeypatch.setattr(A, "_north_turnover", lambda: None)

    out = A.fetch_fund_flow_akshare()

    assert out["main_net_yi"] == -123.4
    assert out["main_source"] == "akshare.stock_fund_flow_market_em"
    assert [c["status"] for c in out["main_degrade_chain"]] == ["empty", "blocked", "ok"]


# --------------------------------------------------------------------------- #
# 3. 主力全失败、北向成交额可用 -> 不抛错，主力 None，北向净买入 unavailable
# --------------------------------------------------------------------------- #
def test_main_all_fail_but_north_turnover_ok(monkeypatch):
    def blocked():
        raise A.Push2RateLimited("push2 断开连接")

    def err():
        raise RuntimeError("akshare boom")

    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: None)
    monkeypatch.setattr(A, "_main_flow_push2", blocked)
    monkeypatch.setattr(A, "_main_flow_akshare", err)
    monkeypatch.setattr(A, "_main_flow_efinance", lambda: None)
    monkeypatch.setattr(A, "_hsgt_summary", lambda: _fake_hsgt())
    monkeypatch.setattr(
        A, "_north_turnover",
        lambda: {"north_turnover_yi": 1249.1, "north_turnover_source": "t", "north_turnover_date": "2026-12-24"},
    )

    out = A.fetch_fund_flow_akshare()

    assert out["main_net_yi"] is None
    assert out["main_source"] is None
    assert out["north_net_yi"] is None
    assert out["north_status"] == "unavailable"
    assert out["north_reason"]  # 写明原因
    assert out["north_turnover_yi"] == 1249.1
    statuses = [c["status"] for c in out["main_degrade_chain"]]
    assert statuses == ["empty", "blocked", "error", "empty"]


# --------------------------------------------------------------------------- #
# 4. 全部来源失败 -> EmptyDataError
# --------------------------------------------------------------------------- #
def test_all_sources_fail_raises(monkeypatch):
    def blocked():
        raise A.Push2RateLimited("push2 断开连接")

    monkeypatch.setattr(A, "_main_flow_tencent_snapshot", lambda: None)
    monkeypatch.setattr(A, "_main_flow_push2", blocked)
    monkeypatch.setattr(A, "_main_flow_akshare", lambda: None)
    monkeypatch.setattr(A, "_main_flow_efinance", lambda: None)
    monkeypatch.setattr(A, "_hsgt_summary", lambda: {"south_net_yi": None, "north_net_yi": None,
                                                       "north_available": False, "north_status": "unavailable",
                                                       "north_reason": "x"})
    monkeypatch.setattr(A, "_north_turnover", lambda: None)

    with pytest.raises(EmptyDataError):
        A.fetch_fund_flow_akshare()


# --------------------------------------------------------------------------- #
# 5. 北向成交额解析（百万元 -> 亿元）
# --------------------------------------------------------------------------- #
def test_north_turnover_parse(monkeypatch):
    payload = {
        "result": {
            "data": [
                {"TRADE_DATE": "2026-12-24 00:00:00", "MUTUAL_TYPE": "001", "DEAL_AMT": 59763.24},
                {"TRADE_DATE": "2026-12-24 00:00:00", "MUTUAL_TYPE": "003", "DEAL_AMT": 65149.46},
                {"TRADE_DATE": "2026-12-24 00:00:00", "MUTUAL_TYPE": "005", "DEAL_AMT": 124912.7},
            ]
        }
    }
    monkeypatch.setattr(A.urllib.request, "urlopen", lambda url, timeout=0: _FakeResp(payload))

    nt = A._north_turnover()

    assert nt is not None
    assert nt["north_turnover_yi"] == 1249.1  # 124912.7 百万元 = 1249.127 亿
    assert nt["north_turnover_date"] == "2026-12-24"


# --------------------------------------------------------------------------- #
# 6. 北向净买入 = 0 视为未披露，不补 0
# --------------------------------------------------------------------------- #
def test_north_zero_treated_unavailable(monkeypatch):
    df = pd.DataFrame(
        [
            {"交易日": "2026-12-24", "类型": "沪股通", "板块": "沪股通", "资金方向": "北向", "成交净买额": 0.0},
            {"交易日": "2026-12-24", "类型": "深股通", "板块": "深股通", "资金方向": "北向", "成交净买额": 0.0},
            {"交易日": "2026-12-24", "类型": "港股通(沪)", "板块": "港股通(沪)", "资金方向": "南向", "成交净买额": 8.927337},
        ]
    )
    monkeypatch.setattr("akshare.stock_hsgt_fund_flow_summary_em", lambda: df)

    res = A._hsgt_summary()

    assert res["north_net_yi"] is None
    assert res["north_status"] == "unavailable"
    assert res["north_available"] is False
    assert res["north_reason"]
    assert res["south_net_yi"] == 8.9
