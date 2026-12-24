"""Stage-0 upstream fixes: official-title prefixes and the 券商 alias precision."""
from __future__ import annotations

from tools.lib.fetch_policy import classify_news, match_watchlist_tags


def test_exchange_and_regulator_titles_classified_as_policy():
    titles = [
        "上交所：关于某某公司股票停牌的公告",
        "深交所：关于对某某公司予以纪律处分的决定",
        "北交所：关于优化新股发行承销机制的通知",
        "医保局：关于2026年医保药品目录调整的公告",
        "全国社保基金：关于增加股票投资比例的通知",
    ]
    for t in titles:
        assert classify_news(t) == "policy", t


def test_bare_securities_does_not_tag_brokerage_watchlist():
    cfg = {
        "sectors": ["券商"],
        "alias": {"券商": ["证券公司", "证券股份", "券商", "两融", "经纪", "投行"]},
    }
    # A brokerage sponsorship/custody filing that merely contains "证券" must NOT
    # be tagged as a brokerage watchlist hit.
    assert match_watchlist_tags("某某股份有限公司首次公开发行股票并上市保荐书", cfg) == []
    # Real brokerage keywords still tag.
    assert "券商" in match_watchlist_tags("两融余额环比回升，经纪业务回暖", cfg)
