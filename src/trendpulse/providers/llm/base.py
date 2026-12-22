"""Provider-independent LLM interface, schemas, and exceptions."""

from abc import ABC, abstractmethod
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
TModel = TypeVar("TModel", bound=BaseModel)


class LLMProviderError(Exception):
    """Base exception for all LLM provider failures."""


class LLMConnectionError(LLMProviderError):
    """Raised when the LLM provider cannot be reached."""


class LLMTimeoutError(LLMProviderError):
    """Raised when a request to the LLM provider times out."""


class LLMModelNotFoundError(LLMProviderError):
    """Raised when the requested model is not available from the provider."""


class LLMResponseError(LLMProviderError):
    """Raised when the provider returns an error or invalid response payload."""


class LLMMessage(BaseModel):
    """Single chat message passed to an LLM provider."""

    model_config = ConfigDict(str_strip_whitespace=True)

    role: Literal["system", "user", "assistant"]
    content: NonEmptyStr


class LLMRequest(BaseModel):
    """Normalized request payload sent to any LLMProvider implementation."""

    model_config = ConfigDict(str_strip_whitespace=True)

    messages: list[LLMMessage] = Field(min_length=1)
    model: NonEmptyStr | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    response_format: dict[str, Any] | None = None


class LLMResponse(BaseModel):
    """Normalized response returned by any LLMProvider implementation."""

    content: str
    model: str
    provider: str


class LLMProvider(ABC):
    """Abstract interface decoupling TrendPulse AI from specific LLM backends."""

    @abstractmethod
    def generate(self, request: LLMRequest) -> LLMResponse:
        """Generate a completion for the given normalized request."""

    @abstractmethod
    def list_models(self) -> list[str]:
        """Return available model names reported by the provider."""

    def is_available(self) -> bool:
        """Return True if the provider responds; False on connection/timeout errors.

        Unexpected programming errors and malformed responses are allowed to
        propagate instead of being masked.
        """
        try:
            self.list_models()
        except (LLMConnectionError, LLMTimeoutError):
            return False
        return True

    def generate_structured(
        self,
        request: LLMRequest,
        response_model: type[TModel],
    ) -> TModel:
        """Generate output matching a Pydantic schema and validate the result.

        Derives the JSON schema from ``response_model``, passes it via
        ``request.response_format``, invokes ``generate()``, and validates the
        returned JSON string against ``response_model``.
        """
        if not (
            isinstance(response_model, type) and issubclass(response_model, BaseModel)
        ):
            raise TypeError("response_model must be a Pydantic BaseModel subclass.")

        schema = response_model.model_json_schema()
        structured_request = request.model_copy(update={"response_format": schema})
        response = self.generate(structured_request)

        try:
            return response_model.model_validate_json(response.content)
        except ValidationError as exc:
            raise LLMResponseError(
                f"Model output failed validation for {response_model.__name__}."
            ) from exc
