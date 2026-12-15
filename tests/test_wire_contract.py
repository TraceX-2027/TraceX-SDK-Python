from __future__ import annotations

from datetime import datetime
import gzip
import importlib.util
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, List, Tuple

import tracex
from tracex.breadcrumbs import BreadcrumbBuffer
from tracex.buffer import SQLiteBuffer
from tracex.client import Hub
from tracex.dispatcher import BackgroundDispatcher
from tracex.scrubber import PIIScrubber


def test_wire_contract_headers_environment_dto_and_iso8601_utc(tmp_path: Path) -> None:
    captured_calls: List[Tuple[str, Dict[str, str], Dict[str, Any]]] = []

    def capture_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        raw = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
        captured_calls.append((url, dict(headers), json.loads(raw.decode("utf-8"))))
        return 202

    tracex.init(
        project_key="tracex_live_contract_key",
        endpoint="https://edge.example.com/api/v1/crashes",
        environment="staging",
        app_version="2.4.1",
        install_hooks=False,
        enable_gzip=False,
        sqlite_path=str(tmp_path / "contract.sqlite3"),
        transport=capture_transport,
    )

    tracex.add_breadcrumb(
        message="GET /api/orders",
        category="http",
        action="http.request",
        target="/api/orders",
        data={
            "Authorization": "Bearer supersecrettoken",
            "password": "secret-password",
            "order_id": "ORD-901",
        },
    )

    try:
        raise ValueError("Customer validation failed")
    except ValueError as exc:
        payload = tracex.capture_exception(exc, extra_context={"api_key": "sk_live_987654"})

    tracex.flush(timeout=2.0)

    assert payload is not None
    assert len(captured_calls) == 1
    url, headers, wire = captured_calls[0]
    serialized_wire = json.dumps(wire)

    assert url == "https://edge.example.com/api/v1/crashes"
    assert headers["X-TraceX-Key"] == "tracex_live_contract_key"
    assert headers["Content-Type"] == "application/json"

    assert wire["project_key"] == "tracex_live_contract_key"
    assert wire["platform"] == "python"
    assert wire["language"] == "python"
    assert wire["exception_type"] == "ValueError"
    assert wire["error_message"] == "Customer validation failed"
    assert isinstance(wire["stack_trace"], str) and "ValueError" in wire["stack_trace"]

    parsed_ts = datetime.fromisoformat(wire["occurred_at"])
    assert parsed_ts.tzinfo is not None
    assert parsed_ts.utcoffset() is not None
    assert parsed_ts.utcoffset().total_seconds() == 0

    # Verify required EnvironmentDto fields
    env_dto = wire["environment"]
    assert env_dto["app_version"] == "2.4.1"
    assert isinstance(env_dto["os_name"], str) and len(env_dto["os_name"]) > 0
    assert isinstance(env_dto["os_version"], str) and len(env_dto["os_version"]) > 0
    assert isinstance(env_dto["device_model"], str) and len(env_dto["device_model"]) > 0
    assert "staging" in serialized_wire

    # Verify Breadcrumb wire structure & redaction
    crumbs = wire["breadcrumbs"]
    assert len(crumbs) == 1
    assert crumbs[0]["sequence_order"] == 1
    assert crumbs[0]["action"] == "http.request"
    assert crumbs[0]["target"] == "/api/orders"
    assert datetime.fromisoformat(crumbs[0]["timestamp"]).tzinfo is not None
    assert crumbs[0]["data"]["Authorization"] == "Bearer [REDACTED]"
    assert crumbs[0]["data"]["password"] == "[REDACTED]"
    assert crumbs[0]["data"]["api_key"] == "[REDACTED]"
    assert crumbs[0]["data"]["order_id"] == "ORD-901"
    assert "supersecrettoken" not in serialized_wire
    assert "sk_live_987654" not in serialized_wire

    Hub.current().reset()


def test_batch_wire_envelope_contract(tmp_path: Path) -> None:
    batch_calls: List[Tuple[str, Dict[str, str], Dict[str, Any]]] = []

    def capture_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        raw = gzip.decompress(body) if headers.get("Content-Encoding") == "gzip" else body
        batch_calls.append((url, dict(headers), json.loads(raw.decode("utf-8"))))
        return 202

    buf = SQLiteBuffer(db_path=str(tmp_path / "batch_contract.sqlite3"))
    buf.enqueue({"exception_type": "KeyError", "error_message": "missing_id"})
    buf.enqueue({"exception_type": "IndexError", "error_message": "out_of_bounds"})

    disp = BackgroundDispatcher(
        project_key="tracex_live_batch_key",
        endpoint="https://edge.example.com/api/v1/crashes",
        origin_endpoint=None,
        sqlite_buffer=buf,
        enable_gzip=False,
        transport=capture_transport,
        auto_start=False,
    )
    flushed = disp.flush_offline_buffer(batch_size=10)
    assert flushed == 2
    assert len(batch_calls) == 1

    url, headers, envelope = batch_calls[0]
    assert url == "https://edge.example.com/api/v1/crashes/batch"
    assert headers["X-TraceX-Key"] == "tracex_live_batch_key"
    assert headers["Content-Type"] == "application/json"
    assert envelope["project_key"] == "tracex_live_batch_key"
    assert len(envelope["events"]) == 2
    assert [ev["exception_type"] for ev in envelope["events"]] == ["KeyError", "IndexError"]

    disp.close()
    buf.close()


