# IdentityFlow AI backend

Run from the `backend` directory with Python 3.12 and uv.

```sh
uv run --locked uvicorn backend.main:app
uv run --locked pytest -v
```

FastAPI opens the SQLite checkpointer at startup and closes it at shutdown. The default path is `.identityflow/checkpoints.sqlite3` relative to the working directory. Set `IDENTITYFLOW_DB_PATH` to a persistent local file to choose another location. Use the same path after a restart to retrieve or resume workflows. Keep custom database locations outside the repository or use an ignored directory or SQLite filename extension.

## Document providers

The default `IDENTITYFLOW_DOCUMENT_PROVIDER=fake` produces deterministic documents offline and needs no credentials. To opt into the OpenAI provider, copy the repository's `.env.example` to an ignored `.env`, change the provider to `openai`, and set `OPENAI_API_KEY` to your real key. `IDENTITYFLOW_OPENAI_MODEL` defaults to `gpt-5-mini` and must name a model that supports the Responses API and Structured Outputs. From `backend`, run:

```sh
uv run --locked --env-file ../.env uvicorn backend.main:app
```

OpenAI mode fails at startup when the key is missing or still a placeholder. The SDK uses a 10-second HTTP timeout, a 768-token output cap, and zero automatic SDK retries. LangGraph retries eligible connection, timeout, rate-limit, and server errors up to three total attempts. Authentication, exhausted quota, invalid configuration or output, refusals, and incomplete responses fail the workflow before ingestion. The application returns a generic error and keeps provider exception details out of application logs.

