import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Request, status
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from langsmith import tracing_context

from backend.models import ApprovalRequest, CustomerRequest, OnboardingResponse, WorkflowStatus
from backend.workflows.services import HIGH_RISK_THRESHOLD
from backend.workflows.storage import (
    IdempotencyConflict,
    WorkflowStore,
    WorkflowTransitionConflict,
    fingerprint,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1")


@contextmanager
def workflow_execution(
    workflow_id: UUID,
    *,
    reservation_known: bool = False,
    on_error: Callable[[], object] | None = None,
) -> Iterator[None]:
    try:
        with tracing_context(enabled=False, parent=False):
            yield
        return
    except Exception as exc:
        logger.error("Onboarding workflow %s failed (%s)", workflow_id, type(exc).__name__)
    if on_error is not None:
        try:
            on_error()
        except Exception as exc:
            logger.error(
                "Onboarding workflow %s outcome could not be persisted (%s)",
                workflow_id,
                type(exc).__name__,
            )

    raise workflow_failed(workflow_id if reservation_known else None) from None


def workflow_failed(workflow_id: UUID | None = None) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Onboarding workflow failed",
        headers={"X-Workflow-ID": str(workflow_id)} if workflow_id is not None else None,
    )


def workflow_config(workflow_id: UUID) -> RunnableConfig:
    return {"configurable": {"thread_id": str(workflow_id)}}


def workflow_response(
    workflow_id: UUID, values: dict, *, paused: bool, running: bool = False, failed: bool = False
) -> OnboardingResponse:
    if values and values["workflow_id"] != workflow_id:
        raise ValueError("Workflow ID does not match checkpoint")

    workflow_status = values.get("status")
    if failed:
        workflow_status = WorkflowStatus.FAILED
    elif running and workflow_status in (None, WorkflowStatus.AWAITING_APPROVAL):
        workflow_status = WorkflowStatus.IN_PROGRESS if values else WorkflowStatus.PENDING

    response = OnboardingResponse.model_validate(
        {
            "workflow_id": workflow_id,
            "status": workflow_status,
            "identity_verified": values.get("identity_verified"),
            "risk_score": values.get("risk_score"),
            "risk_reasons": values.get("risk_reasons"),
            "document": values.get("generated_document"),
        },
        strict=True,
    )
    score = response.risk_score
    approval = values.get("approval_granted")
    assessed = score is not None and response.risk_reasons is not None
    high_risk = score is not None and score >= HIGH_RISK_THRESHOLD
    match response.status:
        case WorkflowStatus.COMPLETED:
            valid = (
                not paused
                and response.identity_verified is True
                and assessed
                and (approval is True if high_risk else "approval_granted" not in values)
                and response.document
                and response.document.strip()
            )
        case WorkflowStatus.REJECTED:
            valid = (
                not paused
                and response.document is None
                and (
                    (
                        response.identity_verified is True
                        and assessed
                        and high_risk
                        and approval is False
                    )
                    or (
                        response.identity_verified is False
                        and score is None
                        and response.risk_reasons is None
                        and "approval_granted" not in values
                    )
                )
            )
        case WorkflowStatus.AWAITING_APPROVAL:
            valid = (
                paused
                and response.identity_verified is True
                and assessed
                and high_risk
                and response.document is None
                and "approval_granted" not in values
            )
        case _:
            valid = failed or running
    if not valid:
        raise ValueError("Inconsistent onboarding workflow result")
    return response


def checkpoint_outcome(
    graph: CompiledStateGraph, store: WorkflowStore, workflow_id: UUID
) -> WorkflowStatus:
    with tracing_context(enabled=False, parent=False):
        receipt = store.ingestion_fingerprint(workflow_id)
        snapshot = graph.get_state(workflow_config(workflow_id))

    incomplete = WorkflowStatus.OUTCOME_UNKNOWN if receipt else WorkflowStatus.FAILED
    if not snapshot.created_at or any(task.error is not None for task in snapshot.tasks):
        return incomplete
    paused = bool(snapshot.interrupts) and snapshot.next == ("human_approval",)
    if (snapshot.next or snapshot.interrupts) and not paused:
        return incomplete

    response = workflow_response(workflow_id, snapshot.values, paused=paused)
    return verify_receipt(response, receipt).status


