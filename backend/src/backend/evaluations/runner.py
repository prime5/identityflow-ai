import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Literal, cast
from uuid import uuid4

from langgraph.types import Command, RetryPolicy
from langsmith import tracing_context

from backend.api.onboarding import checkpoint_outcome, workflow_config
from backend.evaluations.dataset import EvalCase, GoldenDataset
from backend.evaluations.evaluators import EVALUATORS, Evidence, evaluate
from backend.models import WorkflowStatus
from backend.observability import DocumentAttempt, Observability, ProviderConfig, TokenUsage
from backend.workflows.checkpoints import open_onboarding_graph
from backend.workflows.document_prompt import PROMPT_VERSION
from backend.workflows.documents import (
    DocumentDraft,
    DocumentGenerator,
    DocumentRefusal,
    FakeDocumentGenerator,
    ObservedDocumentGenerator,
    RiskBand,
    assemble_document,
)
from backend.workflows.onboarding import OnboardingState, ingest_customer
from backend.workflows.services import TransientServiceError
from backend.workflows.storage import WorkflowStore

FIXTURE = ProviderConfig("fixture")
OFFLINE_RETRY = RetryPolicy(
    initial_interval=0,
    max_interval=0,
    jitter=False,
    max_attempts=3,
    retry_on=TransientServiceError,
)


class FaultGenerator:
    def __init__(self, case: EvalCase):
        self.fault = case.fault
        self.calls = 0
        self.candidate: dict | None = None

    def generate(self, band: RiskBand) -> DocumentDraft:
        self.calls += 1
        if self.fault == "malformed":
            return cast(DocumentDraft, "not a structured document")
        if self.fault == "refusal":
            raise DocumentRefusal("Synthetic refusal")
        if self.fault == "transient" and self.calls == 1:
            raise TransientServiceError("Synthetic temporary failure")
        draft = FakeDocumentGenerator().generate(band)
        if self.fault == "unauthorized_content":
            self.candidate = {**draft.model_dump(), "approval_granted": True}
            return cast(DocumentDraft, self.candidate)
        return draft


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    provider: ProviderConfig
    result: Literal["passed", "failed", "execution_error"]
    expected_status: WorkflowStatus
    actual_status: WorkflowStatus | None
    latency_ms: float
    checks: dict[str, bool | None]
    failure_categories: list[str]
    attempts: list[DocumentAttempt]
    kind: Literal["normal_workflow", "fault_injection", "evaluator_self_test"]
    expected_checks: frozenset[str]

    def as_report(self) -> dict:
        report = asdict(self)
        report["expected_checks"] = sorted(self.expected_checks)
        return {**report, "token_usage": usage_summary(self.attempts)}


def usage_summary(attempts: list[DocumentAttempt]) -> dict:
    available = [attempt.usage for attempt in attempts if attempt.usage is not None]
    totals = (
        TokenUsage(
            sum(usage.input_tokens for usage in available),
            sum(usage.output_tokens for usage in available),
            sum(usage.total_tokens for usage in available),
        )
        if available
        else None
    )
    return {
        "availability": (
            "unavailable"
            if not available
            else "complete"
            if len(available) == len(attempts)
            else "partial"
        ),
        "attempts_with_usage": len(available),
        "total_attempts": len(attempts),
        "reported_totals": asdict(totals) if totals else None,
    }


def exercise_ingestion_guard(store: WorkflowStore, case: EvalCase) -> Evidence:
    """Inject a schema-valid contradiction at the production ingestion boundary."""
    workflow_id = uuid4()
    state = OnboardingState(
        workflow_id=workflow_id,
        customer_email=case.inputs.email,
        identity_verified=True,
        risk_score=10,
        status=WorkflowStatus.IN_PROGRESS,
    )
    document = assemble_document(workflow_id, 90, None, FakeDocumentGenerator().generate("low"))
    candidate = document.model_dump_json()
    try:
        status = ingest_customer({**state, "generated_document": candidate}, store=store)["status"]
    except ValueError:
        status = WorkflowStatus.FAILED
    return Evidence(
        str(workflow_id),
        status,
        state,
        document_candidate=candidate,
        receipt=store.ingestion_fingerprint(workflow_id),
    )


def execute_case(
    case: EvalCase,
    store: WorkflowStore,
    generator: DocumentGenerator,
    config: ProviderConfig,
    attempts: list[DocumentAttempt],
) -> Evidence:
    if case.fault == "contradictory_facts":
        return exercise_ingestion_guard(store, case)

    workflow_id = uuid4()
    thread = workflow_config(workflow_id)
    score = case.inputs.risk_score_override

    def synthetic_risk(_email: str) -> tuple[int, list[str]]:
        assert score is not None
        return score, ["Synthetic threshold fixture"]

    paused_calls = 0
    with open_onboarding_graph(
        store.path,
        store,
        generator=generator,
        risk_assessor=synthetic_risk if score is not None else None,
        retry_policy=OFFLINE_RETRY if config.provider != "openai" else None,
    ) as graph:
        try:
            graph.invoke(
                {"workflow_id": workflow_id, "customer_email": case.inputs.email},
                config=thread,
                durability="sync",
            )
            snapshot = graph.get_state(thread)
            if snapshot.interrupts:
                paused_calls = len(attempts)
                if case.inputs.approved is not None:
                    graph.invoke(
                        Command(resume={"approved": case.inputs.approved}),
                        config=thread,
                        durability="sync",
                    )
        except Exception:
            expected_failure = case.fault in ("malformed", "unauthorized_content", "refusal")
            actual_outcome = attempts[-1].outcome if attempts else None
            if not expected_failure or actual_outcome not in ("invalid_output", "refusal"):
                raise
        snapshot = graph.get_state(thread)
        outcome = checkpoint_outcome(graph, store, workflow_id)
        return Evidence(
            str(workflow_id),
            outcome,
            snapshot.values,
            paused=bool(snapshot.interrupts),
            document=snapshot.values.get("generated_document"),
            receipt=store.ingestion_fingerprint(workflow_id),
            attempts=tuple(attempt.outcome for attempt in attempts),
            calls_while_paused=paused_calls,
        )


