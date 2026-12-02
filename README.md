# IdentityFlow AI

IdentityFlow AI is a portfolio project for **synthetic customer onboarding**. It models a workflow that checks identity, assesses risk, pauses for human approval when needed, and generates a document before simulated ingestion. It demonstrates how to keep authorization, workflow state, and recovery under application control while using schema-constrained LLM output for document wording.

## Architecture

```mermaid
flowchart LR
    Client["React frontend, API client or Swagger UI"] --> API["FastAPI and Pydantic"]
    API --> Graph["LangGraph workflow"]
    Graph --> Checks["Synthetic identity and risk checks"]
    Graph --> Documents["Document validation and assembly"]
    Documents --> Provider["Deterministic provider or OpenAI Structured Outputs"]
    API --> Store["SQLite: idempotency registry and workflow status"]
    Graph --> DB["SQLite: checkpoints, ingestion receipts and audit events"]
    Eval["Offline evaluation CLI"] --> Graph
    Documents -.-> Trace["Optional metadata-only LangSmith export"]
    Eval -.-> Trace
```

The backend is a Python 3.12 modular monolith using FastAPI, Pydantic, LangGraph, SQLite, and the OpenAI Python SDK. uv manages the environment and lockfile, and pytest runs the regression suite. The API, workflow orchestration, provider adapters, and persistence are separate modules. The SQLite tables share a local database, with separate transaction boundaries for checkpoints, workflow settlement, and ingestion.

## Onboarding workflow

```mermaid
flowchart TD
    Start["Start onboarding"] --> Identity{"Identity verified?"}
    Identity -->|No| IdentityReject["Rejected"]
    Identity -->|Yes| Risk{"Risk score at least 70?"}
    Risk -->|No| Document["Generate and validate document"]
    Risk -->|Yes| Pause["Checkpoint and await human approval"]
    Pause --> Decision{"Human decision"}
    Decision -->|Deny| Denied["Rejected"]
    Decision -->|Approve| Document
    Document --> Ingest["Record simulated ingestion receipt"]
    Ingest --> Complete["Completed"]
```

- **Deterministic authorization and trusted-state validation.** Sensitive steps recheck identity, risk, and approval. The model can select approved wording and step order. Application code supplies the workflow ID, identity result, risk score, and approval decision.
- **Durable execution.** SQLite checkpoints support approval after restart. Transient failures use bounded retries, and recovery reconciles checkpoint state with the ingestion receipt. An inconclusive outcome is reported as `outcome_unknown`.
- **Idempotency and audit.** An optional `Idempotency-Key` binds equivalent requests to one workflow. Ingestion deduplicates by workflow ID and rejects conflicting payloads. Audit events capture transitions without raw customer fields or documents.
- **Mutation-tested evaluation.** Deterministic checks inspect actual workflow outcomes, documents, provider attempts, and ingestion receipts. Optional telemetry exports only allowlisted metadata.

## Run locally