def verify_receipt(response: OnboardingResponse, receipt: str | None) -> OnboardingResponse:
    if response.status is WorkflowStatus.COMPLETED:
        consistent = response.document is not None and receipt == fingerprint(response.document)
    else:
        consistent = receipt is None
    if not consistent:
        return OnboardingResponse(
            workflow_id=response.workflow_id, status=WorkflowStatus.OUTCOME_UNKNOWN
        )
    return response


def reconcile_workflow(
    graph: CompiledStateGraph,
    store: WorkflowStore,
    workflow_id: UUID,
    *,
    expected: WorkflowStatus,
) -> WorkflowStatus:
    try:
        recovered = checkpoint_outcome(graph, store, workflow_id)
    except Exception as exc:
        logger.error(
            "Onboarding workflow %s could not be read (%s)", workflow_id, type(exc).__name__
        )
        recovered = WorkflowStatus.OUTCOME_UNKNOWN
    store.transition(workflow_id, recovered, expected=expected)
    return recovered


def recover_interrupted_runs(graph: CompiledStateGraph, store: WorkflowStore) -> None:
    """Reconcile durable checkpoints after restart without re-executing tasks."""
    for workflow_id, expected in store.recovery_candidates():
        try:
            reconcile_workflow(graph, store, workflow_id, expected=expected)
        except Exception as exc:
            logger.error(
                "Onboarding workflow %s could not be reconciled (%s)",
                workflow_id,
                type(exc).__name__,
            )


@router.post(
    "/onboarding",
    responses={500: {"description": "Unexpected workflow execution failure"}},
)
def create_onboarding(
    customer: CustomerRequest,
    request: Request,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=255)] = None,
) -> OnboardingResponse:
    """Run onboarding synchronously. Skipped results are null."""
    workflow_id = uuid4()
    graph = request.app.state.onboarding_graph
    store = request.app.state.workflow_store
    key_hash = request_fingerprint = None
    if idempotency_key is not None:
        key_hash = fingerprint(idempotency_key)
        request_fingerprint = fingerprint(
            json.dumps([customer.full_name, customer.email.casefold(), customer.country])
        )
    with request.app.state.workflow_lock:
        with workflow_execution(workflow_id):
            try:
                reservation = store.reserve(workflow_id, key_hash, request_fingerprint)
            except IdempotencyConflict:
                reservation = None
        if reservation is None:
            raise HTTPException(status_code=409, detail="Idempotency key is already in use")
        workflow_id, persisted_status, created = reservation
        if not created:
            if persisted_status in (WorkflowStatus.IN_PROGRESS, WorkflowStatus.OUTCOME_UNKNOWN):
                with workflow_execution(workflow_id, reservation_known=True):
                    persisted_status = reconcile_workflow(
                        graph, store, workflow_id, expected=persisted_status
                    )
            if persisted_status is WorkflowStatus.FAILED:
                raise workflow_failed(workflow_id)
            if persisted_status is WorkflowStatus.OUTCOME_UNKNOWN:
                return OnboardingResponse(workflow_id=workflow_id, status=persisted_status)
            with workflow_execution(workflow_id, reservation_known=True):
                snapshot = graph.get_state(workflow_config(workflow_id))
                response = workflow_response(
                    workflow_id, snapshot.values, paused=bool(snapshot.interrupts)
                )
                return verify_receipt(response, store.ingestion_fingerprint(workflow_id))

        with workflow_execution(
            workflow_id,
            reservation_known=True,
            on_error=partial(
                reconcile_workflow, graph, store, workflow_id, expected=WorkflowStatus.IN_PROGRESS
            ),
        ):
            result = graph.invoke(
                {"workflow_id": workflow_id, "customer_email": customer.email},
                config=workflow_config(workflow_id),
                durability="sync",
            )
            response = workflow_response(
                workflow_id, result, paused=bool(result.get("__interrupt__"))
            )
            store.transition(workflow_id, response.status, expected=WorkflowStatus.IN_PROGRESS)
            return response


