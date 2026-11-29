import logging
from uuid import uuid4

from fastapi import APIRouter, HTTPException, status

from backend.models import CustomerRequest, OnboardingResponse, WorkflowStatus
from backend.workflows.onboarding import onboarding_graph

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")


@router.post(
    "/onboarding",
    status_code=status.HTTP_200_OK,
    responses={500: {"description": "Unexpected workflow execution failure"}},
)
def create_onboarding(customer: CustomerRequest) -> OnboardingResponse:
    """Run onboarding synchronously. Results from skipped steps are returned as null."""
    workflow_id = uuid4()
    try:
        result = onboarding_graph.invoke({"workflow_id": workflow_id, "customer": customer})
        response = OnboardingResponse.model_validate(
            {
                "workflow_id": workflow_id,
                "status": result["status"],
                "identity_verified": result.get("identity_verified"),
                "risk_score": result.get("risk_score"),
                "risk_reasons": result.get("risk_reasons"),
                "document": result.get("generated_document"),
            },
            strict=True,
        )
        if response.status not in (
            WorkflowStatus.COMPLETED,
            WorkflowStatus.REJECTED,
            WorkflowStatus.AWAITING_APPROVAL,
        ):
            raise ValueError("Onboarding workflow returned a nonterminal status")
        return response
    except Exception as exc:
        logger.error("Onboarding workflow %s failed (%s)", workflow_id, type(exc).__name__)

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Onboarding workflow failed",
    ) from None
