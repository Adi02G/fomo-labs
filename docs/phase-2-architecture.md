# Phase 2 Architecture Reference

This document describes the **implemented** Phase 2 discovery, trend intelligence, and persistence architecture in `src/fomo_labs/` on branch `phase-2-discovery` (`v0.1.0`, commit `abc4ead`).

For setup and quick-start commands, see [README.md](../README.md). For the original Phase 1 foundation snapshot, see [docs/phase-1-architecture.md](phase-1-architecture.md).

---

## 1. End-to-End Discovery Architecture & Data Flow

FOMO Labs runs as a modular monolith with synchronous request execution in FastAPI's worker threadpool. Every discovery request passes through a deterministic, fail-isolated pipeline:

```mermaid
sequenceDiagram
    participant Client
    participant API as "POST /api/trends/discover"
    participant Repo as "DiscoveryRepository"
    participant Pipe as "run_discovery()"
    participant Col as "Collectors (sequential)"
    participant HTTP as "collectors.http"
    participant Score as "score_trends()"
    participant DB as "SQLite / PostgreSQL"

    Client->>API: TrendDiscoveryRequest JSON
    Note over API: Strict Pydantic validation (422 on bad input or unsupported SourceType)
    alt persist_results or use_stored_history is true
        API->>Repo: Lazy init_database() + SessionLocal()
    end
    API->>Pipe: run_discovery(...)
    opt seen_history is null AND use_stored_history is true
        Pipe->>Repo: get_recent_seen_history(limit=500)
        Repo->>DB: SELECT discovered_items (releases own snapshot)
        DB-->>Repo: Rows
        Repo-->>Pipe: Detached ContentItem list
    end
    loop For each Source within DiscoveryDeadline
        Pipe->>Col: collector.collect(source)
        Col->>HTTP: fetch_bounded_bytes/response(...)
        HTTP-->>Col: Validated bounded payload
        Col-->>Pipe: list[ContentItem] (or CollectorDeadlineExceededError with partial_items)
    end
    Pipe->>Score: score_trends(combined_items, config, reference_time, effective_seen_history)
    Score-->>Pipe: Deterministic TrendReport
    opt persist_results is true
        Pipe->>Repo: record_discoveries(persistence_records)
        alt Non-empty records
            Repo->>DB: BEGIN IMMEDIATE (SQLite) / FOR UPDATE + savepoints (PostgreSQL)
            DB-->>Repo: Commit
        else Empty records
            Note over Repo: Zero DB I/O; returns persisted=False
        end
        Repo-->>Pipe: PersistenceSummary
    end
    Pipe-->>API: DiscoveryReport
    API-->>Client: HTTP 200 JSON (or generic HTTP 500 on unexpected/DB error)
```

---

## 2. Module Dependency Boundaries

Task 2.9-B extracted pure normalization helpers into `fomo_labs.models.normalization` so the package graph is a strictly acyclic DAG with zero deferred imports between `database/` and `trends/`.

```mermaid
flowchart TD
    api_app["api.app"] --> api_health["api.routes.health"]
    api_app --> api_trends["api.routes.trends"]
    api_trends --> pipeline["trends.pipeline"]
    api_trends --> db["database"]
    api_trends --> collectors["collectors"]
    api_trends --> models["models"]

    pipeline --> collectors
    pipeline --> db_repo["database.repository"]
    pipeline --> scoring["trends.scoring"]
    pipeline --> t_schemas["trends.schemas"]
    pipeline --> core["core (config, logging)"]

    scoring --> dedup["trends.dedup"]
    scoring --> t_schemas
    dedup --> norm["models.normalization"]
    dedup --> t_schemas

    db_repo --> norm
    db_repo --> db_models["database.models"]
    db_models --> db_base["database.base"]
    db_models --> db_session["database.session"]
    db_session --> core

    norm --> m_schemas["models.schemas"]
    m_schemas --> m_enums["models.enums"]

    collectors --> c_http["collectors.http"]
    collectors --> c_base["collectors.base"]
    collectors --> core
    collectors --> models

    llm["providers.llm.ollama"] --> llm_base["providers.llm.base"]
    llm --> core
```

