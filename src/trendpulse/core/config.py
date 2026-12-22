from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application configuration."""

    app_name: str = "TrendPulse AI"
    app_env: str = "development"
    debug: bool = True

    data_dir: Path = Path("./data")
    database_url: str = "sqlite:///./data/trendpulse.db"

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "gemma3:1b"

    log_level: str = "INFO"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


settings = Settings()
