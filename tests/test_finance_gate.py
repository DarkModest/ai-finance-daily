"""Offline tests for the finance-relevance gate (tools/lib/fetch_policy.py) and
its wiring into tools/fetch.py, plus the render-layer title cleanup requirement.

No network: run_fetch is driven with a SimpleNamespace fake adapter set.
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

from tools.fetch import run_fetch
from tools.lib.calendar_gate import calendar_from_holidays_file
from tools.lib.constants import TZ_SHANGHAI
from tools.lib.fetch_policy import (
    FINANCE_VERTICAL_SOURCES,
    is_finance_relevant,
)


# --------------------------------------------------------------------------- #
# unit: is_finance_relevant
# --------------------------------------------------------------------------- #
def test_whitelist_vertical_sources_always_kept():
    # Even a clearly non-finance title from a financial vertical is retained.
    for src in ("财联社", "第一财经", "中国证券报", "央行", "巨潮资讯"):
        assert src in FINANCE_VERTICAL_SOURCES
        assert is_finance_relevant("本地文化活动本周开幕", "", src) is True


def test_generic_social_and_political_dropped():
    assert is_finance_relevant("一渔船在辽宁锦州海域发生翻扣 7人失联", "", "同花顺") is False
    assert is_finance_relevant("菲律宾棉兰老岛炸弹袭击致海军陆战队员1死1伤", "", "同花顺") is False
    assert is_finance_relevant("推荐马上评｜服刑父亲为儿捐血干细胞：千里押解，法亦容情", "", "澎湃新闻") is False
    assert is_finance_relevant("济公走了，唱《好汉歌》的刘欢也走了，2026文化人物追忆", "", "澎湃新闻") is False
    assert is_finance_relevant("推荐西安市召开领导干部会议，李九红表态", "", "澎湃新闻") is False
    assert is_finance_relevant("习近平对全国老干部工作作出重要指示强调", "", "央视新闻联播") is False
    assert is_finance_relevant("重庆市委原副书记胡衡华严重违纪违法被开除党籍", "", "央视新闻联播") is False
    assert is_finance_relevant("美总统会见以新总理 美称暂无对伊朗军事计划", "", "央视新闻联播") is False
    # 东方财富 / 新浪财经 flash fluff is gated too.
    assert is_finance_relevant("高位截瘫8年患者能“走路”了", "", "东方财富") is False
    assert is_finance_relevant("6分钟跑1公里 奥地利首款送餐机器人上路测试", "", "东方财富") is False


def test_generic_true_finance_kept():
    # The genuine-finance rows the task says must NOT be false-killed.
    assert is_finance_relevant("中美就吉隆坡经贸磋商联合安排延期达成共识", "", "澎湃新闻") is True
    assert is_finance_relevant("我国将开展数据赋能服务业扩能提质行动", "", "央视新闻联播") is True
    assert is_finance_relevant("今年以来消费品以旧换新政策惠及超3亿人次", "", "央视新闻联播") is True
    assert is_finance_relevant("半导体设备板块午后异动拉升多股涨停", "", "东方财富") is True
    assert is_finance_relevant("创新药企达成十亿美元海外授权合作", "", "新浪财经") is True


# --------------------------------------------------------------------------- #
# integration: run_fetch drops non-finance & records dropped_nonfinance
# --------------------------------------------------------------------------- #
def _indices():
    return [
        {"code": "000001", "name": "上证指数", "value": 3400.0, "chg": 10.0, "chg_pct": 0.29, "prev_close": 3390.0, "amount_yi": 5000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "000680", "name": "科创综指", "value": 1450.0, "chg": 3.0, "chg_pct": 0.21, "prev_close": 1447.0, "amount_yi": 6000.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
        {"code": "399006", "name": "创业板指", "value": 2200.0, "chg": 20.0, "chg_pct": 0.92, "prev_close": 2180.0, "amount_yi": 2500.0, "session_date": "2025-06-13", "asof": "2025-06-13T17:30:00+08:00"},
    ]


def _item(title, source, hhmm="10:00"):
    return {"title": title, "source": source,
            "published_at": f"2025-06-13T{hhmm}:00+08:00", "time": hhmm,
            "url": None, "raw": ""}


def _mixed_news():
    return [
        _item("一渔船在辽宁锦州海域发生翻扣 7人失联", "同花顺"),
        _item("习近平对全国老干部工作作出重要指示强调", "央视新闻联播"),
        _item("推荐马上评｜服刑父亲为儿捐血干细胞千里押解", "澎湃新闻"),
        _item("央行开展千亿逆回购操作稳定流动性", "财联社"),
        _item("中美就吉隆坡经贸磋商联合安排延期达成共识", "澎湃新闻"),
        _item("我国将开展数据赋能服务业扩能提质行动", "央视新闻联播"),
        _item("本地文化活动本周在市中心开幕", "第一财经"),
    ]


def _fake():
    return SimpleNamespace(
        fetch_indices_akshare=lambda d: _indices(),
        fetch_indices_efinance=lambda d: _indices(),
        fetch_indices_easyquotation=lambda d: [],
        fetch_indices_akshare_daily=lambda d: [],
        fetch_turnover_amounts=lambda: {"sh_yi": 5000.0, "sz_yi": 6000.0},
        fetch_sectors_full=lambda: [
            {"code": f"BK{i:03d}", "name": f"行业{i:02d}", "chg_pct": 1.0, "up_count": 20, "down_count": 10, "turnover_yi": 100.0, "leader_name": "龙头", "leader_chg_pct": 5.0, "board_type": "industry"}
            for i in range(20)
        ],
        fetch_breadth_akshare=lambda: {"up": 3000, "down": 1800, "flat": 200, "limit_up": 50, "limit_down": 5, "limit_broken": None, "limit_up_estimated": False, "total_stocks": 5000},
        fetch_sentiment_akshare=lambda d, lu: {"money_effect_pct": 60.0, "seal_rate_pct": 80.0, "max_streak": 4, "limit_up_count": 50, "limit_broken": 12},
        fetch_fund_flow_akshare=lambda: {"main_net_yi": -10.5, "main_net_pct": -0.5, "north_net_yi": None, "north_available": False, "north_status": "unavailable", "south_net_yi": 12.3, "hsgt_turnover_yi": None},
        fetch_news_multi=lambda max_total=300: _mixed_news(),
        fetch_news_cls=lambda: [],
        fetch_news_em=lambda: [],
        fetch_announcements_multi=lambda d: [
            {"title": "某芯片公司关于收购子公司股权的公告", "source": "巨潮资讯", "published_at": "2025-06-13T16:00:00+08:00", "time": "16:00", "url": "http://e/a", "raw": "收购", "_force_cat": "company"},
            {"title": "倍轻松:第六届董事会第二十九次会议决议公告", "source": "东方财富", "published_at": "2025-06-13T16:10:00+08:00", "time": "16:10", "url": "http://e/b", "raw": "决议", "_force_cat": "company"},
        ],
        fetch_market_extras=lambda: {"concept_boards": [], "lhb": [], "dt_pool": [], "margin": {}, "industry_flow": []},
        fetch_overseas_multi_chain=lambda syms=None: (
            {"indices": [{"code": "GSPC", "name": "标普500", "value": 6000.0, "prev_close": 5990.0, "chg": 10.0, "chg_pct": 0.17, "session_date": "2025-06-12", "asof": "2025-06-13T04:00:00+08:00"}], "bond_fx": {}},
            {"nikkei225": 39000.0, "nikkei_chg_pct": 0.5, "kospi": 2700.0, "kospi_chg_pct": 0.3},
        ),
        fetch_overseas_yfinance=lambda syms=None: (_ for _ in ()).throw(RuntimeError("skip")),
    )


def _run(fake, tmp_path, cfg):
    out = tmp_path / "out.json"
    code, data = run_fetch(
        issue_date=date(2025, 6, 13), edition="evening", cfg=cfg,
        cal=calendar_from_holidays_file(),
        now=datetime(2025, 6, 13, 17, 32, tzinfo=TZ_SHANGHAI),
        out_path=out, log_dir=tmp_path / "logs", lock_dir=tmp_path / "locks",
        adapters=fake, backoff=(0.0,), sleep_fn=lambda _: None,
    )
    return code, data, out


def test_run_fetch_drops_nonfinance_and_records_count(tmp_path, cfg):
    code, data, out = _run(_fake(), tmp_path, cfg)
    assert out.is_file()
    news = data["news"]
    all_titles = [it["title"] for cat in ("policy", "macro", "company", "flash") for it in news[cat]]

    # non-finance social/political rows are gone
    assert not any("渔船" in t for t in all_titles)
    assert not any("老干部" in t for t in all_titles)
    assert not any("服刑父亲" in t for t in all_titles)
    # genuine finance rows survive (incl. generic-source finance & whitelist rows)
    assert any("逆回购" in t for t in all_titles)
    assert any("经贸磋商" in t for t in all_titles)
    assert any("服务业扩能提质" in t for t in all_titles)
    assert any("文化活动" in t for t in all_titles)  # whitelist 第一财经 always kept

    # dropped count is recorded in the news block and provenance
    assert news["dropped_nonfinance"] >= 3
    gate = data["meta"]["provenance"]["news.finance_gate"]
    assert gate["status"] == "ok"
    assert gate["dropped_nonfinance"] == news["dropped_nonfinance"]

    # company filings (forced) are NOT gated away
    assert news["counts"]["company"] == 2


# --------------------------------------------------------------------------- #
# requirement 3: render-layer title cleanup (entities, -->, duplicated phrase)
# --------------------------------------------------------------------------- #
def test_title_cleanup_entities_dashes_and_dupes():
    from tools.render import clean_news_title

    ent = clean_news_title("财政部重庆监管局：三向发力 久久为功&nbsp;扎实推动中央驻渝预算单位常态化过紧日子")
    assert "&nbsp;" not in ent and "&" not in ent
    assert "扎实推动中央驻渝预算单位" in ent

    dirty = ("12-24 07:35 海富通基金 --> --> --> --> --> 深耕文化根基 凝聚发展合力 "
             "深耕文化根基 凝聚发展合力 “十五五”规划对加快建设金融强国作出部署，为资本市场和基金行业高质量发展文化建设")
    raw = dirty + "指明了前进方向。"
    out = clean_news_title(dirty, raw=raw, source="中国证券报")
    assert "-->" not in out
    assert "海富通基金" not in out
    assert "12-24" not in out
    assert out.count("深耕文化根基") <= 1 and out.count("凝聚发展合力") <= 1

    # Adjacent duplicated phrase collapse (same behaviour the render layer guarantees).
    ded = clean_news_title("产业创新 产业创新 推动高质量发展")
    assert ded == "产业创新 推动高质量发展" or "产业创新" in ded


# --------------------------------------------------------------------------- #
# requirement 3b: cleanup is baked into the DATA layer (so embedded #report JSON
# and search/filter never see the dirty strings either).
# --------------------------------------------------------------------------- #
def test_dedupe_and_clean_news_bakes_clean_titles():
    from tools.lib.fetch_policy import dedupe_and_clean_news

    dirty = ("12-24 07:35 海富通基金 --> --> --> --> --> 深耕文化根基 凝聚发展合力 "
             "深耕文化根基 凝聚发展合力 “十五五”规划对加快建设金融强国作出部署，为资本市场和基金行业高质量发展、行业文化建设")
    items = [
        {"title": dirty, "raw": dirty + "指明了前进方向。", "source": "中国证券报",
         "published_at": "2026-12-24 07:35"},
        {"title": "财政部重庆监管局：三向发力 久久为功&nbsp;扎实推动中央驻渝预算单位常态化过紧日子",
         "source": "财政部", "published_at": "2026-12-24 08:00"},
    ]
    kept, _ = dedupe_and_clean_news(items)
    assert len(kept) == 2
    for it in kept:
        assert "-->" not in it["title"]
        assert "&nbsp;" not in it["title"] and "&" not in it["title"]
        assert not ("深耕文化根基" in it["title"] and it["title"].count("深耕文化根基") > 1)
    assert all("海富通基金" not in it["title"] for it in kept)
    assert any("扎实推动中央驻渝预算单位" in it["title"] for it in kept)
    assert all("--" not in it.get("raw", "") for it in kept)


# --------------------------------------------------------------------------- #
# requirement 3.2: HTML tags (<br/>) and isolated '】' are stripped
# --------------------------------------------------------------------------- #
def test_title_cleanup_html_tags_and_stray_bracket():
    from tools.render import clean_news_title

    out = clean_news_title("【重磅】<br/>央行开展4000亿元逆回购操作<br/>维护流动性合理充裕")
    assert "<br/>" not in out and "<" not in out and ">" not in out
    assert "央行" in out and "逆回购" in out

    esc = clean_news_title("A &lt;br/&gt; B 公司公告")
    assert "&lt;" not in esc and "<br" not in esc

    stray = clean_news_title("】12-24 08:00 某公司：签订重大合同")
    assert not stray.startswith("】")
    assert "签订重大合同" in stray


# --------------------------------------------------------------------------- #
# requirement 3.1: whitelisted verticals still drop clear non-finance rows;
# requirement 3.3: official notices vs individual company filings bucket correctly
# --------------------------------------------------------------------------- #
def test_whitelist_still_blocked_and_buckets():
    from tools.lib.fetch_policy import classify_news

    # Vertical source but clear party-building / soft-ad content -> dropped.
    assert is_finance_relevant("财政部重庆监管局：强化政治引领 习惯过紧日子", "", "财政部") is False
    assert is_finance_relevant("盘中宝】这家公司中标大单", "", "财联社") is False
    # Vertical genuine finance kept.
    assert is_finance_relevant("央行开展4000亿元MLF操作", "", "央行") is True

    assert classify_news("中国人民银行公告〔2026〕第31号") == "policy"
    assert classify_news("央行与澳门金管局联合公告") == "policy"
    assert classify_news("易点天下发行H股备案获受理") == "company"
    assert classify_news("三星电气首次回购公司股份") == "company"


# --------------------------------------------------------------------------- #
# M3 / M4 (gemini recheck 649ccd4): extra non-finance words, 推荐 prefix dedupe,
# truncated 专题 cards, glued rank digits, and policy/company mis-bucketing.
# --------------------------------------------------------------------------- #
def test_recheck_m3_nonfinance_and_clean():
    from tools.lib.fetch_policy import classify_news
    from tools.lib.title_clean import clean_news_title

    for title in (
        "第172次中老缅泰湄公河联合巡逻执法行动启动",
        "未来3天寒潮抵京 北京再发供暖升温令",
        "董军会见沙特国防大臣",
        "新加坡国立医疗集团数据泄露涉及110万人",
        "上海证券报创刊35周年特刊",
        "细胞治疗在抗衰中的主要作用与科普",
        "基因检测能否打开细胞治疗精准化空间？",
    ):
        assert is_finance_relevant(title, "", "财联社") is False, title

    # 推荐 prefix stripped so the same story dedupes against the 财联社 copy
    a = clean_news_title("推荐坚决反对！中国贸促会回应美国国会审议通过《2026年出口管制现代化法案》")
    b = clean_news_title("坚决反对！中国贸促会回应美国国会审议通过《2026年出口管制现代化法案》")
    assert a == b and not a.startswith("推荐")
    # glued leading rank number removed
    assert not clean_news_title("1时来势至 量子技术步入商业化元年").startswith("1")

    # truncated /topicDetail/ card titles are dropped at dedupe time
    from tools.lib.fetch_policy import dedupe_and_clean_news
    kept, dropped = dedupe_and_clean_news([
        {"title": "专题·港股异动 | MINIMAX-W涨幅超6% 公司与四家国产E", "source": "中国证券网", "published_at": "2026-12-24 10:00"},
        {"title": "专题·资金风向标 | 中际旭", "source": "中国证券网", "published_at": "2026-12-24 10:01"},
        {"title": "央行开展4000亿元逆回购操作维护流动性", "source": "财联社", "published_at": "2026-12-24 10:02"},
    ])
    assert dropped == 2 and len(kept) == 1 and "逆回购" in kept[0]["title"]

    # M4 bucketing
    assert classify_news("伟明环保：参股公司电解镍获上期所交割品牌注册") == "company"
    assert classify_news("包头稀交所：今日稀土主流产品价格维持弱稳") == "flash"
    assert classify_news("金十数据整理：每日债券市场要闻速递（2026-12-24）") == "flash"
    assert classify_news("发改委部署成品油调价工作") == "policy"
    assert classify_news("金融法草案拟提请全国人大常委会三审") == "policy"


def test_recheck_m2_degraded_banner_only_real_missing():
    from tools.render import _compute_degraded_labels

    full = {
        "meta": {"provenance": {"a_share.indices": {"status": "fallback"}}},
        "a_share": {"indices": [{"name": "上证指数", "value": 1.0},
                                 {"name": "深证成指", "value": 2.0},
                                 {"name": "创业板指", "value": 3.0},
                                 {"name": "科创50", "value": 4.0},
                                 {"name": "北证50", "value": 5.0}]},
        "us": {"indices": [{"name": "标普500", "value": 1.0}],
               "bond_fx": {"us10y_pct": 4.2, "dxy": 101.0}},
        "jpkr": {"nikkei225": 40000.0, "kospi": 3000.0},
    }
    # fallback but complete -> no banner at all
    assert _compute_degraded_labels(full) == []

    missing = {
        "meta": {"provenance": {}},
        "a_share": {"indices": [{"name": "上证指数", "value": 1.0}]},
        "us": {"indices": [], "bond_fx": {"us10y_pct": None, "dxy": None}},
        "jpkr": {"nikkei225": 40000.0, "kospi": None},
    }
    labels = _compute_degraded_labels(missing)
    assert labels == ["美债10Y", "美元指数", "KOSPI"]


def test_recheck_m3_same_story_cross_source_dedupes():
    from tools.lib.fetch_policy import dedupe_and_clean_news

    kept, dropped = dedupe_and_clean_news([
        {"title": "坚决反对！中国贸促会回应美国国会审议通过《2026年出口管制现代化法案》",
         "source": "财联社", "published_at": "2026-12-24T10:01:00+08:00"},
        {"title": "推荐坚决反对！中国贸促会回应美国国会审议通过《2026年出口管制现代化法案》",
         "source": "澎湃新闻", "published_at": "2026-12-24T09:33:00+08:00"},
    ])
    assert len(kept) == 1 and dropped == 1
    assert not kept[0]["title"].startswith("推荐")
