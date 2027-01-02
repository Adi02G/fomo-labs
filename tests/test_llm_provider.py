"""Isolated unit tests for the LLM provider abstraction and Ollama adapter."""

import logging
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import ollama
import pytest
from pydantic import BaseModel, ValidationError

from fomo_labs.core.config import settings
from fomo_labs.core.logging import (
    APP_LOGGER_NAME,
    CONSOLE_HANDLER_NAME,
    FILE_HANDLER_NAME,
    LOG_FILENAME,
    configure_logging,
)
from fomo_labs.providers import LLMProvider, OllamaProvider
from fomo_labs.providers.llm import (
    LLMConnectionError,
    LLMMessage,
    LLMModelNotFoundError,
    LLMRequest,
    LLMResponse,
    LLMResponseError,
    LLMTimeoutError,
)
from fomo_labs.providers.llm import ollama as ollama_module


class _TopicSummary(BaseModel):
    topic: str
    score: int


class _FakeProvider(LLMProvider):
    """Minimal non-Ollama provider verifying ABC reusability."""

    def __init__(self, reply: str, models: list[str] | None = None) -> None:
        self.reply = reply
        self.models = ["fake-model"] if models is None else models
        self.last_request: LLMRequest | None = None

    def generate(self, request: LLMRequest) -> LLMResponse:
        self.last_request = request
        return LLMResponse(
            content=self.reply,
            model=request.model or "fake-model",
            provider="fake",
        )

    def list_models(self) -> list[str]:
        return list(self.models)


@pytest.fixture(autouse=True)
def _cleanup_logging() -> Generator[None]:
    """Ensure managed log handlers are removed after any logging test."""
    logger = logging.getLogger(APP_LOGGER_NAME)
    original_level = logger.level
    original_propagate = logger.propagate
    yield
    for handler in list(logger.handlers):
        if handler.name in {CONSOLE_HANDLER_NAME, FILE_HANDLER_NAME}:
            logger.removeHandler(handler)
            handler.close()
    logger.setLevel(original_level)
    logger.propagate = original_propagate


def _sample_request(**overrides: object) -> LLMRequest:
    """Return a valid baseline LLMRequest."""
    return LLMRequest(
        messages=[LLMMessage(role="user", content="Summarize the latest AI trend.")],
        **overrides,  # type: ignore[arg-type]
    )


def test_ollama_provider_uses_settings_defaults_without_network_call() -> None:
    """Constructing OllamaProvider should read Settings and stay lazy."""
    with patch.object(ollama_module.ollama, "Client") as mock_client_cls:
        provider = OllamaProvider()

    assert provider.base_url == settings.ollama_base_url
    assert provider.model == settings.ollama_model
    assert provider.timeout == 30.0
    mock_client_cls.assert_not_called()


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"base_url": "   "}, "base_url must not be empty"),
        ({"model": ""}, "model must not be empty"),
        ({"timeout": 0}, "timeout must be greater than 0"),
        ({"timeout": -5}, "timeout must be greater than 0"),
        ({"timeout": True}, "timeout must be greater than 0"),
    ],
)
def test_ollama_provider_rejects_invalid_config(
    kwargs: dict[str, object],
    match: str,
) -> None:
    """Invalid provider configuration values should raise ValueError."""
    with pytest.raises(ValueError, match=match):
        OllamaProvider(**kwargs)  # type: ignore[arg-type]


def test_request_and_message_validation() -> None:
    """LLMRequest and LLMMessage should reject empty, invalid, or out-of-range data."""
    with pytest.raises(ValidationError):
        LLMMessage(role="user", content="   ")

    with pytest.raises(ValidationError):
        LLMMessage(role="invalid", content="hello")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        LLMRequest(messages=[])

    with pytest.raises(ValidationError):
        _sample_request(temperature=2.5)


def test_generate_sends_payload_and_returns_normalized_response() -> None:
    """generate() should map LLMRequest fields to client.chat and return LLMResponse."""
    mock_client = MagicMock()
    mock_client.chat.return_value = SimpleNamespace(
        model="custom-model:latest",
        message=SimpleNamespace(content="Concise trend summary."),
    )
    provider = OllamaProvider(
        base_url="http://localhost:11434",
        model="gemma3:1b",
        client=mock_client,
    )

    request = _sample_request(model="custom-model:latest", temperature=0.2)
    response = provider.generate(request)

    mock_client.chat.assert_called_once_with(
        model="custom-model:latest",
        messages=[{"role": "user", "content": "Summarize the latest AI trend."}],
        stream=False,
        options={"temperature": 0.2},
    )
    assert response == LLMResponse(
        content="Concise trend summary.",
        model="custom-model:latest",
        provider="ollama",
    )


def test_generate_structured_reuses_abc_logic_and_validates_schema() -> None:
    """generate_structured() should derive schema, call generate(), and validate."""
    provider = _FakeProvider(reply='{"topic": "Local LLMs", "score": 95}')
    result = provider.generate_structured(_sample_request(), _TopicSummary)

    assert result == _TopicSummary(topic="Local LLMs", score=95)
    assert provider.last_request is not None
    assert provider.last_request.response_format == _TopicSummary.model_json_schema()


