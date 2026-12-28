"""Offline tests for per-host Eastmoney breakers and the shared HTTP helper."""
from __future__ import annotations

import contextvars
import threading
from datetime import datetime

import pytest
import requests
from requests.adapters import HTTPAdapter

from tools.lib import fetch_policy as fp
from tools.lib import http_client as hc


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, reason: str = "", *, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self.reason = reason
        self._json_error = json_error
        self.closed = False

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        if self._payload is None:
            raise ValueError("no payload")
        return self._payload

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def _next(self, method: str, url: str, kwargs: dict):
        self.calls.append((method, url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def get(self, url, **kwargs):
        return self._next("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._next("POST", url, kwargs)


@pytest.fixture(autouse=True)
def _clean_state():
    fp.reset_push2_breaker()
    hc.reset_http_stats()
    hc.clear_last_good()
    yield
    fp.reset_push2_breaker()
    hc.reset_http_stats()
    hc.clear_last_good()


def test_em_host_for_url_normalizes_push2_family():
    assert fp.em_host_for_url("push2.eastmoney.com") == "push2"
    assert fp.em_host_for_url("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2") == "push2"
    assert fp.em_host_for_url("push2his.eastmoney.com") == "push2his"
    assert fp.em_host_for_url("https://push2his.eastmoney.com/api/qt/stock/kline/get") == "push2his"
    assert fp.em_host_for_url("push2ex.eastmoney.com") == "push2ex"
    assert fp.em_host_for_url("https://push2ex.eastmoney.com/getTopicZTPool") == "push2ex"
    assert fp.em_host_for_url("datacenter-web.eastmoney.com") == "datacenter"
    assert fp.em_host_for_url("https://datacenter-web.eastmoney.com/api/data/v1/get") == "datacenter"
    assert fp.em_host_for_url("push2") == "push2"
    assert fp.em_host_for_url("https://news.example.com/a") is None
    assert fp.em_host_for_url("") is None


def test_host_breakers_trip_independently():
    fp.reset_push2_breaker()
    fp.mark_push2_blocked("push2 429")
    assert fp.is_push2_blocked("push2") is True
    assert fp.is_push2_blocked() is True
    assert fp.push2_blocked_reason("push2") == "push2 429"
    for other in ("push2his", "push2ex", "datacenter"):
        assert fp.is_push2_blocked(other) is False
        assert fp.push2_blocked_reason(other) == ""

    fp.mark_push2_blocked("his 502", "push2his")
    fp.mark_push2_blocked("keep first", host="https://push2his.eastmoney.com/api/x")
    assert fp.is_push2_blocked("push2his") is True
    assert fp.push2_blocked_reason("push2his") == "his 502"
    assert fp.is_push2_blocked("push2") is True

    fp.mark_push2_blocked("ex 429", "push2ex")
    fp.mark_push2_blocked("dc 503", "datacenter")
    fp.mark_push2_blocked("long reason " * 40, "extra")
    assert len(fp.push2_blocked_reason("extra")) == 200
    assert fp.is_push2_blocked("extra") is True

    fp.reset_push2_blocked("push2")
    assert fp.is_push2_blocked("push2") is False
    assert fp.push2_blocked_reason("push2") == ""
    for host in ("push2his", "push2ex", "datacenter"):
        assert fp.is_push2_blocked(host) is True

    fp.reset_push2_blocked("https://datacenter-web.eastmoney.com/api")
    assert fp.is_push2_blocked("datacenter") is False
    assert fp.is_push2_blocked("push2his") is True
    assert fp.is_push2_blocked("push2ex") is True

    fp.reset_push2_breaker()
    for host in ("push2", "push2his", "push2ex", "datacenter"):
        assert fp.is_push2_blocked(host) is False


def test_breaker_scope_and_contextvar_isolation():
    fp.reset_push2_breaker()
    fp.mark_push2_blocked("outer his", "push2his")
    with fp.push2_breaker_scope():
        assert fp.is_push2_blocked("push2his") is False
        assert fp.push2_blocked_reason("push2his") == ""
        fp.mark_push2_blocked("inner push2", "push2")
        assert fp.is_push2_blocked("push2") is True
    assert fp.is_push2_blocked("push2") is False
    assert fp.is_push2_blocked("push2his") is True
    assert fp.push2_blocked_reason("push2his") == "outer his"

    child = contextvars.copy_context()
    assert child.run(lambda: fp.is_push2_blocked("push2ex")) is False
    child.run(lambda: fp.mark_push2_blocked("child ex", "push2ex"))
    assert fp.is_push2_blocked("push2ex") is False
    assert child.run(lambda: fp.push2_blocked_reason("push2ex")) == "child ex"

    seen: dict[str, object] = {}

    def worker():
        seen["initial"] = fp.is_push2_blocked("datacenter")
        fp.mark_push2_blocked("thread dc", "datacenter")
        seen["after"] = fp.is_push2_blocked("datacenter")
        seen["reason"] = fp.push2_blocked_reason("datacenter")

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert seen == {"initial": False, "after": True, "reason": "thread dc"}
    assert fp.is_push2_blocked("datacenter") is False


def test_is_push2_block_error_unchanged_after_host_split():
    assert fp.is_push2_block_error(requests.HTTPError("HTTP 429 Too Many Requests")) is True
    assert fp.is_push2_block_error("row 429 invalid") is False


def test_http_get_retries_429_and_502_with_exponential_backoff():
    sleeps: list[float] = []
    fake = _FakeSession([
        _FakeResponse(429, reason="Too Many Requests"),
        _FakeResponse(502, reason="Bad Gateway"),
        _FakeResponse(200, {"ok": True}),
    ])
    resp = hc.http_get(
        "https://push2his.eastmoney.com/api/a",
        source="em_push2his",
        max_retries=2,
        backoff_base=0.5,
        sleep_fn=sleeps.append,
        session=fake,
    )
    assert resp.status_code == 200
    assert sleeps == [0.5, 1.0]
    assert len(fake.calls) == 3
    stat = hc.SOURCE_HTTP_STATS["em_push2his"]
    assert stat["status_code"] == 200
    assert stat["ok"] is True
    assert stat["attempts"] == 3
    assert stat["error"] is None
    assert isinstance(stat["latency_ms"], int) and stat["latency_ms"] >= 0
    assert datetime.fromisoformat(stat["updated_at"])


def test_http_get_does_not_retry_404():
    sleeps: list[float] = []
    fake = _FakeSession([_FakeResponse(404, reason="Not Found")])
    with pytest.raises(requests.HTTPError, match="404"):
        hc.http_get(
            "https://push2.eastmoney.com/api/a",
            source="em_push2",
            max_retries=2,
            sleep_fn=sleeps.append,
            session=fake,
        )
    assert sleeps == []
    assert len(fake.calls) == 1
    stat = hc.SOURCE_HTTP_STATS["em_push2"]
    assert stat["status_code"] == 404
    assert stat["ok"] is False
    assert stat["attempts"] == 1
    assert "404" in (stat["error"] or "")


def test_http_get_timeout_retries_then_raises():
    sleeps: list[float] = []
    fake = _FakeSession([
        requests.exceptions.Timeout("read timed out"),
        requests.exceptions.ConnectionError("connection reset"),
    ])
    with pytest.raises(requests.exceptions.ConnectionError):
        hc.http_get(
            "https://push2.eastmoney.com/api/a",
            source="em_push2",
            max_retries=1,
            backoff_base=0.5,
            sleep_fn=sleeps.append,
            session=fake,
        )
    assert sleeps == [0.5]
    assert len(fake.calls) == 2
    stat = hc.SOURCE_HTTP_STATS["em_push2"]
    assert stat["status_code"] is None
    assert stat["ok"] is False
    assert stat["attempts"] == 2
    assert "reset" in (stat["error"] or "")


def test_http_get_headers_params_and_keepalive_session_reuse(monkeypatch):
    sess = hc.get_session()
    assert isinstance(sess, requests.Session)
    assert hc.get_session() is sess
    assert sess.headers["User-Agent"] == hc.DEFAULT_UA
    assert sess.headers["Connection"] == "keep-alive"
    for prefix in ("http://", "https://"):
        adapter = sess.get_adapter(prefix)
        assert isinstance(adapter, HTTPAdapter)
        assert adapter.max_retries.total == 0

    fake = _FakeSession([_FakeResponse(200, {}), _FakeResponse(200, {})])
    monkeypatch.setattr(hc, "get_session", lambda: fake)
    r1 = hc.http_get(
        "https://push2his.eastmoney.com/api/x",
        params={"secid": "1.000001"},
        headers={"X-Trace": "1"},
        referer="https://data.eastmoney.com/",
        source="reuse",
    )
    r2 = hc.http_get("https://push2his.eastmoney.com/api/y", source="reuse")
    assert r1.status_code == 200 and r2.status_code == 200
    assert len(fake.calls) == 2
    _, _, kwargs = fake.calls[0]
    assert kwargs["params"] == {"secid": "1.000001"}
    assert kwargs["timeout"] == 8.0
    headers = kwargs["headers"]
    assert headers["User-Agent"] == hc.DEFAULT_UA
    assert headers["Connection"] == "keep-alive"
    assert headers["Referer"] == "https://data.eastmoney.com/"
    assert headers["X-Trace"] == "1"


def test_http_get_json_stale_snapshot_on_failure():
    fake_ok = _FakeSession([_FakeResponse(200, {"rows": [1, 2]})])
    data, stale = hc.http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        source="em_dc",
        cache_key="dc:key",
        session=fake_ok,
    )
    assert data == {"rows": [1, 2]} and stale is False
    entry1 = hc.get_last_good_entry("dc:key")
    assert entry1["value"] == {"rows": [1, 2]}
    assert isinstance(entry1["ts"], float)

    sleeps: list[float] = []
    fake_fail = _FakeSession([
        _FakeResponse(429, reason="Too Many Requests"),
        _FakeResponse(429, reason="Too Many Requests"),
    ])
    data2, stale2 = hc.http_get_json(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        source="em_dc",
        cache_key="dc:key",
        allow_stale=True,
        max_retries=1,
        sleep_fn=sleeps.append,
        session=fake_fail,
    )
    assert data2 == {"rows": [1, 2]} and stale2 is True
    assert sleeps == [0.5]
    entry2 = hc.get_last_good_entry("dc:key")
    assert entry2["value"] == {"rows": [1, 2]}
    assert entry2["ts"] == entry1["ts"]
    assert hc.SOURCE_HTTP_STATS["em_dc"]["ok"] is False
    assert hc.SOURCE_HTTP_STATS["em_dc"]["status_code"] == 429

    fake_timeout = _FakeSession([requests.exceptions.Timeout("timed out")])
    with pytest.raises(requests.exceptions.Timeout):
        hc.http_get_json(
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            source="em_dc",
            cache_key="dc:key",
            allow_stale=False,
            max_retries=0,
            session=fake_timeout,
        )
    assert hc.get_last_good("dc:key") == {"rows": [1, 2]}

    fake_missing = _FakeSession([_FakeResponse(502, reason="Bad Gateway")])
    with pytest.raises(requests.HTTPError):
        hc.http_get_json(
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            source="em_dc",
            cache_key="missing",
            allow_stale=True,
            max_retries=0,
            session=fake_missing,
        )
    assert hc.get_last_good_entry("missing") is None


def test_http_post_form_sends_form_headers_and_records_stats():
    sleeps: list[float] = []
    fake = _FakeSession([
        _FakeResponse(502, reason="Bad Gateway"),
        _FakeResponse(200, {"ok": True}),
    ])
    resp = hc.http_post_form(
        "https://www.szse.cn/api/report/ShowReport",
        data={"PAGENO": 1, "txtDMorJC": "000001"},
        headers={"X-Test": "yes"},
        referer="https://www.szse.cn/disclosure/",
        origin="https://www.szse.cn",
        source="szse_ann",
        max_retries=1,
        backoff_base=0.25,
        sleep_fn=sleeps.append,
        session=fake,
    )
    assert resp.status_code == 200
    assert sleeps == [0.25]
    assert len(fake.calls) == 2
    for method, _url, kwargs in fake.calls:
        assert method == "POST"
        assert kwargs["data"] == {"PAGENO": 1, "txtDMorJC": "000001"}
        assert "json" not in kwargs
        headers = kwargs["headers"]
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert headers["Referer"] == "https://www.szse.cn/disclosure/"
        assert headers["Origin"] == "https://www.szse.cn"
        assert headers["User-Agent"] == hc.DEFAULT_UA
        assert headers["Connection"] == "keep-alive"
        assert headers["X-Test"] == "yes"
    stat = hc.SOURCE_HTTP_STATS["szse_ann"]
    assert stat["status_code"] == 200
    assert stat["ok"] is True
    assert stat["attempts"] == 2
    assert stat["latency_ms"] >= 0
