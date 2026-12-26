# FOMO Labs

**Open-source, local-first AI-powered social media management and content intelligence platform.**

FOMO Labs aims to help creators, developers, founders, professionals, and businesses discover emerging trends, research topics, create high-quality content, manage social media workflows, and understand content performance — running locally without requiring a paid AI API for core workflows.

> **Project status:** Early development — **Phase 1: Foundation and Architecture** (`v0.1.0`, initial foundation commit `a15e2da`). Task 8 documentation is in review. Most end-user features are planned and not yet implemented.

---

## Implemented vs. Planned

### Implemented (Phase 1 Foundation)
- **Configuration:** Central `Settings` loaded from environment variables or `.env` via Pydantic Settings (`src/fomo_labs/core/config.py`).
- **Database foundation:** URL-configurable SQLAlchemy 2.x engine factory (SQLite default), declarative `Base`, `SessionLocal`, and FastAPI `get_db()` session dependency (`src/fomo_labs/database/`).
- **Common schemas & enums:** Reusable Pydantic 2.x `ContentItem` and `Source` models plus `ContentCategory`, `ContentType`, and `SourceType` enums (`src/fomo_labs/models/`).
- **Logging:** Centralized standard-library logging with console output, rotating file logs under `data/logs/`, duplicate-handler protection, and pattern-based secret redaction (`src/fomo_labs/core/logging.py`).
- **FastAPI foundation:** Application factory (`create_app()`), startup/shutdown `lifespan` logging, safe `500` error handling, `GET /api/health`, and `GET /api/info` (`src/fomo_labs/api/`).
- **LLM provider abstraction:** Provider-independent `LLMProvider` interface and lazy local `OllamaProvider` adapter (`src/fomo_labs/providers/llm/`).
- **Developer tooling:** Pytest test suite, Ruff linting/formatting rules (`pyproject.toml`), `.env.example`, and `.gitignore`.

For module-level implementation details, error mappings, and internal design notes, see [docs/phase-1-architecture.md](docs/phase-1-architecture.md).

### Planned (Not Yet Implemented)
- **Phase 2 — Multi-source discovery:** Collectors for GitHub, Hugging Face, arXiv, Reddit, Hacker News, RSS feeds, and public blogs, plus deduplication.
- **Phase 3 — Trend intelligence:** Scoring, emerging topic detection, and trend reports.
- **Phase 4 — Research & fact verification:** Claim extraction, evidence tracking, and uncertainty checks.
- **Phase 5 — Content strategy & generation:** Brand voice profiles, LinkedIn/X/newsletter generation, and editing workflows.
- **Phase 6 — Editorial visual engine:** Reusable HTML/CSS/SVG templates and carousel/graphic rendering.
- **Phase 7 — Dashboard & approvals:** React + TypeScript frontend, content calendar, and approval UI.
- **Phase 8 — Publishing & community management:** Officially permitted platform integrations with user approval by default.
- **Phase 9 — Analytics & improvement:** Metrics tracking and performance comparisons.
- **Phase 10 — Open-source release:** Final license, packaging, and release preparation.

---

## Technology Stack

| Area | Technology | Status |
|---|---|---|
| Language | Python `>=3.13` | Implemented |
| Backend API | FastAPI + Uvicorn | Implemented |
| Validation & Settings | Pydantic 2.x + Pydantic Settings | Implemented |
| ORM | SQLAlchemy 2.x | Implemented |
| Database | SQLite (default) | Implemented |
| Future database option | PostgreSQL (via URL configuration) | Planned (not yet verified) |
| Local AI | Ollama (`ollama` SDK + `httpx`) | Adapter implemented (no API route yet) |
| Frontend | React + TypeScript | Planned |
| Testing & Code Quality | Pytest + Ruff | Implemented |

Runtime and dev dependencies are declared in [pyproject.toml](pyproject.toml).

---

## Getting Started (Windows PowerShell)

### Requirements
- **Python 3.13** or newer
- **Git**
- **Ollama** (optional for running tests; required only when calling a local Ollama server)

