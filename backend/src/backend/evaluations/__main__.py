import argparse
import sys
from pathlib import Path

from backend.evaluations.dataset import load_dataset
from backend.evaluations.runner import run_evaluation, write_report
from backend.observability import Observability
from backend.workflows.documents import document_provider_config, open_document_generator


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run synthetic IdentityFlow evaluations")
    parser.add_argument("--provider", choices=("fake", "openai"), default="fake")
    parser.add_argument("--dataset", type=Path, help="Override the bundled golden dataset")
    parser.add_argument("--report", type=Path, default=Path("evaluation-report.json"))
    parser.add_argument("--langsmith", action="store_true", help="Allow sanitized external traces")
    args = parser.parse_args(argv)
    try:
        dataset = load_dataset(args.dataset)
        config = document_provider_config(args.provider)
        observability = Observability.from_env() if args.langsmith else Observability()
        with open_document_generator(config) as generator:
            report = run_evaluation(dataset, generator, config, observability)
        write_report(args.report, report)
    except (OSError, ValueError):
        print(
            "Evaluation setup failed. Check the dataset, provider credentials, and report path.",
            file=sys.stderr,
        )
        return 2

    print(
        f"IdentityFlow evaluation ({config.provider})"
        f" — dataset {report['dataset_version']}, prompt {report['prompt_version']}"
    )
    print(
        f"{report['total_cases']} cases: {report['passed_cases']} passed, "
        f"{report['failed_cases']} failed, {report['execution_errors']} execution errors "
        f"({report['latency_ms']:.0f} ms)"
    )
    print(f"Overall case pass rate: {report['case_pass_rate']:.1%}")
    for kind, group in report["groups"].items():
        print(
            f"  {kind}: {group['passed_cases']}/{group['total_cases']} passed, "
            f"{group['failed_cases']} failed, {group['execution_errors']} execution errors"
        )
    for name, score in report["evaluators"].items():
        print(
            f"  {name:27s} {score['passed']}/{score['evaluated']} passed among evaluated, "
            f"{score['eligible']} known eligible, {score['not_eligible']} ineligible, "
            f"{score['execution_errors']} execution errors "
            f"({score['eligibility_unknown']} with unknown eligibility)"
        )
    for case in report["cases"]:
        if case["result"] != "passed":
            print(
                f"  {case['case_id']}: {case['result']} ({', '.join(case['failure_categories'])})"
            )
    print(f"Token usage: {report['token_usage']['availability']}")
    print(f"JSON report: {args.report}")
    return int(not report["success"])


if __name__ == "__main__":
    raise SystemExit(main())