Key boundary rules:
- `fomo_labs.models` (`enums.py`, `schemas.py`, `normalization.py`) has **zero** imports from `database`, `collectors`, `trends`, `providers`, or `api`.
- `fomo_labs.database` imports `fomo_labs.models` and `fomo_labs.core` only — **never** `fomo_labs.trends`.
- `fomo_labs.collectors.base` and `fomo_labs.providers.llm.base` have zero HTTP/SDK imports.
- `fomo_labs.api.routes` stays thin and delegates orchestration to `fomo_labs.trends.pipeline`.

---

## 3. Collector Architecture & Registration

### Interface & Exception Hierarchy (`src/fomo_labs/collectors/base.py`)
- Abstract interface: `Collector.collect(self, source: Source) -> list[ContentItem]`.
- Exception hierarchy:
  - `CollectorError`
    - `CollectorValidationError` (invalid URL, config, query, or source type)
    - `CollectorConnectionError` (DNS/socket/TLS failure)
    - `CollectorTimeoutError`
      - `CollectorDeadlineExceededError` (carries immutable `partial_items: tuple[ContentItem, ...]`)
    - `CollectorFetchError` (HTTP error, redirect/size/Content-Type violation)
      - `CollectorRateLimitError` (validated optional `retry_after_seconds` and UTC `reset_at`)
    - `CollectorParseError` (malformed JSON/XML or unsafe XML construct)

### Single Collector Registry (`src/fomo_labs/trends/pipeline.py`)
- `_COLLECTOR_SPECS` maps each `SourceType` to a frozen `_CollectorSpec(factory, default_max_items)`.
- `SUPPORTED_SOURCE_TYPES` is derived directly as `frozenset(_COLLECTOR_SPECS)`.
- `_effective_source_cap()` and `default_collectors()` both read from `_COLLECTOR_SPECS`, preserving dict insertion order (`RSS`, `HACKER_NEWS`, `GITHUB`, `ARXIV`, `HUGGING_FACE`).

### Implemented Collectors

| Collector | Module | Allowed Origin / Path | Default Cap | Max Body | Content-Type | Special Controls |
|---|---|---|---|---|---|---|
| `RSSCollector` | `collectors/rss.py` | Public HTTP/HTTPS URLs | `50` | `5 MiB` | Allows missing | `defusedxml` (`forbid_dtd`, `forbid_entities`, `forbid_external`); cross-host public redirects validated per hop. |
| `HackerNewsCollector` | `collectors/hacker_news.py` | `https://hacker-news.firebaseio.com` + `/v0/{top,new,best,show,ask,job}stories.json` and `/v0/item/<id>.json` | `30` | `1 MiB` | Allows missing | Origin/path pinned; strict JSON (rejects `NaN`/`Infinity`); duplicate ID dedup; `DEFAULT_MAX_CONSECUTIVE_ITEM_ERRORS=5`; HN discussion URL fallback for invalid external story URLs. |
| `GitHubCollector` | `collectors/github.py` | `https://api.github.com/search/repositories` | `30` | `2 MiB` | Strict `application/json` | Origin/path pinned; strict UTF-8 query parsing; `MAX_QUERY_LENGTH=256`, `MAX_PER_PAGE=30`, `DEFAULT_MAX_PAGES=1`, `HARD_MAX_PAGES=3`, `HARD_MAX_PAGE_NUMBER=3`, `GITHUB_SEARCH_MAX_RESULTS=1000`; optional `GITHUB_TOKEN` (`SecretStr`); `Retry-After` (delta-seconds and HTTP-date) + `X-RateLimit-*` handling. |
| `ArxivCollector` | `collectors/arxiv.py` | `https://export.arxiv.org/api/query` | `25` | `2 MiB` | Strict XML (`allow_xml_suffix=True`) | Origin/path pinned; `HARD_MAX_RESULTS=50`, `MAX_START_OFFSET=1000`, `MAX_QUERY_PARAM_LENGTH=256`; process-wide FIFO exclusive `RequestThrottle` (`DEFAULT_MIN_REQUEST_INTERVAL_SECONDS=3.0`) enforced around initial request and every redirect hop. |
| `HuggingFaceCollector` | `collectors/hugging_face.py` | `https://huggingface.co/api/models` & `/api/datasets` | `25` | `2 MiB` | Strict `application/json` | Origin/path pinned; `HARD_MAX_LIMIT=50`, `MAX_QUERY_PARAM_LENGTH=128`; single-segment and `owner/name` repo IDs capped at `96` chars; case-sensitive `.git` suffix rejection; `createdAt` primary / `lastModified` fallback; `Retry-After` header support. |

