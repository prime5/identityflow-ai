"""Explicit metadata-only LangSmith runs. Automatic tracing is managed separately."""

import json
import logging
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from http.client import HTTPSConnection
from typing import Literal
from uuid import uuid4

from backend.workflows.document_prompt import PROMPT_VERSION

logger = logging.getLogger(__name__)

Provider = Literal["fake", "openai", "fixture"]
AttemptOutcome = Literal[
    "ok", "transient", "refusal", "invalid_output", "provider_error", "unexpected"
]


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    total_tokens: int

    @classmethod
    def from_sdk(cls, usage) -> "TokenUsage | None":
        if usage is None:
            return None
        counts = tuple(
            getattr(usage, field, None)
            for field in ("input_tokens", "output_tokens", "total_tokens")
        )
        if all(type(count) is int and count >= 0 for count in counts):
            return cls(*counts)
        return None


@dataclass(frozen=True)
class ProviderConfig:
    provider: Provider
    model: str | None = None


@dataclass(frozen=True)
class DocumentAttempt:
    config: ProviderConfig
    outcome: AttemptOutcome
    latency_ms: float
    usage: TokenUsage | None


class Observability:
    def __init__(self, api_key: str | None = None):
        self._api_key = api_key

    @classmethod
    def from_env(cls) -> "Observability":
        if os.getenv("IDENTITYFLOW_LANGSMITH_ENABLED", "").lower() not in ("1", "true"):
            return cls()
        key = os.getenv("LANGSMITH_API_KEY", "").strip()
        if not key or key == "replace-with-your-langsmith-api-key":
            logger.warning("Sanitized tracing is enabled but the LangSmith key is missing")
            return cls()
        return cls(key)

    def document_attempt(self, attempt: DocumentAttempt) -> None:
        if attempt.outcome not in (
            "ok",
            "transient",
            "refusal",
            "invalid_output",
            "provider_error",
            "unexpected",
        ):
            return
        self._emit(
            "document_generation",
            attempt.config,
            attempt.latency_ms,
            {
                "outcome": attempt.outcome,
                "token_usage": asdict(attempt.usage) if attempt.usage else None,
            },
        )

    def evaluation_case(
        self,
        config: ProviderConfig,
        latency_ms: float,
        *,
        passed: int,
        applicable: int,
        execution_error: bool,
        usage: TokenUsage | None,
    ) -> None:
        self._emit(
            "evaluation_case",
            config,
            latency_ms,
            {
                "passed_checks": passed,
                "applicable_checks": applicable,
                "execution_error": execution_error,
                "token_usage": asdict(usage) if usage else None,
            },
        )

    def _emit(
        self,
        operation: Literal["document_generation", "evaluation_case"],
        config: ProviderConfig,
        latency_ms: float,
        outputs: dict,
    ) -> None:
        if self._api_key is None or config.provider not in ("fake", "openai", "fixture"):
            return
        # Free-form model configuration is kept local unless it looks like a public model ID.
        safe_model = config.model and re.fullmatch(
            r"gpt-[0-9](?:\.[0-9])?(?:-(?:mini|nano|pro))?(?:-\d{4}-\d{2}-\d{2})?",
            config.model,
        )
        now = datetime.now(UTC)
        trace_id = str(uuid4())
        payload = {
            "id": trace_id,
            "trace_id": trace_id,
            "name": f"identityflow.{operation}",
            "run_type": "chain",
            "session_name": "identityflow-ai",
            "start_time": (now - timedelta(milliseconds=latency_ms)).isoformat(),
            "end_time": now.isoformat(),
            "inputs": {},
            "outputs": outputs,
            "extra": {
                "metadata": {
                    "provider": config.provider,
                    "model": safe_model.group() if safe_model else None,
                    "prompt_version": PROMPT_VERSION,
                    "latency_ms": latency_ms,
                }
            },
        }
        try:
            self._send(payload)
        except Exception:
            logger.warning("Sanitized LangSmith trace could not be sent")

    def _send(self, payload: dict) -> None:
        # Fixed HTTPS host, no redirect handling, no retries, and no response body logging.
        connection = HTTPSConnection("api.smith.langchain.com", timeout=1.0)
        try:
            connection.request(
                "POST",
                "/runs",
                body=json.dumps(payload),
                headers={"Content-Type": "application/json", "X-Api-Key": self._api_key},
            )
            if not 200 <= connection.getresponse().status < 300:
                raise RuntimeError("Trace rejected")
        finally:
            connection.close()
