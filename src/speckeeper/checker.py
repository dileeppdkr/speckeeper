"""The one place that talks to the Claude API."""

from __future__ import annotations

import logging
from typing import Any, Protocol

import anthropic
from pydantic import ValidationError

from speckeeper.config import Settings
from speckeeper.exceptions import (
    CheckError,
    CheckIncompleteError,
    CheckRefusedError,
    ConfigError,
)
from speckeeper.models import CheckOutcome, DriftReport, TokenUsage

logger = logging.getLogger(__name__)

# Server-side refusal fallback: if the model's safety classifier declines the request,
# the API re-runs it on Anthropic's recommended fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

_AUTH_HELP = (
    "No Anthropic credentials found. Set ANTHROPIC_API_KEY "
    "(get a key at https://platform.claude.com/settings/keys)."
)


class SupportsCheck(Protocol):
    """Anything that turns a prompt into a :class:`CheckOutcome` (lets the CLI use fakes)."""

    def check(self, system: str, user: str) -> CheckOutcome: ...


class Checker:
    """Sends the documents and the diff to Claude and returns a validated report.

    The reply is streamed, so a long one (full section rewrites, thinking) never
    runs into the SDK's limit for non-streaming requests.
    """

    def __init__(self, client: anthropic.Anthropic, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    @classmethod
    def from_settings(cls, settings: Settings) -> Checker:
        """A checker with a default client (credentials come from the environment)."""
        return cls(anthropic.Anthropic(max_retries=3), settings)

    def check(self, system: str, user: str) -> CheckOutcome:
        request: dict[str, Any] = {
            "model": self._settings.model,
            "max_tokens": self._settings.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_format": DriftReport,
            "output_config": {"effort": self._settings.effort},
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
        }
        response = self._send(request)
        if response.stop_reason == "refusal":
            raise CheckRefusedError("Claude declined to check this change.")
        if response.stop_reason == "max_tokens":
            raise CheckIncompleteError(
                "Claude's reply was cut off before it finished. Raise --max-tokens."
            )
        report = response.parsed_output
        if report is None:
            raise CheckIncompleteError("Claude returned an empty reply.")
        usage = response.usage
        logger.info(
            "model=%s stop_reason=%s input_tokens=%s output_tokens=%s",
            response.model,
            response.stop_reason,
            usage.input_tokens,
            usage.output_tokens,
        )
        return CheckOutcome(
            report=report,
            usage=TokenUsage(
                model=response.model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_input_tokens or 0,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
            ),
        )

    def _send(self, request: dict[str, Any]) -> Any:
        model = self._settings.model
        try:
            with self._client.beta.messages.stream(**request) as stream:
                return stream.get_final_message()
        except ValidationError as exc:
            raise CheckIncompleteError(
                "Claude's reply did not match the expected format (it may have been cut "
                "off). Try again, or raise --max-tokens."
            ) from exc
        except anthropic.AuthenticationError as exc:
            raise ConfigError(f"Authentication failed: {exc.message}. {_AUTH_HELP}") from exc
        except anthropic.PermissionDeniedError as exc:
            raise CheckError(f"This API key cannot use {model}.") from exc
        except anthropic.NotFoundError as exc:
            raise ConfigError(f"Unknown model {model!r}.") from exc
        except anthropic.RateLimitError as exc:
            raise CheckError("Rate limited by the Claude API. Wait a moment and retry.") from exc
        except anthropic.APIStatusError as exc:
            raise CheckError(f"Claude API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise CheckError("Could not reach the Claude API. Check your connection.") from exc
        except TypeError as exc:
            # The SDK raises TypeError before sending anything when it has no credentials.
            # Check the client's state, not the error text, which the SDK may reword.
            if self._client.api_key is None and self._client.auth_token is None:
                raise ConfigError(_AUTH_HELP) from exc
            raise
