from __future__ import annotations

import copy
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
    """Best-effort reset of shared module-level caches/dicts between tests."""
    for mod_name, dict_names, flag_names in (
        ("tools.sources.adapters", ("LAST_SUB_PROVENANCE", "LAST_OVERSEAS_EXTRAS"), ()),
        ("tools.sources.overseas_multi", ("LAST_OVERSEAS_EXTRAS",), ()),
        ("tools.fetch", (), ("_DOTENV_LOADED",)),
        ("tools.rank_news", (), ("_DOTENV_LOADED",)),
    ):
        try:
            import importlib

            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        for name in dict_names:
            try:
                val = getattr(mod, name, None)
                if isinstance(val, dict):
                    val.clear()
            except Exception:
                pass
        for name in flag_names:
            try:
                if hasattr(mod, name):
                    setattr(mod, name, False)
            except Exception:
                pass
            cache = getattr(mod, "_DOTENV", None) if name == "_DOTENV_LOADED" else None
            if isinstance(cache, dict):
                try:
                    cache.clear()
                except Exception:
                    pass


@pytest.fixture(autouse=True)
def _reset_shared_module_globals():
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