---

## 4. Shared HTTP Security Model (`src/fomo_labs/collectors/http.py`)

- **Defaults:** `DEFAULT_TIMEOUT_SECONDS = 15.0`, `DEFAULT_MAX_REDIRECTS = 3`, `DEFAULT_USER_AGENT = "FOMO-Labs/0.1 (+https://github.com/Adi02G/fomo-labs)"`.
- **URL validation:** Allows `http` and `https` only; rejects raw ASCII control characters before whitespace normalization (`validate_external_http_url()`), embedded credentials, missing hostnames, and invalid ports.
- **SSRF protections:** Resolves hostnames via injectable `resolver` and rejects loopback, private, link-local, multicast, reserved, and unspecified IP addresses.
- **Redirect validation:** Disables automatic HTTPX redirect following (`follow_redirects=False`); validates every redirect target hop against SSRF rules and optional `redirect_url_policy` (cross-host allowed for RSS only; origin/path pinned for official APIs).
- **Content-Type & bounded reads:** Streams responses with hard byte limits regardless of HTTP status (so 403/429 headers remain accessible while oversized error bodies cannot exhaust memory). Enforces strict Content-Type matching for GitHub, arXiv, and Hugging Face; keeps `allow_missing_content_type=True` for RSS and Hacker News compatibility.
- **Cooperative discovery deadline:** `DiscoveryDeadline` stored in a `ContextVar`, reset reliably in `finally:`. Each HTTP hop clamps timeout to `min(timeout, remaining)`. Checks deadline pre-request, pre-hop, post-headers, and between streamed chunks. On `httpx.TimeoutException`, raises `CollectorDeadlineExceededError` **only** when `deadline.remaining() <= 0.0` (any positive remaining time raises ordinary `CollectorTimeoutError`).
- **Log injection defense:** All **38** source-name logger call sites across all 5 collectors, plus `http.py` and `pipeline.py`, pass `source.name` through `sanitize_for_log()`. URLs pass through `sanitize_url_for_log()`.

---

## 5. Normalization, Deduplication & Clustering

### Shared Normalization (`src/fomo_labs/models/normalization.py`)
Re-exported verbatim by `fomo_labs.trends.dedup` (and therefore `fomo_labs.trends`):
- `normalize_source_name()`: `strip().casefold()`.
- `canonicalize_url()`: rejects non-strings, raw ASCII control chars, invalid schemes, credentials, and malformed URLs; lowercases scheme/host; strips default ports, fragments, non-root trailing slashes, and tracking query parameters (`fbclid`, `gclid`, `igshid`, `mc_cid`, `mc_eid`, `ref`, `utm_*`); sorts remaining parameters; normalizes valid arXiv `/abs/<id>(vN)?` URLs to `https://arxiv.org/abs/<base>`.
- `item_sort_key()`: complete 12-field ascending key guaranteeing permutation-invariant deterministic ordering (`has_pub`, `has_desc`, `pub_utc`, `disc_utc`, `norm_source`, `source_name`, `title`, `description`, `source_url`, `category`, `content_type`, `id`).

