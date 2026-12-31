# Phase 1 Architecture Reference

> [!NOTE]
> **Historical snapshot:** This document preserves the original **Phase 1** foundation architecture (`v0.1.0`, initial foundation commit `a15e2da`). For the current Phase 2 implementation (collectors, HTTP security, trend scoring, discovery persistence, and `POST /api/trends/discover`), see [docs/phase-2-architecture.md](phase-2-architecture.md) and [README.md](../README.md).

This document summarizes the **implemented** Phase 1 foundation modules in `src/fomo_labs/` (`v0.1.0`, initial foundation commit `a15e2da`). For installation, environment variables, and getting-started commands, see [README.md](../README.md).

> **Scope note:** Only Phase 1 foundation components exist today. Collectors, agents, content pipelines, visual generation, publishing, analytics, and the frontend dashboard are planned for Phases 2–10.

---

## Module Overview

| Package | Responsibility | Key Exports |
|---|---|---|
| `fomo_labs.core` | Configuration and logging | `Settings`, `settings`, `configure_logging`, `get_logger` |
| `fomo_labs.database` | SQLAlchemy 2.x engine and sessions | `Base`, `create_database_engine`, `engine`, `SessionLocal`, `get_db` |
| `fomo_labs.models` | Domain Pydantic 2.x schemas & enums | `ContentItem`, `Source`, `ContentCategory`, `ContentType`, `SourceType` |
| `fomo_labs.api` | FastAPI app factory and routes | `app`, `create_app`, `health_router` |
| `fomo_labs.providers.llm` | Provider-independent LLM interface & Ollama adapter | `LLMProvider`, `OllamaProvider`, request/response models, exception types |

### Dependency Direction

```text
core (config, logging)
 ├── database (reads settings.database_url)
 ├── providers.llm (OllamaProvider reads settings & logger; base.py has no SDK imports)
 └── api (wires config, logging lifespan, exception handler, and /api routes)

models (standalone Pydantic 2.x schemas — no SQLAlchemy imports)
```

---

## 1. Configuration (`src/fomo_labs/core/config.py`)

