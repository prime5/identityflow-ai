# IdentityFlow AI backend

Run from the `backend` directory with Python 3.12 and uv.

```sh
uv run --locked uvicorn backend.main:app
uv run --locked pytest -v
```

FastAPI opens the SQLite checkpointer at startup and closes it at shutdown. The default path is `.identityflow/checkpoints.sqlite3` relative to the working directory. Set `IDENTITYFLOW_DB_PATH` to a persistent local file to choose another location. Use the same path after a restart to retrieve or resume workflows. Keep custom database locations outside the repository or use an ignored directory or SQLite filename extension.

## Local approval API

These local MVP endpoints are unauthenticated. Bind the server to loopback, use only synthetic customer data, and run a single worker. Workflow creation and approval requests are serialized within that worker. Checkpoints may contain unencrypted customer email and workflow execution data. The mock services only need the email, so full names and countries are excluded from graph input. The interrupt payload contains only the action name. External LangSmith tracing is disabled for API workflow operations.

Start a synthetic high-risk workflow:

```sh
curl -sS http://127.0.0.1:8000/api/v1/onboarding \
  -H 'Content-Type: application/json' \
  -d '{"full_name":"Sample Customer","email":"high-risk@example.test","country":"GB"}'
```

The response is HTTP 200 with a generated `workflow_id`, status `awaiting_approval`, and a null `document`. Substitute that ID below:

```sh
workflow_id='<workflow_id>'
url="http://127.0.0.1:8000/api/v1/onboarding/$workflow_id"
curl -sS "$url"
curl -sS "$url/approval" -H 'Content-Type: application/json' -d '{"approved":true}'
```

Approval runs document generation and simulated ingestion and returns `completed`. A decision of `{"approved":false}` returns `rejected` without either operation. Both decisions preserve the original score and reasons. Identity rejection cannot be overridden. Lookup and approval return HTTP 404 for unknown workflows. Approval returns HTTP 409 for a workflow without a pending human decision and HTTP 422 for an invalid request body.

## Retries and recovery

Service nodes use LangGraph's retry policy for failures explicitly classified as transient, with up to three total attempts per node. The simulated ingestion adapter classifies SQLite busy and locked errors as transient. Other exceptions, authorization and state errors, identity rejection, and human denial do not trigger retries. Every attempt re-enters the node's authorization guard. Set `IDENTITYFLOW_RETRY_INITIAL_SECONDS` and `IDENTITYFLOW_RETRY_MAX_SECONDS` to change the base delay and cap (defaults `0.1` and `0.5` seconds). The base delay doubles on the second retry. Native jitter adds up to one second per delay and can be disabled with `IDENTITYFLOW_RETRY_JITTER=false`. Tests use zero delay and disable jitter.

Execution errors and retry exhaustion return a generic JSON HTTP 500. The response includes `X-Workflow-ID` only when the server knows the reservation exists. **A 500 does not establish that ingestion failed.** Use the workflow ID to check status and reuse the original idempotency key when retrying a keyed request. A new key starts a separate workflow, which can create another receipt. An unkeyed create has no request-level deduplication.

After an execution error and at restart, the app compares the checkpoint with the ingestion receipt. It restores a consistent terminal result or pending approval, records `failed` when it can establish that an incomplete execution did not ingest, and records `outcome_unknown` when a receipt or unreadable state prevents a definitive result. A completed checkpoint must match the receipt fingerprint. Recovery isolates unreadable checkpoints and never re-executes workflow steps. Neither `failed` nor `outcome_unknown` can be resumed through the approval API.

## Idempotency and audit

`POST /api/v1/onboarding` accepts an optional `Idempotency-Key` header. An equivalent request with the same key returns the existing workflow's latest outcome. Reusing the key for a different request returns HTTP 409. A same-key replay of a definitive failure returns the generic HTTP 500 and the original workflow ID. A replay with an ambiguous outcome returns HTTP 200 with status `outcome_unknown` and the original workflow ID. Requests without a key receive a new UUID. The registry stores a SHA-256 hash of the opaque key and a fingerprint of the validated fields, with trimmed name and case-folded, trimmed email.

The local database has separate transaction boundaries:

- Reservation and the creation audit event commit together before graph execution. A crash in that gap may leave an empty reservation. Restart marks it failed and keeps the key bound to it.
- Simulated ingestion atomically inserts a unique workflow ID, a document fingerprint, and its audit event. An equivalent retry returns the same receipt. A conflicting document raises a permanent error. A commit can survive a lost confirmation or a crash before a graph checkpoint. The receipt remains. If recovery cannot establish completion, the workflow reports `outcome_unknown`.
- LangGraph commits checkpoints separately from the application registry. Settlement and its audit event share a transaction. Restart can recover a completed checkpoint after that checkpoint commits and before settlement commits. A crash before stable checkpoint completion may leave an `outcome_unknown` run with a committed ingestion receipt.
- Identity, risk, approval, and retry events are written near node execution. Their UTC timestamps, status transitions, and fixed event names are stored in SQLite. The workflow ID, event type, step, and attempt deduplicate logical events where practical. These event writes are separate from graph checkpoints, so an event can precede a lost checkpoint and a crash can omit later events. Audit rows exclude customer fields, documents, and exception messages. An approval or denial event can represent an attempted decision that was not durably applied to the graph, so checkpoint loss can leave contradictory decision events. Reconciling those audit events is deferred technical debt.

This is a local synthetic-data system. Checkpoints and fingerprints are unencrypted, and hashes of predictable inputs are not anonymization. Running multiple application processes against the same database is unsupported. The single-process lock and conditional SQLite status updates do not provide distributed coordination. Document generation is mocked, ingestion is simulated locally, and checkpointing and audit writes do not provide exactly-once execution.
