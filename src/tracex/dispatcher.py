from __future__ import annotations

import atexit
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
import gzip
import json
import queue
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import weakref

from tracex.buffer import SQLiteBuffer

DEFAULT_EDGE_ENDPOINT = "https://tracex-edge-ingest.kareemadel10110.workers.dev/api/v1/crashes"
DEFAULT_ORIGIN_ENDPOINT = "https://api.tracex.dev/api/v1/crashes"
DEFAULT_QUEUE_MAXSIZE = 500
GZIP_THRESHOLD_BYTES = 1024
MAX_BATCH_SIZE = 100
MAX_RETRY_AFTER_SECONDS = 60.0

_UNSET = object()

TransportResult = Union[int, Tuple[int, Mapping[str, str]]]
TransportCallable = Callable[[str, bytes, Dict[str, str], float], TransportResult]


class DispatchOutcome(Enum):
    DELIVERED = "delivered"
    RETRYABLE_FAILURE = "retryable_failure"
    PERMANENT_FAILURE = "permanent_failure"


def _default_http_transport(
    url: str,
    body: bytes,
    headers: Dict[str, str],
    timeout: float,
) -> Tuple[int, Dict[str, str]]:
    req = urllib_request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()} if resp.headers else {}
            return status, resp_headers
    except urllib_error.HTTPError as exc:
        try:
            status = int(exc.code)
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return status, resp_headers
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except Exception:
        return 0, {}


def _normalize_transport_result(result: TransportResult) -> Tuple[int, Dict[str, str]]:
    if isinstance(result, tuple):
        status_code, raw_headers = result
        normalized_headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        return int(status_code), normalized_headers
    return int(result), {}


def parse_retry_after(
    headers: Mapping[str, str],
    max_cap: float = MAX_RETRY_AFTER_SECONDS,
) -> Optional[float]:
    raw_val: Optional[str] = None
    for k, v in headers.items():
        if k.lower() == "retry-after":
            raw_val = v.strip()
            break
    if not raw_val:
        return None

    try:
        seconds = float(raw_val)
        if seconds >= 0:
            return min(seconds, max_cap)
    except ValueError:
        pass

    try:
        dt = parsedate_to_datetime(raw_val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(0.0, delta), max_cap)
    except Exception:
        return None


def derive_batch_endpoint(single_endpoint: str) -> str:
    parts = urllib_parse.urlsplit(single_endpoint)
    clean_path = parts.path.rstrip("/")
    if clean_path.endswith("/api/v1/crashes"):
        batch_path = f"{clean_path}/batch"
    elif clean_path.endswith("/batch"):
        batch_path = clean_path
    else:
        batch_path = f"{clean_path}/batch"
    return urllib_parse.urlunsplit(
        (parts.scheme, parts.netloc, batch_path, parts.query, parts.fragment)
    )


def _atexit_flush_dispatcher(weak_disp: weakref.ReferenceType[BackgroundDispatcher]) -> None:
    disp = weak_disp()
    if disp is not None:
        try:
            disp.close(timeout=1.0, flush_pending=True)
        except Exception:
            pass


