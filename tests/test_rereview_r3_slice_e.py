"""Round 3 Slice E schema, ECMA-262 RegExp, and real-file regression tests.

Offline only: Node.js RegExp probes run locally via subprocess; no network or LLM calls.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from tools.lib import validate_core
from tools.lib.config import ConfigError, load_config, validate_config
from tools.lib.title_clean import clean_news_title

ROOT = Path(__file__).resolve().parents[1]
DATA_SCHEMA = json.loads((ROOT / "schemas/data.schema.json").read_text(encoding="utf-8"))
REPORT_SCHEMA = json.loads((ROOT / "schemas/report.schema.json").read_text(encoding="utf-8"))

URL_PATTERN = DATA_SCHEMA["$defs"]["newsItems"]["items"]["properties"]["url"]["pattern"]

LEGACY_SPACE_DATA_REL = {
    "public/issues/2026/12/24/evening/data.json",
    "public/issues/2026/12/25/morning/data.json",
}
LEGACY_SPACE_REPORT_REL = {
    "public/issues/2026/12/24/evening/report.json",
    "public/issues/2026/12/25/morning/report.json",
    "content/issues/2026/12/2026-12-24-evening.json",
    "content/issues/2026/12/2026-12-25-morning.json",
}


def _committed_files() -> tuple[list[Path], list[Path]]:
    data_files = sorted((ROOT / "public/issues").glob("**/data.json")) + [
        ROOT / "public/data/latest.json",
        ROOT / "tests/fixtures/evening_2025_06_13.json",
    ]
    report_files = sorted((ROOT / "public/issues").glob("**/report.json")) + sorted(
        (ROOT / "content/issues").glob("*/*/*.json")
    )
    return data_files, report_files


def _collect_patterns(schema: dict) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []

    def _walk(node, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                child = f"{path}/{k}"
                if k == "pattern" and isinstance(v, str):
                    found.append((child, v))
                else:
                    _walk(v, child)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _walk(item, f"{path}[{i}]")

    _walk(schema, "#")
    return found


def _schema_node(schema: dict, pointer: str):
    node = schema
    for raw_part in pointer.lstrip("#").strip("/").split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


# Reviewer url_cases plus query-component and end-anchor probes.
# Literal ASCII space is permitted ONLY in the query component (legacy cninfo compatibility).
URL_CASES: list[tuple[str, bool]] = [
    ("http://static.cninfo.com.cn/finalpage/2026-12-24/123.PDF?announcementTime=2026-12-24 17:42:08", True),
    ("https://example.com/path?a=1&b=2", True),
    ("https://example.com", True),
    ("http://", False),
    ("https://", False),
    ("http:///path", False),
    ("http://ok.com foo", False),
    ("http://ok.com/a b", False),
    ("http://ok.com\nfoo", False),
    ("http://ok.com/a\n", False),
    ("http://ok.com/a\r", False),
    ("http://ok.com/a\t", False),
    ("http://ok.com/a\u2028b", False),
    ("http://ok.com/a\u2029b", False),
    ("http://ok.com\u2028foo", False),
    ("http://ok.com\u2029foo", False),
    ("http://ok.com\u00a0foo", False),
    ("http://ok.com/a\u00a0b", False),
    ("http://ok.com/a\x7fb", False),
    ("http://ok.com/a\x00b", False),
    ("http://user:pass@ok.com", False),
    ("http://user:pass@ok.com/a", False),
    ("http://user@ok.com", False),
    ("http://ok.com?a=1\n", False),
    ("http://ok.com?a=1\u2028b", False),
    ("http://ok.com?a=1\x7fb", False),
    ("http://ok.com?a=1", True),
    ("http://ok.com\\evil", False),
    ("http://ok.com/a\\evil", False),
    ("http://evil.com:abc/x", False),
    ("http://[invalid", False),
    (" https://ok.com/a", False),
    ("https://ok.com/a ", False),
    ("https://example.com/path?q=1", True),
    ("HTTP://EXAMPLE.COM:8080/a%20b?x=1", True),
    ("http://user:pass@ok.com/", False),
    ("http://:80/", False),
    ("http://ok.com:abc/", False),
    ("http://ok.com:99999/", False),
    ("http://ok.com/a?x=\"bad", False),
    ("http://ok.com/a?x=<script>", False),
    ("http://ok.com/a?x=a>b", False),
    ("http://ok.com/a?x=\\bad", False),
    ("http://ok.com/a?x=a\u00a0b", False),
    ("http://ok.com/a?x=a\u2029b", False),
    ("http://ok.com/a?x=a\rb", False),
    ("http://ok.com/a?x=a\tb", False),
    ("http://ok.com/a?x=hello world", True),
    ("http://ok.com/a b?x=hello world", False),
    ("http://ok.com/a#frag space", False),
    # With a true absolute-end anchor this is an ordinary complete URL path (not a Z-suffix exploit).
    ("http://ok.com/fooZbar", True),
    ("http://ok.com/fooZbar\n", False),
]


def test_r3_schemas_valid_and_all_patterns_compile_in_node_non_u_and_u():
    fc = FormatChecker()
    for schema in (DATA_SCHEMA, REPORT_SCHEMA):
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=fc).check_schema(schema)

    raw_texts = [
        (ROOT / "schemas/data.schema.json").read_text(encoding="utf-8"),
        (ROOT / "schemas/report.schema.json").read_text(encoding="utf-8"),
    ]
    assert all(r"\\Z" not in raw for raw in raw_texts)
    all_patterns = [
        (f"data:{p}", pat) for p, pat in _collect_patterns(DATA_SCHEMA)
    ] + [
        (f"report:{p}", pat) for p, pat in _collect_patterns(REPORT_SCHEMA)
    ]
    assert len(all_patterns) == 9
    assert all("\\Z" not in pat for _, pat in all_patterns)
    assert URL_PATTERN == REPORT_SCHEMA["properties"]["blocks"]["items"]["properties"]["items"]["items"]["properties"]["url"]["pattern"]

    node = shutil.which("node")
    assert node, "node is required for ECMA-262 RegExp verification"
    script = r"""