@router.get("/onboarding/{workflow_id}")
def get_onboarding(workflow_id: UUID, request: Request) -> OnboardingResponse:
    """Read the latest persisted status. This local MVP endpoint is unauthenticated."""
    store = request.app.state.workflow_store
    with workflow_execution(workflow_id):
        persisted_status = store.status(workflow_id)
    if persisted_status in (
        WorkflowStatus.IN_PROGRESS,
        WorkflowStatus.FAILED,
        WorkflowStatus.OUTCOME_UNKNOWN,
    ):
        return OnboardingResponse(workflow_id=workflow_id, status=persisted_status)
    with workflow_execution(workflow_id, reservation_known=persisted_status is not None):
        snapshot = request.app.state.onboarding_graph.get_state(workflow_config(workflow_id))
        if snapshot.created_at is not None:
            response = workflow_response(
                workflow_id,
                snapshot.values,
                paused=bool(snapshot.interrupts),
                running=bool(snapshot.next and not snapshot.interrupts),
                failed=any(task.error is not None for task in snapshot.tasks),
            )
            if response.status in (WorkflowStatus.PENDING, WorkflowStatus.IN_PROGRESS):
                return response
            return verify_receipt(response, store.ingestion_fingerprint(workflow_id))
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")


@router.post("/onboarding/{workflow_id}/approval")
def approve_onboarding(
    workflow_id: UUID, decision: ApprovalRequest, request: Request
) -> OnboardingResponse:
    """Approve or deny a paused workflow. This local MVP endpoint is unauthenticated."""
    graph = request.app.state.onboarding_graph
    store = request.app.state.workflow_store
    config = workflow_config(workflow_id)
    with request.app.state.workflow_lock:
        with workflow_execution(workflow_id):
            persisted_status = store.status(workflow_id)
        with workflow_execution(workflow_id, reservation_known=persisted_status is not None):
            snapshot = graph.get_state(config)
        if persisted_status is None and snapshot.created_at is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")
        if (
            persisted_status not in (None, WorkflowStatus.AWAITING_APPROVAL)
            or snapshot.values.get("status") is not WorkflowStatus.AWAITING_APPROVAL
            or snapshot.next != ("human_approval",)
            or not snapshot.interrupts
            or any(task.error is not None for task in snapshot.tasks)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Workflow is not awaiting approval"
            )
        with workflow_execution(workflow_id, reservation_known=persisted_status is not None):
            workflow_response(workflow_id, snapshot.values, paused=True)
            claimed = False
            if store.ingestion_fingerprint(workflow_id) is None:
                try:
                    store.transition(
                        workflow_id, WorkflowStatus.IN_PROGRESS, expected=persisted_status
                    )
                except WorkflowTransitionConflict:
                    pass
                else:
                    claimed = True
        if not claimed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Workflow is not awaiting approval"
            )
        with workflow_execution(
            workflow_id,
            reservation_known=True,
            on_error=partial(
                reconcile_workflow, graph, store, workflow_id, expected=WorkflowStatus.IN_PROGRESS
            ),
        ):
            result = graph.invoke(
                Command(resume=decision.model_dump()), config=config, durability="sync"
            )
            if result.get("__interrupt__"):
                raise ValueError("Onboarding workflow unexpectedly paused after approval")
            response = workflow_response(workflow_id, result, paused=False)
            store.transition(workflow_id, response.status, expected=WorkflowStatus.IN_PROGRESS)
            return response
