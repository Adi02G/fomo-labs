# FOMO Labs — AI Agent Instructions

## 1. Project Identity

You are contributing to FOMO Labs, an open-source, local-first AI-powered social media management and content intelligence platform.

The long-term objective is to build a complete system for:

- Multi-source trend discovery.
- Trend analysis and ranking.
- Research and fact verification.
- AI-assisted content generation.
- Editorial-quality visual creation.
- Social media management.
- Community interaction assistance.
- Content analytics.

The project is currently at **Phase 2 complete (on `phase-2-discovery`, commit `abc4ead`, pending merge to `master`)**, preparing for **Phase 3: Engagement and Popularity Intelligence**.

Do not assume that planned features (Phases 3–10) already exist.

## 2. Core Development Principles

Follow these principles in every implementation:

1. Prefer simple, maintainable, modular code.
2. Avoid unnecessary abstractions and premature optimization.
3. Keep the application local-first and provider-independent.
4. Avoid mandatory paid APIs for core functionality.
5. Protect user data, credentials, and privacy.
6. Use deterministic Python logic wherever possible.
7. Use LLMs for tasks that genuinely require language understanding or generation.
8. Keep source references and evidence traceable.
9. Make workflows resumable and handle failures gracefully.
10. Keep users in control of publishing actions.

## 3. Technology Stack

Use the following technologies unless an architectural decision is explicitly changed:

- Python 3.13
- FastAPI
- SQLAlchemy 2.x
- Pydantic 2.x
- Pydantic Settings
- HTTPX
- defusedxml
- SQLite initially
- PostgreSQL as a future database option (mock-tested only; not yet live-verified)
- Ollama for local LLM execution
- Pytest for automated tests
- Ruff for formatting and linting
- React and TypeScript for the planned frontend

Do not introduce additional dependencies without explaining why they are needed.

Prefer established, actively maintained libraries.

## 4. Architecture Rules

Use a modular monolith architecture.

Keep responsibilities separated:

- `api/`: HTTP endpoints and request handling (`health.py`, `trends.py`).
- `core/`: Configuration, logging, `sanitize_for_log()`, and shared infrastructure.
- `models/`: Standalone Pydantic schemas, enums, and pure shared normalization (`normalization.py`).
- `database/`: Database engine, sessions, SQLAlchemy persistence models, lazy initialization, and repositories.
- `providers/`: External and local AI provider integrations (`providers/llm/`).
- `collectors/`: Collector ABC, shared HTTP/SSRF safety (`http.py`), and source integrations (`rss.py`, `hacker_news.py`, `github.py`, `arxiv.py`, `hugging_face.py`).
- `trends/`: Clustering (`dedup.py`), deterministic scoring (`scoring.py`), schemas, and discovery orchestration (`pipeline.py` with `_COLLECTOR_SPECS`).
- `agents/`: Planned — research, reasoning, analysis, and orchestration.
- `content/`: Planned — content strategy, generation, and quality checks.
- `design/`: Planned — visual and graphic generation.
- `publishing/`: Planned — social platform integrations and publishing workflows.
- `analytics/`: Planned — performance analysis and reporting.

Keep the dependency graph strictly acyclic:

- `models/` must not import `database`, `collectors`, `trends`, `providers`, or `api`.
- `database/` must not import `trends` (use `fomo_labs.models.normalization` for shared URL/source/sort helpers).
- `collectors/base.py` and `providers/llm/base.py` must not import HTTP or vendor SDKs.
- Register new built-in collectors in `_COLLECTOR_SPECS` inside `trends/pipeline.py`.

Do not place all application logic in one file.

Do not create circular imports.

Keep API routes thin. Put business logic in appropriate service or domain modules.

Use dependency injection where appropriate.

## 5. Python Coding Standards

