from __future__ import annotations

import gzip
import json
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Tuple

import tracex
from tracex.buffer import SQLiteBuffer
from tracex.client import Hub
from tracex.dispatcher import (
    BackgroundDispatcher,
    DEFAULT_ORIGIN_ENDPOINT,
    derive_batch_endpoint,
)


def test_dispatcher_gzip_toggle_threshold_and_auth_header(tmp_path: Path) -> None:
    captured_requests: List[Tuple[str, bytes, Dict[str, str]]] = []

    def mock_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        captured_requests.append((url, body, dict(headers)))
        return 202

    buf = SQLiteBuffer(db_path=str(tmp_path / "gzip.sqlite3"))
    dispatcher = BackgroundDispatcher(
        project_key="tracex_live_testkey123",
        endpoint="https://edge.example.com/api/v1/crashes",
        origin_endpoint="https://origin.example.com/api/v1/crashes",
        sqlite_buffer=buf,
        enable_gzip=True,
        transport=mock_transport,
        auto_start=False,
    )

    small_payload = {"exception_type": "ValueError", "error_message": "short"}
    assert dispatcher.dispatch_now(small_payload) is True

    large_payload = {
        "exception_type": "RuntimeError",
        "error_message": "x" * 2048,
    }
    assert dispatcher.dispatch_now(large_payload) is True

    dispatcher.enable_gzip = False
    assert dispatcher.dispatch_now(large_payload) is True

    assert len(captured_requests) == 3

    _, small_body, small_headers = captured_requests[0]
    assert small_headers["X-TraceX-Key"] == "tracex_live_testkey123"
    assert "Content-Encoding" not in small_headers
    assert json.loads(small_body.decode("utf-8")) == small_payload

    _, large_body, large_headers = captured_requests[1]
    assert large_headers["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(large_body).decode("utf-8")) == large_payload

    _, plain_large_body, plain_large_headers = captured_requests[2]
    assert "Content-Encoding" not in plain_large_headers
    assert json.loads(plain_large_body.decode("utf-8")) == large_payload

    dispatcher.close()
    buf.close()


def test_dispatcher_default_origin_and_disable_failover(tmp_path: Path) -> None:
    assert DEFAULT_ORIGIN_ENDPOINT == "https://api.tracex.dev/api/v1/crashes"
    assert (
        derive_batch_endpoint("https://api.tracex.dev/api/v1/crashes?tenant=1")
        == "https://api.tracex.dev/api/v1/crashes/batch?tenant=1"
    )

    called_urls: List[str] = []

    def mock_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        called_urls.append(url)
        if "edge" in url:
            return 503
        return 200

    buf1 = SQLiteBuffer(db_path=str(tmp_path / "f1.sqlite3"))
    disp_default = BackgroundDispatcher(
        project_key="proj_default_origin",
        sqlite_buffer=buf1,
        max_retries=0,
        transport=mock_transport,
        auto_start=False,
    )
    assert disp_default.dispatch_now({"exception_type": "TimeoutError"}) is True
    assert called_urls[-1] == "https://api.tracex.dev/api/v1/crashes"
    disp_default.close()
    buf1.close()

    called_urls.clear()
    buf2 = SQLiteBuffer(db_path=str(tmp_path / "f2.sqlite3"))
    disp_no_failover = BackgroundDispatcher(
        project_key="proj_no_failover",
        endpoint="https://edge.local/api/v1/crashes",
        origin_endpoint=None,
        sqlite_buffer=buf2,
        max_retries=0,
        transport=mock_transport,
        auto_start=False,
    )
    assert disp_no_failover.dispatch_now({"exception_type": "TimeoutError"}) is False
    assert called_urls == ["https://edge.local/api/v1/crashes"]
    assert buf2.count() == 1
    disp_no_failover.close()
    buf2.close()


def test_dispatcher_respects_429_retry_after_and_exponential_backoff(tmp_path: Path) -> None:
    attempt_timestamps: List[float] = []
    attempts = {"count": 0}

    def mock_transport(
        url: str, body: bytes, headers: Dict[str, str], timeout: float
    ) -> Tuple[int, Dict[str, str]]:
        attempts["count"] += 1
        attempt_timestamps.append(time.monotonic())
        if attempts["count"] == 1:
            return 429, {"Retry-After": "0.12"}
        return 202, {}

    buf = SQLiteBuffer(db_path=str(tmp_path / "ratelimit.sqlite3"))
    dispatcher = BackgroundDispatcher(
        project_key="proj_429",
        endpoint="https://custom.local/api/v1/crashes",
        origin_endpoint=None,
        sqlite_buffer=buf,
        max_retries=2,
        base_backoff_seconds=0.01,
        transport=mock_transport,
        auto_start=False,
    )

    assert dispatcher.dispatch_now({"exception_type": "RateLimitTest"}) is True
    assert attempts["count"] == 2
    elapsed = attempt_timestamps[1] - attempt_timestamps[0]
    assert elapsed >= 0.09
    assert buf.count() == 0

    dispatcher.close()
    buf.close()


def test_dispatcher_drops_permanent_4xx_and_spools_retryable_503(tmp_path: Path) -> None:
    network_online = {"state": False}
    batch_deliveries: List[Dict[str, Any]] = []

    def mock_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        raw = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
        parsed = json.loads(raw.decode("utf-8"))
        if parsed.get("poison") is True:
            return 422
        if not network_online["state"]:
            return 503
        if url.endswith("/api/v1/crashes/batch"):
            batch_deliveries.append(parsed)
        return 202

    buf = SQLiteBuffer(db_path=str(tmp_path / "offline.sqlite3"))
    dispatcher = BackgroundDispatcher(
        project_key="proj_offline",
        endpoint="https://edge.example.com/api/v1/crashes",
        origin_endpoint=None,
        sqlite_buffer=buf,
        max_retries=0,
        transport=mock_transport,
        auto_start=False,
    )

    assert dispatcher.dispatch_now({"id": 99, "poison": True}) is False
    assert buf.count() == 0

    assert dispatcher.dispatch_now({"id": 1, "error_message": "offline-1"}) is False
    assert dispatcher.dispatch_now({"id": 2, "error_message": "offline-2"}) is False
    assert buf.count() == 2

    network_online["state"] = True
    assert dispatcher.dispatch_now({"id": 3, "error_message": "online-3"}) is True
    assert buf.count() == 0
    assert len(batch_deliveries) == 1
    assert batch_deliveries[0]["project_key"] == "proj_offline"
    assert [e["id"] for e in batch_deliveries[0]["events"]] == [1, 2]

    dispatcher.close()
    buf.close()


def test_queue_full_overflow_and_gated_flush_waits_for_inflight_worker(tmp_path: Path) -> None:
    release_transport = threading.Event()
    in_flight_started = threading.Event()
    received: List[Dict[str, Any]] = []

    def gated_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        in_flight_started.set()
        release_transport.wait(timeout=2.0)
        raw = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
        received.append(json.loads(raw.decode("utf-8")))
        return 202

    buf = SQLiteBuffer(db_path=str(tmp_path / "gated.sqlite3"))
    disp = BackgroundDispatcher(
        project_key="proj_gated",
        endpoint="https://custom.local/api/v1/crashes",
        origin_endpoint=None,
        sqlite_buffer=buf,
        queue_maxsize=2,
        transport=gated_transport,
        auto_start=True,
    )

    assert disp.enqueue({"seq": 1}) is True
    assert in_flight_started.wait(timeout=1.0)
    assert disp.enqueue({"seq": 2}) is True
    assert disp.enqueue({"seq": 3}) is True
    assert disp.enqueue({"seq": 4}) is False
    assert buf.count() == 1

    release_transport.set()
    disp.flush(timeout=2.0)
    assert buf.count() == 0
    assert len(received) == 4
    disp.close()
    buf.close()


def test_async_client_capture_and_flush_non_blocking(tmp_path: Path) -> None:
    Hub.current().reset()
    received: List[Dict[str, Any]] = []

    def mock_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        raw = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
        received.append(json.loads(raw.decode("utf-8")))
        return 202

    tracex.init(
        project_key="proj_async",
        install_hooks=False,
        enable_gzip=False,
        sqlite_path=str(tmp_path / "client.sqlite3"),
        transport=mock_transport,
    )
    tracex.capture_exception(ZeroDivisionError("async background test"))
    tracex.flush(timeout=2.0)

    assert len(received) == 1
    assert received[0]["exception_type"] == "ZeroDivisionError"
    Hub.current().reset()
