# IdentityFlow AI

[![CI](https://github.com/prime5/identityflow-ai/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/prime5/identityflow-ai/actions/workflows/ci.yml)

IdentityFlow AI is a local portfolio project for **synthetic customer onboarding**. It demonstrates how to pause for human approval, recover a workflow after a restart, and reconcile an uncertain outcome when a response fails after a database write. The application owns workflow authorization and state. An optional LLM supplies structured document wording.

![IdentityFlow AI dashboard showing a high-risk workflow awaiting human approval](demo_screenshots/03-awaiting-approval.png)

[Reproduce the demo](docs/DEMO.md) · [Browse the six screenshots](demo_screenshots/README.md)

## Engineering highlights

- **Durable human approval.** High-risk workflows pause at a LangGraph interrupt and can be recovered by UUID after restart. Sensitive steps recheck eligibility before document generation and simulated ingestion.
- **Idempotency and recovery.** An optional request key binds equivalent submissions to the same workflow. Recovery checks durable checkpoints and ingestion receipts and surfaces `outcome_unknown` when evidence is inconclusive.
- **Constrained document generation.** The offline provider is deterministic. The optional model selects allowlisted wording and next steps from a synthetic risk band. Application code provides and verifies the workflow facts.
- **Evidence-driven verification.** Automated tests exercise normal and fault paths. The offline golden harness evaluates workflow results, document facts, provider attempts, and ingestion evidence. Optional telemetry is limited to allowlisted metadata.

## Architecture

React and TypeScript power the dashboard. Nginx serves it and proxies health and onboarding requests to a single-worker FastAPI backend. LangGraph runs the workflow. SQLite stores reservations, checkpoints, ingestion receipts, and audit records with separate commit boundaries. See [architecture and transaction diagrams](docs/ARCHITECTURE.md).

## Quick start

With Docker and Compose 2.30 or later, run from the repository root:

```sh
docker compose config --quiet
docker compose up --build -d --wait
docker compose ps
curl -fsS http://127.0.0.1:5173/health
```

Open [the dashboard](http://127.0.0.1:5173). The backend defaults to the offline provider and needs no credentials. If you have configured a provider override, use the [demo’s explicit offline configuration](docs/DEMO.md#start-the-offline-stack). Use `docker compose logs -f backend frontend` for logs. Use `docker compose down` to stop the stack while preserving the named SQLite volume.

### Demonstration scenarios

[Low-risk completion](demo_screenshots/01-low-risk-completed.png) · [Identity rejection](demo_screenshots/02-identity-rejected.png) · [Pending approval](demo_screenshots/03-awaiting-approval.png) · [Recovery after restart](demo_screenshots/04-workflow-recovered.png) · [Approval and document](demo_screenshots/05-approved-completed.png) · [Human denial](demo_screenshots/06-human-denied.png)

The [demo guide](docs/DEMO.md) gives the synthetic inputs and expected outcomes, including an API example that replays a request with a newly generated key.

## Verification

The Day 6 local baseline on `f0cdeb8` was **208 passing automated tests** (173 backend and 35 Playwright), **96.07% combined backend line and branch coverage** against a **93% enforced threshold**, and **12/12 passing offline golden evaluation cases**. Hosted GitHub Actions separately passed backend validation, frontend validation, and Docker integration for that commit. [Hosted CI run 47006119606](https://github.com/prime5/identityflow-ai/actions/runs/47006119606)

The golden results measure the bundled synthetic cases. Live OpenAI execution, live LangSmith export, and live model accuracy have not been independently verified.

Run the local equivalents from the repository root with Python 3.12, uv 0.12.5, and Node.js 24:

```sh
(cd backend && uv sync --locked && uv run --locked ruff check . && \
  uv run --locked ruff format --check . && \
  uv run --locked pytest -q --cov --cov-report=term-missing \
    --cov-report=json:coverage.json --cov-report=xml:coverage.xml && \
  uv run --locked python -m backend.evaluations --provider fake --report evaluation-report.json)

(cd frontend && npm ci && npm run lint && npm run typecheck && npm run build && \
  npx playwright install chromium && npm test && \
  npm audit --audit-level=high && npm audit --omit=dev --audit-level=high)

python3 scripts/smoke-compose.py
```

On Linux, use `npx playwright install --with-deps chromium` when system libraries are needed. To include runtime image scans, pass `--scan-dir runtime-image-scans` to the smoke test with Trivy 0.77.0 installed. The [CI workflow](.github/workflows/ci.yml) shows the hosted commands, gates, and artifacts.

## Documentation

- [Demo guide](docs/DEMO.md) and [screenshot index](demo_screenshots/README.md)
- [Architecture, workflow routing, and recovery](docs/ARCHITECTURE.md)
- [Threat model and runtime image findings](docs/THREAT-MODEL.md)
- [Backend API, evaluation, provider, and telemetry reference](backend/README.md)

For development without Docker, run `uv sync --locked` and `uv run --locked uvicorn backend.main:app` from `backend/`. In a second terminal, run `npm ci` and `npm run dev` from `frontend/`. Vite proxies the API to FastAPI at `127.0.0.1:8000`.

## Security and deployment limits

Use synthetic data only. The stack uses local HTTP, unauthenticated approval and lookup, one worker, and unencrypted SQLite. The backend runtime still has known base-image findings. See the [threat model](docs/THREAT-MODEL.md) for point-in-time scan results and applicability limits. Local idempotency and receipt deduplication do not provide distributed exactly-once execution.

## Future research

Unimplemented directions include authenticated and auditable decisions, comparison of live and deterministic document quality, and investigation of how Entitlement Auditor might contribute policy evidence to approval decisions. The current implementation contains no Entitlement Auditor integration.
