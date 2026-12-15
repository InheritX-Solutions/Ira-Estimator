# Estimator — Delivery Report

Branch `finalize-estimator` (from `dev`), baseline tag `baseline-pre-finalize`, 14 Dec 2026.

## 1. Outcome

The Estimator now has **one estimation workflow and one set of company standards** for every
input format: chat text, PDF, Word, Markdown, CSV, text files, Google Docs/Sheets links, Excel
requirement lists and Excel estimate sheets. Estimate sheets are filled in place and returned
through a direct, expiring download link. Chat requests are durable and survive
restarts without duplicate estimates or cards.

| | Before | After |
|---|---|---|
| Source code | 9,210 lines, 18 modules | 4,931 lines, 16 modules (no new modules) |
| Estimation paths | 2 (text: old rules, QA 30%; sheets: QA 15%) | 1, shared standards file |
| Supporting effort | Fixed table fitted to one sheet | Estimated from each project's scope, calibrated on human sheets |
| AI productivity | Ad-hoc 50% switch | Approved 70/30 model `ai-prod-v1`, off by default, applied once |
| Chat processing | In-process background task (lost on restart) | Durable job queue with leases, recovery, idempotency |
| Sheet delivery | Impersonation upload or bearer link | Direct token link (no sign-in), 7-day expiry |
| HTTP API, `/docs` | Public | API key required; docs off |
| Tests | 178 (many for removed features) | 113, all passing, incl. real PostgreSQL |

## 2. How it works

```
Chat event ──> verify token + allowlist ──> save job (idempotent, daily limits) ──> 200 OK
worker: claim job (lease) ──> processing card ──> read inputs ──> engine.estimate_input
   estimate sheet ──> sheet_layout (no AI) ──┐
   any other input ──> feature list (AI) ────┴─> estimate_project (AI, calibrated)
        ──> productivity model (optional, once) ──> standards (Design/PM/QA %)
        ──> fill + verify sheet ──> save estimate + download (one transaction)
        ──> replace the processing card with the result card
```

| File | Role |
|---|---|
| `main.py` | Routes (`/chat`, `/estimate`, `/estimate/upload`, `/downloads/...`), job worker, Chat inputs |
| `engine.py` | The workflow: module estimation prompt, batching, cache; text and sheet paths |
| `analyzer.py` | Provider-neutral AI client with cost reservation; feature list from requirements |
| `standards.py` + `config/sheet_standards.json` | Company standards and the productivity model |
| `sheet_layout.py` | Deterministic reading of any estimate-sheet layout |
| `sheet_estimator.py` | Writing hours into the sheet; verification |
| `sheet_formulas.py` | Safe evaluation of the sheet's own formulas |
| `sheet_calibration.py` | Human-estimate examples (by technology role) |
| `database.py` | History, jobs, usage limits, downloads |
| `downloads.py` | Random tokens, expiry, log redaction |
| `chat.py`, `chat_cards.py` | Chat API (app identity only) and cards |
| `documents.py` | Text extraction, Google Drive files, archive safety |
| `models.py`, `config.py` | Data types; validated settings |

## 3. What was adopted from the old project (read-only review)

| Adopted | How |
|---|---|
| Approved AI productivity model (70/30, task-type gains, 25% review overhead, 75% floor) | Values in the standards file; applied once to new development hours |
| QA 15% / Design 10% / PM 10% support rules | Confirmed by both human sheets' formulas; in the standards file |
| Durable job manager (idempotency key, leases, `SKIP LOCKED`, lease recovery) | Rewritten compactly in `database.py` + `main.py` |
| Daily per-user / global request limits | `usage_counters` table, `.env` limits |
| Rule versioning | Every estimate stores standards version + content fingerprint |
| Benchmark metrics idea | `scripts/calibration.py evaluate` |

**Measured and not adopted:** the old deterministic hours formula (`slot_engine`). On the two
human sheets, with the human's own technology allocation given to it, its median module error
was 22% on School (the sheet it appears tuned to) but **42% on Ramsden**, where it predicted
223h of Python against the human's 360h. It does not generalize, so it was not added.
Also not adopted: dashboards, catalog/rate-card approval, Drive integration, PDF export,
revisions, ballpark/detailed modes, the 4,720-line template filler.

## 4. Removed

Clarification dialogs and sessions, estimate revisions, thread Q&A, card-click actions, the
clarification card, user impersonation and attachment upload (`GOOGLE_CHAT_IMPERSONATED_USER`),
the legacy workbook engine (`workbooks.py`, 2,197 lines), the old text engine and its standards,
the scope cache (`analysis_cache.py`), the AI "repair" request (`AI_VALIDATION_REPAIR_MAX_ATTEMPTS`),
`AI_PRODUCTIVITY_REDUCTION_PCT`, and the three clarification tables (migration 006; their rows
are in the backup). The real client sheets were removed from `tests/fixtures/` and replaced by
anonymised copies with identical structure.

## 5. Database

