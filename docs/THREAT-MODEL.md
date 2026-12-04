# Threat model

## Scope, assets, and boundaries

IdentityFlow AI is an unauthenticated local demo for synthetic data. In Compose, Nginx publishes only `127.0.0.1:5173`. FastAPI is reachable on the Compose network, with one Uvicorn worker and local SQLite storage. Local HTTP provides no transport encryption. The model does not cover a hostile host, a compromised container runtime, or a shared deployment.

Assets include submitted customer fields, workflow UUIDs and decisions, checkpoints, generated documents, ingestion receipts, audit records, and optional provider credentials. The browser crosses a local HTTP boundary to Nginx and FastAPI. The API crosses persistence boundaries when writing registries, graph checkpoints, and receipts. External boundaries exist only when a network provider or telemetry exporter is enabled. Build and CI tooling also consume external packages, container images, and advisory data.

## Threats and implemented controls

| Threat | Implemented controls | Residual risk |
| --- | --- | --- |
| Unauthorized workflow progression | Deterministic identity and risk checks, strict approval booleans, state guards in routing and sensitive nodes, and fact validation before ingestion | The checks simulate identity and risk. They do not establish anyone’s identity or authorization. |
| LLM output manipulation or tool execution | Optional OpenAI adapter sends a synthetic risk band, supplies no tools, validates structured output, and restricts wording and next steps. The application supplies and verifies workflow facts. | Schema and wording checks do not establish live-provider quality. A provider can refuse, fail, or return invalid output. |
| Duplicate execution and ambiguous failure | An optional key binds normalized input to a UUID, and simulated ingestion deduplicates by UUID and fingerprint. Recovery compares durable evidence and can return `outcome_unknown`. | Keyless creates allocate new UUIDs. A response can fail after ingestion commits. Separate writes preclude a distributed exactly-once guarantee. |
| Approval bypass or concurrent decisions | The API checks the interrupt and checkpoint, serializes mutations with a process-local lock, and claims the workflow using an expected-state transition. An unexpected receipt blocks approval. Attempt and rejection settlement events have distinct meanings. | A local client with a workflow UUID can request a decision. The lock is scoped to one process. A client timeout does not cancel the original request. |
| Data or credential exposure | HTTP 422 details omit submitted values and unrecognized field names. Workflow errors and audit events omit raw customer fields and exception messages. Supported graph paths disable ambient tracing. Optional telemetry is allowlisted and provider credentials stay on the backend. | Infrastructure access logs can record URLs. Keep sensitive values out of URLs. Custom graph callbacks or instrumentation can introduce additional exposure. |
| DNS rebinding, framing, or browser content injection | Nginx rejects unexpected Host values, including absolute-form requests with an unexpected Host. It suppresses the HTTP version and sets a same-origin CSP with `frame-ancestors 'none'`, `X-Frame-Options: DENY`, and `nosniff`. The dashboard renders document content as text. | Host checks and browser headers do not authenticate local clients. Development server configuration differs from the Compose proxy. |
| Unauthenticated approval and lookup | Loopback-only publication and an unpublished backend narrow access in the Compose configuration. | UUIDs are identifiers. Anyone who can reach the service and knows a UUID can look up snapshots or submit an eligible decision. |
| Unencrypted persistence | The backend runs as a non-root container user and stores SQLite in a local named volume. Audit payloads omit raw customer fields. | Checkpoints can include customer email and documents. Access to the host or volume can expose them. Hashes of predictable inputs do not anonymize them. |
| Supply-chain vulnerabilities | Dependency lockfiles, pinned multi-platform base digests and full-SHA CI actions constrain inputs. CI audits npm and scans built runtime images with checksum-verified Trivy, retaining reports and failing on fixable critical findings. | Advisory coverage and package availability change. A passing gate can coexist with known vulnerabilities. Alpine updates resolve against its supported package repositories. |

## Point-in-time vulnerability evidence

The final Day 6 local ARM64 scan found zero findings in the rebuilt Nginx runtime after supported Alpine updates cleared the 13 fixable high-severity findings in the initial Nginx 1.30 candidate. Both npm audits reported zero vulnerabilities, and pip-audit reported zero advisories for the locked Python runtime and development sets. These results apply to the scanned inputs and advisory databases at that time.

The Debian Bookworm backend image scan reported **2 critical and 100 high OS package findings**, with fixes listed for six high findings. Bundled pip had five medium and one low finding, separate from the locked Python dependencies. Trivy listed no Bookworm fix for either critical finding:

- SQLite CVE-2025-7458 requires arbitrary SQL execution. The application uses parameterized SQL and provides no SQL console. [Debian advisory](https://security-tracker.debian.org/tracker/CVE-2025-7458)
- Trivy flags zlib CVE-2023-45853. Debian says its Bookworm zlib build omits the affected MiniZip component. [Debian advisory](https://security-tracker.debian.org/tracker/CVE-2023-45853)

These observations limit the applicability assessment. They do not establish exploitability across every runtime path. Backend base migration and non-root Nginx remain deferred. To refresh the evidence, inspect the official image tag with `docker buildx imagetools inspect IMAGE:TAG`, verify the top-level index covers Linux ARM64 and AMD64, update the pinned digest, then rebuild and run `python3 scripts/smoke-compose.py --scan-dir runtime-image-scans` with Trivy 0.77.0. Review both reports, including unfixed findings.

Use synthetic data on a trusted host, keep the stack on loopback, and keep a single backend worker. Authentication, TLS, encrypted storage, and distributed coordination would require additional design and verification. See the [architecture](ARCHITECTURE.md) and [backend reference](../backend/README.md).