### Related-Story Clustering (`src/fomo_labs/trends/dedup.py`)
- Exact canonical URL duplicates collapse first using `item_sort_key()`.
- Unique URL groups cluster via **Union-Find** single-linkage connected components whenever normalized title-token Jaccard similarity `>= cluster_similarity_threshold` (default `0.50`) and shared token count `>= min_shared_tokens` (default `2`).
- Every `TopicCluster` preserves `canonical_item`, `canonical_url`, `duplicate_items`, `related_items`, `original_urls`, `source_names`, `duplicate_count`, and `member_count`.

---

## 6. Trend Intelligence Scoring (`src/fomo_labs/trends/scoring.py`)

Canonical representation is separated from cluster-level scoring so an older canonical representative never hides a recent related story.

Default `TrendWeights` (renormalized over available signals; `total_score` scaled `0.0–100.0`):

| Signal | Default Weight | Availability | Formula / Rule |
|---|---|---|---|
| **Recency** | `0.30` | When any member has valid `published_at` within future skew | Latest valid `published_at` across all members; `2 ** (-age_hours / recency_half_life_hours)` (defaults: `24h` half-life, `168h` max age, `24h` max future skew clamp). |
| **Popularity** | `0.20` | **Always unavailable** | `score=None`, `effective_weight=0.0` until collectors expose typed engagement metrics (Phase 3). |
| **Corroboration** | `0.20` | When batch has `>= 2` distinct configured source names | `min(other_sources / (corroboration_saturation_sources - 1), 1.0)` (default saturation `3`). Counts distinct normalized **configured source names**, not verified independent publishers. |
| **Freshness** | `0.15` | When `seen_history` is not `None` | Continuous piecewise-linear decay above `freshness_similarity_threshold` (default `0.55`, strictly in `(0, 1)`), evaluated against **every** cluster member (least-fresh wins; exact canonical URL match yields `0.0`). |
| **Relevance** | `0.15` | When keywords or categories configured | Best member match score using boundary-safe cached regexes (`lru_cache(maxsize=512)`). Keyword limits: `MAX_KEYWORDS=50`, `MAX_KEYWORD_LENGTH=64`. `excluded_keywords` suppresses matching member. |

---

## 7. Persistence Schema, Fingerprinting & Concurrency

### Schema (`src/fomo_labs/database/models.py`)
- **`UTCDateTime` (`TypeDecorator`):** Stores timezone-aware UTC values (`DateTime(timezone=True)`), rejects naive datetimes on bind (`ValueError` wrapped as SQLAlchemy `StatementError`), and restores `tzinfo=UTC` on load.
- **`discovered_items` (`DiscoveredItem`):**
  - `id` (PK), `canonical_url_hash` (`String(64)`, `UNIQUE`, indexed SHA-256 of UTF-8 `canonical_url`), `canonical_url` (`Text`), `original_url` (`Text`, immutable), `title` (`Text`), `description` (`Text`, nullable, max `1000` chars), `first_source_name` (`String(255)`, immutable), `first_source_type` (`String(64)`, immutable), `category` (`String(64)`), `content_type` (`String(64)`), `published_at` (`UTCDateTime`, nullable, indexed), `first_seen_at` (`UTCDateTime`, immutable, indexed), `last_seen_at` (`UTCDateTime`, monotonic max, indexed), `discovery_count` (`Integer`, `CHECK >= 1`), `content_fingerprint` (`String(64)`, nullable, indexed), `created_at` (`UTCDateTime`, immutable), `updated_at` (`UTCDateTime`).
- **`discovered_item_sources` (`DiscoveredItemSource`):**
  - `id` (PK), `item_id` (`FK -> discovered_items.id ON DELETE CASCADE`, indexed), `source_name` (`String(255)`), `normalized_source_name` (`String(255)`), `source_type` (`String(64)`), `original_url_hash` (`String(64)`), `original_url` (`Text`), `first_seen_at` (`UTCDateTime`, immutable), `last_seen_at` (`UTCDateTime`, monotonic max), `discovery_count` (`Integer`, `CHECK >= 1`).
  - Unique constraint `uq_item_source_url` on `(item_id, normalized_source_name, original_url_hash)`.
  - Index `ix_item_sources_norm_name_last_seen` on `(normalized_source_name, last_seen_at)`.