class BackgroundDispatcher:
    """Non-blocking daemon worker with Gzip compression, 429 Retry-After, Edge-to-Origin failover, and SQLite spool."""

    def __init__(
        self,
        project_key: str,
        endpoint: str = DEFAULT_EDGE_ENDPOINT,
        origin_endpoint: Any = _UNSET,
        sqlite_buffer: Optional[SQLiteBuffer] = None,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        max_retries: int = 2,
        base_backoff_seconds: float = 0.05,
        timeout_seconds: float = 5.0,
        enable_gzip: bool = True,
        transport: Optional[TransportCallable] = None,
        auto_start: bool = True,
    ) -> None:
        if queue_maxsize <= 0:
            raise ValueError("queue_maxsize must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        self.project_key = project_key
        self.endpoint = endpoint.strip() if endpoint and endpoint.strip() else DEFAULT_EDGE_ENDPOINT

        if origin_endpoint is _UNSET:
            self.origin_endpoint: Optional[str] = (
                DEFAULT_ORIGIN_ENDPOINT if self.endpoint == DEFAULT_EDGE_ENDPOINT else None
            )
        elif origin_endpoint is None or (isinstance(origin_endpoint, str) and not origin_endpoint.strip()):
            self.origin_endpoint = None
        else:
            self.origin_endpoint = str(origin_endpoint).strip()

        self.buffer = (
            sqlite_buffer
            if sqlite_buffer is not None
            else SQLiteBuffer(project_key=self.project_key)
        )
        self._owns_buffer = sqlite_buffer is None
        self.max_retries = max(0, max_retries)
        self.base_backoff_seconds = max(0.0, base_backoff_seconds)
        self.timeout_seconds = timeout_seconds
        self.enable_gzip = enable_gzip
        self._transport: TransportCallable = (
            transport if transport is not None else _default_http_transport
        )

        self._queue: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue(maxsize=queue_maxsize)
        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()
        self._flush_lock = threading.RLock()
        self._worker: Optional[threading.Thread] = None
        self._worker_exited = False
        self._closed = False

        self._atexit_cb: Optional[Callable[[], None]] = None
        weak_self = weakref.ref(self)

        def _on_exit() -> None:
            _atexit_flush_dispatcher(weak_self)

        self._atexit_cb = _on_exit
        atexit.register(_on_exit)

        if auto_start:
            self.start()

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    def adopt_buffer_ownership(self) -> None:
        close_now = False
        with self._state_lock:
            self._owns_buffer = True
            if self._closed and (self._worker is None or self._worker_exited):
                close_now = True
        if close_now:
            self.buffer.close()

    def start(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker_exited = False
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="tracex-telemetry-dispatcher",
                daemon=True,
            )
            self._worker.start()

    def enqueue(self, payload: Dict[str, Any]) -> bool:
        with self._state_lock:
            if self._stop_event.is_set() or self._closed:
                self.buffer.enqueue(payload)
                return False
            try:
                self._queue.put_nowait(payload)
                return True
            except queue.Full:
                self.buffer.enqueue(payload)
                return False

    def prepare_wire_payload(self, data_obj: Any) -> Tuple[bytes, Dict[str, str]]:
        raw_bytes = json.dumps(data_obj, separators=(",", ":"), default=str).encode("utf-8")
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "X-TraceX-Key": self.project_key,
        }
        if self.enable_gzip and len(raw_bytes) > GZIP_THRESHOLD_BYTES:
            compressed = gzip.compress(raw_bytes)
            headers["Content-Encoding"] = "gzip"
            return compressed, headers
        return raw_bytes, headers

    def _candidate_endpoints(self, is_batch: bool = False) -> List[str]:
        endpoints: List[str] = []
        primary = derive_batch_endpoint(self.endpoint) if is_batch else self.endpoint
        endpoints.append(primary)
        if self.origin_endpoint and self.origin_endpoint != self.endpoint:
            secondary = (
                derive_batch_endpoint(self.origin_endpoint)
                if is_batch
                else self.origin_endpoint
            )
            if secondary not in endpoints:
                endpoints.append(secondary)
        return endpoints

    def _send_with_failover_and_retry(
        self,
        data_obj: Any,
        is_batch: bool = False,
        deadline: Optional[float] = None,
    ) -> DispatchOutcome:
        body, headers = self.prepare_wire_payload(data_obj)
        endpoints = self._candidate_endpoints(is_batch=is_batch)

        for attempt in range(self.max_retries + 1):
            if self._stop_event.is_set():
                return DispatchOutcome.RETRYABLE_FAILURE
            if deadline is not None and time.monotonic() >= deadline:
                return DispatchOutcome.RETRYABLE_FAILURE

            retry_after_delay: Optional[float] = None
            saw_retryable = False

            for url in endpoints:
                if self._stop_event.is_set():
                    return DispatchOutcome.RETRYABLE_FAILURE
                if deadline is not None and time.monotonic() >= deadline:
                    return DispatchOutcome.RETRYABLE_FAILURE

                call_timeout = self.timeout_seconds
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return DispatchOutcome.RETRYABLE_FAILURE
                    call_timeout = min(call_timeout, remaining)

                raw_result = self._transport(url, body, headers, call_timeout)
                status, resp_headers = _normalize_transport_result(raw_result)

                if 200 <= status < 300:
                    return DispatchOutcome.DELIVERED

                if status in (429, 503):
                    saw_retryable = True
                    parsed_ra = parse_retry_after(resp_headers)
                    if parsed_ra is not None:
                        retry_after_delay = (
                            parsed_ra
                            if retry_after_delay is None
                            else max(retry_after_delay, parsed_ra)
                        )
                    continue

                if 400 <= status < 500 and status != 408:
                    return DispatchOutcome.PERMANENT_FAILURE

                saw_retryable = True

            if not saw_retryable:
                return DispatchOutcome.PERMANENT_FAILURE

            if attempt < self.max_retries:
                delay = (
                    retry_after_delay
                    if retry_after_delay is not None
                    else self.base_backoff_seconds * (2**attempt)
                )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return DispatchOutcome.RETRYABLE_FAILURE
                    delay = min(delay, remaining)
                if delay > 0 and self._stop_event.wait(delay):
                    return DispatchOutcome.RETRYABLE_FAILURE

        return DispatchOutcome.RETRYABLE_FAILURE

    def dispatch_now(
        self,
        payload: Dict[str, Any],
        deadline: Optional[float] = None,
    ) -> bool:
        outcome = self._send_with_failover_and_retry(payload, is_batch=False, deadline=deadline)
        if outcome is DispatchOutcome.DELIVERED:
            self.flush_offline_buffer(deadline=deadline)
            return True
        if outcome is DispatchOutcome.RETRYABLE_FAILURE:
            self.buffer.enqueue(payload)
        return False

    def flush_offline_buffer(
        self,
        batch_size: int = 50,
        deadline: Optional[float] = None,
    ) -> int:
        clamped_size = max(1, min(batch_size, MAX_BATCH_SIZE))
        with self._flush_lock:
            total_flushed = 0
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                records = self.buffer.peek_batch(limit=clamped_size)
                if not records:
                    break
                batch_payload = {
                    "project_key": self.project_key,
                    "events": [rec.payload for rec in records],
                }
                outcome = self._send_with_failover_and_retry(
                    batch_payload, is_batch=True, deadline=deadline
                )
                if outcome is DispatchOutcome.DELIVERED:
                    deleted = self.buffer.delete_ids([rec.id for rec in records])
                    if deleted <= 0:
                        break
                    total_flushed += deleted
                elif outcome is DispatchOutcome.PERMANENT_FAILURE:
                    deleted = self.buffer.delete_ids([rec.id for rec in records])
                    if deleted <= 0:
                        break
                else:
                    break
            return total_flushed

    def _worker_loop(self) -> None:
        try:
            while not self._stop_event.is_set() or not self._queue.empty():
                try:
                    item = self._queue.get(timeout=0.05)
                except queue.Empty:
                    continue

                try:
                    if item is None:
                        break
                    self.dispatch_now(item)
                except Exception:
                    try:
                        if item is not None:
                            self.buffer.enqueue(item)
                    except Exception:
                        pass
                finally:
                    self._queue.task_done()
        finally:
            with self._state_lock:
                self._worker_exited = True
                should_close = self._owns_buffer and self._closed
            if should_close:
                self.buffer.close()

    def flush(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._queue.all_tasks_done.wait(timeout=min(0.02, remaining))
        if time.monotonic() < deadline:
            self.flush_offline_buffer(deadline=deadline)

    def _drain_queue_to_sqlite(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                if item is not None:
                    self.buffer.enqueue(item)
            finally:
                self._queue.task_done()

    def close(self, timeout: float = 2.0, flush_pending: bool = False) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
            atexit_cb = self._atexit_cb
            self._atexit_cb = None

        if atexit_cb is not None:
            try:
                atexit.unregister(atexit_cb)
            except Exception:
                pass

        if flush_pending:
            self.flush(timeout=min(timeout, 0.5))

        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

        self._drain_queue_to_sqlite()

        with self._state_lock:
            can_close_now = self._owns_buffer and (worker is None or self._worker_exited)
        if can_close_now:
            self.buffer.close()