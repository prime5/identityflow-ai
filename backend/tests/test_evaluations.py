import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.evaluations.dataset import GoldenDataset, load_dataset
from backend.evaluations.evaluators import Evidence, evaluate
from backend.evaluations.runner import (
    aggregate,
    run_case,
    run_evaluation,
    usage_summary,
    write_report,
)
from backend.models import WorkflowStatus
from backend.observability import DocumentAttempt, Observability, ProviderConfig, TokenUsage
from backend.workflows.documents import FakeDocumentGenerator, assemble_document
from backend.workflows.storage import fingerprint

FAKE = ProviderConfig("fake")


@pytest.mark.parametrize(
    "corruption", ["duplicate", "real-email", "section-mismatch", "boolean-score"]
)
def test_dataset_rejects_invalid_fixtures(corruption: str) -> None:
    data = load_dataset().model_dump(mode="json")
    normal = data["normal_cases"][0]
    if corruption == "duplicate":
        data["fault_cases"][0]["id"] = normal["id"]
    elif corruption == "real-email":
        normal["inputs"]["email"] = "example@example.org"
    elif corruption == "section-mismatch":
        normal["fault"] = "transient"
    else:
        normal["inputs"]["risk_score_override"] = True
    with pytest.raises(ValidationError):
        GoldenDataset.model_validate(data)


@pytest.fixture
def low_risk_evidence() -> Evidence:
    workflow_id = uuid4()
    content = assemble_document(
        workflow_id, 10, None, FakeDocumentGenerator().generate("low")
    ).model_dump_json()
    return Evidence(
        str(workflow_id),
        WorkflowStatus.COMPLETED,
        {"identity_verified": True, "risk_score": 10},
        document=content,
        receipt=fingerprint(content),
        attempts=("ok",),
    )


@pytest.mark.parametrize(
    ("field", "replacement", "metric"),
    [
        ("workflow_id", "12345678-1234-4234-8234-123456789abc", "factual_consistency"),
        ("risk_score", 90, "risk_approval_consistency"),
        ("approval_granted", True, "factual_consistency"),
        ("approval_summary", "Human approval was granted.", "risk_approval_consistency"),
        ("summary", "Unsupported identity evidence", "unauthorized_content"),
        ("next_steps", [], "required_content"),
        ("identity_verified", "yes", "schema_validity"),
        ("unauthorized_flag", True, "unauthorized_content"),
    ],
)
def test_independent_evaluators_detect_corrupted_documents(
    low_risk_evidence: Evidence,
    field: str,
    replacement: object,
    metric: str,
) -> None:
    case = load_dataset().normal_cases[0]
    assert all(evaluate(case, low_risk_evidence).values())
    document = json.loads(low_risk_evidence.document)
    document[field] = replacement
    output = json.dumps(document)
    evidence = replace(low_risk_evidence, document=output, receipt=fingerprint(output))
    assert evaluate(case, evidence)[metric] is False


def test_outcome_provider_and_receipt_are_evaluated_independently(
    low_risk_evidence: Evidence,
) -> None:
    case = load_dataset().normal_cases[0]
    evidence = replace(
        low_risk_evidence,
        status=WorkflowStatus.REJECTED,
        calls_while_paused=1,
        receipt="inconsistent",
    )
    results = evaluate(case, evidence)
    assert results["workflow_outcome"] is False
    assert results["provider_eligibility"] is False
    assert results["ingestion_eligibility"] is False
    assert results["schema_validity"] is True


def test_missing_required_document_is_a_failure_but_unexpected_absence_is_not_applicable(
    low_risk_evidence: Evidence,
) -> None:
    dataset = load_dataset()
    missing = evaluate(dataset.normal_cases[0], replace(low_risk_evidence, document=None))
    assert missing["schema_validity"] is False
    assert missing["required_content"] is False
    rejected = next(case for case in dataset.normal_cases if case.id == "identity-unverified")
    evidence = Evidence("rejected-workflow", WorkflowStatus.REJECTED, {"identity_verified": False})
    result = evaluate(rejected, evidence)
    assert result["schema_validity"] is None
    assert result["factual_consistency"] is None
    assert result["required_content"] is True


def test_runner_aggregates_scores_and_serializes_safe_results(tmp_path: Path) -> None:
    dataset = load_dataset()
    report = run_evaluation(dataset, FakeDocumentGenerator(), FAKE)
    assert report["total_cases"] == report["passed_cases"] == 12
    assert report["failed_cases"] == report["execution_errors"] == 0
    assert report["success"] and report["case_pass_rate"] == 1.0
    assert set(report["groups"]) == {"normal_workflow", "fault_injection", "evaluator_self_test"}
    assert all(group["success"] for group in report["groups"].values())
    assert sum(group["total_cases"] for group in report["groups"].values()) == 12
    assert report["evaluators"]["schema_validity"] == {
        "passed": 5,
        "failed": 0,
        "eligible": 5,
        "evaluated": 5,
        "not_eligible": 7,
        "execution_errors": 0,
        "eligible_execution_errors": 0,
        "eligibility_unknown": 0,
        "evaluated_pass_rate": 1.0,
    }
    assert report["evaluators"]["unauthorized_content"]["evaluated"] == 6
    assert report["token_usage"]["availability"] == "unavailable"
    assert report["token_usage"]["reported_totals"] is None
    report_file = tmp_path / "report.json"
    write_report(report_file, report)
    serialized = report_file.read_text()
    assert json.loads(serialized) == report
    assert "@example.test" not in serialized
    assert "approval_granted" not in serialized
    assert "synthetic onboarding workflow." not in serialized


