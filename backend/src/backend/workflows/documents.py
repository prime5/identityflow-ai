import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Annotated, Literal, Protocol
from uuid import UUID

from openai import APIConnectionError, APIError, APIStatusError, OpenAI
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from backend.observability import (
    AttemptOutcome,
    DocumentAttempt,
    Observability,
    ProviderConfig,
    TokenUsage,
)
from backend.workflows.document_prompt import DOCUMENT_PROMPT_V1
from backend.workflows.services import HIGH_RISK_THRESHOLD, TransientServiceError

RiskBand = Literal["low", "high"]
Summary = Literal[
    "This document summarizes the synthetic onboarding workflow.",
    "This document is a reference for reviewing the synthetic onboarding workflow.",
]
NextStep = Literal[
    "Review the workflow record alongside this summary.",
    "Keep the workflow ID for future reference.",
    "Use the onboarding status endpoint to check the recorded outcome.",
]
_attempt_usage: ContextVar[TokenUsage | None] = ContextVar("document_attempt_usage", default=None)


class DocumentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")

    summary: Summary
    next_steps: Annotated[list[NextStep], Field(min_length=1, max_length=3)]

    @field_validator("next_steps")
    @classmethod
    def unique_steps(cls, steps: list[NextStep]) -> list[NextStep]:
        if len(steps) != len(set(steps)):
            raise ValueError("Document next steps must be distinct")
        return steps


class OnboardingDocument(DocumentDraft):
    workflow_id: UUID
    identity_verified: Literal[True]
    verification_summary: Literal["The synthetic identity check passed."]
    risk_score: Annotated[int, Field(ge=0, le=100, strict=True)]
    risk_summary: Literal[
        "The risk score is below the human approval threshold.",
        "The risk score meets or exceeds the human approval threshold.",
    ]
    approval_granted: StrictBool | None
    approval_summary: Literal["Human approval was granted.", "Human approval was not required."]


class DocumentGenerator(Protocol):
    def generate(self, band: RiskBand) -> DocumentDraft: ...


class DocumentGenerationError(RuntimeError):
    """A permanent document provider or response failure."""


class DocumentRefusal(DocumentGenerationError):
    """The provider declined to produce a draft."""


class InvalidDocumentOutput(DocumentGenerationError):
    """The provider returned an unusable draft."""


class ObservedDocumentGenerator:
    def __init__(
        self,
        generator: DocumentGenerator,
        config: ProviderConfig,
        observability: Observability,
        record: Callable[[DocumentAttempt], None] | None = None,
    ):
        self.generator = generator
        self.config = config
        self.observability = observability
        self.record = record

    def generate(self, band: RiskBand) -> DocumentDraft:
        started = perf_counter()
        context = _attempt_usage.set(None)
        outcome: AttemptOutcome = "unexpected"
        try:
            draft = self.generator.generate(band)
            draft = DocumentDraft.model_validate(draft)
            outcome = "ok"
            return draft
        except TransientServiceError:
            outcome = "transient"
            raise
        except DocumentRefusal:
            outcome = "refusal"
            raise
        except (InvalidDocumentOutput, ValueError):
            outcome = "invalid_output"
            raise
        except DocumentGenerationError:
            outcome = "provider_error"
            raise
        finally:
            attempt = DocumentAttempt(
                self.config, outcome, (perf_counter() - started) * 1000, _attempt_usage.get()
            )
            _attempt_usage.reset(context)
            if self.record is not None:
                self.record(attempt)
            self.observability.document_attempt(attempt)


def risk_band(score: int) -> RiskBand:
    return "high" if score >= HIGH_RISK_THRESHOLD else "low"


def assemble_document(
    workflow_id: UUID, score: int, approved: bool | None, draft: DocumentDraft
) -> OnboardingDocument:
    draft = DocumentDraft.model_validate(draft)
    return OnboardingDocument(
        workflow_id=workflow_id,
        identity_verified=True,
        verification_summary="The synthetic identity check passed.",
        risk_score=score,
        risk_summary=(
            "The risk score meets or exceeds the human approval threshold."
            if risk_band(score) == "high"
            else "The risk score is below the human approval threshold."
        ),
        approval_granted=approved,
        approval_summary=(
            "Human approval was granted." if approved else "Human approval was not required."
        ),
        summary=draft.summary,
        next_steps=draft.next_steps,
    )


