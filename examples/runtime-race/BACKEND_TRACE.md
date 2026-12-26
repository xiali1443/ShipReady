# Explicit synthetic backend spans

The old A/B/C service remains unchanged. The independent new
`instrumented_server.py` voluntarily imports the backend tracing SDK and
installs it with a fixed low-sensitivity span-name allowlist. Explicitly launch
it as an independent loopback FastAPI service from the ShipReady Python
environment. It is never executed automatically from an imported snapshot.

The original rapid-switch UI and A/B/C JS are reused, but the new service
voluntarily reports nested handler/service/synthetic-in-memory-SQLite spans
for requests that the operator authorized at both service registration and
approved case scope. The selected vehicle and synthetic metric have the same
independent expected values as the prior fixture. The backend span is a
service-reported observation, not an authenticated source-line execution,
complete call stack, database coverage, or proof of the frontend race's
cause.

The adversarial service is separate, without the SDK; its invalid/missing/
oversized header probes are controlled synthetic metadata, not real secrets
or external connections. A boolean probe records whether the correlation
header actually arrived; it never returns the raw request ID. All examples
run only on explicitly registered loopback services and isolated test data.
