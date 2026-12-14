# Estimator

A Google Chat bot that turns project requirements into realistic, human-like effort estimates.
Send requirements as a chat message, PDF, Word, Markdown, CSV or text file, a Google Docs/Sheets
link, or an Excel file. Attach an Excel **estimate sheet** and the bot fills its hour cells and
returns a completed copy through a secure download link.

## How an estimate is made

One workflow for every input format (`src/estimation_bot/engine.py`):

1. **Read the input.** Estimate sheets are read deterministically (`sheet_layout.py`, no AI):
   modules, sub-items, technology hour columns, supporting rows and formulas. Any other input
   becomes text, and one AI request writes the feature list a senior analyst would (modules
   grouped by section, and the technologies) — `analyzer.py`.
2. **Estimate.** One compact AI request returns human development hours per module and
   technology, plus project setup, database design and deployment scaled to the project's
   scope. The AI first sizes each module by its technical scope (screens, operations, data
   entities, integrations, business rules, complexity), then gives hours. Human-filled sheets
   from past projects calibrate it as company norms per technology role plus example modules
   shown exactly like the modules being estimated (`sheet_calibration.py`), so hours follow
   scope rather than how much text a module has. Missing modules are asked for once more;
   implausible answers are rejected, never guessed.
3. **Apply company standards** (`config/sheet_standards.json`, `standards.py`): design 10%,
   project management 10%, QA 15% of development + setup + database design (rounded down like
   the standard template). The optional AI-assisted productivity model (70% human / 30%
   AI-assisted, rule `ai-prod-v1`, off by default) is applied once, to newly estimated
   development hours only.
4. **Fill the sheet** (`sheet_estimator.py`): hours go into the template's own cells; formulas,
   merged cells, formatting and hours already entered are preserved; the file is re-opened and
   verified. Totals come from the sheet's own formulas, so the card and the sheet agree.
   Add "recalculate" to the message to replace existing hours.
5. **Reply** with one card, updated in place: project, total, development by technology,
   supporting effort, assumptions, and a download button for completed sheets.

Each estimate records the standards version and fingerprint, model, AI calls, cost and duration.

## Reliability and security

- **Durable jobs.** A Chat message is saved as a job before Chat is answered. Background workers
  claim jobs with a lease (PostgreSQL `SKIP LOCKED`); a job whose worker stopped is resumed.
  A retried job reuses its saved estimate and its processing card, so nothing is estimated or
  posted twice. Redelivered Chat events are ignored.
- **AI cost control.** All AI calls of one estimate share `AI_MAX_COST_USD_PER_WORKBOOK`; each
  call is reserved before it is sent. Results are cached for an hour. Daily per-user and global
  estimate limits. AI failures are reported, not retried at extra cost.
- **Download links** open the file directly from the Chat card, without signing in, and can be
  shared. Each carries a 256-bit random token (only its hash is stored), expires after
  `DOWNLOAD_LINK_EXPIRY_DAYS` (default 7), is deleted hourly once expired (estimation history
  is kept) and is redacted from logs.
- **Endpoints.** `/chat` verifies Google's signed token and the optional domain/space
  allowlists. `/estimate` and `/estimate/upload` are disabled unless `API_KEY` is set, and then
  need the `X-API-Key` header. `/docs` is off unless `ENABLE_API_DOCS=true` (refused in
  production). `/health` reveals nothing about configuration.
- **Files** are size-limited; Office files are checked for zip bombs and unsupported parts.

## Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env      # fill in the values; see the comments in the file
```

Apply the migrations in order (startup refuses an older schema). Back up first:

```bash
pg_dump -Fc -f backups/estimator.dump estimator
for f in migrations/00*.sql; do psql -v ON_ERROR_STOP=1 -d estimator -f "$f"; done
```

Rollback scripts are in `migrations/rollback/`.

Build calibration examples from human-filled estimate sheets (kept out of git):

```bash
.venv/bin/python scripts/calibration.py build calibration/human_sheets/*.xlsx
```

Run (this project uses port 8001; port 8000 belongs to a separate project):

```bash
.venv/bin/python run.py
```

## Google Chat and downloads

- Configure `GOOGLE_CHAT_AUDIENCE` or `GOOGLE_CHAT_PROJECT_NUMBER` and a service account
  (`GOOGLE_APPLICATION_CREDENTIALS`, file mode 600). The bot only uses the `chat.bot` scope.
  Google Docs/Sheets links must be shared with the service account.
- `PUBLIC_BASE_URL` is the app's public HTTPS address: the ngrok URL for local development only,
  the permanent server URL once deployed. No code change is needed to switch.

## Accuracy evaluation

```bash
# Free dry run: prints the plan and its worst-case cost
.venv/bin/python scripts/calibration.py evaluate calibration/human_sheets/*.xlsx
# Paid run (needs approval): leave-one-out, sheet and text formats
.venv/bin/python scripts/calibration.py evaluate --live --max-cost 1.00 \
    --report docs/ACCURACY_REPORT.md calibration/human_sheets/*.xlsx
```

Each human sheet is estimated with calibration from the other sheets only, and compared module
by module: totals, per technology, supporting rows, technology allocation and completeness.

## Tests

```bash
PYTHONPATH=src .venv/bin/python -m pytest      # offline; no AI requests
.venv/bin/ruff check src tests scripts
# Optional PostgreSQL integration against a disposable database named estimator_test:
TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost/estimator_test \
    PYTHONPATH=src .venv/bin/python -m pytest tests/test_database.py
```
