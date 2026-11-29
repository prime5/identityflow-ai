from uuid import UUID

from backend.models import CustomerRequest

HIGH_RISK_THRESHOLD = 70


def mock_verify_identity(customer: CustomerRequest) -> bool:
    return customer.email.casefold() != "unverified@example.test"


def mock_assess_risk(customer: CustomerRequest) -> tuple[int, list[str]]:
    if customer.email.casefold() == "high-risk@example.test":
        return 90, ["Synthetic high-risk scenario"]
    return 10, []


def mock_generate_document(workflow_id: UUID) -> str:
    return f"Mock onboarding document for workflow {workflow_id}"


def mock_ingest_customer(customer: CustomerRequest, document: str) -> None:
    """Simulate accepting the customer and document without storing either."""