- **Source-name length guard:** Both raw `source_name` and Unicode `.casefold()`-normalized `norm_source` are validated against `MAX_SOURCE_NAME_LENGTH = 255` before opening any transaction.

### Deterministic Merges, Fingerprinting & Collision Defense (`src/fomo_labs/database/repository.py`)
- **Intra-run merge:** Groups by `canonical_url_hash`, orders by `(item_sort_key, source_type.value, original_url)`, anchors immutable identity on `ordered[0]`, and folds every duplicate field-by-field for best `title`, longest `description` (capped at `1000` chars), earliest `published_at`, non-`other` `category`, and highest-specificity `content_type` (`other < article < discussion < news < product < video < model < dataset < repository < research_paper`).
- **Cross-run merge:** Never overwrites immutable attribution (`first_source_name`, `first_source_type`, `original_url`, `first_seen_at`, `created_at`); never wipes `description` with `None`; allows same-source `description` updates only when `len >= len(existing)`; allows same-source `title` edits; keeps earliest valid `published_at`; upgrades `category` (`other` → non-`other`) and `content_type` (rank order) only.
- **Content fingerprint (`v1`):** Truncate stripped `description` to `1000` chars → `NFKC` normalize → collapse Unicode whitespace → `.casefold()` → SHA-256 of UTF-8 length-prefixed payload `v1\0<title_bytes_len>:<norm_title>\0<desc_bytes_len>:<norm_desc>`. Recomputing from stored DB columns always yields the exact stored digest.
- **Collision defense:** `discovered_items` verifies `existing.canonical_url == candidate.canonical_url` (allowing tracking-param `original_url` variants); `discovered_item_sources` verifies `existing_sighting.original_url == sighting.original_url`.
- **Counting invariants (`PersistenceSummary`):** `new_item_count + seen_item_count + updated_item_count == unique_item_count`. Timestamp-only changes and new source sightings do not flip an item from `seen` to `updated`. `discovery_count` increments once per run at both item and unique-sighting levels.
- **Empty batch (`record_discoveries([])`):** Returns `PersistenceSummary(persisted=False, ...)` immediately with zero calls to `session.connection()` and zero SQL emitted.

### Initialization, Transactions & Concurrency
- **`init_database(bind=None)`:** Lazy, thread-safe (`_INIT_LOCK` + `_INITIALIZED_ENGINES: WeakSet[Engine]`), creates only `[DiscoveredItem.__table__, DiscoveredItemSource.__table__]`, caches only on success, resolves `db_session.engine` dynamically when `bind is None`.
  - SQLite: `BEGIN IMMEDIATE` + bounded retries (`3` attempts) + `inspect().has_table()` check on `"already exists"`.
  - PostgreSQL: `SELECT pg_advisory_xact_lock(...)` inside a transaction *(mock-tested only)*.
- **SQLite writes:** `PRAGMA foreign_keys=ON` and `PRAGMA busy_timeout=5000` set on connect (`session.py`). Non-empty `record_discoveries()` enforces the idle-session contract (rejects active transactions or `new`/`dirty`/`deleted` state without disturbing caller work), executes `BEGIN IMMEDIATE` as the sole `BEGIN` on the exact enlisted `self._session.connection()`, retries transient SQLite lock errors up to `3` attempts (`0.02s`, `0.05s` backoff), and rolls back cleanly on any failure.
- **PostgreSQL writes:** Orders `SELECT ... FOR UPDATE` by sorted hash/key to prevent deadlocks; wraps inserts in `begin_nested()` savepoints; uses `.one_or_none()` and re-raises the original `IntegrityError` when no conflicting row exists so non-unique constraint errors are never masked as `NoResultFound` *(mock-tested only)*.
- **Read path (`get_recent_seen_history`):** Validates `1 <= limit <= 500`, returns detached `ContentItem` objects, and rolls back on exit **only** if it opened the transaction so sequential read → score → write succeeds on one session.

