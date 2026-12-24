from __future__ import annotations

import copy

from tools.lib.validate_core import validate_data, validate_report, validate_site
from tools.render import build_report_from_data


def test_fixture_data_and_report_pass(sample_data, cfg):
    assert validate_data(sample_data) == []
    report = build_report_from_data(sample_data, cfg)
    assert validate_report(report, sample_data) == []


def test_data_validator_catches_zero_north_future_time_negative_amount(sample_data):
    bad1 = copy.deepcopy(sample_data)
    bad1["a_share"]["capital"]["north_status"] = "unavailable"
    bad1["a_share"]["capital"]["north_net_yi"] = 0.0
    assert any("A7" in e for e in validate_data(bad1))

    bad2 = copy.deepcopy(sample_data)
    bad2["a_share"]["indices"][0]["amount_yi"] = -5.0
    assert any("A2" in e for e in validate_data(bad2))

    bad3 = copy.deepcopy(sample_data)
    bad3["meta"]["generated_at"] = "2099-01-01T00:00:00+08:00"
    assert any("A9" in e for e in validate_data(bad3))


def test_report_validator_catches_banned_words_invented_news_bad_disclaimer_and_numeric(sample_data, cfg):
    base = build_report_from_data(sample_data, cfg)

    # Banned wording
    w = copy.deepcopy(base)
    w["meta"]["dek"] = "值得关注的是两市成交额放大"
    assert any("B_wording" in e for e in validate_report(w, sample_data))

    # Invented news
    inv = copy.deepcopy(base)
    for b in inv["blocks"]:
        if b["type"] == "news_group" and b["category"] == "policy":
            b["items"].append({"id": "n_fake", "title": "虚构新闻", "source": "匿名", "time": "10:00"})
    assert any("B6" in e for e in validate_report(inv, sample_data))

    # Missing disclaimer
    disc = copy.deepcopy(base)
    disc["meta"]["disclaimer"] = "没有合规声明的文本测试长度足够"
    assert any("B9" in e for e in validate_report(disc, sample_data))

    # Numeric mismatch
    num = copy.deepcopy(base)
    num["blocks"][0]["cells"][0]["display"] = "9999.99"
    assert any("B5" in e for e in validate_report(num, sample_data))


def test_site_validator_catches_external_script_and_undefined(tmp_path):
    (tmp_path / ".nojekyll").write_text("", encoding="utf-8")
    (tmp_path / "index.html").write_text(
        '<html><head><script src="https://evil.example/x.js"></script></head>'
        '<body>undefined<script type="application/json" id="report">{"blocks":[]}</script></body></html>',
        encoding="utf-8",
    )
    errs = validate_site(tmp_path)
    assert any("external <script" in e for e in errs)
    assert any("undefined" in e for e in errs)
