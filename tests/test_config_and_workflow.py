from __future__ import annotations

import copy
import re

import pytest
import yaml

from tools.lib.config import ConfigError, validate_config
from tools.preflight import run_preflight


def test_config_valid(cfg):
    validate_config(cfg)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["sources"]["a_share"].update({"primary": []}),
        lambda c: c["watchlist"].update({"sectors": []}),
        lambda c: c["schedule"]["morning"].update({"at": "25:99"}),
        lambda c: c["archive"].update({"retention_days": 10}),
        lambda c: c["mainlines"].update({"pin_top": ["不存在的主线"]}),
    ],
)
def test_config_rejects_invalid(cfg, mutate):
    bad = copy.deepcopy(cfg)
    mutate(bad)
    with pytest.raises(ConfigError):
        validate_config(bad)


def test_workflow_pages_only_constraints(repo_root):
    wf_text = (repo_root / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    on_block = wf.get("on", wf.get(True, {}))
    assert "schedule" not in on_block
    assert "pull_request" not in on_block
    assert "workflow_dispatch" in on_block
    assert "public/**" in on_block["push"]["paths"]
    expected_perms = {"contents": "read", "pages": "write", "id-token": "write"}
    if "permissions" in wf:
        assert wf["permissions"] == expected_perms
    else:
        # Job-scoped permissions (least privilege) are equally acceptable.
        perms = [job.get("permissions") for job in (wf.get("jobs") or {}).values()]
        assert perms and all(p == expected_perms for p in perms)
    assert "pip install" not in wf_text
    assert "setup-python" not in wf_text
    assert "secrets." not in wf_text
    assert "path: public" in wf_text


def test_preflight_offline_passes():
    res = run_preflight(offline=True)
    assert res["ok"] is True


def test_no_local_paths_or_tokens_in_repo_sources(repo_root):
    local_pat = re.compile(r"(F:/AI|F:\\AI|C:\\Users\\|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,})")
    for folder in ("tools", "templates", "assets", "prompts", "schemas"):
        for path in (repo_root / folder).rglob("*"):
            if path.is_file() and path.suffix in (".py", ".js", ".css", ".j2", ".md", ".json"):
                text = path.read_text(encoding="utf-8")
                assert not local_pat.search(text), f"forbidden path/token found in {path}"
    for top in ("README.md", "config.yaml", ".github/workflows/pages.yml"):
        text = (repo_root / top).read_text(encoding="utf-8")
        assert not local_pat.search(text), f"forbidden path/token found in {top}"
