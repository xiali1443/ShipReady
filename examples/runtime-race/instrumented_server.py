"""Explicitly installed, synthetic backend instrumentation fixture.

This service is deliberately separate from the existing server.py. Only
hand-registered synthetic service functions are spanned; there is no automatic
instrumentation, no user data, and no claim that the observed spans constitute
complete backend execution or database coverage.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from shipready.backend_trace_sdk import BackendTraceMiddleware, span

ROOT = Path(__file__).resolve().parent
VARIANT = os.environ.get("SR_RACE_VARIANT", "B")
if VARIANT not in {"A", "B", "C"}:
    raise RuntimeError("Select explicit fixture A/B/C.")
VEHICLES = {"CAR-A": (1.40, 110), "CAR-B": (0.30, 220), "CAR-C": (0.04, 330)}
ALLOWED = {"http.handler": "handler", "service.operation": "service", "db.query": "db"}

app = FastAPI(title="Opt-in synthetic backend tracing", docs_url=None, redoc_url=None)
app.add_middleware(BackendTraceMiddleware, allowed_spans=ALLOWED)

@app.get("/")
async def index():
    return FileResponse(ROOT / "index.html")

@app.get("/app.js")
async def javascript():
    return FileResponse(ROOT / f"app.{VARIANT}.js", media_type="text/javascript")

@app.get("/style.css")
async def stylesheet():
    return FileResponse(ROOT / "style.css", media_type="text/css")

@app.get("/health")
async def health():
    return {"status": "ok", "fixture": "instrumented-synthetic-vehicles", "variant": VARIANT}

async def lookup_metric(vehicle: str) -> int:
    with span("service.operation", kind="service"):
        delay, _ = VEHICLES[vehicle]
        await asyncio.sleep(delay)  # genuine upstream delay, not a test-step delay
        with span("db.query", kind="db"):
            # A real in-memory SQLite call on invented rows. The SDK span is a
            # service declaration; ShipReady is not tracing SQLite internals.
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.execute("CREATE TABLE reading(vehicle TEXT PRIMARY KEY, value INTEGER)")
                conn.executemany("INSERT INTO reading VALUES (?,?)",
                                 [(name, reading) for name, (_, reading) in VEHICLES.items()])
                row = conn.execute("SELECT value FROM reading WHERE vehicle=?", (vehicle,)).fetchone()
                return int(row[0])

@app.get("/api/signals")
async def signals(vehicle: str, private_probe: str | None = None):
    with span("http.handler", kind="handler"):
        if vehicle not in VEHICLES:
            raise HTTPException(404, "unknown synthetic vehicle")
        value = await lookup_metric(vehicle)
        return JSONResponse({"vehicle": vehicle, "metric": value,
                             "token": "QA_SYNTH_PRIVATE_RESPONSE_582",
                             "private_probe": private_probe})

@app.get("/api/probe")
async def probe(request: Request):
    with span("http.handler", kind="handler"):
        # No request identifier or header contents are echoed.
        return {"received": request.headers.get("X-ShipReady-Trace-Request") is not None}

@app.get("/api/error")
async def error_probe():
    with span("http.handler", kind="handler"):
        raise HTTPException(503, "synthetic controlled error")

@app.get("/api/items/{item_id}/meta")
async def item_meta(item_id: str):
    with span("http.handler", kind="handler"):
        return {"available": True}

@app.get("/api/items/{item_id}")
async def item(item_id: str):
    with span("http.handler", kind="handler"):
        return {"available": True}

@app.get("/api/unseen")
async def unseen():
    with span("http.handler", kind="handler"):
        return {"available": True}