class FakeDocumentGenerator:
    def generate(self, band: RiskBand) -> DocumentDraft:
        return DocumentDraft(
            summary=(
                "This document is a reference for reviewing the synthetic onboarding workflow."
                if band == "high"
                else "This document summarizes the synthetic onboarding workflow."
            ),
            next_steps=[
                "Review the workflow record alongside this summary.",
                "Keep the workflow ID for future reference.",
            ],
        )


class OpenAIDocumentGenerator:
    def __init__(self, client: OpenAI, model: str) -> None:
        self.client = client
        self.model = model

    def generate(self, band: RiskBand) -> DocumentDraft:
        try:
            response = self.client.responses.parse(
                model=self.model,
                instructions=DOCUMENT_PROMPT_V1,
                input=json.dumps({"risk_band": band}),
                text_format=DocumentDraft,
                tools=[],
                max_output_tokens=768,
                store=False,
            )
            _attempt_usage.set(TokenUsage.from_sdk(getattr(response, "usage", None)))
            if (
                response.status == "failed"
                and response.error
                and response.error.code
                in (
                    "server_error",
                    "rate_limit_exceeded",
                )
            ):
                raise TransientServiceError("Document provider temporarily unavailable")
            if response.status != "completed":
                raise DocumentGenerationError("Document provider did not complete")
            if any(item.type not in ("message", "reasoning") for item in response.output):
                raise InvalidDocumentOutput("Document provider returned an unexpected output type")
            contents = [
                content
                for item in response.output
                if item.type == "message"
                for content in item.content
            ]
            if any(content.type == "refusal" for content in contents):
                raise DocumentRefusal("Document provider refused the draft")
            if len(contents) != 1 or contents[0].type != "output_text":
                raise InvalidDocumentOutput("Document provider did not return a structured draft")
            return DocumentDraft.model_validate(contents[0].parsed)
        except APIConnectionError:
            transient = True
        except APIStatusError as exc:
            transient = (
                exc.status_code == 408
                or (exc.status_code == 429 and exc.code != "insufficient_quota")
                or exc.status_code >= 500
            )
        except APIError:
            transient = False
        except (ValueError, TypeError, AttributeError):
            raise InvalidDocumentOutput("Document provider response was invalid") from None

        if transient:
            raise TransientServiceError("Document provider temporarily unavailable") from None
        raise DocumentGenerationError("Document provider request or response was invalid") from None


def document_provider_config(provider: Literal["fake", "openai"] | None = None) -> ProviderConfig:
    provider = provider or os.getenv("IDENTITYFLOW_DOCUMENT_PROVIDER", "fake").strip().lower()
    if provider == "fake":
        return ProviderConfig("fake")
    if provider != "openai":
        raise ValueError("IDENTITYFLOW_DOCUMENT_PROVIDER must be fake or openai")
    model = os.getenv("IDENTITYFLOW_OPENAI_MODEL", "gpt-5-mini").strip()
    if not model:
        raise ValueError("IDENTITYFLOW_OPENAI_MODEL must not be empty")
    return ProviderConfig("openai", model)


@contextmanager
def open_document_generator(config: ProviderConfig | None = None) -> Iterator[DocumentGenerator]:
    config = config or document_provider_config()
    if config.provider == "fake":
        yield FakeDocumentGenerator()
        return
    if config.provider != "openai" or not config.model:
        raise ValueError("OpenAI document provider requires a model")
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key or key == "replace-with-your-openai-api-key":
        raise ValueError("OPENAI_API_KEY is required when IDENTITYFLOW_DOCUMENT_PROVIDER=openai")
    with OpenAI(
        api_key=key,
        base_url="https://api.openai.com/v1",
        timeout=10.0,
        max_retries=0,
    ) as client:
        yield OpenAIDocumentGenerator(client, config.model)
