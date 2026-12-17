# TraceX Python SDK - FastAPI Showcase

Runnable FastAPI sample demonstrating automatic exception capture via TraceXASGIMiddleware, breadcrumb trails, PII redaction, and graceful shutdown flushing.

## Quickstart

1. Install dependencies (installs local tracex-sdk from repo root plus FastAPI/Uvicorn):
   pip install -r requirements.txt

2. Set your TraceX Project Key and start the server:
   export TRACEX_PROJECT_KEY="tracex_live_your_key_here"
   uvicorn main:app --reload --port 8000

3. Test endpoints:
   - GET http://127.0.0.1:8000/health : Healthy response with system breadcrumb.
   - POST http://127.0.0.1:8000/checkout : Demonstrates business breadcrumb trail with automatic redaction of token fields.
   - GET http://127.0.0.1:8000/crash/unhandled?divisor=0 : Triggers an unhandled ZeroDivisionError captured automatically by TraceXASGIMiddleware while preserving HTTP 500 propagation.
   - GET http://127.0.0.1:8000/crash/manual : Demonstrates manual tracex.capture_exception() with automatic scrubbing of sensitive keys (token, api_key).
