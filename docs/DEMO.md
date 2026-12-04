# Reproduce the IdentityFlow AI demo

The results below were observed manually on December 3, 2026. The [screenshot index](../demo_screenshots/README.md) shows the original captures. The workflow UUIDs in those images belong to that run. Use the UUID returned by your own run.

## Start the offline stack

Run from the repository root with Docker and Compose 2.30 or later. The demo uses loopback port 5173 and synthetic data. The API replay example and smoke test also require Python 3.

```sh
demo_env=$(mktemp)
printf '%s\n' 'IDENTITYFLOW_DOCUMENT_PROVIDER=fake' 'IDENTITYFLOW_LANGSMITH_ENABLED=false' > "$demo_env"
export IDENTITYFLOW_BACKEND_ENV_FILE="$demo_env"

docker compose config --quiet
docker compose up --build -d --wait --wait-timeout 75
docker compose ps
curl -fsS http://127.0.0.1:5173/health
```

Expect both containers to be healthy and the proxied health endpoint to return `{"status":"healthy","service":"identityflow-ai"}`. Open [the dashboard](http://127.0.0.1:5173) and check that it shows **Backend connected**. Run `docker compose logs backend frontend` if startup fails.

## Walk through the dashboard

In **New customer**, enter the listed name, email and country code, then select **Start onboarding**. Use **Clear form** between customer submissions. Stage labels in the dashboard are inferred from the returned snapshot.

| Synthetic input | Expected outcome | Manual evidence |
| --- | --- | --- |
| Alice Morgan · `alice@example.test` · `US` | `completed`, risk 10, human approval skipped | [Low-risk completion](../demo_screenshots/01-low-risk-completed.png) |
| Bob Taylor · `unverified@example.test` · `US` | `rejected` at identity verification, all downstream stages skipped | [Identity rejection](../demo_screenshots/02-identity-rejected.png) |
| Charlie Wilson · `high-risk@example.test` · `US` | `awaiting_approval`, risk 90, document and ingestion not reached | [Pending approval](../demo_screenshots/03-awaiting-approval.png) |

Copy Charlie’s **Workflow ID** from your snapshot and keep the current Compose project and volume. Run:

```sh
docker compose restart backend
docker compose up -d --wait --wait-timeout 75
curl -fsS http://127.0.0.1:5173/health
```

1. Reload the browser. Under **Recover a workflow**, paste the UUID you just copied and select **Look up workflow**. Expect the same UUID, risk score 90, and `awaiting_approval`. [Recovered workflow](../demo_screenshots/04-workflow-recovered.png)
2. Select **Approve**. Expect `completed` with the same UUID and risk score. Expand **Synthetic onboarding document** and confirm that the document records the same UUID, successful synthetic identity verification, score 90, and approval granted. [Approved workflow](../demo_screenshots/05-approved-completed.png)
3. Submit Diana Smith, `high-risk@example.test`, `US` as a new customer. Select **Deny** on her pending workflow. Expect `rejected`, human approval marked denied, and document generation and ingestion skipped. The recovered UUID may remain in the lookup field. Read Diana’s UUID from the **Workflow snapshot**. [Human denial](../demo_screenshots/06-human-denied.png)

## Replay a request with the same key

This reproduces the manually observed Ethan Davis scenario. The script creates a fresh idempotency key, sends the same JSON twice and checks the returned responses. The backend assigns the workflow UUID.

```sh
python3 - <<'PY'
import json
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

url = "http://127.0.0.1:5173/api/v1/onboarding"
key = str(uuid4())
body = json.dumps({
    "full_name": "Ethan Davis",
    "email": "ethan@example.test",
    "country": "US",
}).encode()

def create():
    request = Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Idempotency-Key": key,
    })
    with urlopen(request, timeout=15) as response:
        assert response.status == 200, response.status
        return json.load(response)

first, replay = create(), create()
assert first == replay, (first, replay)
assert first["status"] == "completed" and first["risk_score"] == 10, first
print("Same completed response and workflow UUID:", UUID(first["workflow_id"]))
PY
```

This comparison checks same-key replay for two successful requests. It does not establish exactly-once execution under crashes or ambiguous failures.

## Run automated checks

With Python 3.12 and uv 0.12.5 available, run the bundled offline evaluations:

```sh
(cd backend && uv sync --locked && \
  uv run --locked python -m backend.evaluations --provider fake --report evaluation-report.json)
```

Expect 12 passing cases and zero execution errors. The Docker smoke test uses a separate Compose project, loopback port, and disposable SQLite volume:

```sh
python3 scripts/smoke-compose.py
```

The smoke test asserts proxy and Host-header behavior, workflow outcomes, same-key replay, and recovery and approval after backend restart. These are automated assertions separate from the manual walkthrough. See the [verification summary](../README.md#verification) for the broader test suite.

## Shut down and keep the demo state

```sh
docker compose down
rm -f "$demo_env"
unset IDENTITYFLOW_BACKEND_ENV_FILE demo_env
```

The named SQLite volume survives shutdown. To look up the same workflow later, start the same Compose project and reuse its UUID. Leave off the `--volumes` flag to preserve that data.