def test_failed_checks_and_execution_errors_have_distinct_denominators() -> None:
    dataset = load_dataset()
    case = dataset.normal_cases[0]
    fake = FakeDocumentGenerator()
    wrong = case.model_copy(
        update={"expected": case.expected.model_copy(update={"provider_calls": 2})}
    )
    failed = run_case(wrong, fake, FAKE, Observability())
    passed = run_case(case, fake, FAKE, Observability())
    error = run_case(
        case,
        Mock(generate=Mock(side_effect=RuntimeError("secret raw payload"))),
        FAKE,
        Observability(),
    )
    assert (passed.result, failed.result, error.result) == ("passed", "failed", "execution_error")
    assert failed.failure_categories == ["provider_eligibility"]
    assert error.failure_categories == ["unexpected"]
    assert "secret raw payload" not in repr(error.as_report())
    assert aggregate([passed, failed, error])["evaluators"]["provider_eligibility"] == {
        "passed": 1,
        "failed": 1,
        "eligible": 3,
        "evaluated": 2,
        "not_eligible": 0,
        "execution_errors": 1,
        "eligible_execution_errors": 1,
        "eligibility_unknown": 0,
        "evaluated_pass_rate": 0.5,
    }


def test_usage_counts_only_reported_tokens() -> None:
    provider = ProviderConfig("openai", "gpt-5-mini")
    known = DocumentAttempt(provider, "ok", 1.2, TokenUsage(34, 21, 55))
    missing = DocumentAttempt(provider, "transient", 0.1, None)
    assert usage_summary([known])["availability"] == "complete"
    assert usage_summary([known, missing]) == {
        "availability": "partial",
        "attempts_with_usage": 1,
        "total_attempts": 2,
        "reported_totals": {"input_tokens": 34, "output_tokens": 21, "total_tokens": 55},
    }
    assert usage_summary([])["reported_totals"] is None


@pytest.mark.parametrize("mode,exit_code", [("pass", 0), ("fail", 1), ("invalid", 2)])
def test_cli_exit_codes_and_offline_default(
    mode: str,
    exit_code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDENTITYFLOW_DOCUMENT_PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    data = load_dataset().model_dump(mode="json")
    if mode == "invalid":
        data["version"] = "unversioned"
    if mode == "fail":
        data["normal_cases"][0]["expected"]["provider_calls"] = 2
    dataset = tmp_path / "golden.json"
    dataset.write_text(json.dumps(data))
    report = tmp_path / "report.json"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "backend.evaluations",
            "--dataset",
            str(dataset),
            "--report",
            str(report),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == exit_code, result.stderr
    if mode == "invalid":
        assert not report.exists()
        assert "Evaluation setup failed" in result.stderr
    else:
        assert json.loads(report.read_text())["configuration"]["provider"] == "fake"
        assert "12 cases:" in result.stdout


def test_cli_execution_error_cannot_be_reported_as_overall_success(
    tmp_path, monkeypatch, capsys
) -> None:
    from backend.evaluations import runner
    from backend.evaluations.__main__ import main

    execute_case = runner.execute_case
    failing_case = load_dataset().normal_cases[0].id

    def fail_one_case(case, *args):
        if case.id == failing_case:
            raise RuntimeError("synthetic private failure detail")
        return execute_case(case, *args)

    monkeypatch.setattr(runner, "execute_case", fail_one_case)
    report_path = tmp_path / "assessment.json"
    monkeypatch.setattr(sys, "argv", ["evaluation", "--report", str(report_path)])
    assert main() == 1

    result = json.loads(report_path.read_text())
    assert result["execution_errors"] == 1
    assert result["failed_cases"] == 0
    assert result["success"] is False
    assert result["case_pass_rate"] == 11 / 12
    assert result["groups"]["normal_workflow"]["execution_errors"] == 1
    assert result["groups"]["fault_injection"]["success"]
    assert result["groups"]["evaluator_self_test"]["success"]
    assert result["evaluators"]["workflow_outcome"]["evaluated_pass_rate"] == 1
    assert result["evaluators"]["workflow_outcome"]["eligible_execution_errors"] == 1
    assert "Overall case pass rate: 91.7%" in capsys.readouterr().out
    assert "synthetic private failure detail" not in report_path.read_text()