| Migration | Change | Applied to `estimator` |
|---|---|---|
| 005 | `estimation_jobs`, `usage_counters`, `workbook_downloads.requester_email` | Yes |
| 006 | Drop the three clarification tables | Yes |

Backups (mode 600, gitignored): `backups/estimator_20261214T045138Z.dump` (before any change)
and `backups/estimator_pre005_*.dump` (just before 005/006). Estimation history: 5 rows before
and after. Rollback: `migrations/rollback/006_down.sql`, `005_down.sql`, then
`pg_restore --data-only` from the backup; code: `git checkout baseline-pre-finalize`.

## 6. Verification

- **113 tests pass** (`pytest`), lint and format clean. No test makes an AI request.
- **PostgreSQL integration** on a disposable `estimator_test` database: migrations 001–006
  apply, the 006 rollback applies, 8 concurrent identical saves converge to one record,
  12 concurrent deliveries of 6 events create exactly 6 jobs, and 8 concurrent workers claim
  each job exactly once.
- **Startup smoke test** against the real database: schema check passes, 2 workers start and
  stop cleanly, `/docs` 404, API without key 404, `/chat` without token 401.
- **Placement and arithmetic:** given the human's hours, the filler reproduces the human sheet
  exactly (every module cell, every supporting row, 675h total via the sheet's own formulas,
  merges unchanged).
- **All 5 sample sheets** parse; each request reserves $0.032–0.045, so one retry fits the
  $0.10 cap (the original Ramsden failure).
- **Chat flow:** one job per message, redelivery ignored, one processing card replaced by one
  result card, failed delivery retried without a second estimate (link replaced, one download
  row), restart recovery, attempts exhausted → error card, input errors reported without AI.
- **Downloads:** files download directly without sign-in and links can be shared; unknown,
  malformed and expired links get the same 404; only token hashes are stored; tokens are
  redacted from logs (including URL objects).

## 7. Accuracy — what is and isn't measured yet

| Measure | Status |
|---|---|
| Sheet structure, filling, formulas, totals | Verified offline (exact match with human sheet) |
| Old deterministic formula | Measured: 22% / 42% median module error — rejected |
| AI accuracy vs human (module, technology, supporting, total) | Measured (§9): development total +21–28% on School, +71–102% on Ramsden |
| Consistency | Identical input → cached identical answer; fresh repeat runs vary −5% (School) to +18% (Ramsden); text vs sheet differ (fewer, larger modules) |
| Completeness | All modules estimated in every sheet run (25/25, 30/30) |
| Manual time saved | Bot time is recorded per estimate (`elapsed_seconds`); manual estimation time not yet provided |

**Limitations.** Only two human-filled sheets exist (School 675h, Ramsden). Leave-one-out with
two sheets shows whether calibration transfers between two projects; it cannot prove accuracy
in general. More human-filled sheets (completed CRM, Pet Shack, Demo) would make the
evaluation meaningful and improve calibration — add them to `calibration/human_sheets/` and run
`scripts/calibration.py build`. Time saved needs the typical manual estimation time per sheet.

## 8. Open items for you

1. **`.env` cleanup:** remove `GOOGLE_CHAT_IMPERSONATED_USER` and
   `AI_VALIDATION_REPAIR_MAX_ATTEMPTS` (now ignored). Set `API_KEY` only if you need the HTTP API.
2. **Client data in git history:** the first commit (`5dfeab5`, pushed to `origin/main`) contains
   three client sheets in `tests/fixtures/`. They are removed going forward; purging them from
   history needs a history rewrite and force-push — your decision (simpler if the repo is
   private and recently created).
3. **Commit** the branch when satisfied (nothing has been committed or pushed).

## 9. Paid accuracy run (done 14 Dec 2026)

Approved limit $0.50; actual cost **$0.0605** for 6 estimates (8 AI requests). Results,
root causes and recommendations: [`docs/ACCURACY_REPORT.md`](ACCURACY_REPORT.md). In short:
the bot is close on School (+21–28%) and heavily overestimates Ramsden (1.7–2×), mainly
because its examples were shown far more briefly than the modules being estimated, which
raised the whole project's level, worst on small modules. General fixes have been made and
verified offline (shared format for modules and examples, company norms by role,
scope-before-hours, text input that keeps the feature breakdown); see §8 of the accuracy
report. A repeat of the paid run is needed to measure their effect, and more human-filled sheets
remain the largest lever. Still to do: one live end-to-end test from Google Chat by you.

## 10. Delivery steps

1. Review the branch: `git diff baseline-pre-finalize --stat`.
2. Complete §8 item 1 in `.env`.
3. Start the server: `.venv/bin/python run.py` (port 8001; ngrok already forwards to it).
4. Review `docs/ACCURACY_REPORT.md` (§9).
5. In Google Chat: send one requirements message and one estimate sheet; download the sheet
   from the card.
6. Commit and push the branch; merge to `dev` / `main` after review.
7. For the permanent server: set `APP_ENV=production`, `PUBLIC_BASE_URL` to its HTTPS URL, an allowlist (`ALLOWED_WORKSPACE_DOMAINS`), apply migrations,
   and stop using ngrok.
