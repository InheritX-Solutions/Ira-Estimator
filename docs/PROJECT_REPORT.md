# Estimator Bot — Project Report

*Status as of 14 December 2026. Covers the code in `/home/inx-user/Vishwa/Estimator`.*

---

## 1. Summary

The Estimator is a Google Chat bot that estimates software projects in hours. A user mentions the bot in Google Chat and sends requirements as a message or as a file (PDF, Word, text, CSV or an Excel estimate sheet). The bot answers with an estimate card. When the file is an Excel estimate sheet, the bot also fills the hours into the sheet and offers the completed file for download.

| Area | Status |
|---|---|
| Text, PDF, Word, CSV estimates in Chat | Working in Chat before the current changes |
| Excel sheet filling | Built and tested offline. **Not yet run live in Chat** |
| Completed-sheet download link | Built and tested offline. Database migration 004 applied to the local database. **Not yet run live** |
| AI estimate accuracy against human sheets | **Not measured yet**; needs one live run (about $0.03–$0.04 per sheet) |
| Automated tests | 178 pass, 1 skipped (needs a separate test database), lint clean |

The service runs locally on port **8001** and is reached through the ngrok tunnel `https://dilation-broadways-confiding.ngrok-free.dev`. Port 8000 belongs to a different project ("Estimation Bot") and is not part of this code.

---

## 2. What the user sees

1. The user mentions the bot in a Google Chat space and sends requirements or attaches files.
2. The bot immediately posts a **Processing** card.
3. When the work is done, that same card is replaced with the result:
   - **Text or document:** an **Estimate complete** card with total hours, hours per technology, supporting effort (setup, QA, management …), assumptions and, when the AI has questions, a **Reply to clarifications** button.
   - **Excel sheet:** the same card plus a **Download completed sheet** button. The link expires after 7 days by default.
4. If something fails, the card is replaced with an **Error** card that explains what happened and shows a short reference code (for example `EST-9254F09F8FBE`) for support.

Saying "hi" or adding the bot to a space shows a **Welcome** card, and no AI call is made.

---

## 3. How a request flows

### 3.1 Google Chat entry (all requests)

```
Google Chat ──POST /chat──▶ verify Google's signed token ──▶ check allowed domain/space
      │                                                        │
      │◀──────────── HTTP 200 immediately (no waiting) ◀────────┘
      │
      └─ background task: post "Processing" card ─▶ download attachments ─▶ choose path:
             • Excel attached            → sheet path (3.3)
             • text / PDF / Word / CSV   → text path (3.2)
             • nothing usable            → "please send requirements" card
         ─▶ replace the Processing card with the result or error card
```

- The bot answers Google within milliseconds and does the work afterwards. Google Chat gives bots very little time to reply, so this avoids timeouts.
- Every message the bot sends carries an ID derived from the original message, so a retried event does not produce duplicate replies.
- Up to 5 attachments per message, with at most one Excel sheet.

### 3.2 Text path (messages, PDF, Word, CSV, Google Doc links)

1. `documents.py` extracts text from each file. Links to Google Docs in the message are downloaded and included.
2. `analyzer.py` sends the text to the configured AI model. The AI returns a structured list of tasks: type of work (login, CRUD screen, payment, custom …), technologies, and a breakdown for custom work. **The AI does not choose the final hours** for standard work.
3. `engine.py` calculates the hours from the fixed company rules in `standards.py` (for example: CRUD list API 4h, email/password login 10–12h, QA 30%, project management 10%).
4. The result is saved to PostgreSQL and shown as the estimate card.
5. If the AI listed open questions and migration 003 is present, the card offers **Reply to clarifications**. The user's answers produce a revised estimate, stored as a new revision.

### 3.3 Excel sheet path (new)

```
sheet ─▶ sheet_layout.py   read structure, no AI
       ─▶ sheet_estimator.py   one small AI request: hours per module per technology column
       ─▶ write hours into the sheet, keep formulas, re-open and verify the file
       ─▶ totals taken from the sheet itself ─▶ card + download link (or attachment)
```

1. **Read the structure (no AI)** — `sheet_layout.py`
   - Finds the header row: it looks for "Module" with "Sub-Module" or "Description", in any row, not a fixed one.
   - Finds the hour columns. These can be one per technology (Flutter / React / Node, React / Python …), a single "Hours" column, or both.
   - Classifies each technology as mobile, web, backend or other, using keywords in `config/sheet_standards.json`.
   - Groups each module row with its detail rows into one "unit" to estimate.
   - Recognises standard rows: Project Setup, Database Design, Deployment, Design / UI-UX, Project Management, QA and Total.
   - Skips headings and info rows (Country, Language, section titles) and stops at "Assumptions".
   - Chooses where each number goes: the top cell of the template's merged block, which is where people write it.