- Follow PEP 8.
- Use meaningful variable and function names.
- Add type hints to public functions and important interfaces.
- Use docstrings for classes and public methods.
- Prefer small, focused functions.
- Avoid duplicated code.
- Handle exceptions explicitly.
- Avoid bare `except` statements.
- Never silently ignore errors.
- Use structured logging instead of excessive print statements.
- Keep configuration outside application logic.
- Avoid hardcoded credentials, tokens, and API keys.

Use SQLAlchemy 2.x style APIs.

Use Pydantic 2.x conventions.

## 6. Configuration and Secrets

- Read application settings through `fomo_labs.core.config`.
- Use `.env.example` to document environment variables.
- Never commit `.env` or credentials.
- Never print secrets in logs.
- Validate required configuration.
- Provide sensible local-development defaults where safe.

## 7. Database Rules

- Use SQLAlchemy for database access.
- Use the shared database engine and session configuration.
- Keep database operations separate from API routes.
- Use repositories or focused persistence services where appropriate.
- Avoid raw SQL unless justified.
- Ensure database sessions are properly closed.
- Design schemas so that future PostgreSQL support remains practical.
- Do not delete or overwrite user data during migrations or tests.
- Use `UTCDateTime` for persisted timestamps so values stay UTC-aware across SQLite and PostgreSQL.
- Validate both raw and Unicode `.casefold()`-normalized source names against `MAX_SOURCE_NAME_LENGTH` (`255`).
- Keep `init_database()` lazy, thread-safe, and free of import-time DDL; never cache failed initialization.
- Enforce the idle-session contract for `DiscoveryRepository.record_discoveries()` (non-empty batches); return zero-SQL `persisted=False` for empty batches.
- On SQLite, acquire `BEGIN IMMEDIATE` on the exact enlisted `Session` connection with bounded lock retries; on PostgreSQL, lock in sorted order with `SELECT ... FOR UPDATE` and preserve non-unique `IntegrityError` failures via `.one_or_none()`.
- Keep persistence opt-in by default on discovery API/pipeline calls (`persist_results=False`, `use_stored_history=False`).
- Introduce Alembic when schema migration complexity justifies it (planned before Phase 3 schema evolution).

## 8. AI and LLM Integration Rules

Use a provider abstraction rather than coupling application logic directly to Ollama.

The application should be able to support multiple local or optional cloud providers in the future.

- Keep prompts separate from business logic where practical.
- Validate structured model outputs.
- Handle timeouts and model failures.
- Support configurable model names.
- Avoid unnecessary model calls.
- Never treat model-generated information as verified fact.
- Preserve source references.
- Do not expose private user data to external providers without explicit authorization.
- Avoid assuming that a model is available or loaded.

Python should handle deterministic operations such as sorting, filtering, deduplication, persistence, and validation.

LLMs should handle tasks such as summarization, reasoning, and content generation.

## 9. Testing and Quality

Every meaningful feature should have tests.

Use Pytest.

Tests should cover:

- Normal behavior.
- Invalid input.
- Edge cases.
- Failure scenarios.
- Database behavior.
- Security-sensitive behavior.

Use mocks for external services where appropriate.

Do not make tests dependent on paid APIs or unreliable external services.

Before considering a task complete, run relevant tests.

Preferred commands (Windows PowerShell):

```powershell
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\ruff.exe check .
.\venv\Scripts\ruff.exe format --check .
git diff --check
```

Note: FastAPI `TestClient` tests can hang inside restricted Windows sandboxes due to loopback socketpair binding; run `pytest` in a standard PowerShell terminal when needed.

If a command fails, investigate and report the failure rather than claiming success.

## 10. Security and Privacy