def test_generate_structured_raises_on_invalid_json_or_schema() -> None:
    """Invalid JSON or mismatched fields should raise LLMResponseError."""
    bad_json_provider = _FakeProvider(reply="not valid json")
    with pytest.raises(LLMResponseError, match="_TopicSummary"):
        bad_json_provider.generate_structured(_sample_request(), _TopicSummary)

    wrong_schema_provider = _FakeProvider(reply='{"topic": "AI", "score": "high"}')
    with pytest.raises(LLMResponseError, match="_TopicSummary"):
        wrong_schema_provider.generate_structured(_sample_request(), _TopicSummary)

    with pytest.raises(TypeError, match="Pydantic BaseModel subclass"):
        bad_json_provider.generate_structured(_sample_request(), dict)  # type: ignore[arg-type]


def test_list_models_normalizes_sdk_objects_and_mappings() -> None:
    """list_models() should return consistent model name strings."""
    mock_client = MagicMock()
    mock_client.list.return_value = SimpleNamespace(
        models=[
            SimpleNamespace(model="gemma3:1b", name="gemma3:1b"),
            SimpleNamespace(model=None, name="llama3.2:3b"),
        ]
    )
    provider = OllamaProvider(client=mock_client)
    assert provider.list_models() == ["gemma3:1b", "llama3.2:3b"]

    mock_client.list.return_value = {"models": [{"name": "  qwen2.5:3b  "}]}
    assert provider.list_models() == ["qwen2.5:3b"]


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"models": "not-a-list"},
        {"models": [{}]},
        {"models": [{"model": "   "}]},
        SimpleNamespace(models=None),
    ],
)
def test_list_models_rejects_malformed_responses(bad_payload: object) -> None:
    """Malformed list responses should raise LLMResponseError."""
    mock_client = MagicMock()
    mock_client.list.return_value = bad_payload
    provider = OllamaProvider(client=mock_client)

    with pytest.raises(LLMResponseError):
        provider.list_models()


def test_is_available_handles_expected_failures_and_surfaces_bugs() -> None:
    """is_available() returns False on connection/timeout only, not bugs."""
    mock_client = MagicMock()
    provider = OllamaProvider(client=mock_client)

    mock_client.list.return_value = {"models": [{"model": "gemma3:1b"}]}
    assert provider.is_available() is True

    mock_client.list.side_effect = httpx.ConnectError("refused")
    assert provider.is_available() is False

    mock_client.list.side_effect = httpx.ReadTimeout("timed out")
    assert provider.is_available() is False

    mock_client.list.side_effect = RuntimeError("unexpected programming bug")
    with pytest.raises(RuntimeError, match="unexpected programming bug"):
        provider.is_available()


def test_generate_error_translation_and_empty_response() -> None:
    """Ollama SDK and HTTPX errors must map cleanly to normalized exceptions."""
    mock_client = MagicMock()
    provider = OllamaProvider(client=mock_client)

    mock_client.chat.side_effect = httpx.ReadTimeout("slow")
    with pytest.raises(LLMTimeoutError):
        provider.generate(_sample_request())

    mock_client.chat.side_effect = httpx.ConnectError("down")
    with pytest.raises(LLMConnectionError):
        provider.generate(_sample_request())

    mock_client.chat.side_effect = ollama.ResponseError("missing", status_code=404)
    with pytest.raises(LLMModelNotFoundError):
        provider.generate(_sample_request())

    mock_client.chat.side_effect = ollama.ResponseError("server error", status_code=500)
    with pytest.raises(LLMResponseError):
        provider.generate(_sample_request())

    mock_client.chat.side_effect = None
    mock_client.chat.return_value = SimpleNamespace(
        model="gemma3:1b",
        message=SimpleNamespace(content="   "),
    )
    with pytest.raises(LLMResponseError):
        provider.generate(_sample_request())


def test_provider_does_not_log_prompts_or_generated_responses(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sensitive prompt and response text must never be written to logs."""
    configure_logging(log_level="DEBUG", log_dir=tmp_path)
    secret_prompt = "PRIVATE USER DRAFT DO NOT LOG 98765"
    secret_reply = "CONFIDENTIAL MODEL OUTPUT 54321"

    mock_client = MagicMock()
    mock_client.chat.return_value = SimpleNamespace(
        model="gemma3:1b",
        message=SimpleNamespace(content=secret_reply),
    )
    provider = OllamaProvider(client=mock_client)
    provider.generate(
        LLMRequest(messages=[LLMMessage(role="user", content=secret_prompt)])
    )

    captured = capsys.readouterr()
    log_text = (tmp_path / LOG_FILENAME).read_text(encoding="utf-8")

    for output in (captured.err, log_text):
        assert secret_prompt not in output
        assert secret_reply not in output
        assert "provider=ollama" in output


@pytest.mark.parametrize(
    "bad_timeout",
    [
        0,
        -1,
        -0.5,
        True,
        False,
        "10",
        float("nan"),
        float("inf"),
        float("-inf"),
        10**400,
    ],
)
def test_ollama_provider_rejects_invalid_timeout_values(
    bad_timeout: object,
) -> None:
    """Timeout must reject bool, non-numeric, non-positive, NaN, inf, and overflow."""
    with pytest.raises(ValueError, match="timeout must be greater than 0"):
        OllamaProvider(timeout=bad_timeout)  # type: ignore[arg-type]


def test_ollama_provider_accepts_valid_int_and_float_timeouts() -> None:
    """Positive finite int and float timeout values are accepted as float."""
    assert OllamaProvider(timeout=10).timeout == 10.0
    assert OllamaProvider(timeout=0.5).timeout == 0.5
