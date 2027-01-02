# FOMO Labs

**Open-source, local-first AI-powered social media management and content intelligence platform.**

FOMO Labs helps creators, developers, founders, professionals, and businesses discover emerging trends, verify ideas, create editorial-quality content, manage social media workflows, and analyze content performance — running locally without requiring paid AI APIs for core functionality.

> **Project status:** **Phase 2 complete on `phase-2-discovery`** (`v0.1.0`, commit `abc4ead`, pending merge into `master`). Multi-source discovery, trend scoring, SQLite discovery persistence, and the discovery API endpoint are implemented. Phase 3–10 features (popularity/engagement intelligence, research, content generation, visuals, frontend dashboard, publishing, analytics) are planned and not yet implemented.

---

## Implemented vs. Planned

### Implemented (Phases 1 & 2)

- **Phase 1 — Foundation:**
  - Central `Settings` loaded from environment variables or `.env` via Pydantic Settings (`src/fomo_labs/core/config.py`).
  - URL-configurable SQLAlchemy 2.x engine factory (SQLite default), declarative `Base`, `SessionLocal`, and FastAPI `get_db()` dependency (`src/fomo_labs/database/`).
  - Common Pydantic 2.x `ContentItem` and `Source` schemas (with `SafeNameStr` control-character rejection) and `ContentCategory`, `ContentType`, and `SourceType` enums (`src/fomo_labs/models/`).
  - Centralized standard-library logging with console + rotating file logs under `data/logs/`, secret redaction (`SensitiveDataFilter`), and log-injection escaping (`sanitize_for_log()`).
  - FastAPI application factory (`create_app()`), startup/shutdown `lifespan` logging, safe HTTP `500` error handling, `GET /api/health`, and `GET /api/info`.
  - Provider-independent `LLMProvider` interface and lazy local `OllamaProvider` adapter (`src/fomo_labs/providers/llm/`, Python-only — no HTTP endpoints yet).
- **Phase 2 — Multi-Source Discovery, Trend Intelligence & Persistence:**
  - Shared safe HTTP transport (`src/fomo_labs/collectors/http.py`) with SSRF public-IP validation, per-hop redirect checks, bounded reads, strict Content-Type checks, cooperative discovery deadlines (`DiscoveryDeadline`), and sanitized logging.
  - Five collectors registered in `_COLLECTOR_SPECS`: **RSS/Atom**, **Hacker News**, **GitHub**, **arXiv**, and **Hugging Face**.
  - Shared acyclic normalization module (`src/fomo_labs/models/normalization.py`) for URL canonicalization, source-name normalization, and deterministic 12-field item sorting (re-exported by `fomo_labs.trends.dedup`).
  - Deterministic trend engine (`src/fomo_labs/trends/`) with exact URL deduplication, Union-Find single-linkage clustering, and four active scoring signals (**recency**, **corroboration**, **continuous freshness**, **relevance**). Popularity remains explicitly unavailable.
  - Normalized SQLite discovery persistence (`discovered_items` and `discovered_item_sources`), UTC-aware `UTCDateTime`, deterministic field-by-field intra-run and cross-run metadata merges, versioned SHA-256 content fingerprints (`v1`), hash collision checks, exact-connection SQLite `BEGIN IMMEDIATE` with bounded lock retries, PostgreSQL `FOR UPDATE` + savepoint code paths (mock-tested only), lazy `init_database()`, and bounded `seen_history` queries.
  - Synchronous `POST /api/trends/discover` endpoint with strict request validation, partial-result preservation on deadline timeout, and opt-in persistence (`persist_results=False` and `use_stored_history=False` by default so default requests never touch the database).

For full technical details on Phases 1 and 2, see [docs/phase-2-architecture.md](docs/phase-2-architecture.md) and the historical [docs/phase-1-architecture.md](docs/phase-1-architecture.md) snapshot.

### Planned (Not Yet Implemented)

- **Phase 3 — Engagement & popularity intelligence:** Typed engagement metrics (`stars`, `points`, `downloads`, `likes`), time-series metric snapshots, velocity scoring, and Alembic schema migrations.
- **Phase 4 — Research & fact verification:** Claim extraction, evidence tracking, and uncertainty checks.
- **Phase 5 — Content strategy & generation:** Brand voice profiles, LinkedIn/X/newsletter generation, and editing workflows.
- **Phase 6 — Editorial visual engine:** Reusable HTML/CSS/SVG templates and carousel/graphic rendering.
- **Phase 7 — Dashboard & approvals:** React + TypeScript frontend, content calendar, and approval UI.
- **Phase 8 — Publishing & community management:** Officially permitted platform integrations with explicit user approval by default.
- **Phase 9 — Analytics & improvement:** Performance tracking and comparisons.
- **Phase 10 — Open-source release:** Final license, `CONTRIBUTING.md`, packaging, and release preparation.