- Never commit secrets or credentials.
- Validate all external input.
- Avoid SQL injection and unsafe deserialization.
- Use safe file paths.
- Avoid executing untrusted generated code.
- Apply authentication and authorization when required.
- Respect API rate limits and external service terms.
- Do not scrape platforms or automate accounts in violation of their policies.
- Require explicit user authorization before publishing or sending messages.
- Keep sensitive logs redacted (`SensitiveDataFilter`) and escape untrusted strings (including `source.name`) with `sanitize_for_log()` and URLs with `sanitize_url_for_log()`.
- Route all collector HTTP traffic through `collectors/http.py` to enforce SSRF public-IP validation, per-hop redirect validation, Content-Type rules, bounded reads, and cooperative discovery deadlines.
- Parse untrusted XML with `defusedxml` (`forbid_dtd`, `forbid_entities`, `forbid_external`).
- Return sanitized generic HTTP `500` responses for unexpected and persistence errors — never leak raw SQL, stack traces, or credentials.

## 11. Git and File Management

- Use one development branch per phase (e.g., `phase-2-discovery`); `master` is the stable integration branch.
- Do not delete existing files without a clear reason.
- Do not overwrite user work without permission.
- Avoid large unrelated refactors.
- Keep changes focused on the requested task.
- Do not commit generated databases, secrets, virtual environments, temporary files, or untracked review export artifacts (`task-2-*.txt`, `task-2.*.patch`).
- Require explicit user approval before staging, committing, merging into `master`, pushing, or switching branches.
- Stage files by explicit path (do not use `git add .` or `git add -A`).
- Use meaningful commit messages when preparing commits.
- Review the Git diff before proposing a commit.

## 12. Antigravity Agent Workflow

Follow this workflow for every substantial task:

1. Inspect the existing project structure.
2. Read relevant source files before changing them.
3. Understand the current implementation.
4. Explain the proposed changes and why they are necessary.
5. Identify files that will be created or modified.
6. Implement in small, logical steps.
7. Add or update tests.
8. Run relevant tests and quality checks.
9. Review the changes for regressions and security issues.
10. Summarize the files changed, tests executed, results, and remaining issues.

Do not claim a task is complete until its acceptance criteria have been verified.

For large tasks, divide the work into smaller steps and wait for approval before proceeding.

## 13. Current Development Scope

Current state: **Phase 2 complete (pending merge to `master` from `phase-2-discovery`)**

Implemented across Phases 1–2:

- Central application configuration (incl. optional `GITHUB_TOKEN`).
- Logging, secret redaction, and control-character sanitization.
- Common Pydantic schemas, enums, and pure shared normalization (`models/normalization.py`).
- Shared HTTP/SSRF safety helper, cooperative discovery deadlines, and five collectors (RSS/Atom, Hacker News, GitHub, arXiv, Hugging Face).
- Deterministic deduplication, Union-Find clustering, and trend scoring (recency, corroboration, continuous freshness, relevance; popularity explicitly unavailable).
- SQLite discovery persistence (`discovered_items`, `discovered_item_sources`), fingerprint `v1`, lazy `init_database()`, and bounded `seen_history`.
- FastAPI app with `GET /api/health`, `GET /api/info`, and synchronous `POST /api/trends/discover`.
- Local `OllamaProvider` adapter (Python-only; no HTTP routes yet).
- Offline Pytest suite (`655` passing tests at `abc4ead`) and Ruff configuration.

Do not implement Phase 3+ features (popularity/engagement metrics, Alembic migrations, research agents, content generation, visual engine, frontend dashboard, publishing, or analytics) unless explicitly requested.

## 14. Communication Style

When working with the project owner:

- Explain technical decisions in beginner-friendly language.
- Avoid assuming advanced Python knowledge.
- Explain why a change is needed.
- Provide exact commands for Windows PowerShell.
- Do not overwhelm the user with unrelated changes.
- Clearly distinguish implemented features from planned features.
- Ask before making significant architectural changes.
- Never hide test failures or known limitations.

## Final Rule

**Understand first. Plan second. Implement third. Test fourth. Explain the result.**

Maintain the long-term vision of FOMO Labs without sacrificing code quality, security, simplicity, or user control.