2. **Ask the AI once** — `sheet_estimator.py`
   - Sends the project information from the top of the sheet, the user's message, the hour columns with their roles, the units with their sub-items, and **examples of human estimates** from `calibration/examples.json`.
   - The AI returns whole hours per unit per column. Answers are checked (numbers only, 0–1000, every unit present). Missing units are asked for once more, then the request fails with the module names.
   - Large sheets are split into several requests automatically. Results are cached for one hour, so repeating the same sheet costs nothing.
3. **Fill and verify**
   - Writes the AI hours.
   - Writes the standard hours for Setup, Database Design and Deployment from the config file.
   - Design, PM and QA: if the sheet has formulas for them, the formulas are kept. If not, the bot calculates them from configured percentages (10% / 10% / 15%).
   - Existing human hours are kept unless the message says "recalculate". Formulas are never overwritten.
   - The finished file is re-opened and checked: every written cell has the expected value, and all formulas and merged cells are unchanged.
4. **Totals**
   - `sheet_formulas.py` evaluates the sheet's own formulas (SUM, ROUNDDOWN …), so the card shows exactly the totals Excel will show.
   - If a formula uses something the evaluator does not support, the card says the totals could not be checked; it does not guess.
5. **Delivery**
   - If `GOOGLE_CHAT_IMPERSONATED_USER` is configured, the file is attached to a Chat message. Google requires Workspace domain-wide delegation for that.
   - Otherwise, the file is stored in PostgreSQL and the card gets a **Download completed sheet** button. This is the current setup.
   - If neither is available, the bot stops **before** the AI call, so nothing is spent.

### 3.4 Download link

- The link is `PUBLIC_BASE_URL/downloads/<random 256-bit code>`, valid for `DOWNLOAD_LINK_EXPIRY_DAYS` (default 7).
- Only a SHA-256 hash of the code is stored, so the database never holds a working link.
- The codes are hidden in the server's request log.
- Wrong and expired links both get the same "invalid or has expired" answer.
- A background job deletes expired files every hour. Estimate history in `estimations` is never deleted.
- On ngrok's free plan, the browser first shows an ngrok warning page; the user clicks **Visit Site**.

### 3.5 Swagger / HTTP (outside Chat)

| Endpoint | Purpose |
|---|---|
| `GET /health` | Status and whether AI is configured |
| `POST /estimate` | JSON text requirements → estimate JSON |
| `POST /estimate/upload` | File upload. Documents → estimate JSON. Excel → completed `.xlsx` with totals in response headers |
| `GET /downloads/{code}` | Completed-sheet download (hidden from Swagger) |
| `POST /chat` | Google Chat events (Google-signed requests only) |

---

## 4. Google Chat cards

All cards are built in `chat_cards.py` as Google Chat **Cards v2** and sent with the bot's own identity (`chat.bot` scope). Every card has a short title, sections and a plain-text fallback. Each card is kept under Chat's 32 KB message limit; long text is shortened automatically.

| Card | When | Content |
|---|---|---|
| **Welcome** (`welcome_card`) | Bot added to a space, or a plain greeting ("hi", "hello") | What the bot does and how to use it. No AI call |
| **Processing** (`processing_card`) | Immediately after a request | "Working on it" and the reference code. Later replaced in place |
| **Estimate complete** (`estimate_card`) | Success | Executive summary (project, overview, **total hours**, development vs supporting), technology stack, **Development by technology** (collapsible), **Supporting effort** (collapsible), clarification questions, and for sheets a **Completed sheet** section with the download button and expiry date |
| **Clarification** (`clarification_card`) | Too little information to estimate | The questions to answer; no estimate |
| **Error** (`error_card`) | Any failure | What happened and the reference code |
| **Clarification dialog** (`clarification_dialog`) | User clicks **Reply to clarifications** | Numbered form with one field per question; partial answers allowed. Only the original requester can submit, and only for the current version of the estimate |
| **Clarification notice** (`clarification_notice_dialog`) | Dialog-related messages | Short notices (for example "already processed") |

How delivery works:
- The Processing card is created with a stable request ID and later **patched in place**.
- If Google refuses the patch, the bot sends a new card instead.
- Estimates from clarification answers are linked to the original requester, space and message.

---

## 5. Files — what each one does

