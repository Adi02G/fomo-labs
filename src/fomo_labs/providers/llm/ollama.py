"""Local Ollama implementation of the FOMO Labs LLMProvider interface."""

import math
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import ollama

from fomo_labs.core.config import settings
from fomo_labs.core.logging import get_logger
from fomo_labs.providers.llm.base import (
    LLMConnectionError,
    LLMModelNotFoundError,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    LLMResponseError,
    LLMTimeoutError,
)

PROVIDER_NAME = "ollama"
DEFAULT_TIMEOUT_SECONDS = 30.0

logger = get_logger("providers.llm.ollama")


def _validate_timeout(timeout: object) -> float:
    """Validate that a timeout is a finite positive number (rejecting bool)."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be greater than 0 and finite.")
    try:
        numeric = float(timeout)
    except OverflowError as exc:
        raise ValueError("timeout must be greater than 0 and finite.") from exc
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError("timeout must be greater than 0 and finite.")
    return numeric


def _extract_chat_content(response: Any) -> tuple[str, str | None]:
    """Extract message content and optional model name from an Ollama chat response."""
    if isinstance(response, Mapping):
        message = response.get("message")
        model_name = response.get("model")
    else:
        message = getattr(response, "message", None)
        model_name = getattr(response, "model", None)

    if isinstance(message, Mapping):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)

    if not isinstance(content, str) or not content.strip():
        raise LLMResponseError("Ollama returned an empty or malformed message payload.")

    resolved_model = (
        model_name.strip()
        if isinstance(model_name, str) and model_name.strip()
        else None
    )
    return content, resolved_model


def _extract_model_names(response: Any) -> list[str]:
    """Validate an Ollama list response and return normalized model names."""
    if isinstance(response, Mapping):
        raw_models = response.get("models")
    else:
        raw_models = getattr(response, "models", None)

    if isinstance(raw_models, (str, bytes)) or not isinstance(raw_models, Sequence):
        raise LLMResponseError("Ollama returned a malformed model list response.")

    model_names: list[str] = []
    for entry in raw_models:
        if isinstance(entry, Mapping):
            raw_name = entry.get("model") or entry.get("name")
        else:
            raw_name = getattr(entry, "model", None) or getattr(entry, "name", None)

        if not isinstance(raw_name, str) or not raw_name.strip():
            raise LLMResponseError(
                "Ollama returned a model entry missing a valid name."
            )
        model_names.append(raw_name.strip())

    return model_names


class OllamaProvider(LLMProvider):
    """LLMProvider adapter backed by a local Ollama server."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: ollama.Client | None = None,
    ) -> None:
        """Initialize the Ollama adapter without making any network calls.

        Args:
            base_url: Optional Ollama server URL. Defaults to
                ``settings.ollama_base_url``.
            model: Optional default model name. Defaults to
                ``settings.ollama_model``.
            timeout: Request timeout in seconds (must be positive).
            client: Optional pre-configured ``ollama.Client`` for testing or reuse.

        Raises:
            ValueError: If ``base_url`` or ``model`` is blank, or ``timeout <= 0``.
        """
        resolved_base_url = settings.ollama_base_url if base_url is None else base_url
        resolved_model = settings.ollama_model if model is None else model

        if not resolved_base_url or not resolved_base_url.strip():
            raise ValueError("base_url must not be empty.")
        if not resolved_model or not resolved_model.strip():
            raise ValueError("model must not be empty.")
        self.timeout = _validate_timeout(timeout)

        self.base_url = resolved_base_url.strip()
        self.model = resolved_model.strip()
        self._client = client

    def _get_client(self) -> ollama.Client:
        """Lazily create the underlying Ollama client on first use."""
        if self._client is None:
            self._client = ollama.Client(host=self.base_url, timeout=self.timeout)
        return self._client

    def _translate_response_error(
        self,
        exc: ollama.ResponseError,
        model_name: str | None = None,
    ) -> LLMModelNotFoundError | LLMResponseError:
        """Map an Ollama ResponseError to a provider-independent exception."""
        status_code = getattr(exc, "status_code", None)
        if status_code == 404:
            label = model_name or self.model
            return LLMModelNotFoundError(
                f"Ollama model '{label}' was not found (HTTP 404)."
            )
        return LLMResponseError(
            f"Ollama returned an error response (HTTP {status_code})."
        )

    def generate(self, request: LLMRequest) -> LLMResponse:
        """Send a normalized chat request to Ollama and return the response."""
        target_model = request.model or self.model
        messages = [
            {"role": message.role, "content": message.content}
            for message in request.messages
        ]

        chat_kwargs: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "stream": False,
        }
        if request.temperature is not None:
            chat_kwargs["options"] = {"temperature": request.temperature}
        if request.response_format is not None:
            chat_kwargs["format"] = request.response_format

        logger.debug(
            "Sending generate request (provider=%s, model=%s).",
            PROVIDER_NAME,
            target_model,
        )
        try:
            raw_response = self._get_client().chat(**chat_kwargs)
        except httpx.TimeoutException as exc:
            logger.warning(
                "LLM request timed out (provider=%s, model=%s).",
                PROVIDER_NAME,
                target_model,
            )
            raise LLMTimeoutError(
                f"Ollama request timed out after {self.timeout}s."
            ) from exc
        except (httpx.ConnectError, httpx.NetworkError, ConnectionError) as exc:
            logger.warning(
                "LLM connection failed (provider=%s, model=%s, error=%s).",
                PROVIDER_NAME,
                target_model,
                type(exc).__name__,
            )
            raise LLMConnectionError("Could not connect to the Ollama server.") from exc
        except ollama.ResponseError as exc:
            translated = self._translate_response_error(exc, model_name=target_model)
            logger.warning(
                "LLM response error (provider=%s, model=%s, error=%s).",
                PROVIDER_NAME,
                target_model,
                type(translated).__name__,
            )
            raise translated from exc

        content, response_model = _extract_chat_content(raw_response)
        final_model = response_model or target_model
        logger.debug(
            "Received generate response (provider=%s, model=%s).",
            PROVIDER_NAME,
            final_model,
        )
        return LLMResponse(
            content=content,
            model=final_model,
            provider=PROVIDER_NAME,
        )

    def list_models(self) -> list[str]:
        """Return model names currently reported by the local Ollama server."""
        try:
            raw_response = self._get_client().list()
        except httpx.TimeoutException as exc:
            logger.warning("LLM list_models timed out (provider=%s).", PROVIDER_NAME)
            raise LLMTimeoutError(
                f"Ollama list_models timed out after {self.timeout}s."
            ) from exc
        except (httpx.ConnectError, httpx.NetworkError, ConnectionError) as exc:
            logger.warning(
                "LLM list_models connection failed (provider=%s, error=%s).",
                PROVIDER_NAME,
                type(exc).__name__,
            )
            raise LLMConnectionError("Could not connect to the Ollama server.") from exc
        except ollama.ResponseError as exc:
            translated = self._translate_response_error(exc)
            logger.warning(
                "LLM list_models response error (provider=%s, error=%s).",
                PROVIDER_NAME,
                type(translated).__name__,
            )
            raise translated from exc

        return _extract_model_names(raw_response)