def test_sqlite_buffer_all_corrupt_continuation_and_delete_failure_bailout(tmp_path: Path) -> None:
    db_file = tmp_path / "corrupt_recovery.sqlite3"
    buf = SQLiteBuffer(db_path=str(db_file))

    with sqlite3.connect(str(db_file)) as raw_conn:
        raw_conn.execute(
            "INSERT INTO offline_crashes (payload_json, created_at) VALUES (?, ?)",
            ("{not-valid-json", "2026-12-08T00:00:00+00:00"),
        )
        raw_conn.execute(
            "INSERT INTO offline_crashes (payload_json, created_at) VALUES (?, ?)",
            ('["list-not-dict"]', "2026-12-08T00:00:01+00:00"),
        )
        raw_conn.commit()
    buf.enqueue({"exception_type": "RecoveredError"})

    batch = buf.peek_batch(limit=2)
    assert len(batch) == 1
    assert batch[0].payload["exception_type"] == "RecoveredError"
    assert buf.count() == 1

    with sqlite3.connect(str(db_file)) as raw_conn:
        raw_conn.execute("DELETE FROM offline_crashes")
        raw_conn.execute(
            "INSERT INTO offline_crashes (payload_json, created_at) VALUES (?, ?)",
            ("corrupt-row", "2026-12-08T00:00:02+00:00"),
        )
        raw_conn.commit()

    buf.delete_ids = lambda _ids: 0  # type: ignore[method-assign]
    assert buf.peek_batch(limit=5) == []
    buf.close()


def test_client_close_ownership_handoff_after_worker_exit_closes_sqlite(tmp_path: Path) -> None:
    release_send = threading.Event()
    started_send = threading.Event()

    def slow_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> int:
        started_send.set()
        release_send.wait(timeout=3.0)
        return 202

    tracex.init(
        project_key="tracex_live_handoff_key",
        endpoint="https://edge.example.com/api/v1/crashes",
        origin_endpoint=None,
        install_hooks=False,
        sqlite_path=str(tmp_path / "handoff.sqlite3"),
        transport=slow_transport,
    )
    client = Hub.current().client
    assert client is not None
    sqlite_buf = client._sqlite_buffer
    dispatcher = client._dispatcher
    assert sqlite_buf is not None and dispatcher is not None

    tracex.capture_exception(RuntimeError("slow-shutdown-event"))
    assert started_send.wait(timeout=1.0)

    # Close client while worker is blocked beyond its 2.0s join timeout -> transfers ownership
    client.close()
    assert sqlite_buf.is_closed is False

    # Allow worker to finish after close() returned -> worker must close SQLite handle
    release_send.set()
    deadline = time.monotonic() + 1.5
    while not sqlite_buf.is_closed and time.monotonic() < deadline:
        time.sleep(0.01)

    assert sqlite_buf.is_closed is True
    Hub.current().reset()


def test_breadcrumb_fifo_eviction_and_scrubber_redaction() -> None:
    buf = BreadcrumbBuffer(maxlen=3)
    for idx in range(1, 6):
        buf.add(message=f"step-{idx}", category="navigation")

    snap = buf.snapshot()
    assert len(snap) == 3
    assert [item["action"] for item in snap] == ["step-3", "step-4", "step-5"]
    assert [item["sequence_order"] for item in snap] == [1, 2, 3]

    scrubber = PIIScrubber()
    scrubbed = scrubber.scrub_dict(
        {
            "authorization": "Bearer secret-token",
            "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.signature123",
            "password": "my-password-123",
            "api_key": "sk_live_123456",
            "safe_field": "healthy",
        }
    )
    assert scrubbed["authorization"] == "Bearer [REDACTED]"
    assert scrubbed["token"] == "[REDACTED]"
    assert scrubbed["password"] == "[REDACTED]"
    assert scrubbed["api_key"] == "[REDACTED]"
    assert scrubbed["safe_field"] == "healthy"


def test_fastapi_sample_module_import_smoke() -> None:
    sample_path = Path(__file__).resolve().parents[1] / "examples" / "fastapi_sample" / "main.py"
    assert sample_path.exists()
    if importlib.util.find_spec("fastapi") is None:
        return
    spec = importlib.util.spec_from_file_location("tracex_fastapi_sample", str(sample_path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert hasattr(module, "app")