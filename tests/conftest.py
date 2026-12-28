from __future__ import annotations

import contextvars
import copy
import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.lib.config import load_config
from tools.lib.fetch_policy import reset_push2_breaker
from tools.lib.io_utils import compute_data_hash

FIXTURE_PATH = ROOT / "tests" / "fixtures" / "evening_2025_06_13.json"


@pytest.fixture(autouse=True)
def _reset_shared_push2_breaker():
    reset_push2_breaker()
    yield
    reset_push2_breaker()


def _reset_module_globals() -> None:
    """Reset shared module-level caches/dicts between tests."""
    for mod_name, dict_names in (
        ("tools.sources.adapters", ("LAST_SUB_PROVENANCE", "LAST_OVERSEAS_EXTRAS", "SECTORS_RUN_META", "_INDUSTRY_BOARDS_CACHE")),
        ("tools.sources.overseas_multi", ("LAST_OVERSEAS_EXTRAS",)),
        ("tools.lib.http_client", ("SOURCE_HTTP_STATS",)),
        ("tools.sources.market_cn_extra", ("_CNINFO_ORGID_CACHE",)),
    ):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        for name in dict_names:
            val = getattr(mod, name, None)
            if isinstance(val, contextvars.ContextVar):
                val.set(None)
            else:
                clear = getattr(val, "clear", None)
                if callable(clear):
                    clear()

    try:
        import tools.lib.http_client as _hc

        clear_lg = getattr(_hc, "clear_last_good", None)
        if callable(clear_lg):
            clear_lg()
    except ImportError:
        pass

    for mod_name in ("tools.fetch", "tools.rank_news"):
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        setattr(mod, "_DOTENV_LOADED", False)
        setattr(mod, "_DOTENV_CACHE", None)


@pytest.fixture(autouse=True)
def _reset_shared_module_globals(monkeypatch, tmp_path):
    monkeypatch.setenv("AFD_TURNOVER_CACHE_DIR", str(tmp_path / "turnover-cache"))
    _reset_module_globals()
    yield
    _reset_module_globals()


@pytest.fixture
def repo_root() -> Path:
    return ROOT


@pytest.fixture
def cfg() -> dict:
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def sample_data() -> dict:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    data["meta"]["content_hash"] = compute_data_hash(data)
    return copy.deepcopy(data)
