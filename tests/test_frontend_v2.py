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
        "overview", "watch", "mainlines", "wire", "archive",
        "ov-title", "watch-title", "ml-title", "wire-title", "arc-title", "map-title",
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
    assert probe.mastheads >= 1
    assert probe.tocs >= 1
    assert probe.header_tags == 0, "use <div class='masthead'>/<div class='sec-head'> so sticky nav is .toc"
    assert set(probe.pills) >= {"all", "policy", "macro", "company", "flash"}

    expected_wire = sum(len(grp["items"]) for grp in _wire_groups(d))
    assert probe.wire_items == expected_wire
    assert "—（已停披露）" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"' in html
    assert "fin-daily-revision" in html


def _wire_groups(d: dict):
    return [
        {"cat": c, "items": d["news"].get(c, [])}
        for c in ("policy", "macro", "company", "flash")
    ]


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
    assert probe.wire_items == 1516, f"expected 1516 wire items, got {probe.wire_items}"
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
