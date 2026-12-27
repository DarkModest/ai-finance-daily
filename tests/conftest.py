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