---

## 8. API Integration & Error Handling (`src/fomo_labs/api/routes/trends.py`)

- **`POST /api/trends/discover`** is a synchronous `def` executed in FastAPI's worker threadpool.
- **Strict request validation (`TrendDiscoveryRequest`, `extra="forbid"`):**
  - `sources`: `1..10` entries; unsupported `SourceType` values return **HTTP `422`** (even when `enabled=false`).
  - Strict `BeforeValidator` guards reject booleans/floats/strings for integers, non-finite/out-of-range deadlines (`0 < deadline_seconds <= 300.0`), and non-booleans for `persist_results` / `use_stored_history`.
  - `max_items_per_source`: `1..50` (default `30`); `max_total_items`: `1..500` (default `500`); `seen_history`: optional, max `500`.
- **Zero DB touch by default:** `_default_repository_context()` is invoked **only** when `persist_results=True` or `use_stored_history=True`.
- **Precedence:** Caller `seen_history` (including explicit `[]`) overrides `use_stored_history=True`.
- **Partial timeout results:** Valid `partial_items` from `CollectorDeadlineExceededError` enter `score_trends()` and persist when `persist_results=True`.
- **Error mapping:**
  - Invalid request payload / unsupported `source_type` → HTTP `422`.
  - Collector failures → isolated per source (`source_outcomes`), sanitized codes (`rate_limited`, `validation_error`, `timeout`, `connection_error`, `fetch_error`, `parse_error`, `collector_error`), HTTP `200` (`overall_status="partial"` or `"failed"`).
  - Unhandled / `PersistenceError` → logged server-side by `api/app.py`, returns HTTP `500 {"detail": "Internal server error."}`.

---

## 9. LLM Provider Abstraction (`src/fomo_labs/providers/llm/`)

Unchanged from Phase 1 aside from hardened `OllamaProvider` timeout validation (Task 2.8-H: rejects `bool`, `NaN`, `inf`, `-inf`, `<= 0`, and `OverflowError`). No HTTP routes expose LLM execution yet. See [docs/phase-1-architecture.md](phase-1-architecture.md#6-llm-provider-abstraction-srcfomo_labsprovidersllm) for full details.

---

## 10. Current Limitations & Deferred Improvements

1. **Popularity/engagement intelligence (Phase 3):** Collectors do not yet emit typed engagement metrics (`stars`, `points`, `downloads`, `likes`), no time-series snapshot table exists, and `_score_popularity()` always reports unavailable.
2. **Schema migrations (Phase 3):** `create_all()` cannot evolve existing tables; introduce **Alembic** before changing production schemas.
3. **Live PostgreSQL verification:** Advisory-lock initialization and `SELECT ... FOR UPDATE` + savepoint recovery are verified via unit mocks only.
4. **API security:** No authentication or rate limiting yet (`POST /api/trends/discover` should stay localhost-only until added).
5. **SQLite concurrency:** Single-writer rollback-journal mode; WAL mode is intentionally deferred.
6. **Cooperative deadlines & DNS rebinding:** Blocking DNS resolution cannot be interrupted mid-call, and IP validation occurs before HTTPX opens the socket (no socket-level IP pinning).
7. **Deferred cleanups:** Full `ARCH-1` lazy engine refactor (`session.engine` is created on import), `Task 2.9-C` (collector parsing helper deduplication), `HuggingFaceCollector(timeout_seconds=...)` vs `timeout=` naming inconsistency, unused `Settings.debug`, and unused `TrendConfig.corroboration_similarity_threshold`.
8. **Not yet implemented:** Reddit collector, frontend dashboard, publishing integrations, research/verification, content generation, visuals, and analytics.
