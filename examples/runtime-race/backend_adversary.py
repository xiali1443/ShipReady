"""Independent synthetic service emitting deliberately invalid trace headers.

No SDK is installed here, intentionally. This service only replies to the
authorized local browser/API client and never connects anywhere else.
"""
from __future__ import annotations
import asyncio
import base64
import json
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

app = FastAPI(title="Synthetic adversarial backend telemetry", docs_url=None, redoc_url=None)
hold_started = 0

@app.get("/health")
async def health():
    return {"status": "ok", "fixture": "synthetic-invalid-backend-trace", "hold_started": hold_started}

@app.get("/api/probe")
async def probe(request: Request):
    return {"received": request.headers.get("X-ShipReady-Trace-Request") is not None}

def encoded(data):
    return base64.urlsafe_b64encode(json.dumps(data,separators=(",",":")).encode()).decode().rstrip("=")

@app.get("/api/missing")
async def missing():
    return {"status": "ok"}

@app.get("/api/wrong-id")
async def wrong_id(request: Request):
    return JSONResponse({"status": "ok"}, headers={"X-ShipReady-Trace": encoded({
        "version": 1, "request_id": "rq_"+"f"*32, "spans": [], "truncated": False})})

@app.get("/api/leak")
async def leak(request: Request):
    # Additional freeform text is intentionally outside the allowed schema.
    return JSONResponse({"status": "ok"}, headers={"X-ShipReady-Trace": encoded({
        "version": 1, "request_id": request.headers.get("X-ShipReady-Trace-Request",""),
        "spans": [], "truncated": False, "secret": "QA_SYNTH_FORBIDDEN_HEADER_MARKER_187"})})

@app.get("/api/oversize")
async def oversize():
    return JSONResponse({"status": "ok"},headers={"X-ShipReady-Trace":"A"*13000})

@app.get("/api/hold")
async def hold():
    global hold_started
    hold_started += 1
    await asyncio.sleep(3)
    return {"status": "ok"}

def envelope(request, spans, **extras):
    return {"version":1,"request_id":request.headers.get("X-ShipReady-Trace-Request",""),
            "spans":spans,"truncated":False,**extras}

def node(i=1, parent=None, **extra):
    return {"span_id":"sp_"+format(i,"032x"),"parent_id":parent,
            "name":"http.handler","kind":"handler","start_offset_ms":0,
            "end_offset_ms":1,"status":"ok",**extra}

def trace_response(payload):
    return JSONResponse({"status":"ok"},headers={"X-ShipReady-Trace":encoded(payload)})

@app.get("/api/too-many")
async def too_many(request: Request):
    return trace_response(envelope(request,[node(i+1) for i in range(33)]))

@app.get("/api/bad-parent")
async def bad_parent(request: Request):
    return trace_response(envelope(request,[node(1,"sp_"+"e"*32)]))

@app.get("/api/duplicate")
async def duplicate(request: Request):
    return trace_response(envelope(request,[node(1),node(1)]))

@app.get("/api/bad-name")
async def bad_name(request: Request):
    return trace_response(envelope(request,[node(name="QA_SYNTH_FORBIDDEN_LABEL_188")]))

@app.get("/api/bad-offset")
async def bad_offset(request: Request):
    return trace_response(envelope(request,[node(start_offset_ms=8,end_offset_ms=1)]))

@app.get("/api/bad-status")
async def bad_status(request: Request):
    return trace_response(envelope(request,[node(status="QA_SYNTH_FORBIDDEN_STATUS_189")]))

@app.get("/api/redirect")
async def redirect_probe(request: Request):
    # A redirect cannot establish a trace or successful completion of the destination.
    return RedirectResponse("/api/probe",status_code=307,headers={"X-ShipReady-Trace":encoded(envelope(request,[node()]))})

@app.get("/api/truncated")
async def truncated(request: Request):
    return trace_response(envelope(request,[node()],truncated=True))
