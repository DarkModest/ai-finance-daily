from __future__ import annotations

import copy
import json
from datetime import date, timedelta

from tools.build_archive_index import build_archive_index, prune_archive
from tools.lib.io_utils import compute_data_hash
from tools.lib.validate_core import validate_site
from tools.render import render_site


def test_render_deterministic_and_autoescape_and_null_safe(tmp_path, sample_data, cfg):
    # Inject XSS payload into news title and set north_net_yi to null
    d = copy.deepcopy(sample_data)
    d["news"]["flash"][0]["title"] = "<script>alert(1)</script> 测试转义"
    d["a_share"]["capital"]["north_net_yi"] = None
    d["a_share"]["capital"]["north_available"] = False
    d["a_share"]["capital"]["north_status"] = "unavailable"
    d["overview"]["capital"]["north_net_yi"] = None
    d["overview"]["capital"]["north_status"] = "unavailable"
    d["meta"]["data_status"] = "partial"
    d["meta"]["content_hash"] = compute_data_hash(d)

    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    pub1 = tmp_path / "pub1"
    pub2 = tmp_path / "pub2"
    c1, _ = render_site(data_path=data_file, public_dir=pub1, content_dir=tmp_path / "c1", cfg=cfg)
    c2, _ = render_site(data_path=data_file, public_dir=pub2, content_dir=tmp_path / "c2", cfg=cfg)
    assert c1 == 0 and c2 == 0
    assert validate_site(pub1) == []

    html1 = (pub1 / "index.html").read_text(encoding="utf-8")
    html2 = (pub2 / "index.html").read_text(encoding="utf-8")
    assert html1 == html2
    assert "<script>alert(1)</script>" not in html1
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html1
    assert "—（已停披露）" not in html1


def test_archive_366_day_rolling_prune_and_idempotency(tmp_path):
    pub = tmp_path / "public"
    today = date(2025, 6, 13)
    # Create 366 daily issues (age 0..365 days; age=365 is the 366th calendar day)
    for i in range(366):
        d = today - timedelta(days=i)
        dstr = d.isoformat()
        ed_dir = pub / "issues" / dstr[:4] / dstr[5:7] / dstr[8:10] / "evening"
        ed_dir.mkdir(parents=True, exist_ok=True)
        (ed_dir / "report.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "meta": {
                        "issue_id": f"{dstr}.evening",
                        "issue_date": dstr,
                        "weekday": "周五",
                        "edition": "evening",
                        "slot": "17:30",
                        "title": f"测试期 {dstr}",
                        "dek": "测试摘要。",
                    },
                    "blocks": [{"type": "news_group", "id": "b1", "category": "policy", "total": 1, "items": [{"tags": ["半导体"]}]}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # Dry-run finds exactly 1 expired issue (366th day) without deleting
    dry_targets = prune_archive(pub, today=today, retention_days=365, min_keep_issues=8, apply=False)
    assert len(dry_targets) == 1
    assert dry_targets[0].exists()

    # Apply deletes 366th day, keeps 365 days (inclusive of today)
    applied = prune_archive(pub, today=today, retention_days=365, min_keep_issues=8, apply=True)
    assert len(applied) == 1
    assert not applied[0].exists()

    idx = build_archive_index(pub, today=today, retention_days=365)
    assert idx["count"] == 365
    oldest_expected = (today - timedelta(days=364)).isoformat()
    expired_date = (today - timedelta(days=365)).isoformat()
    dates = {e["date"] for e in idx["entries"]}
    assert today.isoformat() in dates
    assert oldest_expected in dates
    assert expired_date not in dates

    # Re-running index rebuild does not resurrect expired issue
    idx2 = build_archive_index(pub, today=today, retention_days=365)
    assert idx2["count"] == 365


def test_build_report_null_us10y_bp_no_typeerror(sample_data, cfg):
    # Regression: us.bond_fx.us10y_bp=None must not raise
    # "TypeError: unsupported format string passed to NoneType.__format__"
    # and must never be defaulted to a fake 0bp / +0bp.
    from tools.render import build_report_from_data

    def _clues(d):
        rep = build_report_from_data(d, cfg)
        overview = next(b for b in rep["blocks"] if b["type"] == "overview")
        return "".join(overview["clues"])

    # us10y_pct present, us10y_bp None -> renders pct without any bp, no crash
    d = copy.deepcopy(sample_data)
    d["overview"]["capital"]["south_net_yi"] = None
    d["us"]["bond_fx"]["us10y_pct"] = 4.28
    d["us"]["bond_fx"]["us10y_bp"] = None
    joined = _clues(d)
    assert "美债10Y" in joined
    assert "0bp" not in joined  # catches both "0bp" and "+0bp"

    # both us10y_pct and us10y_bp None -> no 美债 line, no crash
    d = copy.deepcopy(sample_data)
    d["overview"]["capital"]["south_net_yi"] = None
    d["us"]["bond_fx"]["us10y_pct"] = None
    d["us"]["bond_fx"]["us10y_bp"] = None
    assert "美债10Y" not in _clues(d)

    # real integer bp values still format correctly (legit +0bp is retained)
    for bp, expect in [(0, "+0bp"), (2, "+2bp"), (-3, "-3bp")]:
        d = copy.deepcopy(sample_data)
        d["overview"]["capital"]["south_net_yi"] = None
        d["us"]["bond_fx"]["us10y_pct"] = 4.28
        d["us"]["bond_fx"]["us10y_bp"] = bp
        assert expect in _clues(d), (bp, expect)