---

## Architecture Overview

FOMO Labs is structured as a modular monolith with an acyclic dependency graph:

```mermaid
flowchart TD
    api["api (app, health, trends routes)"] --> pipeline["trends.pipeline"]
    api --> db["database"]
    pipeline --> collectors["collectors (5 sources + http safety)"]
    pipeline --> db_repo["database.repository"]
    pipeline --> scoring["trends.scoring"]
    scoring --> dedup["trends.dedup"]
    dedup --> norm["models.normalization"]
    db_repo --> norm
    db_repo --> db_models["database.models"]
    db_models --> db_session["database.session"]
    norm --> schemas["models.schemas & enums"]
    collectors --> core["core (config, logging)"]
    db_session --> core
    llm["providers.llm (OllamaProvider)"] --> core
```

### Technology Stack

| Area | Technology | Status |
|---|---|---|
| Language | Python `>=3.13` | Implemented |
| Backend API | FastAPI + Uvicorn | Implemented |
| Validation & Settings | Pydantic 2.x + Pydantic Settings | Implemented |
| ORM | SQLAlchemy 2.x | Implemented |
| Database | SQLite (default) | Implemented |
| Future database option | PostgreSQL (URL-configurable; mock-tested only) | Planned / not live-tested |
| HTTP & XML Safety | `httpx>=0.27` + `defusedxml>=0.7.1` | Implemented |
| Local AI | Ollama (`ollama>=0.4` + `httpx`) | Adapter implemented (no HTTP routes yet) |
| Frontend | React + TypeScript | Planned |
| Testing & Code Quality | Pytest + Ruff | Implemented |

All dependencies are declared in [pyproject.toml](pyproject.toml).

---

## Supported Discovery Sources

| Source | `source_type` | Allowed Endpoint(s) | Default Cap | Max Body | Content-Type Rule | Notes |
|---|---|---|---|---|---|---|
| **RSS / Atom** | `rss` | Public HTTP/HTTPS feed URLs | `50` | `5 MiB` | Allows missing | Safe XML (`defusedxml`); cross-host public redirects validated per hop. |
| **Hacker News** | `hacker_news` | `https://hacker-news.firebaseio.com/v0/{top,new,best,show,ask,job}stories.json` | `30` | `1 MiB` | Allows missing | Origin/path pinned; duplicate ID dedup; max `5` consecutive item errors; falls back to HN discussion URL on invalid external URL. |
| **GitHub** | `github` | `https://api.github.com/search/repositories` | `30` | `2 MiB` | Strict JSON | Origin/path pinned; `max_pages=1` default (`HARD_MAX_PAGES=3`, `HARD_MAX_PAGE_NUMBER=3`, `MAX_PER_PAGE=30`, 1,000-result window); optional `GITHUB_TOKEN`. |
| **arXiv** | `arxiv` | `https://export.arxiv.org/api/query` | `25` | `2 MiB` | Strict XML (`+xml` suffix) | Origin/path pinned; `HARD_MAX_RESULTS=50`, `MAX_START_OFFSET=1000`; process-wide FIFO `RequestThrottle` with `3.0s` completion-to-start cooldown. |
| **Hugging Face** | `hugging_face` | `https://huggingface.co/api/models`, `/api/datasets` | `25` | `2 MiB` | Strict JSON | Origin/path pinned; `HARD_MAX_LIMIT=50`; repo ID length capped at `96` chars; exact lowercase `.git` suffix rejected. |

Planned enum values (`reddit`, `blog`, `api`, `other`) exist in `SourceType` for future phases and are rejected with **HTTP `422`** by `POST /api/trends/discover` (even when `enabled=false`).

---

## Trend Discovery, Scoring & Persistence

