from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application configuration."""

    app_name: str = "FOMO Labs"
    app_env: str = "development"
    debug: bool = True

    data_dir: Path = Path("./data")
    database_url: str = "sqlite:///./data/fomo_labs.db"

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "gemma3:1b"

    github_token: SecretStr | None = None

    log_level: str = "INFO"

    @field_validator("github_token", mode="after")
    @classmethod
    def _normalize_github_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if not raw or not raw.strip():
            return None
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
            raise ValueError("GITHUB_TOKEN must not contain ASCII control characters.")
        return SecretStr(raw.strip())

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


settings = Settings()
