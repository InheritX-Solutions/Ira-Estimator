# Estimator

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-psycopg3-4169E1?logo=postgresql&logoColor=white)
![Google Chat](https://img.shields.io/badge/Google%20Chat-Bot%20%26%20Drive-4285F4?logo=google&logoColor=white)
![OpenPyXL](https://img.shields.io/badge/OpenPyXL-3.1+-217346)
![python-docx](https://img.shields.io/badge/python--docx-1.x-2B579A)

An AI-assisted software estimation bot for **Google Chat** and **FastAPI** that turns project requirements into realistic, calibrated human-effort estimates across Excel estimate sheets, Ballpark Word/Google Docs, and free-form requirements.

---

## Business Objective

Standardize and accelerate pre-sales and engineering effort estimation across the organization by:
- Applying **one unified set of company estimation standards** (`config/sheet_standards.json`) regardless of whether requirements arrive as chat text, PDF, Word, Google Docs, or Excel templates.
- Eliminating manual boilerplate work on Excel estimate sheets and Ballpark Word documents while **preserving existing client formatting, formulas, and human-entered hours**.
- Delivering consistent, auditable estimates with cost controls, idempotent job processing, and expiring download links directly in Google Chat.

---

## Estimation Workflow

```mermaid
flowchart LR
    A["Chat / HTTP Input"] --> B{"Input Type"}
    B -->|"Excel (.xlsx / GSheet)"| C["sheet_layout.py (No AI)"]
    B -->|"Ballpark (.docx / GDoc)"| D["ballpark_layout.py + feature_list"]
    B -->|"Text / PDF / MD / CSV"| E["analyzer.feature_list (AI)"]
    C --> F["engine.estimate_project (AI + Calibration)"]
    D --> F
    E --> F
    F --> G["standards.py (Design/PM/QA % + AI Productivity)"]
    G -->|"Excel / Ballpark"| H["sheet_estimator.py / ballpark_estimator.py"]
    G -->|"Text / PDF / MD / CSV"| J["Chat Card / JSON Response"]
    H --> I["Chat Card + Shareable Download Link"]
```

### Supported Inputs & Outputs

| Input | Behavior | Output |
|---|---|---|
| **Excel Estimate Sheet** (`.xlsx`, Google Sheets link) | Parses modules, sub-items, technology columns, supporting rows, and formulas (`sheet_layout.py`). Preserves existing hours unless `recalculate` is requested. | Chat card + completed `.xlsx` download link |
| **Ballpark Document** (`.docx`, Google Docs link with `Efforts` section) | Extracts requirements and specified technologies (`ballpark_layout.py`), fills missing slots (`ballpark_estimator.py`) with `±5%` ranges (`<15 hrs` single value), and preserves styles/bullets. | Chat card + completed `.docx` download link |
| **Free-Form Requirements** (Chat text, `.pdf`, `.md`, `.txt`, `.csv`, plain `.docx` / Google Doc) | Extracts a structured feature list (`analyzer.py`) and estimates modules and supporting effort. | Chat card (or JSON from `/estimate`) |

---

## Technology Stack

| Layer | Technology |
|---|---|
| **API & Async Runtime** | Python 3.12, FastAPI, Uvicorn |
| **Database & Job Queue** | PostgreSQL, SQLAlchemy 2.0, `psycopg` (durable `SKIP LOCKED` job queue) |
| **AI Providers** | Provider-neutral HTTP client (`httpx`) supporting OpenRouter / OpenAI-compatible, Anthropic, and Gemini APIs |
| **Document Processing** | `openpyxl` (`.xlsx` + formula evaluation), `python-docx` (`.docx` XML run preservation), `pypdf` (`.pdf`) |
| **Google Workspace** | `google-auth`, `google-api-python-client` (Google Chat v1, Google Drive v3 with `supportsAllDrives=True`) |
| **Quality & Testing** | `pytest`, `ruff` |

---

## Company Standards & Calibration

- **Scope-First Sizing (`engine.py`):** Structured JSON output requires `{screens, operations, entities, integrations, rules, complexity}` before assigning human hours per technology, plus `project_setup`, `database_design`, and `deployment`.
- **Supporting Percentages (`config/sheet_standards.json`, `standards.py`):** **Design 10%**, **Project Management 10%**, and **QA 15%** of `development + project_setup + database_design` (floored).
- **Optional AI Productivity Model (`ai-prod-v1`):** Off by default (`AI_PRODUCTIVITY_ENABLED`); when enabled, applied at most once to newly estimated development hours.
- **Calibration (`sheet_calibration.py`):** Uses `calibration/examples.json` for role-based company norms (`mobile`, `web`, `backend`, `other`) and comparable past module examples.

---

## Practical Usage Examples

### Google Chat
- **Estimate a Ballpark Google Doc:**
  > `@Estimator_V2 https://docs.google.com/document/d/<doc-id>/edit`
- **Recalculate all pre-filled hours in an attached `.xlsx` or `.docx`:**
  > `@Estimator_V2 recalculate` *(with file attached or linked)*
- **Combine a Ballpark `.docx` with extra context (e.g., `.pdf` or `.md`):**
  Attach both files in the same Chat message; the `.pdf`/`.md` text is appended as additional requirements context.

### Direct HTTP API (when `API_KEY` is set)
```bash
# Estimate plain text requirements
curl -X POST "http://127.0.0.1:8001/estimate" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -d '{"requirements": "Web portal with login, dashboard, and Stripe billing in React and Node.js."}'

# Upload and fill a Ballpark .docx or Excel .xlsx (add ?recalculate=true to overwrite existing hours)
curl -X POST "http://127.0.0.1:8001/estimate/upload?recalculate=true" \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@path/to/ballpark.docx" \
  -o completed.docx
```

---

## Reliability & Security

- **Durable Jobs & Idempotency:** Chat events are persisted in PostgreSQL before returning `200 OK`; worker leases recover interrupted jobs without duplicate AI calls or duplicate cards.
- **Cost & Rate Limits:** Per-workbook `AICostBudget` reservation, 1-hour in-memory caching, and daily per-user/global limits (`usage_counters`).
- **Shareable Download Links:** 256-bit random tokens (`downloads.py`) open the completed file directly from the Chat card without signing in and can be shared. Only SHA-256 hashes are stored, tokens are redacted from logs, and expired files are purged hourly after `DOWNLOAD_LINK_EXPIRY_DAYS` (default `7`) while estimation history is preserved.
- **Hardened Surface:** `/chat` verifies Google's bearer token and allowlists; `/estimate` and `/estimate/upload` return `404` unless `API_KEY` is configured; `/docs` is disabled in production; Office files are checked for zip bombs.

---

## Setup, Google Chat & Calibration

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env

# Back up, then apply migrations in order (startup refuses an older schema; rollback scripts in migrations/rollback/)
pg_dump -Fc -f backups/estimator.dump estimator
for f in migrations/00*.sql; do psql -v ON_ERROR_STOP=1 -d estimator -f "$f"; done

# Optional: rebuild calibration examples from local human-filled sheets
.venv/bin/python scripts/calibration.py build calibration/human_sheets/*.xlsx

# Start server (port 8001)
.venv/bin/python run.py
```

### Docker Deployment

`docker-compose.yml` runs PostgreSQL (`db`) and Ira (`ira`) with `restart: unless-stopped`, overriding `DB_HOST=db` so the **same `.env`** using `DB_*` works both locally and in Docker:

```bash
# 1. Ensure .env uses DB_HOST=127.0.0.1, DB_PORT=5432, DB_NAME, DB_USER, DB_PASSWORD (not DATABASE_URL)
# 2. Copy credentials/ (chmod 600) and calibration/examples.json onto the server
# 3. Build and start (migrations 001-007 run automatically on a fresh DB volume)
APP_UID=$(id -u) APP_GID=$(id -g) docker compose up -d --build
```

For **future migrations** (`008+`) on an existing database volume:
```bash
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" < migrations/008_example.sql
```

- **Google Chat & Drive:** Configure `GOOGLE_CHAT_AUDIENCE` or `GOOGLE_CHAT_PROJECT_NUMBER` and `GOOGLE_APPLICATION_CREDENTIALS` (file mode `600`). The bot uses `chat.bot` for Chat and `drive.readonly` (`supportsAllDrives=True`) for Google Docs/Sheets links, which must be shared with the service account `client_email`.
- **Public URL:** Set `PUBLIC_BASE_URL` to your HTTPS address (ngrok for local development, or your permanent server URL in production) to enable download links.

```bash
# Offline tests (no AI requests)
PYTHONPATH=src .venv/bin/python -m pytest

# Lint
.venv/bin/ruff check src tests scripts

# PostgreSQL integration tests (isolated disposable database)
TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost/estimator_test \
    PYTHONPATH=src .venv/bin/python -m pytest tests/test_database.py

# Calibration evaluation (dry run; add --live --max-cost 1.00 for paid run)
.venv/bin/python scripts/calibration.py evaluate calibration/human_sheets/*.xlsx
```

---

## Known Limitations

- **Calibration Dataset Size:** `calibration/examples.json` currently includes 2 reference projects; expanding `calibration/human_sheets/` with more diverse projects (via `scripts/calibration.py build`) improves accuracy for niche stacks.
- **Word Table `Efforts` Sections:** `ballpark_layout.py` expects paragraph-based `Efforts` sections (`.docx` files placing `Efforts` inside a Word table fall back to text-only estimation).
- **Cross-Format Granularity:** Free-form text/PDF/Word inputs rely on `FEATURE_PROMPT` to split modules, whereas `.xlsx` sheets use exact human-defined rows, so module counts can differ between text and sheet formats.
- **Single-Turn Chat Context:** Each Google Chat message or thread reply is processed independently from the text, links, and attachments included in that message.
