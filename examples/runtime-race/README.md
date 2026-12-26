# Public synthetic asynchronous vehicle switch race

No real vehicle, user, credential, model or database data. Explicitly launch this
fixture on an unused loopback port with `SR_RACE_VARIANT=A|B|C python -m uvicorn
server:app --host 127.0.0.1 --port PORT` from this directory. ShipReady never
runs imported source; the independent QA harness starts and terminates the
registered service.

A uses a monotonically increasing request sequence, B removes the guard, C
restores it and verifies returned identity. Real independent service delays are
A=1.40 s, B=.30 s and C=.04 s. All versions use identical synthetic readings:
CAR-A=110, CAR-B=220, CAR-C=330. After a rapid A→B→C sequence, the active
selection and displayed metric must represent C once all issued requests
finish. While a request is pending the correct UI clears the metric instead of
showing another vehicle's data. Tests wait for actual browser request completion,
not a predetermined pause.

The explicit privacy probe attempts an invalid, forbidden non-loopback origin;
the browser proxy must prevent any upstream request. Query/response/console
markers are synthetic redaction probes, never secrets or external data. The
registered combined source remains *unverified* unless a separate trusted
binding process proves actual running source. Static findings are candidates.
