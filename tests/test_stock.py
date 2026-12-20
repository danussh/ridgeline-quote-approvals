from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from app.drafts import Draft, DraftLine
from app.stock import StockClient, stock_flags

NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
RULES = {
    "specialist_review": {
        "max_stock_age_hours": 24,
        "flag_out_of_stock_all_warehouses": True,
        "flag_part_not_found_in_stock_api": True,
    }
}
OK_BODY = {
    "items": [{"part_number": "P1", "warehouses": {"DAL": 5, "PHX": 0, "ATL": 1}, "as_of": "2026-10-12T08:00:00-05:00"}],
    "not_found": ["P2"],
}


def _client(handler, sleeps, max_retries=3):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return StockClient("http://stock", max_retries=max_retries, backoff_seconds=0.5, http=http, sleep=sleeps.append)


def _draft(*parts):
    lines = tuple(DraftLine(i + 1, pn, "d", 1, "EA", 0.97) for i, pn in enumerate(parts))
    return Draft("DQ-1", "RFQ-1", "C1", NOW, "S01", Decimal("0"), lines)


def test_success_returns_readings_and_not_found():
    sleeps = []
    lookup = _client(lambda req: httpx.Response(200, json=OK_BODY), sleeps).get_stock(["P1", "P2"])
    assert lookup.readings["P1"].total == 6
    assert lookup.not_found == {"P2"}
    assert lookup.unavailable == frozenset()
    assert sleeps == []


def test_retries_503_then_succeeds_with_backoff_honouring_retry_after():
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) < 3:
            return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})
        return httpx.Response(200, json=OK_BODY)

    sleeps = []
    lookup = _client(handler, sleeps).get_stock(["P1", "P2"])
    assert len(calls) == 3
    assert sleeps == [2.0, 2.0]  # max(backoff 0.5/1.0, retry_after 2)
    assert "P1" in lookup.readings


def test_retries_exhausted_marks_parts_unavailable_instead_of_raising():
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow", request=req)

    sleeps = []
    lookup = _client(handler, sleeps, max_retries=3).get_stock(["P1", "P2"])
    assert len(calls) == 4  # 1 try + 3 retries
    assert sleeps == [0.5, 1.0, 2.0]
    assert lookup.unavailable == {"P1", "P2"}
    assert lookup.readings == {}
    assert "after 4 attempt(s)" in lookup.errors[0]


def test_non_retryable_error_is_not_retried():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(400, json={"error": "bad request"})

    lookup = _client(handler, []).get_stock(["P1"])
    assert len(calls) == 1
    assert lookup.unavailable == {"P1"}


def test_requests_are_chunked_at_50_parts():
    seen = []

    def handler(req):
        pns = req.url.params["part_numbers"].split(",")
        seen.append(len(pns))
        return httpx.Response(200, json={"items": [], "not_found": pns})

    _client(handler, []).get_stock([f"P{i}" for i in range(120)])
    assert seen == [50, 50, 20]


def test_flags_for_unavailable_quote_not_found_out_of_stock_and_stale():
    from app.stock import StockLookup, StockReading

    lookup = StockLookup(
        readings={
            "OOS": StockReading("OOS", {"DAL": 0, "PHX": 0}, NOW),
            "OLD": StockReading("OLD", {"DAL": 3}, datetime.fromisoformat("2026-10-10T08:00:00-05:00")),
        },
        not_found=frozenset({"MISSING"}),
    )
    reasons = {(f.line, f.reason.split(" ")[0]) for f in stock_flags(_draft("OOS", "OLD", "MISSING"), lookup, NOW, RULES)}
    assert reasons == {(1, "part"), (2, "stock"), (3, "part")}

    all_down = StockLookup(unavailable=frozenset({"A", "B"}))
    flags = stock_flags(_draft("A", "B"), all_down, NOW, RULES)
    assert [(f.line, f.reason) for f in flags] == [(None, "stock unavailable after retries")]


# --- Retry details -------------------------------------------------------------

def _counting(responses):
    """Handler that returns/raises the given items in order, then repeats the last one."""
    calls = []

    def handler(req):
        calls.append(req)
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    return handler, calls


def test_success_on_the_last_attempt_is_still_a_success():
    fail = httpx.Response(503, json={"error": "service_unavailable"})
    handler, calls = _counting([fail, fail, fail, httpx.Response(200, json=OK_BODY)])
    sleeps = []
    lookup = _client(handler, sleeps, max_retries=3).get_stock(["P1", "P2"])
    assert len(calls) == 4
    assert sleeps == [0.5, 1.0, 2.0]
    assert "P1" in lookup.readings and lookup.unavailable == frozenset() and lookup.errors == ()


def test_503_without_retry_after_uses_exponential_backoff():
    handler, _ = _counting([httpx.Response(503, text="busy"), httpx.Response(200, json=OK_BODY)])
    sleeps = []
    _client(handler, sleeps).get_stock(["P1"])
    assert sleeps == [0.5]


def test_retry_after_is_capped_at_5_seconds():
    handler, _ = _counting([httpx.Response(503, json={"retry_after_seconds": 300}), httpx.Response(200, json=OK_BODY)])
    sleeps = []
    _client(handler, sleeps).get_stock(["P1"])
    assert sleeps == [5.0]