Totals: **18 source files (~9,200 lines)**, **12 test files (~4,500 lines, 178 test cases)**, 4 SQL migrations, 2 JSON config/data files, 1 script.

### 5.1 Source code — `src/estimation_bot/`

| File | Lines | Role |
|---|---:|---|
| `main.py` | 1,319 | The web application. Defines all endpoints, the Chat background processing, clarification handling, persistence calls, download endpoint and hourly cleanup of expired files |
| `config.py` | 197 | Reads all settings from `.env` and validates them at startup (URLs, limits, cost caps, production safety rules) |
| `chat.py` | 259 | Google Chat API: verifies Google's signed tokens, enforces domain/space allowlists, sends and updates cards, downloads attachments, uploads files (delegated mode), detects greetings |
| `chat_cards.py` | 394 | Builds every Chat card and dialog (section 4) |
| `analyzer.py` | 1,152 | Talks to the AI provider: OpenAI-compatible APIs such as OpenRouter, plus Anthropic and Gemini. Handles prompts, structured JSON output, cost reservation per request and per workbook, one retry for temporary errors, clear timeout errors, and validation and one targeted repair for text estimates |
| `analysis_cache.py` | 132 | Remembers validated text analyses for one hour, so an identical request is not paid for twice |
| `engine.py` | 613 | The calculator for the text path. Turns AI-identified tasks into hours using the company standards, removes duplicate shared work, adds supporting effort, optional AI-productivity reduction (off by default, 50% when on) |
| `standards.py` | 101 | The fixed company rules used by `engine.py` (hours per kind of work, percentages) |
| `models.py` | 213 | Data shapes: project scope, task, estimate, ledger line |
| `documents.py` | 182 | Text extraction from TXT, MD, PDF (max 250 pages), DOCX, CSV, XLSX, and Google Docs/Sheets links. Rejects dangerous or oversized Office files |
| `database.py` | 672 | PostgreSQL: saves estimates and delivery status, clarification sessions and revisions, and stored download files with their expiry and cleanup |
| `sheet_layout.py` | 662 | **New.** Reads any estimate sheet's structure without AI (section 3.3 step 1) |
| `sheet_estimator.py` | 679 | **New.** The sheet pipeline: AI prompt and answer checks, batching, cache, writing, verification, totals and the estimate for the card |
| `sheet_formulas.py` | 253 | **New.** Safe calculator for sheet formulas (SUM, ROUND, ROUNDDOWN, ROUNDUP, MIN, MAX, ABS, INT, + − × ÷ ^ %). Nothing is executed; unsupported formulas are reported, not guessed |
| `sheet_calibration.py` | 105 | **New.** Turns human-filled sheets into examples for the AI, stored by column role so they work for any technology stack |
| `downloads.py` | 79 | **New.** Expiring download links: random codes, hashing, safe file names, log hiding |
| `workbooks.py` | 2,197 | **Old** row-by-row sheet logic. No longer used for filling sheets; kept until the new flow is confirmed live (see section 10) |
| `__init__.py` | 1 | Package marker |

### 5.2 Configuration and data

| File | Role |
|---|---|
| `.env` | Local settings and secrets (database, AI key, Google credentials path, link settings). Not to be shared |
| `.env.example` | Template listing every setting, without secrets |
| `config/sheet_standards.json` | **Editable without code:** column-role keywords, Setup / Database / Deployment hours per column role, Design / PM / QA percentages |
| `calibration/examples.json` | Human estimate examples shown to the AI. Currently 31 modules from the School Maintenance sheet |
| `calibration/human_sheets/` | Human-filled sheets used to build the examples |
| `credentials/chat-service-account.json` | Google service-account key. Secret |
| `migrations/001–004_*.sql` | Database tables: estimates (001), delivery status (002), clarification sessions/revisions/submissions (003), download files (004). All applied to the local database |
| `requirements.txt`, `requirements-dev.txt` | Python packages (FastAPI, Uvicorn, openpyxl, SQLAlchemy, psycopg, Google API client, pypdf, python-docx; plus pytest and Ruff for development) |
| `run.py` | Starts the server using HOST/PORT from `.env` (127.0.0.1:8001) |
| `scripts/build_calibration.py` | Rebuilds `calibration/examples.json` from human-filled sheets |
| `README.md` | Setup and behaviour reference |
| `.ruff.toml`, `pytest.ini` | Lint and test settings |

### 5.3 Tests — `tests/`