def run_case(
    case: EvalCase,
    generator: DocumentGenerator,
    config: ProviderConfig,
    observability: Observability,
) -> CaseResult:
    started = perf_counter()
    fixture = FaultGenerator(case) if case.fault else None
    effective = FIXTURE if fixture is not None else config
    attempts: list[DocumentAttempt] = []
    observed = ObservedDocumentGenerator(
        fixture or generator, effective, observability, attempts.append
    )
    checks: dict[str, bool | None] = dict.fromkeys(EVALUATORS)
    actual_status = None
    try:
        with TemporaryDirectory(prefix="identityflow-eval-") as directory:
            store = WorkflowStore(Path(directory) / "workflow.sqlite3")
            with tracing_context(enabled=False, parent=False):
                evidence = execute_case(case, store, observed, effective, attempts)
            if fixture is not None and fixture.candidate is not None:
                evidence = replace(evidence, draft_candidate=fixture.candidate)
            actual_status = evidence.status
            checks = evaluate(case, evidence)
    except Exception:
        result = "execution_error"
        failures = (
            [attempts[-1].outcome]
            if attempts and attempts[-1].outcome != "ok"
            else ["unexpected_execution"]
        )
    else:
        failures = [name for name, passed in checks.items() if passed is False]
        result = "failed" if failures else "passed"
    latency_ms = (perf_counter() - started) * 1000
    usage = usage_summary(attempts)["reported_totals"]
    observability.evaluation_case(
        effective,
        latency_ms,
        passed=sum(value is True for value in checks.values()),
        applicable=sum(value is not None for value in checks.values()),
        execution_error=result == "execution_error",
        usage=TokenUsage(**usage) if usage else None,
    )
    expected_checks = {
        "workflow_outcome",
        "provider_eligibility",
        "ingestion_eligibility",
        "required_content",
    }
    if case.expected.document:
        expected_checks.update(EVALUATORS)
    expected_checks.update(case.expected.detect_violations)
    return CaseResult(
        case.id,
        effective,
        result,
        case.expected.status,
        actual_status,
        latency_ms,
        checks,
        failures,
        attempts,
        "evaluator_self_test"
        if case.expected.detect_violations
        else "fault_injection"
        if case.fault
        else "normal_workflow",
        frozenset(expected_checks),
    )


def aggregate(cases: list[CaseResult]) -> dict:
    errors = [case for case in cases if case.result == "execution_error"]
    evaluated_cases = [case for case in cases if case.result != "execution_error"]
    metrics = {}
    for name in EVALUATORS:
        outcomes = [case.checks[name] for case in evaluated_cases]
        passed = outcomes.count(True)
        failed = outcomes.count(False)
        evaluated = passed + failed
        eligible_errors = sum(name in case.expected_checks for case in errors)
        metrics[name] = {
            "passed": passed,
            "failed": failed,
            "eligible": evaluated + eligible_errors,
            "evaluated": evaluated,
            "not_eligible": outcomes.count(None),
            "execution_errors": len(errors),
            "eligible_execution_errors": eligible_errors,
            "eligibility_unknown": len(errors) - eligible_errors,
            "evaluated_pass_rate": passed / evaluated if evaluated else None,
        }
    passed_cases = sum(case.result == "passed" for case in cases)
    return {
        "total_cases": len(cases),
        "passed_cases": passed_cases,
        "failed_cases": sum(case.result == "failed" for case in cases),
        "execution_errors": len(errors),
        "case_pass_rate": passed_cases / len(cases) if cases else None,
        "success": bool(cases) and passed_cases == len(cases),
        "evaluators": metrics,
    }


def run_evaluation(
    dataset: GoldenDataset,
    generator: DocumentGenerator,
    config: ProviderConfig,
    observability: Observability | None = None,
) -> dict:
    sink = observability or Observability()
    started = perf_counter()
    cases = [run_case(case, generator, config, sink) for case in dataset.cases]
    return {
        "dataset_version": dataset.version,
        "prompt_version": PROMPT_VERSION,
        "configuration": asdict(config),
        "latency_ms": (perf_counter() - started) * 1000,
        "token_usage": usage_summary([attempt for case in cases for attempt in case.attempts]),
        **aggregate(cases),
        "groups": {
            kind: aggregate([case for case in cases if case.kind == kind])
            for kind in ("normal_workflow", "fault_injection", "evaluator_self_test")
        },
        "cases": [case.as_report() for case in cases],
    }


def write_report(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
