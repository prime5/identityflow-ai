# IdentityFlow AI

[![CI](https://github.com/prime5/identityflow-ai/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/prime5/identityflow-ai/actions/workflows/ci.yml)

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

## Run with Docker Compose

With Docker running, use these commands from the repository root:

```sh
docker compose config --quiet
docker compose up --build -d --wait
docker compose ps
curl -fsS http://127.0.0.1:5173/health
docker compose logs -f backend frontend
```

Open the dashboard at [http://127.0.0.1:5173](http://127.0.0.1:5173). Use `docker compose up --build` to run in the foreground. Nginx serves the production frontend and proxies `/health` and `/api/v1` to FastAPI on the Compose network. The backend runs one worker and only Nginx is published, on loopback.

The backend defaults to the offline deterministic provider. For optional backend settings, place a `KEY=value` file at `.env.docker` or set `IDENTITYFLOW_BACKEND_ENV_FILE` to its path before running Compose. See [.env.example](.env.example) for settings. The file is loaded at runtime by the backend service only. Keep credentials private and use `docker compose config --quiet` for validation or `docker compose config --no-env-resolution` to view the configuration without expanding the service environment file.

SQLite stores checkpoints in the Compose-managed `sqlite-data` volume. To recover a pending approval after a restart, use the same Compose project and look up the workflow UUID in the dashboard. Use synthetic data only. Approval is unauthenticated and the SQLite data is unencrypted.

- `docker compose down` removes the containers and network and preserves the named volume.
- `docker compose down -v` also deletes the named volume and its workflows. Use it only when you intend to erase that Compose project's data.

## Run locally without Docker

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

The CLI separates normal workflows, fault injection, and evaluator self-tests. The overall case pass rate includes execution errors in its denominator. Per-evaluator counts distinguish evaluated, eligible, ineligible, and unknown-eligibility cases. Failed checks and execution errors both fail the command. Token totals cover attempts whose SDK responses report usage. The live-provider baseline still expects one invocation on normal paths, so it can flag a successful retry.

## Continuous integration

The [CI workflow](.github/workflows/ci.yml) runs on pushes to `main`, pull requests targeting `main`, and manual dispatch. It runs three independent jobs on Ubuntu 24.04.

- **Backend validation** uses Python 3.12 and uv 0.12.5. It checks Ruff lint and formatting, runs pytest with a coverage gate, and runs the offline golden evaluations. It uploads the JSON and XML coverage reports and the evaluation JSON report when available, including after validation failures.
- **Frontend validation** uses Node.js 24 and the npm lockfile. It runs ESLint with React Hooks correctness rules, checks TypeScript, builds the production bundle, runs Playwright in Chromium, and uploads failure diagnostics when available. Both npm audits report all findings and fail the job for **high or critical** vulnerabilities.
- **Docker integration** runs actionlint, validates Compose, builds both images, and checks the dashboard and real API responses through Nginx. It verifies idempotent replay and approval after backend restart. The smoke test uses the offline provider, an automatically assigned loopback port, and a disposable project and SQLite volume. It prints container logs on failure and removes the test stack and volume on exit.

Run the equivalent checks from the repository root with the stated Python, uv, and Node versions:

```sh
(cd backend && uv sync --locked && uv run --locked ruff check . && \
  uv run --locked ruff format --check . && \
  uv run --locked pytest -q --cov --cov-report=term-missing \
    --cov-report=json:coverage.json --cov-report=xml:coverage.xml && \
  uv run --locked python -m backend.evaluations --provider fake --report evaluation-report.json)

(cd frontend && npm ci && npm run lint && npm run typecheck && npm run build && \
  npx playwright install --with-deps chromium && npm test -- --trace retain-on-failure && \
  npm audit --audit-level=high && npm audit --omit=dev --audit-level=high)

python3 scripts/smoke-compose.py
```

To format Python files, run `uv run --locked ruff format .` from `backend`. Use `npx playwright install chromium` on macOS. The Docker smoke test requires a running Docker engine and Compose 2.30 or later. For workflow validation, install with `go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.12` and run `actionlint` from the repository root.

### Backend coverage

The Milestone 6.3 baseline covered **95.63% of executable lines** and **85.71% of branches**. The **93% combined coverage gate** was set against that milestone's **93.88%** combined coverage. CI keeps the same gate. Coverage includes the entire backend package and evaluation CLI subprocess tests. The terminal report lists missing lines and branches. The JSON report includes separate line and branch totals for every module.

| Backend module at the Milestone 6.3 baseline | Line coverage | Branch coverage |
|---|---:|---:|
| `__init__.py` | 50.00% | — |
| `api/onboarding.py` | 90.36% | 82.69% |
| `evaluations/__main__.py` | 100.00% | 87.50% |
| `evaluations/dataset.py` | 96.23% | 80.00% |
| `evaluations/evaluators.py` | 96.30% | 93.75% |
| `evaluations/runner.py` | 100.00% | 100.00% |
| `main.py`, `models.py`, `workflows/document_prompt.py` | 100.00% | — |
| `observability.py` | 93.06% | 71.43% |
| `workflows/checkpoints.py` | 97.06% | 75.00% |
| `workflows/documents.py` | 95.49% | 82.14% |
| `workflows/onboarding.py` | 95.93% | 86.84% |
| `workflows/services.py` | 78.95% | 50.00% |
| `workflows/storage.py` | 100.00% | 100.00% |

At Milestone 6.4, the 172-test suite measured **97.27% line**, **90.45% branch**, and **96.07% combined** coverage. It adds fault-injection coverage for receipt mismatches, settlement recovery and replay, approval conflicts and routing, SQLite error classification, and retryable provider error responses. Coverage measures Python execution. Transaction interleavings and SQLite engine behavior remain outside that measurement.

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

Remaining reliability work includes reconciling audit rows and graph checkpoints atomically and distinguishing successful live retries from provider eligibility regressions in evaluations. The UI leaves `in_progress` recovery to same-key replay or backend restart so a refresh cannot interfere with active execution.

### Runtime image security and updates

Nginx accepts only the `localhost` and `127.0.0.1` Host headers, with an optional port. It suppresses the HTTP server version and sends a same-origin Content Security Policy, frame denial, and `nosniff`. The Compose proxy remains bound to loopback. The demo uses local HTTP, has unauthenticated approval, and stores unencrypted SQLite data.

Docker base references pin multi-platform index digests for ARM64 and AMD64. To update one, inspect its official tag with `docker buildx imagetools inspect IMAGE:TAG`, verify both platforms are present, and copy the top-level index digest into the Dockerfile. Rebuild and scan with `python3 scripts/smoke-compose.py --scan-dir runtime-image-scans` using Trivy 0.77.0. Alpine upgrades come from the pinned image's supported release repositories. Their package contents can change as the repositories publish updates. The smoke test cleans up its project-local images and disposable volume.

CI publishes both unfiltered Trivy JSON reports and fails on fixable critical findings or scanner errors. In the local ARM64 scan, the Nginx 1.30 candidate had 13 fixable high findings. The rebuilt frontend runtime had zero findings after supported Alpine updates.

The Debian Bookworm backend scan still reports 2 critical and 100 high OS package findings, 6 of the high findings with fixed versions listed. It also reports five medium and one low finding in the base image's bundled pip. These are separate from the locked Python dependencies. Debian lists Bookworm as affected by [SQLite CVE-2025-7458](https://security-tracker.debian.org/tracker/CVE-2025-7458), whose advisory requires arbitrary SQL execution. The application uses parameterized SQL and provides no SQL console. Trivy also reports [CVE-2023-45853](https://security-tracker.debian.org/tracker/CVE-2023-45853) against `zlib1g`. Debian notes that the affected MiniZip component is omitted from its Bookworm zlib build. These observations do not establish exploitability for every runtime path. Trivy lists neither finding as fixable on this base. The backend distribution migration and non-root Nginx architecture remain deferred.

See the [backend technical documentation](backend/README.md) for API behavior, recovery windows, retry settings, and live-provider evaluation commands.
