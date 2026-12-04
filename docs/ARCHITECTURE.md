# Architecture

## Components

```mermaid
flowchart LR
    Browser["React dashboard with TypeScript"] -->|Local HTTP on loopback| Nginx["Nginx static assets and API proxy"]
    Nginx -->|Health and onboarding routes| API["FastAPI and Pydantic"]
    API --> Graph["LangGraph workflow"]
    API --> Registry["SQLite workflow registry and settlement audit"]
    Graph --> Checkpoint["SQLite graph checkpoints"]
    Graph --> Receipt["SQLite ingestion receipts and audit"]
    Graph --> Provider["Document provider abstraction"]
    Provider --> Fake["Deterministic offline provider"]
    Provider -.-> OpenAI["Optional OpenAI Structured Outputs"]
    CLI["Offline evaluation CLI"] --> Graph
    CLI -.-> Telemetry["Optional metadata-only LangSmith exporter"]
    Provider -.-> Telemetry
```

The FastAPI application is a modular monolith. Routing and validation, graph nodes, document providers, persistence, and evaluations have separate interfaces and share one process boundary. The registry, checkpoints, receipts, and audit tables share a local SQLite database with separate transactions. One Uvicorn worker and an in-process lock serialize create and approval requests. Status lookup can read while work is in progress. This keeps coordination explicit for a local demo. Multiple workers or hosts would require a different coordination design.

## Conditional routing

```mermaid
flowchart TD
    Start["Start"] --> Identity{"Synthetic identity verified?"}
    Identity -->|No| Rejected["Rejected"]
    Identity -->|Yes| Risk{"Risk score at least 70?"}
    Risk -->|No| Document["Generate and validate document"]
    Risk -->|Yes| Pause["Checkpoint and await approval"]
    Pause --> Decision{"Human decision"}
    Decision -->|Deny| Rejected
    Decision -->|Approve| Document
    Document --> Ingest["Validate facts and write simulated ingestion receipt"]
    Ingest --> Complete["Completed"]
```

Identity and risk checks use deterministic synthetic services. Application code evaluates the risk threshold and approval state. Routing guards reject inconsistent state. Document generation and ingestion independently check eligibility, and ingestion compares the parsed document against trusted workflow facts before writing. The optional model receives a synthetic risk band and can choose allowlisted wording and next steps. Application code supplies the workflow ID, identity result, score, and approval facts. The provider request supplies no tools and asks OpenAI not to store the response.

Eligible transient service failures receive up to three node attempts. Examples include selected provider network and server errors and SQLite busy or locked errors during ingestion. Refusals, invalid output, quota exhaustion, and authorization failures do not trigger retries. A retried sensitive node rechecks eligibility.

## Durable approval and recovery

```mermaid
sequenceDiagram
    participant UI as Dashboard
    participant API as FastAPI
    participant G as LangGraph
    participant DB as SQLite
    UI->>API: Create high-risk workflow
    API->>DB: Commit reservation and creation audit
    API->>G: Invoke with workflow UUID
    G->>DB: Save checkpoint at approval interrupt
    API->>DB: Settle awaiting approval
    API-->>UI: Return UUID and pending snapshot
    Note over API,DB: Backend restarts with the same database
    UI->>API: Look up workflow UUID
    API->>DB: Read registry, checkpoint and receipt
    API-->>UI: Return pending snapshot
    UI->>API: Submit explicit approve or deny decision
    API->>DB: Claim pending workflow with expected-state transition
    API->>G: Resume the saved checkpoint
    G->>DB: Record decision attempt and checkpoint graph progress
    opt Approved and eligible
        G->>DB: Commit simulated ingestion receipt and audit
    end
    API->>DB: Commit final registry status and settlement audit
    API-->>UI: Return settled snapshot
```

The API checks that the graph is paused at the human approval interrupt before claiming it. A decision-attempt audit row describes a node attempt and can survive a failed checkpoint write. A rejection settlement row records the committed registry transition. A browser timeout or refresh does not cancel an outstanding decision. After an ambiguous response, the dashboard reconciles by lookup and requires an explicit refresh before reconsidering a still-pending decision. It never retries the decision automatically.

## Idempotency and failure boundaries

```mermaid
flowchart TD
    Request["Onboarding request and optional idempotency key"] --> Reservation["Transaction 1 - Registry reservation and creation audit"]
    Reservation --> Existing{"Existing key?"}
    Existing -->|Different fingerprint| Conflict["HTTP 409"]
    Existing -->|Equivalent request| Lookup["Read or reconcile the existing UUID"]
    Existing -->|New reservation| Nodes["Graph executes eligible nodes"]
    Nodes --> Checkpoints["Separate synchronous graph checkpoints"]
    Nodes --> Receipt["Separate receipt and ingestion audit transaction"]
    Checkpoints --> Settlement["Separate registry settlement and audit transaction"]
    Receipt --> Settlement
    Lookup --> Compare["Compare checkpoint and receipt if needed"]
    Settlement -.->|Failure or startup recovery| Compare
    Compare --> Consistent["Consistent saved outcome"]
    Compare --> Failed["Failed when incomplete and no receipt exists"]
    Compare --> Unknown["Outcome unknown when evidence is inconsistent or unreadable"]
```

The registry binds the hashed optional key to a fingerprint of normalized input. Without a key, each create reserves a new UUID. Ingestion deduplicates by UUID and checks the document fingerprint. A receipt can commit before a checkpoint or final registry update, so a failed response can follow a committed ingestion. Recovery examines durable evidence and does not replay graph steps. Completed results require a matching receipt. Lookup of an active `in_progress` registration does not reconcile it. A same-key replay or backend restart can reconcile a run left in that state after a failed settlement. These boundaries provide local deduplication and recovery without a distributed exactly-once guarantee.

## Evaluation and telemetry

The offline CLI runs synthetic workflows and fault fixtures in temporary SQLite databases. Deterministic evaluators check workflow outcomes, document facts, provider eligibility, and ingestion evidence. Reports separate normal workflows, fault injection, and evaluator self-tests. Execution errors count against overall case success. These results measure the bundled fixtures. Live-provider accuracy and quality gains remain unverified.

Ambient LangSmith tracing is disabled in the supported workflow execution paths. Optional application telemetry exports allowlisted timing, provider metadata, outcome and usage counts, without raw customer fields, prompts, documents, workflow UUIDs, or exceptions. The live export has not been independently verified.

See the [backend reference](../backend/README.md) for API behavior and recovery windows and the [threat model](THREAT-MODEL.md) for deployment limitations.