| File | Tests | Covers |
|---|---:|---|
| `test_sheet_estimator.py` | 21 | New sheet pipeline on the real School and Ramsden sheets with a fake AI: layout reading, placement and totals (reproduces the human total of 675h), budget including a retry, flat sheets, unknown technologies, preserving hours, bad AI answers, cache, formulas, HTTP and Chat |
| `test_downloads.py` | 11 | Link creation, hashing, expiry from settings, safe download headers, uniform 404, cleanup keeps estimate history, log hiding, settings validation, Chat reply with button |
| `test_workbooks.py` | 48 | Old `workbooks.py` logic |
| `test_chat_flow.py` | 17 | Chat authorization, cards, background processing, card replacement fallback, greetings, clarification dialog |
| `test_engine.py` | 15 | Calculator rules and AI-productivity switch |
| `test_ai_config.py` | 15 | AI provider request building and settings |
| `test_analysis_pipeline.py` | 13 | AI validation, repair, retries, cost limits (text path) |
| `test_documents.py` | 7 | File extraction and safety limits |
| `test_analysis_cache.py` | 5 | Cache behaviour |
| `test_api_flow.py` | 3 | `/estimate` endpoint behaviour |
| `test_database.py` | 3 | Persistence (full test needs a separate test database; 1 skipped) |
| `fixtures/` | — | `school_empty.xlsx`, `school_human.xlsx`, `ramsden_ai.xlsx` |

No test contacts a real AI provider, Google or the production database.

---

## 6. Database tables

| Table | Holds | Kept |
|---|---|---|
| `estimations` | Every estimate: project name, full result JSON, channel (message, document, workbook, Chat), delivery status | Permanently (history) |
| `chat_clarification_sessions` | Open clarification conversations, with requester and version | Until expiry |
| `chat_estimate_revisions` | Each revised estimate after clarification answers | Permanently |
| `chat_clarification_submissions` | Duplicate-submission protection | — |
| `workbook_downloads` | Completed sheet files for download links (hash of the code, file, expiry, download count) | Deleted automatically after expiry |

---

## 7. Configuration (`.env`)