With [uv](https://docs.astral.sh/uv/) installed, run from the repository root. The offline provider is the default and needs no credentials.

```sh
cd backend
uv sync --locked
uv run --locked uvicorn backend.main:app
```

Open [Swagger UI](http://127.0.0.1:8000/docs). The local database defaults to `backend/.identityflow/checkpoints.sqlite3` when started from `backend`.

**Low risk.** Expect HTTP `200`, status `completed`, and a JSON-encoded document string.

```sh
curl -sS http://127.0.0.1:8000/api/v1/onboarding \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-low-risk' \
  -d '{"full_name":"Sample Customer","email":"customer@example.test","country":"GB"}'
```

**High risk.** Expect `awaiting_approval` and a null document. Copy the returned `workflow_id` into the second command. An approval completes the run, while `{"approved":false}` rejects it.

```sh
curl -sS http://127.0.0.1:8000/api/v1/onboarding \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-high-risk' \
  -d '{"full_name":"Sample Customer","email":"high-risk@example.test","country":"GB"}'

workflow_id='<workflow_id>'
url="http://127.0.0.1:8000/api/v1/onboarding/$workflow_id"
curl -sS "$url/approval" -H 'Content-Type: application/json' -d '{"approved":true}'
curl -sS "$url"
```

An HTTP `500` can occur after ingestion commits. Check workflow status and reuse the original idempotency key when retrying.

### Frontend

Use Node.js 22.13 or later with npm. Start FastAPI using the commands above, then run these commands from the repository root in a second terminal.

```sh
cd frontend
npm ci
npm run dev
```

Open the URL printed by Vite, normally [http://127.0.0.1:5173](http://127.0.0.1:5173). Vite proxies `/health` and `/api/v1` to FastAPI at `http://127.0.0.1:8000` during development. The dashboard checks backend health on load and lets you retry from the browser. Provider credentials are configured in the backend environment.

Submit a synthetic name and country code such as `GB`. With the default offline provider, use `customer@example.test` for completion, `unverified@example.test` for identity rejection, or `high-risk@example.test` to pause for approval. The dashboard infers stage states from the returned snapshot.

For a workflow awaiting approval, choose **Approve** or **Deny** in the local, unauthenticated approval panel. The dashboard checks the latest snapshot after a decision error and never resends an approval automatically. After a timeout, network error, or server failure, the original decision may still execute. If the workflow still awaits approval, use **Refresh workflow** before considering another decision. Lookup and onboarding replay cannot bypass that requirement while the page remains open. A refresh shows only the state observed at that moment. The original request may still be processing, and the UI cannot guarantee exactly-once delivery.

To recover after reloading the browser or restarting FastAPI, enter the workflow UUID under **Recover a workflow**. Keep the same backend SQLite path across restarts. The approval ambiguity warning is held in page memory, so after reloading a page during an uncertain request, consider that the original decision may still execute before sending another one.

Onboarding creation times out in the browser after 35 seconds. The server can still finish processing the submission. Retrying with unchanged details reuses the original idempotency key while that submission and page remain open. If the backend supplies an `X-Workflow-ID` on an error, the dashboard checks that workflow directly.

Run the following from `frontend` to audit, type-check, build, and test.

```sh
npm audit
npm audit --omit=dev
npm run typecheck
npm run build
npx playwright install chromium
npm test
```

The build writes static assets to `frontend/dist`. The tests start a separate Vite server on port 5174 and mock backend responses, so they can run independently of FastAPI.

## Tests and evaluation

Run from `backend`:

```sh
uv run --locked pytest -v
uv run --locked python -m backend.evaluations --report evaluation-report.json
```

The release baseline has **145 passing tests**, **12 of 12 passing offline golden cases**, and **eight deterministic evaluators**. An independent mutation review detected **all nine injected defects**. These results cover the specified fixtures and mutations.

The CLI reports failed checks and execution errors separately and exits nonzero for either. **Evaluation reporting follow-ups (P2)** include clearer visibility into coverage when execution errors are excluded from metric denominators, separate reporting for live-provider cases and offline fault fixtures, and distinguishing a successful transient retry from an invocation-eligibility regression. Token totals cover only attempts whose SDK responses report usage.

## Optional providers and telemetry

Use [.env.example](.env.example) as a template for an ignored root `.env`. Set `IDENTITYFLOW_DOCUMENT_PROVIDER=openai`, `OPENAI_API_KEY`, and optionally `IDENTITYFLOW_OPENAI_MODEL`. From `backend`, start with `uv run --locked --env-file ../.env uvicorn backend.main:app`. Automated provider tests use an offline SDK transport. Live execution is opt-in and may incur charges.

Set `IDENTITYFLOW_LANGSMITH_ENABLED=true` and `LANGSMITH_API_KEY` to opt into metadata-only telemetry. The evaluation CLI also requires `--langsmith`. The exporter sends operation timing, provider metadata, and available token or evaluation counts. Workflow data, documents, and raw errors stay out of traces. Automated tests mock the export transport. Live LangSmith connectivity is unverified.

## Repository layout

```text
.env.example
backend/
├── pyproject.toml, uv.lock
├── src/backend/
│   ├── api/           HTTP endpoints
│   ├── workflows/     Graph, providers, checkpoints, and storage
│   ├── evaluations/   Golden dataset, evaluators, runner, and CLI
│   └── observability.py
└── tests/
frontend/
├── src/               Dashboard, onboarding form, workflow snapshot, and API client
└── tests/             API client, health status, and onboarding tests
```

## Limits and next milestones

This local MVP is for synthetic data only. Identity and risk checks are simulated, the approval endpoint is unauthenticated, and SQLite checkpoints are unencrypted. Use one application worker on loopback. Checkpoints and audit writes have separate transaction boundaries, so an audit entry can reflect an attempted decision that the graph did not durably apply. The offline evaluations establish behavior on the golden cases. Any improvement in document quality over the deterministic provider remains unmeasured.

Next milestones include authenticated approvals and clearer evaluation reporting. See the [backend technical documentation](backend/README.md) for API behavior, recovery windows, retry settings, and live-provider evaluation commands.