### 1. Clone and enter the repository

```powershell
git clone <repository-url>
cd fomo-labs
```

### 2. Create and activate a virtual environment

```powershell
py -3.13 -m venv venv
.\venv\Scripts\Activate.ps1
```

If PowerShell blocks script activation for your user account, allow local scripts once:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

### 3. Install dependencies

```powershell
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

This installs the core packages (`fastapi`, `uvicorn[standard]`, `pydantic`, `pydantic-settings`, `sqlalchemy`, `ollama`, `httpx`, `python-dotenv`) and development tools (`pytest`, `ruff`).

### 4. Configure environment variables

Copy the example file and edit it if you want non-default values:

```powershell
Copy-Item .env.example .env
```

Never commit `.env` or real credentials. `.gitignore` already excludes `.env` and `.env.*` while keeping `.env.example` tracked.

| Variable | Default | Purpose |
|---|---|---|
| `APP_NAME` | `FOMO Labs` | Application display name and FastAPI title. |
| `APP_ENV` | `development` | Environment label returned by `GET /api/info`. |
| `DEBUG` | `true` | App debug flag. Note: FastAPI runs with `debug=False` so unexpected HTTP errors do not leak tracebacks. |
| `DATA_DIR` | `./data` | Base directory for local runtime data (logs are written to `<DATA_DIR>/logs/`). |
| `DATABASE_URL` | `sqlite:///./data/fomo_labs.db` | SQLAlchemy database URL. SQLite is the current default; PostgreSQL is planned and not yet verified. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama server base URL. |
| `OLLAMA_MODEL` | `gemma3:1b` | Default Ollama model name. |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `WARN`, `ERROR`, `CRITICAL`). |

Environment variable names are case-insensitive, and unrecognized extra variables are ignored. Note that `OllamaProvider`'s request timeout (`30.0` seconds) is currently a Python constructor default, not an environment variable.

### 5. Set up Ollama (Optional for Local AI)

Once Ollama is installed locally:

```powershell
ollama --version
ollama pull gemma3:1b
ollama list
```

Ensure Ollama is serving at `http://localhost:11434` (or update `OLLAMA_BASE_URL` in `.env`). To use a different local model, pull it with Ollama and update `OLLAMA_MODEL` in `.env`.

Important notes:
- FOMO Labs **never** downloads or pulls models automatically.
- Automated tests use mocks and do **not** require Ollama to be running.
- There are no `/api/llm/*` HTTP endpoints yet; the Ollama adapter is currently a Python foundation module.

---

## Running the FastAPI Application

With the virtual environment activated:

```powershell
uvicorn fomo_labs.api.app:app --reload
```

Or without activating the environment:

```powershell
.\venv\Scripts\uvicorn.exe fomo_labs.api.app:app --reload
```

On startup, the application initializes logging and writes rotating logs to `data/logs/fomo_labs.log`. Press `Ctrl+C` in PowerShell to stop the server.

### Implemented API Endpoints

| Method | Path | Purpose | Example `200 OK` Response |
|---|---|---|---|
| `GET` | `/api/health` | Lightweight liveness check (no DB or Ollama calls) | `{"status": "ok"}` |
| `GET` | `/api/info` | Application name, environment, and version (`pyproject.toml`) | `{"app_name": "FOMO Labs", "environment": "development", "version": "0.1.0"}` |

If an unexpected server error occurs, the API returns HTTP `500` with a generic body:

```json
{"detail": "Internal server error."}
```

Quick check in a second PowerShell window while the server is running:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
Invoke-RestMethod http://127.0.0.1:8000/api/info
```

Interactive OpenAPI documentation provided by FastAPI while running:
- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`

---

## Testing and Code Quality

