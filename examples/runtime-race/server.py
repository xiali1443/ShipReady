"""Synthetic QA fixture. Explicitly launch outside ShipReady, never auto-execute imports."""
from __future__ import annotations
import asyncio
import os
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse

ROOT = Path(__file__).resolve().parent
VARIANT = os.environ.get("SR_RACE_VARIANT", "B")
if VARIANT not in {"A", "B", "C"}:
    raise RuntimeError("Select explicit fixture A/B/C.")
VEHICLES = {"CAR-A": (1.40, 110), "CAR-B": (0.30, 220), "CAR-C": (0.04, 330)}
app = FastAPI(title="Synthetic Vehicle Race QA", docs_url=None, redoc_url=None)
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
    return {"status": "ok", "fixture": "synthetic-vehicles", "variant": VARIANT}
@app.get("/api/signals")
async def signals(vehicle: str, private_probe: str | None = None):
    if vehicle not in VEHICLES:
        raise HTTPException(404, "unknown synthetic vehicle")
    delay, metric = VEHICLES[vehicle]
    await asyncio.sleep(delay)  # real differential upstream latency, not a test-step wait
    return JSONResponse({"vehicle": vehicle, "metric": metric,
                         "token": "QA_SYNTH_PRIVATE_RESPONSE_582",
                         "private_probe": private_probe})
