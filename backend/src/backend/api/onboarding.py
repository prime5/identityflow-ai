from uuid import uuid4

from fastapi import APIRouter, status

from backend.models import CustomerRequest, OnboardingResponse, WorkflowStatus

router = APIRouter(prefix="/api/v1")


@router.post("/onboarding", status_code=status.HTTP_201_CREATED)
def create_onboarding(customer: CustomerRequest) -> OnboardingResponse:
    return OnboardingResponse(workflow_id=uuid4(), status=WorkflowStatus.PENDING)