@pytest.mark.parametrize("code", [429, 502, 503, 504])
def test_transient_status_codes_are_retried(code):
    handler, calls = _counting([httpx.Response(code), httpx.Response(200, json=OK_BODY)])
    lookup = _client(handler, []).get_stock(["P1"])
    assert len(calls) == 2 and "P1" in lookup.readings


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_client_errors_are_not_retried(code):
    handler, calls = _counting([httpx.Response(code, json={"error": "x"})])
    lookup = _client(handler, []).get_stock(["P1"])
    assert len(calls) == 1 and lookup.unavailable == {"P1"}


def test_invalid_json_is_retried():
    handler, calls = _counting([httpx.Response(200, text="<html>proxy error</html>"), httpx.Response(200, json=OK_BODY)])
    lookup = _client(handler, []).get_stock(["P1"])
    assert len(calls) == 2 and "P1" in lookup.readings


def test_connection_errors_are_retried():
    handler, calls = _counting([httpx.ConnectError("refused"), httpx.Response(200, json=OK_BODY)])
    assert "P1" in _client(handler, []).get_stock(["P1"]).readings
    assert len(calls) == 2


def test_max_retries_zero_means_a_single_attempt():
    handler, calls = _counting([httpx.Response(503)])
    lookup = _client(handler, [], max_retries=0).get_stock(["P1"])
    assert len(calls) == 1 and lookup.unavailable == {"P1"}


def test_one_failing_chunk_does_not_lose_the_others():
    parts = [f"P{i}" for i in range(60)]
    attempts = {"first": 0}

    def handler(req):
        pns = req.url.params["part_numbers"].split(",")
        if pns[0] == "P0":  # first chunk of 50 is always down
            attempts["first"] += 1
            return httpx.Response(503)
        items = [{"part_number": p, "warehouses": {"DAL": 1}, "as_of": "2026-10-12T08:00:00-05:00"} for p in pns]
        return httpx.Response(200, json={"items": items, "not_found": []})

    lookup = _client(handler, []).get_stock(parts)
    assert attempts["first"] == 4
    assert lookup.unavailable == frozenset(parts[:50])
    assert set(lookup.readings) == set(parts[50:])


def test_parts_missing_from_response_are_unavailable_not_in_stock():
    body = {"items": OK_BODY["items"], "not_found": []}  # P2 silently missing
    lookup = _client(lambda req: httpx.Response(200, json=body), []).get_stock(["P1", "P2"])
    assert lookup.unavailable == {"P2"} and "P2" not in lookup.readings


def test_timeout_and_retry_settings_come_from_config():
    from dataclasses import replace
    from app.config import get_settings

    client = StockClient.from_settings(replace(get_settings(), stock_api_timeout_seconds=2.0, stock_api_max_retries=3))
    try:
        t = client._http.timeout
        assert (t.connect, t.read, t.write, t.pool) == (2.0, 2.0, 2.0, 2.0)
        assert client.max_retries == 3
    finally:
        client.close()


def test_some_lines_unavailable_get_line_level_flags():
    from app.stock import StockLookup, StockReading

    lookup = StockLookup(readings={"OK": StockReading("OK", {"DAL": 5}, NOW)}, unavailable=frozenset({"DOWN"}))
    flags = stock_flags(_draft("OK", "DOWN"), lookup, NOW, RULES)
    assert [(f.line, f.reason) for f in flags] == [(2, "stock unavailable after retries")]


# --- Against the real mock server (data/mock_stock_api.py) -----------------------

def _free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def mock_server():
    """Start data/mock_stock_api.py on a free port with the given failure rate and latency."""
    import os
    import subprocess
    import sys
    import time

    from app.config import REPO_ROOT

    procs = []

    def start(failure_rate, latency_ms=0):
        port = _free_port()
        env = dict(os.environ, PORT=str(port), MOCK_FAILURE_RATE=str(failure_rate), MOCK_LATENCY_MS=str(latency_ms))
        proc = subprocess.Popen([sys.executable, str(REPO_ROOT / "data" / "mock_stock_api.py")], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(proc)
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                # Generous timeout: some tests run the mock with added latency.
                httpx.get(url + "/v1/health", timeout=latency_ms / 1000 + 1)
                return url
            except httpx.HTTPError:
                time.sleep(0.05)
        raise RuntimeError("mock stock API did not start")

    yield start
    for p in procs:
        p.terminate()
        p.wait(timeout=5)


def test_real_mock_healthy(mock_server):
    url = mock_server(failure_rate=0)
    client = StockClient(url, timeout_seconds=2, sleep=lambda s: None)
    lookup = client.get_stock(["RL104165", "RL110322", "RL120374"])
    client.close()
    assert lookup.readings["RL104165"].total == 53
    assert lookup.readings["RL110322"].total == 0
    assert lookup.not_found == {"RL120374"}
    assert lookup.unavailable == frozenset()


def test_real_mock_always_503_exhausts_retries(mock_server):
    url = mock_server(failure_rate=1)
    sleeps = []
    client = StockClient(url, timeout_seconds=2, max_retries=3, backoff_seconds=0.5, sleep=sleeps.append)
    lookup = client.get_stock(["RL104165"])
    client.close()
    assert lookup.unavailable == {"RL104165"}
    assert sleeps == [2.0, 2.0, 2.0]  # mock sends retry_after_seconds=2
    assert "after 4 attempt(s)" in lookup.errors[0]


def test_real_mock_slower_than_timeout_is_retried_then_unavailable(mock_server):
    url = mock_server(failure_rate=0, latency_ms=500)
    client = StockClient(url, timeout_seconds=0.1, max_retries=2, sleep=lambda s: None)
    lookup = client.get_stock(["RL104165"])
    client.close()
    assert lookup.unavailable == {"RL104165"}
    assert "timeout" in lookup.errors[0]
