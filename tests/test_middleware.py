from __future__ import annotations

import asyncio
from typing import Any, Iterable, Iterator, List, MutableMapping, Tuple

import pytest

import tracex
from tracex.client import Hub
from tracex.integrations.asgi import TraceXASGIMiddleware
from tracex.integrations.wsgi import TraceXWSGIMiddleware


def test_asgi_middleware_isolates_concurrent_requests_and_preserves_context() -> None:
    Hub.current().reset()
    client = tracex.init(project_key="proj_asgi", install_hooks=False)

    async def sample_asgi_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["path"] == "/user-a":
            tracex.add_breadcrumb(message="user-a-step", category="db.query", action="SELECT", target="orders")
            await asyncio.sleep(0.01)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
            return

        tracex.add_breadcrumb(message="user-b-step", category="db.query", action="UPDATE", target="profile")
        await asyncio.sleep(0.01)
        raise RuntimeError("boom in fastapi route password=SecretRoutePass")

    app = TraceXASGIMiddleware(sample_asgi_app)

    async def run_concurrent() -> None:
        async def dummy_receive() -> MutableMapping[str, Any]:
            return {"type": "http.request"}

        async def dummy_send(msg: MutableMapping[str, Any]) -> None:
            pass

        task_a = asyncio.create_task(
            app(
                {"type": "http", "method": "GET", "path": "/user-a", "headers": []},
                dummy_receive,
                dummy_send,
            )
        )

        async def run_b() -> None:
            with pytest.raises(RuntimeError, match="boom in fastapi route"):
                await app(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/user-b",
                        "headers": [
                            (b"authorization", b"Bearer top_secret_jwt_123"),
                            (b"cookie", b"sid=secret_cookie_val"),
                        ],
                    },
                    dummy_receive,
                    dummy_send,
                )

        task_b = asyncio.create_task(run_b())
        await asyncio.gather(task_a, task_b)

    asyncio.run(run_concurrent())

    assert len(client.captured_events) == 1
    event = client.captured_events[0]
    assert "context" not in event
    assert "SecretRoutePass" not in event["error_message"]

    crumbs = event["breadcrumbs"]
    assert len(crumbs) == 2
    assert crumbs[0]["action"] == "UPDATE"
    assert crumbs[0]["target"] == "profile"
    assert crumbs[1]["action"] == "POST"
    assert crumbs[1]["target"] == "/user-b"
    req_meta = crumbs[1]["data"]["request"]
    assert req_meta["status_code"] == 500
    assert isinstance(req_meta["duration_ms"], float)
    assert "top_secret_jwt_123" not in req_meta["headers"]["authorization"]
    assert "secret_cookie_val" not in req_meta["headers"]["cookie"]
    Hub.current().reset()


def test_wsgi_middleware_wraps_streaming_close_and_traps_route_exception() -> None:
    Hub.current().reset()
    client = tracex.init(project_key="proj_wsgi", install_hooks=False)
    closed_flag: List[bool] = []

    class ClosableStream:
        def __iter__(self) -> Iterator[bytes]:
            yield b"part-1"
            yield b"part-2"

        def close(self) -> None:
            closed_flag.append(True)

    def sample_wsgi_app(environ: Any, start_response: Any) -> Iterable[bytes]:
        if environ.get("PATH_INFO") == "/health":
            start_response("200 OK", [("Content-Type", "text/plain")])
            return ClosableStream()

        def stream_crash() -> Iterable[bytes]:
            start_response("200 OK", [("Content-Type", "text/plain")])
            yield b"chunk-1"
            raise ValueError("flask streaming crash")

        return stream_crash()

    app = TraceXWSGIMiddleware(sample_wsgi_app)

    def strict_two_arg_start_response(status: str, headers: List[Tuple[str, str]]) -> None:
        pass

    wrapped = app({"REQUEST_METHOD": "GET", "PATH_INFO": "/health"}, strict_two_arg_start_response)
    body = list(wrapped)
    assert body == [b"part-1", b"part-2"]
    close_fn = getattr(wrapped, "close", None)
    assert callable(close_fn)
    close_fn()
    assert closed_flag == [True]

    with pytest.raises(ValueError, match="flask streaming crash"):
        list(
            app(
                {
                    "REQUEST_METHOD": "DELETE",
                    "PATH_INFO": "/items/9",
                    "HTTP_AUTHORIZATION": "Bearer wsgi_secret_token",
                    "HTTP_X_API_KEY": "secret_wsgi_api_key",
                },
                strict_two_arg_start_response,
            )
        )

    assert len(client.captured_events) == 1
    event = client.captured_events[0]
    assert "context" not in event
    crumb = event["breadcrumbs"][0]
    assert crumb["action"] == "DELETE"
    assert crumb["target"] == "/items/9"
    req_meta = crumb["data"]["request"]
    assert isinstance(req_meta["duration_ms"], float)
    assert "wsgi_secret_token" not in req_meta["headers"]["authorization"]
    assert "secret_wsgi_api_key" not in req_meta["headers"]["x-api-key"]
    Hub.current().reset()