Run these commands from the repository root (with `venv` activated, or prefix with `.\venv\Scripts\`):

```powershell
pytest -v
ruff check .
ruff format --check .
```

To auto-format files with Ruff:

```powershell
ruff format .
```

- All tests use mocks, in-memory SQLite, or temporary directories (`tmp_path`), so they do not require a live Ollama server and do not write files into `data/`.
- At the end of Task 7, the last reported run had 68 passing tests; always re-run `pytest -v` to verify the current state of your working tree.

---

## Project Structure

```text
fomo-labs/
├── docs/
│   └── phase-1-architecture.md   # Phase 1 technical reference
├── src/fomo_labs/
│   ├── api/
│   │   ├── app.py                # FastAPI factory, lifespan, error handler
│   │   └── routes/
│   │       └── health.py         # /api/health and /api/info
│   ├── core/
│   │   ├── config.py             # Pydantic Settings configuration
│   │   └── logging.py            # Logging setup & secret redaction
│   ├── database/
│   │   ├── base.py               # SQLAlchemy 2.x DeclarativeBase
│   │   └── session.py            # Engine factory, SessionLocal, get_db()
│   ├── models/
│   │   ├── enums.py              # ContentCategory, ContentType, SourceType
│   │   └── schemas.py            # ContentItem and Source Pydantic schemas
│   ├── providers/
│   │   └── llm/
│   │       ├── base.py           # LLMProvider ABC, schemas, exceptions
│   │       └── ollama.py         # Local OllamaProvider adapter
│   ├── agents/                   # Planned (empty locally)
│   ├── analytics/                # Planned (empty locally)
│   ├── collectors/               # Planned (empty locally)
│   ├── content/                  # Planned (empty locally)
│   ├── design/                   # Planned (empty locally)
│   ├── publishing/               # Planned (empty locally)
├── tests/
│   ├── test_api.py
│   ├── test_database.py
│   ├── test_llm_provider.py
│   ├── test_logging.py
│   └── test_models.py
├── scripts/                      # Planned (empty locally)
├── data/                         # Runtime DB and logs (ignored by Git)
├── .env.example
├── .gitignore
├── AGENTS.md
├── pyproject.toml
└── README.md
```

Empty directories are not tracked by Git yet and represent planned modules.

---

## Development Roadmap

| Phase | Description | Status |
|---|---|---|
| 1 | Foundation and architecture | Implemented |
| 2 | Multi-source discovery | Implemented (RSS/Atom, Hacker News, GitHub, arXiv) |
| 3 | Trend intelligence | Implemented (`POST /api/trends/discover`) |
| 4 | Research and fact verification | Implemented (`POST /api/research/verify`) |
| 5 | Content strategy and generation | Implemented (`POST /api/content/generate`, `POST /api/content/review`) |
| 6 | Editorial visual engine | Planned |
| 7 | Dashboard and approvals | Planned |
| 8 | Publishing and community management | Planned |
| 9 | Analytics and improvement | Planned |
| 10 | Open-source release | Planned |

---

## Project Principles

1. **Open source:** Build a transparent, extensible platform.
2. **Free core functionality:** Support local and self-hosted workflows without mandatory paid AI APIs.
3. **Privacy first:** Keep credentials and local data under user control.
4. **Provider independence:** Avoid coupling core logic to a single AI provider.
5. **Human control:** Keep publishing approval with the user by default.
6. **Evidence-based content:** Preserve source references and avoid fabricated claims.
7. **Modular architecture:** Keep components independently testable and replaceable.
8. **Responsible integrations:** Respect platform API policies, permissions, rate limits, and terms.

---

## Contributing

Contributions, bug reports, documentation improvements, and tests are welcome.

Before contributing:
1. Read [AGENTS.md](AGENTS.md) for architecture, coding, security, and workflow rules.
2. Follow the workflow: **Inspect → Plan → Implement → Test → Review**.
3. Keep changes focused and add Pytest tests for new behavior.
4. Run `pytest -v`, `ruff check .`, and `ruff format --check .` before proposing commits.
5. Never commit `.env`, credentials, virtual environments, generated databases, logs, or caches.

## License

The project license has not yet been finalized. A license will be added before the first public release.

---

**FOMO Labs — Discover trends. Understand ideas. Create better content.**