| Group | Settings |
|---|---|
| Server | `APP_ENV`, `HOST`, `PORT` (8001), `MAX_UPLOAD_MB` |
| Database | `DATABASE_URL` or `DB_HOST` / `DB_PORT` / `DB_NAME` / `DB_USER` / `DB_PASSWORD` |
| AI | `AI_PROVIDER` (openrouter), `AI_MODEL` (google/gemini-3.5-flash-lite), `AI_API_KEY`, `AI_BASE_URL`, `AI_STRUCTURED_OUTPUT`, `AI_TIMEOUT_SECONDS`, `AI_MAX_INPUT_CHARS` |
| AI cost | `AI_MAX_COST_USD_PER_WORKBOOK` (0.10), `AI_WORKBOOK_MAX_TOKENS` (20,000), input/output price per million tokens, `AI_VALIDATION_REPAIR_MAX_ATTEMPTS` |
| Productivity | `AI_PRODUCTIVITY_ENABLED` (false), `AI_PRODUCTIVITY_REDUCTION_PCT` (50) |
| Sheets | `SHEET_STANDARDS_PATH`, `SHEET_CALIBRATION_PATH` |
| Download links | `PUBLIC_BASE_URL` (ngrok URL now, permanent URL when deployed), `DOWNLOAD_LINK_EXPIRY_DAYS` (7) |
| Google Chat | `GOOGLE_CHAT_PROJECT_NUMBER`, `GOOGLE_CHAT_AUDIENCE`, `GOOGLE_CHAT_VERIFY_JWT`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CHAT_IMPERSONATED_USER` (empty), `ALLOWED_WORKSPACE_DOMAINS`, `ALLOWED_CHAT_SPACES` |

---

## 8. Sample sheets in `Test_sheets/`

All seven are read without errors by the new layout reader (offline check, no AI).

| Sheet | Hour columns | Modules | Human hours? |
|---|---|---:|---|
| School Maintenance (test) | Flutter / React / Node | 31 | No (empty) |
| School Maintenance | Flutter / React / Node | 31 | **Yes** (25 modules; total 675h). Used for calibration |
| Ramsden AI | React / Python | 37 | **Yes** (30 modules; development 519h). **Not yet used for calibration** |
| Copy of Ramsden AI | React / Python | 37 | No |
| CRM Tool (test) | React / Python | 28 | No |
| Demo Sheet | Flutter / React js | 24 | No |
| Pet Shack | React / Python | 30 | No |

---

## 9. Good things

- **Works with different sheets, no hardcoding.** The header position, technology columns, module grouping and standard rows are detected per sheet. Seven different sheets read correctly.
- **The AI only does what it is good at.** Code reads the structure, writes the cells, and checks the file and the totals. The AI only judges hours.
- **Calibrated to the company's own estimates.** Human-filled sheets become examples, and adding more needs no code change.
- **Card and sheet always agree.** Totals come from the sheet's own formulas.
- **Safe with people's work.** Existing hours are kept, formulas and merged cells are never changed, and every file is verified before it is sent.
- **Costs are controlled.** A sheet request reserves about $0.03–$0.04 of the $0.10 per-workbook limit, so one retry still fits; the earlier design needed about $0.08 per attempt. Results are cached, and nothing is spent when the result cannot be delivered.
- **Company rules are editable without code.** Standard hours, percentages and column keywords live in `config/sheet_standards.json`.
- **Ready for a permanent server.** The public URL and link expiry come from `.env`; production requires HTTPS.
- **Good Chat behaviour.** Instant acknowledgement, the result replaces the Processing card, no duplicate replies, clear error cards with reference codes.
- **Security basics are in place.** Google-signed Chat requests, domain/space allowlists, hashed download codes, codes removed from logs, safe Office file handling, no secrets in logs.
- **Well tested.** 178 automated tests with no paid calls, including the real sample sheets.

## 10. Problems, risks and limitations

**Not yet proven live**
- The sheet filling and download link have only run against a fake AI. The real model's answers and accuracy are unknown until a live run.
- The configured model is a "lite" model. It may estimate less consistently than a larger one.

**Accuracy**
- Only one human sheet (School Maintenance) is used as AI examples. Testing on that same sheet will look better than reality.
- The fixed hours in `config/sheet_standards.json` come from the School sheet: Setup 16/16/12, Database 10, Deployment 26/8/10. The human Ramsden sheet uses Setup 8/4, Database 8 and Deployment 8/8, so these defaults may be too high for some projects.

**Two estimation methods**
- Text estimates use the older rules in `standards.py` (for example Project Setup 8h, QA 30%). Sheets use the new calibrated method (for example QA 15%). The same project can get different totals depending on how it is sent.

**Security**
- `/estimate`, `/estimate/upload` and the Swagger page `/docs` have **no login** and are reachable by anyone through the ngrok URL. The first two spend AI budget and write to the database. Only `/chat` is protected.
- Anyone holding a download link can download the sheet until it expires, the same as anyone who can see a Chat attachment. Google sign-in on the link is possible but not built.
- ngrok decrypts traffic on its servers, so files and messages pass through a third party during local testing.
- `credentials/chat-service-account.json` is readable by all users on this machine (permissions `rw-rw-r--`). It should be `rw-------`.

**Operations**
- Links work only while the laptop, `run.py` and the 8001 tunnel are running.
- Background work runs inside the web process. If the server stops mid-request, that request is lost.
- The project folder is not a git repository, so there is no change history or easy rollback.

**Code housekeeping**
- About 2,200 lines of old sheet code (`workbooks.py`, plus about 1,700 lines of its tests and some unused branches in `main.py` and `analyzer.py`) are still present.
- Google Sheets shared from Drive (they arrive without an `.xlsx` name) are rejected. A Google Sheet link in a message is read as text only. Both are deferred by decision.
- The sheet must be mainly in the expected shape (a Module column plus Sub-Module/Description, hour columns to the right). Very different templates are rejected with a clear message, not guessed.

---

## 11. Remaining work

**User / admin side**
1. Start the server (`python run.py` in this folder; it is currently stopped) and send a sheet to the bot in Chat for the first live test.
2. Confirm the Chat app endpoint is `https://dilation-broadways-confiding.ngrok-free.dev/chat`.
3. Decide on locking down `/estimate`, `/estimate/upload` and `/docs` (close them publicly, or require a key).
4. Restrict the key file: `chmod 600 credentials/chat-service-account.json`.
5. Optional: set up git for change history.

**Development side**
1. After the first live run, compare the bot's hours with the human sheets module by module and tune the prompt and standards.
2. Add the human-filled Ramsden sheet to the calibration examples, and use a held-out sheet to measure accuracy fairly.
3. Revisit the fixed Setup / Database / Deployment defaults using both human sheets.
4. Build the accuracy-report script that compares a completed sheet with a human one.
5. Align text estimates with the sheet method.
6. Remove the old `workbooks.py` flow once the new one is confirmed live.
7. Later, as decided: fill Google Sheets in place, Drive delivery, Google sign-in on download links.
