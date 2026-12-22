# TrendPulse AI — AI Agent Instructions

## 1. Project Identity

You are contributing to TrendPulse AI, an open-source, local-first AI-powered social media management and content intelligence platform.

The long-term objective is to build a complete system for:

- Multi-source trend discovery.
- Trend analysis and ranking.
- Research and fact verification.
- AI-assisted content generation.
- Editorial-quality visual creation.
- Social media management.
- Community interaction assistance.
- Content analytics.

The project is currently in **Phase 1: Foundation and Architecture**.

Do not assume that planned features already exist.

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
- SQLite initially
- PostgreSQL as a future database option
- Ollama for local LLM execution
- Pytest for automated tests
- Ruff for formatting and linting
- React and TypeScript for the planned frontend

Do not introduce additional dependencies without explaining why they are needed.

Prefer established, actively maintained libraries.

## 4. Architecture Rules

Use a modular monolith architecture.

Keep responsibilities separated:

- `api/`: HTTP endpoints and request handling.
- `core/`: Configuration, logging, exceptions, and shared infrastructure.
- `models/`: Pydantic schemas and domain models.
- `database/`: Database engine, sessions, persistence, and repositories.
- `providers/`: External and local AI provider integrations.
- `collectors/`: Data-source integrations.
- `agents/`: Research, reasoning, analysis, and orchestration.
- `content/`: Content strategy, generation, and quality checks.
- `design/`: Visual and graphic generation.
- `publishing/`: Social platform integrations and publishing workflows.
- `analytics/`: Performance analysis and reporting.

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

- Read application settings through `trendpulse.core.config`.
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
- Introduce Alembic when schema migration complexity justifies it.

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

Preferred commands:

```powershell
pytest -v
ruff check .
ruff format --check .
```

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
- Keep sensitive logs redacted.

## 11. Git and File Management

- Do not delete existing files without a clear reason.
- Do not overwrite user work without permission.
- Avoid large unrelated refactors.
- Keep changes focused on the requested task.
- Do not commit generated databases, secrets, virtual environments, or temporary files.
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

Current phase: **Phase 1 — Foundation and Architecture**

The initial scope includes:

- Central application configuration.
- Database connection and session management.
- Common Pydantic schemas.
- SQLAlchemy base and persistence foundation.
- Local Ollama provider abstraction.
- FastAPI application and health endpoint.
- Logging and exception handling.
- Pytest setup.
- Basic documentation.

Do not implement the complete discovery engine, content generation engine, visual engine, publishing system, or frontend dashboard during Phase 1 unless explicitly requested.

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

Maintain the long-term vision of TrendPulse AI without sacrificing code quality, security, simplicity, or user control.