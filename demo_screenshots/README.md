# IdentityFlow AI demo screenshots

Captured on December 3, 2026, using synthetic customer data. Each image shows the workflow snapshot displayed by the dashboard.

| Screenshot | Expected workflow outcome |
| --- | --- |
| [01 · Low-risk onboarding](01-low-risk-completed.png) | **Completed.** A risk score of 10 skips human approval and allows document generation and simulated ingestion. |
| [02 · Identity rejection](02-identity-rejected.png) | **Rejected.** The identity check fails, and the remaining stages are skipped. |
| [03 · Awaiting approval](03-awaiting-approval.png) | **Awaiting approval.** A risk score of 90 pauses document generation and ingestion pending a human decision. |
| [04 · Workflow recovered](04-workflow-recovered.png) | **Awaiting approval.** The UUID lookup restores the same pending workflow shown in screenshot 03. |
| [05 · Approved workflow](05-approved-completed.png) | **Completed.** The recovered high-risk workflow completes after approval. Its synthetic document is expanded. |
| [06 · Human denial](06-human-denied.png) | **Rejected.** The displayed workflow was denied, so document generation and ingestion are skipped. The lookup field still contains the earlier workflow's UUID. |
