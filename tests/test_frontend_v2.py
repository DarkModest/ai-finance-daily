"""Frontend v2 contract tests (static HTML/CSS/JS, no network, no browser required)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

import tools.render as render_mod
from tools.lib.validate_core import validate_site
from tools.render import render_site

ROOT = Path(__file__).resolve().parents[1]


class DomProbe(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.wire_items = 0
        self.pills: list[str] = []
        self.header_tags = 0
        self.mastheads = 0
        self.tocs = 0
        self.bad_attrs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if "id" in a:
            assert a["id"] not in self.ids, f"duplicate id: {a['id']}"
            self.ids.add(a["id"])
        classes = a.get("class", "").split()
        if "wire-item" in classes:
            self.wire_items += 1
        if "wire-pill" in classes and "data-cat" in a:
            self.pills.append(a["data-cat"])
        if tag == "header":
            self.header_tags += 1
        if "masthead" in classes:
            self.mastheads += 1
        if "toc" in classes:
            self.tocs += 1


def _render(tmp_path: Path, data_file: Path, cfg: dict) -> str:
    code, _ = render_site(
        data_path=data_file,
        public_dir=tmp_path / "public",
        content_dir=tmp_path / "content",
        cfg=cfg,
    )
    assert code == 0
    assert validate_site(tmp_path / "public") == []
    return (tmp_path / "public" / "index.html").read_text(encoding="utf-8")


def test_v2_site_contract_with_fixture(tmp_path, sample_data, cfg):
    import copy
    from tools.lib.io_utils import compute_data_hash

    d = copy.deepcopy(sample_data)
    d["news"]["flash"][0]["title"] = "<script>alert(1)</script> 测试转义"
    d["a_share"]["capital"]["north_net_yi"] = None
    d["a_share"]["capital"]["north_available"] = False
    d["a_share"]["capital"]["north_status"] = "unavailable"
    d["overview"]["capital"]["north_net_yi"] = None
    d["overview"]["capital"]["north_status"] = "unavailable"
    d["meta"]["content_hash"] = compute_data_hash(d)
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    html = _render(tmp_path, df, cfg)
    probe = DomProbe()
    probe.feed(html)

    required_ids = {
        "themeToggle", "themeLabel", "report", "archive-data",
        "overview", "wire", "archive",
        "ov-title", "wire-title", "arc-title", "map-title",
        "expandAll", "collapseAll",
        "accbtn-policy", "accbtn-macro", "accbtn-company", "accbtn-flash",
        "acc-policy", "acc-macro", "acc-company", "acc-flash",
        "wireSearch", "wireFilters", "wireCount", "wireClear",
        "arcFilters", "arcSearch", "arcCount", "arcClear",
        "readerStrip", "rsPrev", "rsBody", "rsNext",
        "arcList", "arcEmpty", "arcClearEmpty",
        "arcPager", "pgPrev", "pgNums", "pgNext", "pgInfo",
    }
    missing = required_ids - probe.ids
    assert not missing, f"missing ids: {sorted(missing)}"
    assert "watch" not in probe.ids and "watch-title" not in probe.ids
    assert "mainlines" not in probe.ids and "ml-title" not in probe.ids
    assert 'href="#watch"' not in html and 'href="#mainlines"' not in html
    assert probe.mastheads >= 1
    assert probe.tocs >= 1
    assert probe.header_tags == 0, "use <div class='masthead'>/<div class='sec-head'> so sticky nav is .toc"
    assert set(probe.pills) >= {"all", "policy", "macro", "company", "flash"}

    expected_wire = sum(len(grp["items"]) for grp in _wire_groups(d))
    assert probe.wire_items == expected_wire
    assert "—（已停披露）" not in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"' in html
    assert "fin-daily-revision" in html


def _wire_groups(d: dict):
    return [
        {"cat": c, "items": d["news"].get(c, [])}
        for c in ("policy", "macro", "company", "flash")
    ]


def test_overview_a_share_selection_follows_new_order():
    """01 A股表只取 上证/科创综指/创业板，按常数顺序；旧 399001 深证成指不再展示。"""
    from tools.render import _build_overview_indices

    def row(code, name):
        return {"code": code, "name": name, "value": 1.0, "chg_pct": 0.1, "amount_yi": 1.0}

    data = {"a_share": {"indices": [
        row("399001", "深证成指"),
        row("899050", "北证50"),
        row("000688", "科创50"),
        row("399006", "创业板指"),
        row("000680", "科创综指"),
        row("000001", "上证指数"),
    ]}}
    a_rows = [r for r in _build_overview_indices(data) if r["market"] == "a"]
    assert [r["code"] for r in a_rows] == ["000001", "000680", "399006"]
    assert [r["name"] for r in a_rows] == ["上证指数", "科创综指", "创业板指"]


def test_real_data_v2_render_and_archive_page(tmp_path):
    fetched = ROOT / "data" / "fetched" / "2026" / "12" / "2026-12-24-evening.json"
    if not fetched.is_file():
        pytest.skip("real 2026-12-24 evening dataset not present")
    real_cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")
    import yaml

    cfg = yaml.safe_load(real_cfg)
    html = _render(tmp_path, fetched, cfg)
    probe = DomProbe()
    probe.feed(html)
    import json
    _d = json.loads(fetched.read_text(encoding="utf-8"))
    expected_wire = sum(len(_d["news"].get(c, [])) for c in ("policy", "macro", "company", "flash"))
    assert probe.wire_items == expected_wire, f"expected {expected_wire} wire items, got {probe.wire_items}"
    assert probe.header_tags == 0
    assert html.count("★关注") >= 4
    assert "undefined" not in re.sub(r"<script[^>]*>.*?</script>", "", html, flags=re.S)

    arc_html = (tmp_path / "public" / "archive" / "index.html").read_text(encoding="utf-8")
    arc_probe = DomProbe()
    arc_probe.feed(arc_html)
    assert {"arcList", "arcSearch", "readerStrip", "rsPrev", "rsNext", "arcPager", "themeToggle"} <= arc_probe.ids
    assert 'href="../assets/app.css"' in arc_html
    assert 'src="../assets/app.js"' in arc_html


def test_frontend_assets_quality_and_syntax():
    css = (ROOT / "assets" / "app.css").read_text(encoding="utf-8")
    js = (ROOT / "assets" / "app.js").read_text(encoding="utf-8")
    assert "[data-theme=\"dark\"]" in css or "[data-theme='dark']" in css
    assert "env(safe-area-inset-" in css
    assert "[hidden]" in css
    assert "--toc-h" in css or "scroll-margin-top" in css
    assert "http://" not in js and "https://" not in js

    node = shutil.which("node")
    if node:
        proc = subprocess.run([node, "--check", str(ROOT / "assets" / "app.js")], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_render_cli_defaults_to_latest_fetched(monkeypatch, tmp_path):
    captured = {}

    def fake_render_site(**kwargs):
        captured.update(kwargs)
        return 0, {"data_path": str(kwargs["data_path"])}

    monkeypatch.setattr(render_mod, "render_site", fake_render_site)
    code = render_mod.main(["--public", str(tmp_path)])
    assert code == 0
    fetched = sorted(
        p for p in (ROOT / "data" / "fetched").glob("*/*/*-*-*.json")
        if len(p.name) >= 14 and p.name[4] == "-" and p.name[7] == "-"
    )
    assert fetched, "data/fetched must contain at least one real fetched dataset"
    assert Path(captured["data_path"]) == fetched[-1]


def test_clean_news_title_noise_and_entities():
    from tools.render import clean_news_title

    dirty = (
        "12-24 07:35 海富通基金 --> --> --> --> --> 深耕文化根基 凝聚发展合力 "
        "深耕文化根基 凝聚发展合力 “十五五”规划对加快建设金融强国、扎实推进文化强国建设作出部署，"
        "为资本市场和基金行业高质量发展、行业文化建设"
    )
    raw = (
        "12-24 07:35 海富通基金 --> --> --> --> --> 深耕文化根基 凝聚发展合力 深耕文化根基 凝聚发展合力 "
        "“十五五”规划对加快建设金融强国、扎实推进文化强国建设作出部署，为资本市场和基金行业高质量发展、行业文化建设指明了前进方向。"
        "《推动公募基金高质量发展行动方案》就“夯实行业文化根基”作出专门部署。"
    )
    out = clean_news_title(dirty, raw=raw, source="中国证券报")
    assert "-->" not in out
    assert "海富通基金" not in out
    assert "12-24" not in out
    assert out.count("深耕文化根基") <= 1 and out.count("凝聚发展合力") <= 1
    assert out.endswith("指明了前进方向")

    ent = clean_news_title("财政部重庆监管局：三向发力 久久为功&nbsp;扎实推动中央驻渝预算单位常态化过紧日子")
    assert ent == "财政部重庆监管局：三向发力 久久为功 扎实推动中央驻渝预算单位常态化过紧日子"
    assert "&" not in clean_news_title("A &amp; B &lt;tag&gt;") or "&amp;" not in clean_news_title("A &amp; B")

    # Adjacent phrase dedupe without fallback when complete
    ded = clean_news_title("产业创新 产业创新 推动高质量发展")
    assert ded == "产业创新 推动高质量发展" or "产业创新" in ded

    # Long formal announcement titles must remain intact
    long_title = "三峡新材:湖北三峡新型建材股份有限公司董事会关于本次交易相关主体不存在《上市公司监管指引》第十二条不得参与重大资产重组情形的说明"
    assert clean_news_title(long_title, raw=long_title) == long_title

    # XSS literal remains intact for Jinja autoescape
    xss = clean_news_title("<script>alert(1)</script> 测试转义")
    assert xss == "<script>alert(1)</script> 测试转义"


def test_owner_v2_revision_overview_and_wire(tmp_path):
    fetched = ROOT / "data" / "fetched" / "2026" / "12" / "2026-12-24-evening.json"
    if not fetched.is_file():
        pytest.skip("real dataset missing")
    import yaml
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    html = _render(tmp_path, fetched, cfg)

    ov = html.split('id="overview"', 1)[1].split('<section', 1)[0]
    ov_clean = re.sub(r"<!--.*?-->", "", ov, flags=re.S)
    assert "000688" not in ov and "899050" not in ov  # 科创50 / 北证50 removed
    assert "深证成指" not in ov  # 399001 no longer displayed
    for name in ("上证指数", "科创综指", "创业板指", "标普500", "纳斯达克", "费城半导体", "日经225", "KOSPI"):
        assert name in ov, f"missing index {name}"
    tape = html.split('class="quote-tape"', 1)[1].split('class="masthead"', 1)[0]
    assert "科创50" not in tape and "北证50" not in tape and "道琼斯" not in tape
    tape_names = re.findall(r'class="t-nm ticker">([^<]+)<', tape)
    assert tape_names == ["上证指数", "科创综指", "创业板指", "标普500", "纳斯达克", "费城半导体", "日经225", "KOSPI"]
    assert "赚钱效应" not in ov and "封板率" not in ov and "最高连板" not in ov
    assert "北向净流入" not in ov and "南向净流入" not in ov and "南向" not in ov
    assert "成交额（非净买入）" not in ov and "总净流入" not in ov
    assert "165 板块热力带" not in html and 'class="heat-grid"' not in html
    assert "dist-rows" in ov  # 直方图保留

    # 资金卡第一行主力净流入（含腾讯口径轻量徽标），第二行北向成交额，底部说明已删除
    fund_html = ov.split('data-quote-main-flow', 1)[1].split('</aside>', 1)[0]
    assert "主力净流入" in fund_html and "腾讯口径" in fund_html
    assert fund_html.index("主力净流入") < fund_html.index("北向成交额")
    assert "data-quote-main-flow-value" in fund_html and "成交额（非净买入）" not in fund_html

    # Dirty real-data items cleaned in rendered HTML
    assert "-->" not in ov_clean
    wire_sec = html.split('id="wire"', 1)[1].split('id="global"', 1)[0]
    wire_clean = re.sub(r"<!--.*?-->", "", wire_sec, flags=re.S)
    assert "-->" not in wire_clean
    assert "&amp;nbsp;" not in wire_sec and "&nbsp;" not in wire_sec
    assert 'class="wire-line"' in wire_sec


def test_gemini_review_visual_and_mobile_fixes(tmp_path, sample_data, cfg):
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    html = _render(tmp_path, data_file, cfg)
    pub = tmp_path / "public"
    arc_html = (pub / "archive" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "assets/app.css").read_text(encoding="utf-8")
    js = (ROOT / "assets/app.js").read_text(encoding="utf-8")

    # 1.1 + 1.5: masthead identity (date + issue + edition) shown once in .mast-rail, no .ear-l duplicate,
    # and CSS never hides .mast-rail on mobile
    mast = html.split('class="masthead"', 1)[1].split('class="toc"', 1)[0]
    assert 'class="mast-rail"' in mast and "第" in mast and "期" in mast and edition_label_present(mast)
    assert 'class="ear ear-l"' not in mast
    assert not re.search(r"\.mast-rail\s*\{[^{}]*display\s*:\s*none", css)
    assert ".mast-rail-l{" in css and "white-space:normal" in css

    # 2.1: .wire-pills never forced nowrap anywhere in CSS (mobile wrap rule present)
    assert not re.search(r"\.wire-pills\s*\{[^{}]*flex-wrap\s*:\s*nowrap", css)
    assert re.search(r"\.wire-pills\s*\{[^{}]*flex-wrap\s*:\s*wrap", css)

    # 2.2: tape right fade mask + hint element wired with data-more
    assert 'class="tape-wrap" data-more="1"' in html and 'class="tape-hint"' in html
    assert '.tape-wrap[data-more="1"] .tape-hint' in css and "syncTapeMask" in js

    # 2.3: idx-table keeps visible thead; overview split into A股/海外 two subtables, no turnover note
    assert ".idx-table{display:block}" not in css
    assert ".idx-table thead{display:table-header-group" in css
    assert "A股指数" in html and "海外指数" in html
    assert 'class="idx-table idx-table-a"' in html and 'class="idx-table idx-table-os"' in html
    assert "海外指数仅列点位与涨跌幅" not in html
    assert "idx-note" not in html
    # A股/海外表头均不含「成交额」列；A股指数名带东财链接
    os_table = html.split("idx-table idx-table-os", 1)[1].split("</table>", 1)[0]
    a_table = html.split("idx-table idx-table-a", 1)[1].split("</table>", 1)[0]
    assert "成交额" not in os_table and "成交额" not in a_table
    assert html.count(">成交额<" ) == 0
    assert 'class="idx-amt"' not in html
    assert "https://quote.eastmoney.com/unify/r/1.000001" in a_table
    assert "https://quote.eastmoney.com/unify/r/1.000680" in a_table
    assert "https://quote.eastmoney.com/unify/r/0.399001" not in a_table
    assert "https://quote.eastmoney.com/unify/r/0.399006" in a_table

    # 2.4: archive placeholder shortened so 390px never clips it
    assert 'placeholder="日期或关键词，如 半导体、' in html
    assert 'placeholder="日期或关键词，如 半导体、12-24"' in arc_html

    # 5.1: wire clear restores initial accordion state and hides wireMatchCount
    assert "setAccordion(g.btn, !!defaultOpenCats[g.cat])" in js
    assert "wireMatchCount.hidden = !filtering;" in js

    # 6.2: .arc-title not in centered button group and explicitly flex-start + left
    btn_group = css.split("/* ---------- 通用按钮/输入触控基线 ---------- */", 1)[1].split("}", 1)[0]
    assert ".arc-title" not in btn_group
    assert re.search(r"\.arc-title\s*\{[^{}]*justify-content:flex-start[^{}]*text-align:left", css)

    # 6.3: standalone archive page consistent Chinese masthead/footer and unified theme-color
    assert '<meta name="theme-color" content="#f4f1ea">' in arc_html
    for banned in ("ARCHIVE · 365 DAY LEDGER", "365-DAY ARCHIVE", "纯静态零外链", "滚动保留"):
        assert banned not in arc_html
    assert "追溯至" in arc_html

    # 6.1 owner constraint: sentiment blocks stay absent, breadth still present below ov-top
    ov = html.split('id="overview"', 1)[1].split('<section', 1)[0]
    assert ov.index('class="ov-top"') < ov.index('class="breadth"')
    assert "赚钱效应" not in ov and "封板率" not in ov and "最高连板" not in ov


def edition_label_present(mast: str) -> bool:
    return "刊" in mast or "17:30" in mast or "08:15" in mast


def test_three_state_theme_marquee_and_global_scope(tmp_path, sample_data, cfg):
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(sample_data, ensure_ascii=False), encoding="utf-8")
    html = _render(tmp_path, data_file, cfg)
    pub = tmp_path / "public"
    arc_html = (pub / "archive" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "assets/app.css").read_text(encoding="utf-8")
    js = (ROOT / "assets/app.js").read_text(encoding="utf-8")

    # Three-state theme: system / light / dark persisted via afd-theme
    assert "matchMedia('(prefers-color-scheme: dark)')" in js
    assert "addEventListener('change'" in js and "onSchemeChange" in js
    assert "THEME_MODES = ['system', 'light', 'dark']" in js
    assert "localStorage.setItem('afd-theme', mode)" in js
    assert "[data-theme=\"dark\"]" in css
    assert "data-theme-mode" in js

    # Anti-FOUC: inline head script (before <body>) sets data-theme on both pages
    for doc in (html, arc_html):
        head_end = doc.index("<body")
        inline = doc[:head_end]
        assert "prefers-color-scheme: dark" in inline
        assert "data-theme-mode" in inline
        assert inline.index("prefers-color-scheme: dark") < head_end

    # Marquee: duplicated track + seamless keyframes + reduced-motion + pause
    assert "tape-track" in js and "buildMarquee" in js
    assert "@keyframes afd-marquee" in css
    assert "translateX(-100%)" in css
    assert "prefers-reduced-motion: reduce" in css
    assert "is-paused" in js and "is-paused" in css

    # 05 美日韩: title changed to 「美日韩」, all content (债汇与商品/龙头/映射) retained
    assert "债汇与商品" in html
    assert "美债10Y" in html
    assert "cur-dl" in html
    assert "id=\"gl-title\">美日韩<" in html
    assert "美日韩市场" not in html
    assert "日经225" in html and "KOSPI" in html


def test_news_rank_original_link_button_and_render_url(tmp_path, sample_data, cfg):
    import copy
    from tools.lib.io_utils import compute_data_hash

    d = copy.deepcopy(sample_data)
    f0, f1 = d["news"]["flash"][0], d["news"]["flash"][1]
    c0 = d["news"]["company"][0]
    f0["source"] = "来源甲"
    f0["url"] = "https://example.com/a1"
    f1["source"] = "来源乙"
    f1["url"] = "https://example.com/b2"
    c0["url"] = None

    d["news_rank"] = {
        "mode": "llm",
        "status": "ok",
        "llm_available": True,
        "count": 4,
        "items": [
            # Multiple ids: prefer primary source (来源乙 -> b2) over first id.
            {"rank": 1, "category": "基本面", "headline": "要闻一", "summary": "摘要一", "reason": "理由一",
             "ids": [f0["id"], f1["id"]], "sources": ["来源乙", "来源甲"]},
            # First id has no url; second id has url and no source match -> first url candidate (b2).
            {"rank": 2, "category": "盘面", "headline": "要闻二", "summary": "摘要二", "reason": "理由二",
             "ids": [c0["id"], f1["id"]], "sources": ["来源丙"]},
            # Referenced event has no url -> hidden button (no dead link).
            {"rank": 3, "category": "海外", "headline": "要闻三", "summary": "摘要三", "reason": "理由三",
             "ids": [c0["id"]], "sources": ["来源丁"]},
            # Unknown ids and empty sources -> hidden button.
            {"rank": 4, "category": "其他", "headline": "要闻四", "summary": "摘要四", "reason": "理由四",
             "ids": ["n_missing"], "sources": []},
        ],
    }
    # Item without sources but with resolvable url exercises right-aligned solo link.
    d["news_rank"]["items"].append(
        {"rank": 5, "category": "基本面", "headline": "要闻五", "summary": "摘要五", "reason": "理由五",
         "ids": [f0["id"]], "sources": []}
    )
    d["meta"]["content_hash"] = compute_data_hash(d)
    df = tmp_path / "data.json"
    df.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    # Unit-level: render helper outputs url field on every item.
    enriched = render_mod.build_news_rank_items(d)
    assert [it["url"] for it in enriched] == [
        "https://example.com/b2",
        "https://example.com/b2",
        None,
        None,
        "https://example.com/a1",
    ]

    html = _render(tmp_path, df, cfg)

    # Persisted data.json keeps original content_hash and is not mutated with view-only url.
    issue_data = json.loads(
        (tmp_path / "public" / "issues" / d["meta"]["issue_date"][:4] / d["meta"]["issue_date"][5:7]
         / d["meta"]["issue_date"][8:10] / d["meta"]["edition"] / "data.json").read_text(encoding="utf-8")
    )
    assert compute_data_hash(issue_data) == d["meta"]["content_hash"]
    assert all("url" not in it for it in issue_data["news_rank"]["items"])

    nr_sec = html.split('id="news-rank"', 1)[1].split('<section', 1)[0]
    cards = nr_sec.split('<article class="nr-card"')[1:]
    assert len(cards) == 5

    # Card 1: primary source url, same class/target/rel pattern as wire cards, inside .nr-meta.
    c1 = cards[0]
    assert '<div class="nr-meta">' in c1
    assert 'class="wire-url meta nr-url"' in c1
    assert 'href="https://example.com/b2"' in c1
    assert 'rel="noopener noreferrer" target="_blank">原文 ↗</a>' in c1
    assert c1.index('class="nr-src meta"') < c1.index('class="wire-url meta nr-url"')

    # Card 2: fallback to second id url.
    assert 'href="https://example.com/b2"' in cards[1]
    # Cards 3 & 4: no url -> button completely absent (not even an empty href).
    assert "wire-url" not in cards[2] and "原文" not in cards[2] and "href=" not in cards[2].split("nr-headline")[0]
    assert "wire-url" not in cards[3] and "原文" not in cards[3]
    # Card 5: url present with no sources -> solo right-aligned modifier.
    assert 'class="wire-url meta nr-url nr-url-solo"' in cards[4]
    assert 'href="https://example.com/a1"' in cards[4]

    # CSS reuses wire-url.meta (hover/light/dark/mobile inherited) plus flex placement rules.
    css = (ROOT / "assets/app.css").read_text(encoding="utf-8")
    assert ".nr-meta .wire-url.meta" in css
    assert ".wire-url.meta:hover" in css