const fs = require('fs');
const inp = JSON.parse(fs.readFileSync(0, 'utf8'));
let okNonU = 0, okU = 0;
const errors = [];
for (const [label, pat] of inp.patterns) {
  try { new RegExp(pat); okNonU += 1; } catch (e) { errors.push(['non-u', label, String(e)]); }
  try { new RegExp(pat, 'u'); okU += 1; } catch (e) { errors.push(['u', label, String(e)]); }
}
const rxNonU = new RegExp(inp.urlPat);
const rxU = new RegExp(inp.urlPat, 'u');
const urlResults = inp.cases.map(c => [rxNonU.test(c[0]), rxU.test(c[0])]);
const arcNode = inp.reportSchema.properties.blocks.items.properties.archive_url;
const arcResults = inp.arcCases.map(s => [arcNode.pattern ? new RegExp(arcNode.pattern).test(s) : (s === arcNode.const), s === arcNode.const]);
console.log(JSON.stringify({total: inp.patterns.length, okNonU, okU, errors, urlResults, arcHasPattern: 'pattern' in arcNode, arcConst: arcNode.const, arcResults}));
"""
    payload = {
        "patterns": all_patterns,
        "urlPat": URL_PATTERN,
        "cases": URL_CASES,
        "reportSchema": REPORT_SCHEMA,
        "arcCases": ["archive/index.html", "archive/index.htmlZevil", "archive/index.html\n"],
    }
    proc = subprocess.run(
        [node, "-e", script],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["errors"] == []
    assert out["total"] == len(all_patterns)
    assert out["okNonU"] == len(all_patterns) and out["okU"] == len(all_patterns)
    assert out["arcHasPattern"] is False and out["arcConst"] == "archive/index.html"
    assert out["arcResults"] == [[True, True], [False, False], [False, False]]

    v_url = Draft202012Validator({"type": "string", "pattern": URL_PATTERN}, format_checker=fc)
    for (url, expected), (m_non_u, m_u) in zip(URL_CASES, out["urlResults"]):
        assert m_non_u is expected and m_u is expected, (url, m_non_u, m_u, expected)
        assert (not list(v_url.iter_errors(url))) is expected, (url, "python jsonschema mismatch")


def test_r3_archive_url_const_and_url_field_schema_validation():
    fc = FormatChecker()
    v_rep = Draft202012Validator(REPORT_SCHEMA, format_checker=fc)
    real = json.loads((ROOT / "public/issues/2026/12/27/single/report.json").read_text(encoding="utf-8"))
    assert list(v_rep.iter_errors(real)) == []

    for bad in ("archive/index.htmlZevil", "archive/index.html\n", "archive/index.html\r"):
        r = copy.deepcopy(real)
        arc = next(b for b in r["blocks"] if b.get("type") == "archive_nav")
        arc["archive_url"] = bad
        assert list(v_rep.iter_errors(r)), bad

    # Path space, quote, angle brackets, userinfo, NBSP/line separators rejected by URL schema.
    url_schema = REPORT_SCHEMA["properties"]["blocks"]["items"]["properties"]["items"]["items"]["properties"]["url"]
    v_item_url = Draft202012Validator(url_schema, format_checker=fc)
    for bad_url in (
        "http://ok.com/a b",
        "http://ok.com/a\"b",
        "http://ok.com/a<script>",
        "http://user:pass@ok.com/",
        "http://ok.com/\u00a0x",
        "http://ok.com/\u2028x",
        "http://ok.com/\u2029x",
        "http://ok.com/a?x=\"",
        "http://ok.com/a?x=<",
        "http://ok.com/a?x=>",
        "http://ok.com/a?x=\u00a0",
        "http://ok.com/a?x=\u2028",
        "http://ok.com/a?x=\u2029",
        "http://ok.com/foo\n",
        "http://ok.com?x=1\n",
    ):
        assert list(v_item_url.iter_errors(bad_url)), bad_url
    assert list(v_item_url.iter_errors("https://example.com/path?q=1")) == []
    assert list(v_item_url.iter_errors("http://www.cninfo.com.cn/new/disclosure/detail?announcementTime=2026-12-24%2017:42:08")) == []


def test_r3_real_files_and_space_policy_experiment_counts():
    fc = FormatChecker()
    v_data = Draft202012Validator(DATA_SCHEMA, format_checker=fc)
    v_rep = Draft202012Validator(REPORT_SCHEMA, format_checker=fc)
    data_files, report_files = _committed_files()
    assert len(data_files) == 6 and len(report_files) == 8

    data_ok = sum(not list(v_data.iter_errors(json.loads(p.read_text(encoding="utf-8")))) for p in data_files)
    rep_ok = sum(not list(v_rep.iter_errors(json.loads(p.read_text(encoding="utf-8")))) for p in report_files)
    assert (data_ok, len(data_files)) == (6, 6)
    assert (rep_ok, len(report_files)) == (8, 8)

    # Experiment variant: disallow literal space in query as well (query class only occurrence
    # lacking a literal space inside [^...]). Record exact counts for the review ledger.
    strict_url_pat = URL_PATTERN.replace(r'(?:\?[^"<>', r'(?:\?[^ "<>', 1)
    assert strict_url_pat != URL_PATTERN

    def _replace_url_pat(node):
        if isinstance(node, dict):
            return {k: (strict_url_pat if k == "pattern" and v == URL_PATTERN else _replace_url_pat(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [_replace_url_pat(v) for v in node]
        return node

    v_data_strict = Draft202012Validator(_replace_url_pat(DATA_SCHEMA), format_checker=fc)
    v_rep_strict = Draft202012Validator(_replace_url_pat(REPORT_SCHEMA), format_checker=fc)

    failing_d: set[str] = set()
    ok_d_strict = 0
    for p in data_files:
        errs = list(v_data_strict.iter_errors(json.loads(p.read_text(encoding="utf-8"))))
        if errs:
            failing_d.add(p.relative_to(ROOT).as_posix())
            assert all(e.validator == "pattern" and "announcementTime=" in e.instance and " " in e.instance for e in errs)
        else:
            ok_d_strict += 1

    failing_r: set[str] = set()
    ok_r_strict = 0
    for p in report_files:
        errs = list(v_rep_strict.iter_errors(json.loads(p.read_text(encoding="utf-8"))))
        if errs:
            failing_r.add(p.relative_to(ROOT).as_posix())
            assert all(e.validator == "pattern" and "announcementTime=" in e.instance and " " in e.instance for e in errs)
        else:
            ok_r_strict += 1

    assert (ok_d_strict, len(data_files)) == (4, 6) and failing_d == LEGACY_SPACE_DATA_REL
    assert (ok_r_strict, len(report_files)) == (4, 8) and failing_r == LEGACY_SPACE_REPORT_REL


FIXED_DATA_OBJECTS: list[tuple[str, tuple]] = [
    ("#/properties/overview/properties/lead_index", ("overview", "lead_index")),
    ("#/properties/overview/properties/breadth", ("overview", "breadth")),
    ("#/properties/overview/properties/capital", ("overview", "capital")),
    ("#/properties/overview/properties/sentiment", ("overview", "sentiment")),
    ("#/properties/a_share/properties/breadth", ("a_share", "breadth")),
    ("#/properties/a_share/properties/capital", ("a_share", "capital")),
    ("#/properties/a_share/properties/sentiment", ("a_share", "sentiment")),
    ("#/properties/us", ("us",)),
    ("#/properties/jpkr", ("jpkr",)),
    ("#/properties/market_extras", ("market_extras",)),
    ("#/properties/overseas_extras", ("overseas_extras",)),
    ("#/properties/news/properties/counts", ("news", "counts")),
    ("#/properties/news/properties/window", ("news", "window")),
    ("#/properties/archive/properties/prev_issue", ("archive", "prev_issue")),
    ("#/properties/archive/properties/next_issue", ("archive", "next_issue")),
]


def test_r3_p3_14_objects_closed_safely_and_dynamic_maps_constrained():
    v_data = Draft202012Validator(DATA_SCHEMA, format_checker=FormatChecker())
    v_rep = Draft202012Validator(REPORT_SCHEMA, format_checker=FormatChecker())
    sample_d = json.loads((ROOT / "public/issues/2026/12/27/single/data.json").read_text(encoding="utf-8"))
    sample_r = json.loads((ROOT / "public/issues/2026/12/27/single/report.json").read_text(encoding="utf-8"))
    assert list(v_data.iter_errors(sample_d)) == []
    assert list(v_rep.iter_errors(sample_r)) == []

    for pointer, inst_path in FIXED_DATA_OBJECTS:
        node = _schema_node(DATA_SCHEMA, pointer)
        assert node["additionalProperties"] is False and node["properties"], pointer
        parent = sample_d
        for key in inst_path[:-1]:
            parent = parent[key]
        key = inst_path[-1]
        orig = parent[key]
        valid_val = copy.deepcopy(orig) if isinstance(orig, dict) else {"issue_id": "2026-12-26.single"}
        m_ok = copy.deepcopy(sample_d)
        m_parent = m_ok
        for k in inst_path[:-1]:
            m_parent = m_parent[k]
        m_parent[key] = valid_val
        assert list(v_data.iter_errors(m_ok)) == [], (pointer, list(v_data.iter_errors(m_ok))[:1])

        m_bad = copy.deepcopy(m_ok)
        bad_parent = m_bad
        for k in inst_path[:-1]:
            bad_parent = bad_parent[k]
        bad_parent[key] = {**valid_val, "evil_extra": 1}
        errs = list(v_data.iter_errors(m_bad))
        assert errs and any(e.validator == "additionalProperties" for e in errs), pointer

    # Remaining objects without "properties" are exactly the two dynamic source maps.
    remaining: list[tuple[str, dict]] = []

    def _walk(node, path="#"):
        if isinstance(node, dict):
            t = node.get("type")
            types = t if isinstance(t, list) else [t]
            if "object" in types and "properties" not in node:
                remaining.append((path, node))
            for k, v in node.items():
                _walk(v, f"{path}/{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                _walk(v, f"{path}[{i}]")

    _walk(DATA_SCHEMA)
    _walk(REPORT_SCHEMA)
    assert {p for p, _ in remaining} == {
        "#/properties/meta/properties/provenance",
        "#/properties/meta/properties/provenance/additionalProperties/properties/sub_sources",
    }
    for _, node in remaining:
        ap = node["additionalProperties"]
        assert isinstance(ap, dict) and "object" in ap["type"] and node.get("description")

    # Dynamic source keys are accepted when their value conforms, and non-object values rejected.
    m_dyn = copy.deepcopy(sample_d)
    m_dyn["meta"]["provenance"]["slice_e_custom_source"] = {
        "status": "ok",
        "sub_sources": {"slice_e_dynamic_sub": {"status": "ok", "count": 2}},
    }
    assert list(v_data.iter_errors(m_dyn)) == []
    m_dyn_bad = copy.deepcopy(m_dyn)
    m_dyn_bad["meta"]["provenance"]["slice_e_bad_value"] = "not-an-object"
    assert list(v_data.iter_errors(m_dyn_bad))

    # report.json prev/next also reject evil_extra while allowing normal issue_id link objects.
    for field in ("prev", "next"):
        node = REPORT_SCHEMA["properties"]["blocks"]["items"]["properties"][field]
        assert node["additionalProperties"] is False and node["properties"]
        r_ok = copy.deepcopy(sample_r)
        r_ok["blocks"][0][field] = {"issue_id": "2026-12-26.single"}
        assert list(v_rep.iter_errors(r_ok)) == []
        r_bad = copy.deepcopy(r_ok)
        r_bad["blocks"][0][field]["evil_extra"] = 1
        assert list(v_rep.iter_errors(r_bad))


def test_r3_title_hot_prefixes_and_config_ascii_digits():
    for source in ("热榜", "人气热榜", "排行榜"):
        assert clean_news_title("30秒速览今日政策", None, source) == "30秒速览今日政策"
        assert clean_news_title("5大亮点解读", None, source) == "5大亮点解读"

    base = load_config(ROOT / "config.yaml")
    for bad in ("١٠", "１２"):
        c = copy.deepcopy(base)
        c["archive"]["min_keep_issues"] = bad
        with pytest.raises(ConfigError):
            validate_config(c)
    ok_cfg = copy.deepcopy(base)
    ok_cfg["archive"]["min_keep_issues"] = "10"
    validate_config(ok_cfg)


def test_r3_runtime_http_url_case_and_userinfo_alignment():
    # Schema intentionally accepts legacy query space; runtime _is_http_url stays stricter on space.
    for fn in (validate_core._is_http_url,):
        assert fn("HTTPS://EXAMPLE.COM/path") is True
        assert fn("http://user:pass@ok.com/") is False
        assert fn("http://:80/") is False
        assert fn("http://ok.com:abc/") is False
        assert fn("http://ok.com/a b") is False
        assert fn("http://ok.com/a\n") is False
