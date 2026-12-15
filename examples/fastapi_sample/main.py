from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

import tracex
from tracex.client import Hub
from tracex.integrations.asgi import TraceXASGIMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    project_key = (os.getenv("TRACEX_PROJECT_KEY") or "").strip() or "tracex_live_demo_project_key"
    endpoint = (os.getenv("TRACEX_ENDPOINT") or "").strip() or (
        "https://tracex-edge-ingest.kareemadel10110.workers.dev/api/v1/crashes"
    )
    environment = (os.getenv("TRACEX_ENV") or "").strip() or "development"

    tracex.init(
        project_key=project_key,
        endpoint=endpoint,
        environment=environment,
        app_version="1.0.0",
    )
    try:
        yield
    finally:
        await asyncio.to_thread(tracex.flush, 2.0)
        await asyncio.to_thread(Hub.current().reset)


app = FastAPI(title="TraceX FastAPI Showcase", version="1.0.0", lifespan=lifespan)
app.add_middleware(TraceXASGIMiddleware)


class CheckoutRequest(BaseModel):
    user_id: str
    order_id: str
    card_token: str
    amount: float


@app.get("/health")
async def health() -> Dict[str, str]:
    tracex.add_breadcrumb(message="Health check invoked", category="system")
    return {"status": "ok"}


@app.post("/checkout")
async def checkout(payload: CheckoutRequest) -> Dict[str, Any]:
    tracex.add_breadcrumb(
        message="Starting checkout flow",
        category="business.checkout",
        data={
            "user_id": payload.user_id,
            "order_id": payload.order_id,
            "token": payload.card_token,
            "amount": payload.amount,
        },
    )
    if payload.amount <= 0:
        raise ValueError(f"Invalid checkout amount {payload.amount} for order {payload.order_id}")
    return {"order_status": "confirmed", "user_id": payload.user_id, "order_id": payload.order_id}


@app.get("/crash/unhandled")
async def trigger_unhandled_crash(divisor: int = Query(default=0)) -> Dict[str, float]:
    tracex.add_breadcrumb(
        message="About to execute division endpoint",
        category="debug",
        data={"divisor": divisor},
    )
    ratio = 100 / divisor
    return {"ratio": ratio}


@app.get("/crash/manual")
async def trigger_manual_capture() -> Dict[str, str]:
    try:
        raise RuntimeError("Upstream payment gateway timeout")
    except RuntimeError as exc:
        tracex.capture_exception(
            exc,
            extra_context={
                "gateway": "stripe-eu",
                "token": "sk_live_secret999",
                "api_key": "rk_live_secret888",
            },
        )
        raise HTTPException(status_code=502, detail="Payment gateway unavailable") from exc