### Discovery Pipeline & Scoring
- **Orchestration (`run_discovery`):** Runs sequentially under a cooperative `DiscoveryDeadline` (default `60.0s`, max `300.0s`). Limits: `MAX_SOURCES_PER_REQUEST=10`, `DEFAULT_MAX_ITEMS_PER_SOURCE=30` (`MAX=50`), `DEFAULT_MAX_TOTAL_ITEMS=500`, `MAX_SEEN_HISTORY_ITEMS=500`.
- **Deduplication & Clustering:** `canonicalize_url()` strips default ports, fragments, trailing slashes, and known tracking parameters (plus normalizes arXiv `/abs/<id>(vN)?` URLs). Exact duplicates collapse deterministically via the 12-field `item_sort_key()`. Related items link into Union-Find connected components using title-token Jaccard similarity.
- **Signals:**
  - **Recency** (default weight `0.30`): half-life exponential decay using the latest valid `published_at` across all cluster members (`24h` half-life, `168h` max age).
  - **Corroboration** (default weight `0.20`): counts distinct normalized **configured source names** (not guaranteed independent publishers).
  - **Freshness** (default weight `0.15`): continuous piecewise-linear decay relative to `seen_history`, evaluated across every cluster member (exact URL or title similarity). `seen_history=null` keeps freshness unavailable; `seen_history=[]` activates freshness against an empty history.
  - **Relevance** (default weight `0.15`): best member match against `interest_keywords` (`50` max, `64` chars max, bounded `lru_cache(maxsize=512)`) and `interest_categories`, with `excluded_keywords` suppression.
  - **Popularity** (default weight `0.20`): **explicitly unavailable** (`score=null`, `effective_weight=0.0`) until real typed engagement metrics are added in Phase 3; active signal weights are renormalized automatically.

### Persistence & Seen History
- **Tables:** `discovered_items` and `discovered_item_sources` (`src/fomo_labs/database/models.py`), created lazily via `init_database()` (thread-safe `WeakSet` per engine, dynamic `db_session.engine` resolution).
- **Opt-in by default:** `persist_results=False` and `use_stored_history=False` perform **zero database access**.
- **Precedence:** Explicit caller `seen_history` (including `[]`) takes precedence over `use_stored_history=True`.
- **Partial timeout results:** Valid `partial_items` retained when a collector hits `discovery_deadline` enter `score_trends()` and persist when `persist_results=True`. True total failures with zero retained items execute `record_discoveries([])`, returning `persisted=False` with zero SQL issued.
- **Determinism & Safety:** UTC-aware `UTCDateTime`, deterministic field-by-field intra-run and cross-run merges, immutable first-source attribution, `MAX_SOURCE_NAME_LENGTH=255` (raw and `.casefold()` validated), `MAX_DESCRIPTION_LENGTH=1000`, versioned `v1` UTF-8 length-prefixed SHA-256 content fingerprints, URL hash collision checks, SQLite exact-connection `BEGIN IMMEDIATE` with up to `3` lock-retry attempts, and `PRAGMA busy_timeout=5000`.

---

## Getting Started (Windows PowerShell)

### Requirements
- **Python 3.13** or newer
- **Git**
- **Ollama** (optional; required only when calling a local Ollama server)

### 1. Clone and enter the repository

```powershell
git clone https://github.com/Adi02G/fomo-labs.git
cd fomo-labs
```

### 2. Create and activate a virtual environment

```powershell
py -3.13 -m venv venv
.\venv\Scripts\Activate.ps1
```

If PowerShell blocks script activation, allow local scripts for your user account:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

### 3. Install dependencies

