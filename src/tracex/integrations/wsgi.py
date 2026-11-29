from __future__ import annotations

from contextvars import Token
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from tracex.breadcrumbs import (
    BreadcrumbBuffer,
    DEFAULT_MAX_BREADCRUMBS,
    reset_request_breadcrumbs,
    start_request_breadcrumbs,
)
from tracex.client import Hub
from tracex.scrubber import PIIScrubber

Environ = Dict[str, Any]
StartResponse = Callable[..., Any]
WSGIApp = Callable[[Environ, StartResponse], Iterable[bytes]]


def _extract_wsgi_headers(environ: Environ) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            header_name = key[5:].replace("_", "-").lower()
            headers[header_name] = str(value)
        elif key in ("CONTENT_TYPE", "CONTENT_LENGTH") and value:
            headers[key.replace("_", "-").lower()] = str(value)
    return headers


class _WSGIResponseWrapper:
    def __init__(
        self,
        iterator: Iterator[bytes],
        close_callback: Optional[Callable[[], Any]],
        start_time: float,
        method: str,
        path: str,
        scrubbed_qs: str,
        scrubbed_headers: Dict[str, str],
        status_holder: Dict[str, Optional[int]],
        req_token: Optional[Token[Optional[BreadcrumbBuffer]]],
    ) -> None:
        self._iterator = iterator
        self._close_callback = close_callback
        self._start_time = start_time
        self._method = method
        self._path = path
        self._scrubbed_qs = scrubbed_qs
        self._scrubbed_headers = scrubbed_headers
        self._status_holder = status_holder
        self._req_token = req_token
        self._finished = False

    def __iter__(self) -> _WSGIResponseWrapper:
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._iterator)
        except StopIteration:
            self._finalize_success()
            raise
        except BaseException as exc:
            self._finalize_error(exc)
            raise

    def close(self) -> None:
        try:
            if not self._finished:
                self._finalize_success()
        finally:
            if callable(self._close_callback):
                self._close_callback()

    def _finalize_success(self) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            duration_ms = round((time.perf_counter() - self._start_time) * 1000.0, 2)
            status_code = (
                self._status_holder["status_code"]
                if self._status_holder["status_code"] is not None
                else 200
            )
            level = "error" if status_code >= 500 else ("warning" if status_code >= 400 else "info")
            Hub.current().add_breadcrumb(
                message=f"{self._method} {self._path} -> {status_code}",
                category="network.http",
                level=level,
                action=self._method,
                target=self._path,
                data={
                    "method": self._method,
                    "path": self._path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    "query_string": self._scrubbed_qs,
                    "headers": self._scrubbed_headers,
                },
            )
        except Exception:
            pass
        finally:
            if self._req_token is not None:
                reset_request_breadcrumbs(self._req_token)

    def _finalize_error(self, exc: BaseException) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            duration_ms = round((time.perf_counter() - self._start_time) * 1000.0, 2)
            status_code = (
                self._status_holder["status_code"]
                if self._status_holder["status_code"] is not None
                else 500
            )
            request_meta: Dict[str, Any] = {
                "method": self._method,
                "path": self._path,
                "status_code": status_code,
                "duration_ms": duration_ms,
                "query_string": self._scrubbed_qs,
                "headers": self._scrubbed_headers,
            }
            crumb = Hub.current().add_breadcrumb(
                message=f"{self._method} {self._path} -> {status_code}",
                category="network.http",
                level="error",
                action=self._method,
                target=self._path,
                data={"request": request_meta},
            )
            if isinstance(exc, Exception):
                extra = {"request": request_meta} if crumb is None else None
                Hub.current().capture_exception(exc, extra_context=extra)
        except Exception:
            pass
        finally:
            if self._req_token is not None:
                reset_request_breadcrumbs(self._req_token)


class TraceXWSGIMiddleware:
    """Zero-dependency WSGI middleware compatible with Flask and Django."""

    def __init__(self, app: WSGIApp) -> None:
        self.app = app
        self._scrubber = PIIScrubber()

    def __call__(self, environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        req_token: Optional[Token[Optional[BreadcrumbBuffer]]] = None
        start_time = time.perf_counter()
        method = "GET"
        path = "/"
        scrubbed_qs = ""
        scrubbed_headers: Dict[str, str] = {}
        status_holder: Dict[str, Optional[int]] = {"status_code": None}

        def _wrapped_start_response(
            status: str,
            response_headers: List[Tuple[str, str]],
            exc_info: Any = None,
        ) -> Any:
            try:
                status_holder["status_code"] = int(status.split(" ", 1)[0])
            except (ValueError, IndexError):
                status_holder["status_code"] = None
            if exc_info is not None:
                return start_response(status, response_headers, exc_info)
            return start_response(status, response_headers)

        try:
            try:
                active_client = Hub.current().client
                maxlen = (
                    active_client.max_breadcrumbs
                    if active_client is not None
                    else DEFAULT_MAX_BREADCRUMBS
                )
                _, req_token = start_request_breadcrumbs(maxlen=maxlen)
                method = str(environ.get("REQUEST_METHOD", "GET")).upper()
                path = str(environ.get("PATH_INFO", "/"))
                query_string = str(environ.get("QUERY_STRING", ""))
                scrubbed_headers = self._scrubber.scrub_dict(_extract_wsgi_headers(environ))
                scrubbed_qs = self._scrubber.scrub_text(query_string)
            except Exception:
                pass

            response_iterable = self.app(environ, _wrapped_start_response)
            iterator = iter(response_iterable)
            close_callback = getattr(response_iterable, "close", None)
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
            finally:
                if req_token is not None:
                    reset_request_breadcrumbs(req_token)
            raise

        return _WSGIResponseWrapper(
            iterator=iterator,
            close_callback=close_callback if callable(close_callback) else None,
            start_time=start_time,
            method=method,
            path=path,
            scrubbed_qs=scrubbed_qs,
            scrubbed_headers=scrubbed_headers,
            status_holder=status_holder,
            req_token=req_token,
        )