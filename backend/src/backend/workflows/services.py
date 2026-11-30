import sqlite3
from uuid import UUID

from backend.workflows.storage import WorkflowStore

HIGH_RISK_THRESHOLD = 70


class TransientServiceError(RuntimeError):
    """An explicitly retryable service failure."""


def mock_verify_identity(email: str) -> bool:
    return email.casefold() != "unverified@example.test"


def mock_assess_risk(email: str) -> tuple[int, list[str]]:
    if email.casefold() == "high-risk@example.test":
        return 90, ["Synthetic high-risk scenario"]
    return 10, []


def mock_generate_document(workflow_id: UUID) -> str:
    return f"Mock onboarding document for workflow {workflow_id}"


def ingest_customer(workflow_id: UUID, document: str, store: WorkflowStore) -> UUID:
    """Persist the simulated receipt, without storing the customer or document."""
    try:
        return store.ingest(workflow_id, document)
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", 0)
        if (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
    raise TransientServiceError("Ingestion store temporarily unavailable") from None
