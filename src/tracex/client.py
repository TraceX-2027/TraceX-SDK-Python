from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import sys
import threading
from types import TracebackType
from typing import Any, Deque, Dict, List, Optional, Type

from tracex.breadcrumbs import (
    Breadcrumb,
    BreadcrumbBuffer,
    DEFAULT_MAX_BREADCRUMBS,
    get_request_breadcrumbs,
)
from tracex.buffer import SQLiteBuffer
from tracex.dispatcher import (
    BackgroundDispatcher,
    DEFAULT_EDGE_ENDPOINT,
    TransportCallable,
    _UNSET,
)
from tracex.environment import collect_environment
from tracex.hooks import GlobalHookManager
from tracex.scrubber import PIIScrubber
from tracex.stacktrace import normalize_exception

DEFAULT_ENDPOINT = DEFAULT_EDGE_ENDPOINT
MAX_CAPTURED_EVENTS = 100


class Client:
    def __init__(
        self,
        project_key: str,
        endpoint: str = DEFAULT_ENDPOINT,
        origin_endpoint: Any = _UNSET,
        environment: str = "production",
        app_version: str = "1.0.0",
        max_breadcrumbs: int = DEFAULT_MAX_BREADCRUMBS,
        install_hooks: bool = True,
        enable_background_dispatch: bool = True,
        enable_gzip: bool = True,
        sqlite_path: Optional[str] = None,
        transport: Optional[TransportCallable] = None,
    ) -> None:
        if not project_key or not project_key.strip():
            raise ValueError("project_key must be a non-empty string")
        if max_breadcrumbs < 0:
            raise ValueError("max_breadcrumbs must be non-negative")

        self.project_key = project_key.strip()
        self.endpoint = endpoint.strip() if endpoint and endpoint.strip() else DEFAULT_ENDPOINT
        self.environment = environment or "production"
        self.app_version = app_version or "1.0.0"
        self.max_breadcrumbs = max_breadcrumbs
        self.enable_gzip = enable_gzip
        self._install_hooks = install_hooks
        self._enable_background_dispatch = enable_background_dispatch
        self._lock = threading.RLock()
        self._captured_events: Deque[Dict[str, Any]] = deque(maxlen=MAX_CAPTURED_EVENTS)
        self._breadcrumbs = BreadcrumbBuffer(maxlen=max_breadcrumbs)
        self._scrubber = PIIScrubber()
        self._hook_manager = GlobalHookManager(self._capture_raw)

        self._sqlite_buffer: Optional[SQLiteBuffer] = None
        self._dispatcher: Optional[BackgroundDispatcher] = None
        if enable_background_dispatch:
            self._sqlite_buffer = SQLiteBuffer(
                db_path=sqlite_path,
                project_key=self.project_key,
            )
            self._dispatcher = BackgroundDispatcher(
                project_key=self.project_key,
                endpoint=self.endpoint,
                origin_endpoint=origin_endpoint,
                sqlite_buffer=self._sqlite_buffer,
                enable_gzip=enable_gzip,
                transport=transport,
                auto_start=True,
            )
            self.origin_endpoint: Optional[str] = self._dispatcher.origin_endpoint
        else:
            if origin_endpoint is _UNSET:
                self.origin_endpoint = None
            elif origin_endpoint is None or (
                isinstance(origin_endpoint, str) and not origin_endpoint.strip()
            ):
                self.origin_endpoint = None
            else:
                self.origin_endpoint = str(origin_endpoint).strip()

        if install_hooks:
            self._hook_manager.install()

    @property
    def captured_events(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._captured_events)

    @property
    def breadcrumbs(self) -> BreadcrumbBuffer:
        req_buf = get_request_breadcrumbs()
        return req_buf if req_buf is not None else self._breadcrumbs

    @property
    def dispatcher(self) -> Optional[BackgroundDispatcher]:
        return self._dispatcher

    @property
    def offline_buffer(self) -> Optional[SQLiteBuffer]:
        return self._sqlite_buffer

    def add_breadcrumb(
        self,
        message: str = "",
        category: str = "custom",
        level: str = "info",
        data: Optional[Dict[str, Any]] = None,
        action: Optional[str] = None,
        target: str = "",
    ) -> Breadcrumb:
        scrubbed_message = self._scrubber.scrub_text(message) if message else ""
        scrubbed_action = self._scrubber.scrub_text(action) if action is not None else None
        scrubbed_target = self._scrubber.scrub_text(target) if target else ""
        scrubbed_data = self._scrubber.scrub_dict(data) if data else None
        return self.breadcrumbs.add(
            message=scrubbed_message,
            category=category,
            level=level,
            data=scrubbed_data,
            action=scrubbed_action,
            target=scrubbed_target,
        )

    def attach_asyncio_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._hook_manager.attach_asyncio_loop(loop)

    def build_crash_payload(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_tb: Optional[TracebackType],
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        exc_dto = normalize_exception(exc_type, exc_value, exc_tb)
        env_dto = collect_environment(
            app_version=self.app_version,
            environment_name=self.environment,
        )
        raw_breadcrumbs = self.breadcrumbs.snapshot()
        scrubbed_breadcrumbs = [self._scrubber.scrub_dict(b) for b in raw_breadcrumbs]

        if extra_context:
            scrubbed_context = self._scrubber.scrub_dict(extra_context)
            if scrubbed_breadcrumbs:
                last_data = scrubbed_breadcrumbs[-1].get("data")
                if isinstance(last_data, dict):
                    last_data.update(scrubbed_context)
                else:
                    scrubbed_breadcrumbs[-1]["data"] = scrubbed_context
            else:
                scrubbed_breadcrumbs.append(
                    {
                        "sequence_order": 1,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "category": "custom",
                        "action": "exception.context",
                        "target": "",
                        "data": scrubbed_context,
                    }
                )

        return {
            "project_key": self.project_key,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "platform": "python",
            "language": "python",
            "exception_type": exc_dto.error_type,
            "error_message": self._scrubber.scrub_text(exc_dto.message),
            "stack_trace": self._scrubber.scrub_text(exc_dto.format_stack_trace()),
            "environment": env_dto.to_dict(),
            "breadcrumbs": scrubbed_breadcrumbs,
        }

    def capture_exception(
        self,
        exception: Optional[BaseException] = None,
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._install_hooks:
            self._hook_manager.attach_asyncio_loop()
        if exception is not None:
            return self._capture_raw(
                type(exception),
                exception,
                exception.__traceback__,
                extra_context=extra_context,
            )

        exc_type, exc_value, exc_tb = sys.exc_info()
        if exc_type is None and exc_value is None:
            return None
        return self._capture_raw(exc_type, exc_value, exc_tb, extra_context=extra_context)

    def _capture_raw(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_value: Optional[BaseException],
        exc_tb: Optional[TracebackType],
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if self._install_hooks:
            self._hook_manager.attach_asyncio_loop()
        payload = self.build_crash_payload(exc_type, exc_value, exc_tb, extra_context=extra_context)
        with self._lock:
            self._captured_events.append(payload)
        if self._dispatcher is not None:
            self._dispatcher.enqueue(payload)
        return payload

    def flush(self, timeout: float = 2.0) -> None:
        if self._dispatcher is not None:
            self._dispatcher.flush(timeout=timeout)

    def close(self) -> None:
        self._hook_manager.uninstall()
        if self._dispatcher is not None:
            self._dispatcher.close(timeout=2.0)
        if self._sqlite_buffer is not None:
            worker = self._dispatcher._worker if self._dispatcher is not None else None
            if worker is None or not worker.is_alive():
                self._sqlite_buffer.close()
            elif self._dispatcher is not None:
                self._dispatcher.adopt_buffer_ownership()


class Hub:
    _instance: Optional[Hub] = None
    _class_lock = threading.RLock()

    def __init__(self) -> None:
        self._client: Optional[Client] = None
        self._lock = threading.RLock()

    @classmethod
    def current(cls) -> Hub:
        with cls._class_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @property
    def client(self) -> Optional[Client]:
        with self._lock:
            return self._client

    def bind_client(self, client: Optional[Client]) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
            self._client = client

    def add_breadcrumb(
        self,
        message: str = "",
        category: str = "custom",
        level: str = "info",
        data: Optional[Dict[str, Any]] = None,
        action: Optional[str] = None,
        target: str = "",
    ) -> Optional[Breadcrumb]:
        with self._lock:
            active = self._client
        if active is None:
            return None
        return active.add_breadcrumb(
            message=message,
            category=category,
            level=level,
            data=data,
            action=action,
            target=target,
        )

    def capture_exception(
        self,
        exception: Optional[BaseException] = None,
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            active = self._client
        if active is None:
            return None
        return active.capture_exception(exception, extra_context=extra_context)

    def flush(self, timeout: float = 2.0) -> None:
        with self._lock:
            active = self._client
        if active is not None:
            active.flush(timeout=timeout)

    def attach_asyncio_loop(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        with self._lock:
            active = self._client
        if active is not None:
            active.attach_asyncio_loop(loop)

    def reset(self) -> None:
        self.bind_client(None)