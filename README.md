# TrendPulse AI

**Open-source, local-first AI-powered social media management and content intelligence platform.**

TrendPulse AI aims to help creators, developers, founders, professionals, and businesses discover emerging trends, research topics, create high-quality content, manage social media workflows, and understand content performance.

The goal is to build a free-to-use, extensible platform that can run locally or be self-hosted, without requiring a paid AI API for its core local workflows.

> **Project status:** Early development — Phase 1 (Foundation and Architecture).

Some features described below are planned and are not yet implemented.

---

## Vision

Build an intelligent social media workspace that combines:

- Trend discovery and monitoring.
- Research and fact verification.
- AI-assisted content creation.
- Editorial-quality visual generation.
- Social media planning and management.
- Community interaction assistance.
- Performance analytics.

TrendPulse AI should provide useful automation while keeping users in control of their content and publishing decisions.

## Planned Features

### 1. Multi-source Trend Discovery
- Discover technology news, AI breakthroughs, research papers, GitHub repositories, product launches, developer tools, and startup updates.
- Support sources such as GitHub, Hugging Face, arXiv, Reddit, Hacker News, RSS feeds, and public technology blogs.
- Deduplicate related stories from multiple sources.
- Track source links and publication dates.

### 2. Trend Intelligence
- Evaluate freshness, popularity, growth, relevance, and source corroboration.
- Identify emerging topics and recurring discussions.
- Generate daily trend reports and weekly summaries.
- Allow users to customize their interests.

### 3. Research and Fact Verification
- Research selected topics using available sources.
- Extract important claims and supporting evidence.
- Preserve original source links.
- Identify unsupported claims and uncertainty.
- Reduce fabricated information in generated content.

### 4. AI Content Creation
- Generate LinkedIn posts, X threads, captions, newsletters, and other formats.
- Support different writing styles and audience types.
- Maintain reusable brand voice profiles.
- Repurpose content across platforms.
- Provide editing and approval workflows.

### 5. Editorial Visual Engine
- Create professional social media graphics and carousel slides.
- Support reusable design templates.
- Generate layouts using HTML, CSS, SVG, and image-processing tools.
- Prioritize typography, readability, consistency, and source attribution.

### 6. Social Media Management
- Manage content calendars and drafts.
- Support platform integrations where officially permitted.
- Assist with comments, replies, and message classification.
- Require user approval by default before publishing.

### 7. Analytics and Improvement
- Track available reach, impressions, engagement, and other platform metrics.
- Compare content performance.
- Identify successful topics and formats.
- Recommend improvements based on available data.

---

## Technology Stack

| Area | Planned technology |
|---|---|
| Programming language | Python |
| Backend API | FastAPI |
| Data validation | Pydantic |
| Database | SQLite initially, PostgreSQL later |
| ORM | SQLAlchemy |
| Local AI | Ollama |
| AI integration | Provider abstraction |
| Frontend | React + TypeScript |
| Testing | Pytest |
| Code quality | Ruff |
| Configuration | Pydantic Settings |

The stack may evolve as the project develops.

## Architecture

TrendPulse AI follows a modular monolith architecture.

```text
TrendPulse AI
│
├── API Layer
│   └── FastAPI routes
│
├── Core
│   ├── Configuration
│   ├── Logging
│   └── Shared utilities
│
├── Database
│   ├── Connections
│   ├── Models
│   └── Repositories
│
├── Providers
│   └── LLM integrations
│
├── Collectors
│   └── External data sources
│
├── Agents
│   ├── Research
│   ├── Trend analysis
│   └── Content intelligence
│
├── Content
│   ├── Strategy
│   ├── Generation
│   └── Quality checks
│
├── Design
│   └── Visual generation
│
├── Publishing
│   └── Platform integrations
│
└── Analytics
    └── Performance analysis
```

## Project Structure

```text
TrendPulse-AI/
│
├── src/
│   └── trendpulse/
│       ├── api/
│       │   └── routes/
│       ├── core/
│       ├── models/
│       ├── database/
│       ├── providers/
│       │   └── llm/
│       ├── collectors/
│       ├── agents/
│       ├── content/
│       ├── design/
│       ├── publishing/
│       └── analytics/
│
├── tests/
├── scripts/
├── data/
├── docs/
│
├── .env.example
├── .gitignore
├── AGENTS.md
├── pyproject.toml
└── README.md
```

## Getting Started

### Requirements

- Python 3.13 or compatible supported Python version.
- Git.
- Ollama for local AI functionality.
- An AI model supported by your available hardware.

### 1. Clone the repository

```bash
git clone <repository-url>
cd TrendPulse-AI
```

### 2. Create a virtual environment

```powershell
py -3.13 -m venv venv
```

### 3. Activate the environment

```powershell
.\venv\Scripts\Activate.ps1
```

### 4. Install dependencies

```powershell
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

### 5. Configure environment variables

Copy `.env.example` to `.env` and update the settings when required.

### 6. Run tests

```powershell
pytest -v
```

Further application startup instructions will be added when the API implementation is ready.

## Development Roadmap

| Phase | Description | Status |
|---|---|---|
| 1 | Foundation and architecture | In progress |
| 2 | Multi-source discovery | Planned |
| 3 | Trend intelligence | Planned |
| 4 | Research and fact verification | Planned |
| 5 | Content strategy and generation | Planned |
| 6 | Editorial visual engine | Planned |
| 7 | Dashboard and approvals | Planned |
| 8 | Publishing and community management | Planned |
| 9 | Analytics and improvement | Planned |
| 10 | Open-source release | Planned |

## Project Principles

1. **Open source:** Build a transparent and extensible project.
2. **Free core functionality:** Support local and self-hosted usage without mandatory paid AI services.
3. **Privacy first:** Keep credentials and local data under user control.
4. **Provider independence:** Avoid locking the project to a single AI provider.
5. **Human control:** Keep publishing approval with the user by default.
6. **Evidence-based content:** Preserve source references and avoid fabricated claims.
7. **Modular architecture:** Keep components independently testable and replaceable.
8. **Responsible integrations:** Respect external platforms' API policies, permissions, rate limits, and terms.

External platforms may impose their own access restrictions, quotas, or fees.

## Contributing

Contributions, bug reports, feature requests, documentation improvements, and testing are welcome.

Before contributing:

- Read `AGENTS.md`.
- Follow the existing architecture.
- Add tests for new functionality.
- Run the test suite before submitting changes.
- Document new dependencies and configuration requirements.

## License

The project license has not yet been finalized. A license will be added before the first public release.

---

**TrendPulse AI — Discover trends. Understand ideas. Create better content.**