- `Settings` subclasses `pydantic_settings.BaseSettings` and loads from `.env` (UTF-8), with `case_sensitive=False` and `extra="ignore"`.
- A shared `settings = Settings()` instance is imported by other foundation modules.
- See [README.md](../README.md#4-configure-environment-variables) for the full variable and default table.

---

## 2. Logging (`src/fomo_labs/core/logging.py`)

- Uses Python's standard library only (`logging`, `logging.handlers.RotatingFileHandler`, `pathlib`, `re`).
- `configure_logging(...)` is **not** called at import time; it runs explicitly or via the FastAPI `lifespan`.
- Managed handlers attached to the `"fomo_labs"` logger (with `propagate = False`):
  - `fomo_labs_console`: `logging.StreamHandler`
  - `fomo_labs_file`: UTF-8 `RotatingFileHandler` defaulting to `settings.data_dir / "logs" / "fomo_labs.log"`, `DEFAULT_MAX_BYTES = 5 * 1024 * 1024` (5 MiB), and `DEFAULT_BACKUP_COUNT = 5`.
- Calling `configure_logging()` repeatedly closes and removes previously managed handlers before attaching new ones, preventing duplicate log lines and open file-handle leaks.
- `LOG_FORMAT`: `%(asctime)s | %(levelname)-8s | %(name)s | %(message)s` with date format `%Y-%m-%d %H:%M:%S`.
- `LOG_LEVEL` validation accepts `DEBUG`, `INFO`, `WARNING`, `WARN`, `ERROR`, `CRITICAL` (case-insensitive) or valid integers (booleans rejected). Invalid `max_bytes`, `backup_count`, or path-like `log_filename` values raise `ValueError`.
- `SensitiveDataFilter` calls `redact_sensitive_text()` to replace common secret patterns (`password`, `passwd`, `pwd`, `secret`, `client_secret`, `api_key`, `apikey`, `access_token`, `auth_token`, `refresh_token`, `token`, `Bearer ...`, and URL credentials `://user:pass@`) with `[REDACTED]`.
- `get_logger(name)` normalizes names into the `fomo_labs.<module>` namespace and reuses standard `logging.getLogger(...)` instances.

---

## 3. Database Foundation (`src/fomo_labs/database/`)

- `base.py` defines `Base(DeclarativeBase)` using SQLAlchemy 2.x conventions.
- `session.py`:
  - `create_database_engine(database_url=None, *, echo=False)` builds a URL-configurable SQLAlchemy 2.x `Engine` defaulting to `settings.database_url` (currently SQLite). Empty or whitespace-only URLs raise `ValueError`.
  - Sets `pool_pre_ping=True` and defaults `echo=False` so SQL statements and parameters are not printed when `settings.debug` is `True`.
  - When the URL backend is `sqlite`:
    - Safely creates the parent directory for file-based databases (skipping `:memory:` and memory URI forms).
    - Passes `connect_args={"check_same_thread": False}` for FastAPI worker thread compatibility.
    - Registers a `connect` listener running `PRAGMA foreign_keys=ON`.
  - Non-SQLite URLs skip SQLite-specific `connect_args` and listeners. *(PostgreSQL is a planned future option and has not yet been tested or verified.)*
  - `SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)`.
  - `get_db()` yields a `Session`, explicitly calls `db.rollback()` and re-raises on `Exception`, and always calls `db.close()` in `finally`.

---

## 4. Common Pydantic Schemas (`src/fomo_labs/models/`)

Schemas are completely independent of SQLAlchemy while enabling `from_attributes=True` and `str_strip_whitespace=True` via `_FomoLabsSchema`.

- **Enums (`enums.py`, all `enum.StrEnum`):**
  - `ContentCategory`: `ai`, `machine_learning`, `research`, `software_engineering`, `developer_tools`, `startups`, `product_launch`, `open_source`, `other`.
  - `ContentType`: `article`, `news`, `research_paper`, `repository`, `model`, `dataset`, `product`, `discussion`, `video`, `other`.
  - `SourceType`: `rss`, `github`, `hugging_face`, `arxiv`, `reddit`, `hacker_news`, `blog`, `api`, `other`.
- **Models (`schemas.py`):**
  - `Source`: optional non-empty `id`, required non-empty `name`, `source_type` (`SourceType`), `base_url` (`HttpUrl`), `enabled` (`bool = True`).
  - `ContentItem`: optional non-empty `id`, required non-empty `title`, optional `description`, required non-empty `source_name`, `source_url` (`HttpUrl`), `category` (`ContentCategory`), `content_type` (`ContentType`), optional timezone-aware `published_at` (`AwareDatetime`), timezone-aware `discovered_at` (`AwareDatetime`, defaults to current UTC).
- `NonEmptyStr` enforces `strip_whitespace=True` and `min_length=1`. Naive datetimes and non-HTTP/HTTPS URLs are rejected.

---

## 5. FastAPI Application (`src/fomo_labs/api/`)

- `app.py`:
  - `create_app()` builds a `FastAPI` instance with `title=settings.app_name`, `version=get_app_version()`, and `debug=False` so Starlette's `ServerErrorMiddleware` never bypasses our custom handler to expose tracebacks.
  - `_lifespan()` calls `configure_logging()` on startup and logs startup/shutdown events via `get_logger("api.app")`.
  - `_register_exception_handlers()` catches unhandled `Exception` instances, logs `Unhandled <Type> while handling <METHOD> <PATH>` with `exc_info=exc` (omitting query strings, headers, and bodies), and returns HTTP `500` with `{"detail": "Internal server error."}`.
  - `_register_routes()` mounts `health_router` under `API_PREFIX = "/api"`.
  - Module-level `app = create_app()` is the ASGI entry point (`uvicorn fomo_labs.api.app:app --reload`).
- `routes/health.py`:
  - `get_app_version()` reads `[project].version` from `pyproject.toml` via `tomllib`, falling back to `importlib.metadata.version("fomo-labs")` and then `"0.0.0"`.
  - `GET /api/health` returns `HealthResponse(status="ok")` with no database or external calls.
  - `GET /api/info` returns `AppInfoResponse(app_name, environment, version)`.

---

## 6. LLM Provider Abstraction (`src/fomo_labs/providers/llm/`)

### `base.py` (Provider-Independent)
- Contains zero `ollama` or `httpx` imports.
- Exceptions inheriting from `LLMProviderError`:
  - `LLMConnectionError`
  - `LLMTimeoutError`
  - `LLMModelNotFoundError`
  - `LLMResponseError`
- Pydantic models:
  - `LLMMessage(role: "system" | "user" | "assistant", content: NonEmptyStr)`
  - `LLMRequest(messages: list[LLMMessage] (min_length=1), model: NonEmptyStr | None, temperature: float | None (0.0..2.0), response_format: dict[str, Any] | None)`
  - `LLMResponse(content: str, model: str, provider: str)`
- Abstract `LLMProvider(ABC)`:
  - Abstract: `generate(request) -> LLMResponse`, `list_models() -> list[str]`.
  - Concrete `is_available() -> bool`: calls `list_models()`, returning `False` **only** on `(LLMConnectionError, LLMTimeoutError)`; unexpected programming errors and malformed responses propagate.
  - Concrete `generate_structured(request, response_model) -> TModel`: validates `response_model` is a Pydantic `BaseModel` subclass, derives `model_json_schema()`, copies `request` with `response_format=schema`, calls `generate()`, and validates JSON output with `model_validate_json()` (wrapping `ValidationError` into `LLMResponseError`).

### `ollama.py` (Local Ollama Adapter)
- `PROVIDER_NAME = "ollama"`, `DEFAULT_TIMEOUT_SECONDS = 30.0` (constructor default, not an env var).
- Defaults to `settings.ollama_base_url` and `settings.ollama_model`; rejects blank `base_url`/`model` or invalid `timeout` (`<= 0` or `bool`).
- Lazily creates `ollama.Client(host=self.base_url, timeout=self.timeout)` on first call (supports injected `client` for tests). Never pulls models automatically.
- Error mapping:
  - `httpx.TimeoutException` → `LLMTimeoutError`
  - `httpx.ConnectError` / `httpx.NetworkError` / `ConnectionError` → `LLMConnectionError`
  - `ollama.ResponseError` with `status_code == 404` → `LLMModelNotFoundError`
  - Other `ollama.ResponseError` / empty or malformed chat payloads → `LLMResponseError`
- `list_models()` validates both SDK object and mapping responses, extracting `model` (falling back to `name`), stripping whitespace, and raising `LLMResponseError` on malformed payloads or blank names.
- Logs metadata only (`provider`, `model`, error class name) — never prompts, generated text, or raw error strings.

---

## 7. Known Notes
- Running `pytest` inside restricted Windows sandboxes may hang on `test_api.py` because Python's Windows `asyncio.new_event_loop()` binds an internal loopback socketpair; run `pytest -v` in a normal PowerShell terminal.
- Current Starlette/FastAPI versions emit a non-blocking `StarletteDeprecationWarning` noting `httpx2` when running `TestClient` with `httpx`.