The versioned prompt sends only a synthetic risk band. The request has no tools and uses `store=false`. The model selects a summary and one to three distinct next steps from approved wording. Application code supplies the workflow UUID, identity result, risk score, and approval decision. This keeps workflow facts independent of model wording. Tests use offline transports and never make paid requests. Real calls may incur API charges, including retried calls. Structured output does not amount to real identity verification or risk assessment. [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs) · [OpenAI API pricing](https://openai.com/api/pricing/)

### Structured document schema

The API still returns `document` as a string or `null`. For newly completed runs, the string contains a JSON object. Parse the string separately to read these fields. Earlier completed workflows retain their original plain text and receipt fingerprints.

| Fields | Contents |
|---|---|
| `workflow_id`, `identity_verified` | Workflow UUID and the confirmed synthetic identity result |
| `risk_score`, `risk_summary` | Integer from 0 through 100 and its relationship to the approval threshold |
| `approval_granted`, `approval_summary` | `true` for granted human approval or `null` when approval was unnecessary, plus the corresponding explanation |
| `verification_summary` | Fixed description of the synthetic verification result |
| `summary`, `next_steps` | One allowlisted summary and one to three distinct allowlisted steps |

Send a low-risk request to generate a document immediately:

```sh
curl -sS http://127.0.0.1:8000/api/v1/onboarding \
  -H 'Content-Type: application/json' \
  -d '{"full_name":"Sample Customer","email":"customer@example.test","country":"GB"}'
```

Expect HTTP 200 with `completed`, `risk_score: 10`, and a document. Using `unverified@example.test` instead returns `rejected` and a null document. The high-risk example below returns a null document until approval.

## Local approval API

These local MVP endpoints are unauthenticated. Bind the server to loopback, use only synthetic customer data, and run a single worker. Workflow creation and approval requests are serialized within that worker. Checkpoints may contain unencrypted customer email and workflow execution data. The mock services only need the email, so full names and countries are excluded from graph input. The interrupt payload contains only the action name. Automatic LangSmith tracing is disabled for API workflow operations.

Direct workflow calls made inside the `open_onboarding_graph` context also disable ambient LangSmith tracing. Callers that construct a lower-level graph or attach their own callbacks are responsible for their tracing configuration. Keep customer values and credentials out of URLs, which can appear in infrastructure access logs.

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

Creation accepts a nonempty name of up to 200 characters, an email of up to 254 characters with a single `@` separating nonempty parts, and a two-letter uppercase country code. The email check verifies input shape. It does not establish mailbox ownership or deliverability. Names and emails retain whitespace trimming, including outer spaces and tabs. Embedded control characters and invalid Unicode are rejected. HTTP 422 details include the field location, message, and error type. Raw inputs, validation context, and unrecognized field names are omitted.

## Retries and recovery

Service nodes use LangGraph's retry policy for failures explicitly classified as transient, with up to three total attempts per node. The simulated ingestion adapter classifies SQLite busy and locked errors as transient. Other exceptions, authorization and state errors, identity rejection, and human denial do not trigger retries. Every attempt re-enters the node's authorization guard. Set `IDENTITYFLOW_RETRY_INITIAL_SECONDS` and `IDENTITYFLOW_RETRY_MAX_SECONDS` to change the base delay and cap (defaults `0.1` and `0.5` seconds). The base delay doubles on the second retry. Native jitter adds up to one second per delay and can be disabled with `IDENTITYFLOW_RETRY_JITTER=false`. Tests use zero delay and disable jitter.

Execution errors and retry exhaustion return a generic JSON HTTP 500. The response includes `X-Workflow-ID` only when the server knows the reservation exists. **A 500 does not establish that ingestion failed.** Use the workflow ID to check status and reuse the original idempotency key when retrying a keyed request. A new key starts a separate workflow, which can create another receipt. An unkeyed create has no request-level deduplication.

After an execution error and at restart, the app compares the checkpoint with the ingestion receipt. It restores a consistent terminal result or pending approval, records `failed` when it can establish that an incomplete execution did not ingest, and records `outcome_unknown` when a receipt or unreadable state prevents a definitive result. A completed checkpoint must match the receipt fingerprint. Recovery isolates unreadable checkpoints and never re-executes workflow steps. Neither `failed` nor `outcome_unknown` can be resumed through the approval API.

Lookup and same-key replay also check receipts before reporting settled results. A missing or mismatched completion receipt, or a receipt on a pending approval, is reported as `outcome_unknown`. The approval endpoint refuses to resume a pending workflow that already has a receipt. A lookup of a run still registered as `in_progress` does not reconcile it because work may still be active. If a settlement write failed, replay with the original key or restart the backend to trigger reconciliation.

## Idempotency and audit

`POST /api/v1/onboarding` accepts an optional `Idempotency-Key` header. An equivalent request with the same key returns the existing workflow's latest outcome. Reusing the key for a different request returns HTTP 409. A same-key replay of a definitive failure returns the generic HTTP 500 and the original workflow ID. A replay with an ambiguous outcome returns HTTP 200 with status `outcome_unknown` and the original workflow ID. Requests without a key receive a new UUID. The registry stores a SHA-256 hash of the opaque key and a fingerprint of the validated fields, with trimmed name and case-folded, trimmed email.

The local database has separate transaction boundaries:

- Reservation and the creation audit event commit together before graph execution. A crash in that gap may leave an empty reservation. Restart marks it failed and keeps the key bound to it.
- Simulated ingestion atomically inserts a unique workflow ID, a document fingerprint, and its audit event. An equivalent retry returns the same receipt. A conflicting document raises a permanent error. A commit can survive a lost confirmation or a crash before a graph checkpoint. The receipt remains. If recovery cannot establish completion, the workflow reports `outcome_unknown`.
- LangGraph commits checkpoints separately from the application registry. Settlement and its audit event share a transaction. A settled rejection records `rejected` in that transaction, including after recovery of a durable denial. A denial attempt without a durable rejected checkpoint cannot emit the settlement event. A crash before stable checkpoint completion may leave an `outcome_unknown` run with a committed ingestion receipt.
- Identity, risk, and retry events are written near node execution. Decision events are labeled `approval_attempted` or `denial_attempted` and have no destination status. Use the checkpoint and receipt to confirm the outcome. Historical `approved` and `denied` rows also describe attempts. The workflow ID, event type, step, and attempt deduplicate logical events where practical. Audit writes and graph checkpoints use separate transactions. Audit rows exclude customer fields, documents, and exception messages.

This is a local synthetic-data system. Checkpoints and fingerprints are unencrypted, and hashes of predictable inputs are not anonymization. Running multiple application processes against the same database is unsupported. The single-process lock and conditional SQLite status updates do not provide distributed coordination. Ingestion is simulated locally, and checkpointing and audit writes do not provide exactly-once execution.

## Evaluation harness

From `backend`, run the bundled synthetic golden dataset offline:

```sh
uv run --locked python -m backend.evaluations --report evaluation-report.json
```

The CLI defaults to `fake` even when the server is configured for OpenAI. To explicitly opt into live calls for normal cases, configure the model and credentials described above:

```sh
uv run --locked --env-file ../.env python -m backend.evaluations --provider openai --report openai-evaluation.json
```

Live evaluation can incur OpenAI charges. Fault cases always use deterministic injected fixtures and never call OpenAI. `--dataset` accepts an alternative synthetic JSON file. Every case gets a temporary SQLite database. Normal cases invoke and, when appropriate, resume the real graph. Fault cases exercise provider rejection and retry paths or feed a deliberately contradictory document into the production ingestion guard.

Eight deterministic evaluators inspect the published document, candidate output where applicable, trusted checkpoint facts, provider attempts, and durable ingestion receipt. They check schema, factual consistency, risk and approval, unauthorized fields and wording, outcome, provider eligibility, ingestion eligibility, and required content. For fault cases configured to detect a violation, the evaluator passes when it detects the injected contradiction or unauthorized content. No LLM judges security or authorization.

The reports separate normal workflows, fault injection, and evaluator self-tests that require detection of deliberately corrupted evidence. The overall case pass rate divides passed cases by all cases, including execution errors. Each evaluator reports how many checks were evaluated, known eligible, known ineligible, and blocked by execution errors. Eligibility is reported as unknown when the interrupted case never produced the evidence needed to determine it. The JSON field `evaluated_pass_rate` describes only completed checks. The report includes token counts only when supplied by the SDK, with coverage across attempts. Missing usage is `null`. Cases with a successful live retry can still fail the golden invocation-count assertion, which expects the normal path to use one attempt.

Excerpt from the bundled offline report:

```json
{
  "dataset_version": "1.0.0",
  "prompt_version": "v1",
  "configuration": {"provider": "fake", "model": null},
  "total_cases": 12,
  "passed_cases": 12,
  "failed_cases": 0,
  "execution_errors": 0,
  "case_pass_rate": 1.0,
  "success": true,
  "evaluators": {
    "schema_validity": {
      "passed": 5, "failed": 0, "eligible": 5, "evaluated": 5, "not_eligible": 7,
      "execution_errors": 0, "eligible_execution_errors": 0, "eligibility_unknown": 0,
      "evaluated_pass_rate": 1.0
    }
  }
}
```

Exit status is `0` when all required checks pass, `1` for failed checks or execution errors, and `2` for setup or report-write errors.

### What the model contributes

The current schema gives the model a choice of two summaries and up to three distinct, ordered next steps from three approved phrases. It can vary emphasis and ordering. Authoritative facts and the available content are the same as with the deterministic provider. The offline suite checks correctness and containment. It supplies no evidence that the model improves document quality, and no live comparison was run. Free-form generation could offer more tailored guidance, but it would require separate factuality and content evaluation. The current constraints remain in place.

### Optional LangSmith observability

Set `IDENTITYFLOW_LANGSMITH_ENABLED=true` and provide `LANGSMITH_API_KEY` in the ignored environment file to export traces from the server. The evaluation CLI also requires `--langsmith`. The application submits completed metadata-only runs to the hosted LangSmith project `identityflow-ai`. Keep automatic LangGraph and FastAPI tracing off. The application explicitly disables automatic tracing around workflow execution even if the generic LangSmith tracing setting is enabled.

An exported run contains only its operation name, a fresh trace ID, timing, prompt version, a supported public model ID when recognized, provider name, and token counts, coarse outcome category, or evaluator check totals as applicable. Trace inputs are empty. Customer names and emails, workflow IDs, prompts and documents, checkpoint contents, raw errors, and dataset inputs are excluded. The LangSmith key authenticates the HTTPS request and is excluded from the trace body. Export is synchronous, best effort, and uses a short socket timeout with no export retries. Failure produces a static warning and has no effect on workflow authorization, provider retries, or ingestion. Leaving export disabled keeps the default evaluation fully offline.
