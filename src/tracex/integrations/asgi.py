from __future__ import annotations

from contextvars import Token
import time
from typing import Any, Awaitable, Callable, Dict, MutableMapping, Optional

from tracex.breadcrumbs import (
    BreadcrumbBuffer,
    DEFAULT_MAX_BREADCRUMBS,
    reset_request_breadcrumbs,
    start_request_breadcrumbs,
)
from tracex.client import Hub
from tracex.scrubber import PIIScrubber

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _extract_asgi_headers(scope: Scope) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    raw_headers = scope.get("headers") or ()
    for item in raw_headers:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            raw_k, raw_v = item
            k = raw_k.decode("latin-1") if isinstance(raw_k, bytes) else str(raw_k)
            v = raw_v.decode("latin-1") if isinstance(raw_v, bytes) else str(raw_v)
            headers[k.lower()] = v
    return headers


class TraceXASGIMiddleware:
    """Zero-dependency ASGI middleware compatible with FastAPI and Starlette."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._scrubber = PIIScrubber()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        req_token: Optional[Token[Optional[BreadcrumbBuffer]]] = None
        start_time = time.perf_counter()
        method = "GET"
        path = "/"
        scrubbed_qs = ""
        scrubbed_headers: Dict[str, str] = {}
        status_holder: Dict[str, Optional[int]] = {"status_code": None}

        async def _send_wrapper(message: Message) -> None:
            if message.get("type") == "http.response.start":
                raw_status = message.get("status")
                if isinstance(raw_status, int):
                    status_holder["status_code"] = raw_status
            await send(message)

        try:
            try:
                active_client = Hub.current().client
                maxlen = (
                    active_client.max_breadcrumbs
                    if active_client is not None
                    else DEFAULT_MAX_BREADCRUMBS
                )
                _, req_token = start_request_breadcrumbs(maxlen=maxlen)
                method = str(scope.get("method", "GET")).upper()
                path = str(scope.get("path", "/"))
                raw_qs = scope.get("query_string", b"")
                query_string = raw_qs.decode("latin-1") if isinstance(raw_qs, bytes) else str(raw_qs)
                scrubbed_headers = self._scrubber.scrub_dict(_extract_asgi_headers(scope))
                scrubbed_qs = self._scrubber.scrub_text(query_string)
            except Exception:
                pass

            await self.app(scope, receive, _send_wrapper)

            try:
                duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                status_code = (
                    status_holder["status_code"]
                    if status_holder["status_code"] is not None
                    else 200
                )
                level = "error" if status_code >= 500 else ("warning" if status_code >= 400 else "info")
                Hub.current().add_breadcrumb(
                    message=f"{method} {path} -> {status_code}",
                    category="network.http",
                    level=level,
                    action=method,
                    target=path,
                    data={
                        "method": method,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                        "query_string": scrubbed_qs,
                        "headers": scrubbed_headers,
                    },
                )
            except Exception:
                pass
        except BaseException as exc:
            try:
                duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                status_code = (
                    status_holder["status_code"]
                    if status_holder["status_code"] is not None
                    else 500
                )
                request_meta: Dict[str, Any] = {
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    "query_string": scrubbed_qs,
                    "headers": scrubbed_headers,
                }
                crumb = Hub.current().add_breadcrumb(
                    message=f"{method} {path} -> {status_code}",
                    category="network.http",
                    level="error",
                    action=method,
                    target=path,
                    data={"request": request_meta},
                )
                if isinstance(exc, Exception):
                    extra = {"request": request_meta} if crumb is None else None
                    Hub.current().capture_exception(exc, extra_context=extra)
            except Exception:
                pass
            raise
        finally:
            if req_token is not None:
                reset_request_breadcrumbs(req_token)
                TraceXMiddleware = TraceXASGIMiddleware


TraceXMiddleware = TraceXASGIMiddleware