```powershell
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

### 4. Configure environment variables

```powershell
Copy-Item .env.example .env
```

Never commit `.env` or real credentials. `.gitignore` excludes `.env` and `.env.*` while keeping `.env.example` tracked.

| Variable | Default | Purpose |
|---|---|---|
| `APP_NAME` | `FOMO Labs` | Application display name and FastAPI title. |
| `APP_ENV` | `development` | Environment label returned by `GET /api/info`. |
| `DEBUG` | `true` | App debug flag. Currently unused: FastAPI runs with `debug=False` and SQLAlchemy with `echo=False` so errors/SQL do not leak secrets. |
| `DATA_DIR` | `./data` | Base directory for local runtime data (logs write to `<DATA_DIR>/logs/`). |
| `DATABASE_URL` | `sqlite:///./data/fomo_labs.db` | SQLAlchemy database URL (SQLite default; PostgreSQL not yet live-tested). |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama server base URL. |
| `OLLAMA_MODEL` | `gemma3:1b` | Default Ollama model name. |
| `GITHUB_TOKEN` | *(empty / unset)* | Optional GitHub personal access token (`SecretStr`, control characters rejected, never logged). Unauthenticated public search works with lower rate limits. |
| `LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `WARN`, `ERROR`, `CRITICAL`). |

Python-level operational defaults (not environment variables today): collector HTTP timeout `15.0s`, max redirects `3`, discovery deadline `60.0s` (max `300.0s`), arXiv throttle interval `3.0s`, and `OllamaProvider` timeout `30.0s`.

### 5. Set up Ollama (Optional for Local AI)

```powershell
ollama --version
ollama pull gemma3:1b
ollama list
```

FOMO Labs never downloads models automatically, automated tests do not require Ollama, and no `/api/llm/*` routes exist yet.

---

## Running the FastAPI Application

```powershell
.\venv\Scripts\uvicorn.exe fomo_labs.api.app:app --reload
```

Interactive OpenAPI docs while running:
- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`

### Implemented API Endpoints

| Method | Path | Purpose | Responses |
|---|---|---|---|
| `GET` | `/api/health` | Lightweight liveness check (no DB or external calls) | `200 {"status": "ok"}` |
| `GET` | `/api/info` | App name, environment, and version from `pyproject.toml` | `200 {"app_name": ..., "environment": ..., "version": ...}` |
| `POST` | `/api/trends/discover` | Synchronous multi-source collection, scoring, and optional persistence | `200 DiscoveryReport` (`overall_status`: `ok`, `partial`, `failed`, or `empty`), `422` validation error, `500 {"detail": "Internal server error."}` |

### Example `POST /api/trends/discover` Request (PowerShell)

```powershell
$body = @{
    sources = @(
        @{
            name = "Hacker News Top"
            source_type = "hacker_news"
            base_url = "https://hacker-news.firebaseio.com/v0/topstories.json"
            enabled = $true
        }
    )
    config = @{
        interest_keywords = @("llm", "python")
    }
    max_items_per_source = 10
    deadline_seconds = 60
    persist_results = $false
    use_stored_history = $false
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/trends/discover" -ContentType "application/json" -Body $body
```

---

## Testing and Code Quality

Run from the repository root in a normal PowerShell terminal:

```powershell
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\ruff.exe check .
.\venv\Scripts\ruff.exe format --check .
git diff --check
```

- **Latest verified run (`abc4ead`):** **`655 passed, 0 failed, 1 warning`** across 14 test modules.
- All tests run fully offline using mocks, in-memory SQLite, or `tmp_path` file-backed SQLite databases (no live network requests, no Ollama server, no writes to `data/`).
- **Windows sandbox note:** Running FastAPI `TestClient` tests inside restricted Windows sandboxes may hang because Python's `asyncio.new_event_loop()` binds an internal loopback socketpair. Run `pytest` in a standard PowerShell terminal.
- **Known test warning:** Starlette emits a non-blocking `StarletteDeprecationWarning` noting `httpx2` when running `TestClient` with `httpx`.

---

## Project Structure

```text
fomo-labs/
├── docs/
│   ├── phase-1-architecture.md      # Historical Phase 1 snapshot
│   └── phase-2-architecture.md      # Current Phase 2 technical reference
├── src/fomo_labs/
│   ├── api/
│   │   ├── app.py                   # FastAPI factory, lifespan, global 500 handler
│   │   └── routes/
│   │       ├── health.py            # GET /api/health, GET /api/info
│   │       └── trends.py            # POST /api/trends/discover
│   ├── collectors/
│   │   ├── base.py                  # Collector ABC & exception hierarchy
│   │   ├── http.py                  # SSRF, redirects, deadlines, bounded fetch
│   │   ├── rss.py                   # RSS 2.0 / Atom collector (defusedxml)
│   │   ├── hacker_news.py           # Hacker News Firebase API collector
│   │   ├── github.py                # GitHub repository search collector
│   │   ├── arxiv.py                 # arXiv Atom API collector (RequestThrottle)
│   │   └── hugging_face.py          # Hugging Face Hub models/datasets collector
│   ├── core/
│   │   ├── config.py                # Pydantic Settings (incl. optional GITHUB_TOKEN)
│   │   └── logging.py               # Rotating file logs, redaction, sanitize_for_log()
│   ├── database/
│   │   ├── base.py                  # SQLAlchemy 2.x DeclarativeBase
│   │   ├── session.py               # Engine factory, SessionLocal, get_db()
│   │   ├── models.py                # UTCDateTime, DiscoveredItem(Source), init_database()
│   │   └── repository.py            # DiscoveryRepository, merges, fingerprint v1, retries
│   ├── models/
│   │   ├── enums.py                 # ContentCategory, ContentType, SourceType
│   │   ├── schemas.py               # Source, ContentItem, SafeNameStr
│   │   └── normalization.py         # canonicalize_url, normalize_source_name, item_sort_key
│   ├── providers/
│   │   └── llm/
│   │       ├── base.py              # LLMProvider ABC, schemas, exceptions
│   │       └── ollama.py            # Local OllamaProvider adapter
│   ├── trends/
│   │   ├── schemas.py               # TrendConfig, TrendWeights, TopicCluster, TrendReport
│   │   ├── dedup.py                 # Union-Find clustering + normalization re-exports
│   │   ├── scoring.py               # Recency, corroboration, freshness, relevance
│   │   └── pipeline.py              # _COLLECTOR_SPECS, run_discovery(), DiscoveryReport
│   ├── agents/, analytics/, content/, design/, publishing/   # Planned (empty)
├── scripts/                         # Planned (empty)
├── tests/                           # 14 offline test modules (655 passing tests)
├── data/                            # Runtime DB and logs (ignored by Git)
├── .env.example
├── .gitignore
├── AGENTS.md
├── pyproject.toml
└── README.md
```

---

## Known Limitations

- **Popularity scoring is unavailable:** Collectors do not yet capture typed engagement metrics (stars, points, downloads, likes).
- **No schema migrations yet:** `init_database()` uses `Base.metadata.create_all()`; Alembic should be introduced before Phase 3 schema evolution.
- **No API authentication or rate limiting:** Intended for local/single-user development (bind to localhost).
- **PostgreSQL is mock-tested only:** Advisory-lock initialization and `SELECT ... FOR UPDATE` + savepoint paths have not yet been verified against a live PostgreSQL server.
- **SQLite single-writer model:** Uses rollback-journal mode with `BEGIN IMMEDIATE` serialization and `PRAGMA busy_timeout=5000`; heavy multi-process write throughput belongs on PostgreSQL.
- **Cooperative discovery deadlines:** DNS resolution and blocking OS calls cannot be forcibly interrupted mid-syscall.
- **DNS rebinding TOCTOU:** Hostname validation resolves IPs before HTTPX connects; full socket-level IP pinning is not implemented.
- **Import-time DB engine (`ARCH-1`):** `fomo_labs.database.session` still constructs the module-level `engine` and `./data/` directory on import.
- **Minor inconsistencies deferred:** `HuggingFaceCollector` uses `timeout_seconds=` while other collectors use `timeout=`; `Settings.debug` and `TrendConfig.corroboration_similarity_threshold` are currently unused; `Task 2.9-C` (collector parsing helper deduplication) is deferred.
- **Not yet implemented:** Reddit collector, frontend dashboard, publishing integrations, research/verification agents, content generation, visual engine, and analytics.

---

## Development Roadmap

| Phase | Description | Status |
|---|---|---|
| 1 | Foundation and architecture | Complete |
| 2 | Multi-source discovery, trend intelligence, and persistence | Complete |
| 3 | Engagement & popularity intelligence (incl. Alembic) | Planned |
| 4 | Research and fact verification | Implemented (`POST /api/research/verify`) |
| 5 | Content strategy and generation | Implemented (`POST /api/content/generate`, `POST /api/content/review`) |
| 6 | Editorial visual engine | Planned |
| 7 | Dashboard and approvals | Planned |
| 8 | Publishing and community management | Planned |
| 9 | Analytics and improvement | Planned |
| 10 | Open-source release (`LICENSE`, `CONTRIBUTING.md`) | Planned |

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

1. Read [AGENTS.md](AGENTS.md) for architecture boundaries, security rules, testing commands, and the phase-based Git workflow.
2. Follow the workflow: **Inspect → Plan → Implement → Test → Review**.
3. Run `.\venv\Scripts\python.exe -m pytest -q`, `.\venv\Scripts\ruff.exe check .`, `.\venv\Scripts\ruff.exe format --check .`, and `git diff --check` before proposing commits.
4. Never commit `.env`, credentials, virtual environments, generated databases, logs, caches, or temporary review artifacts.

## License

The project license has not yet been finalized. A license (and standalone `CONTRIBUTING.md`) will be added in Phase 10 before the first public release.

---

**FOMO Labs — Discover trends. Understand ideas. Create better content.**
