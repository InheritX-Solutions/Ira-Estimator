# Accuracy evaluation — School and Ramsden human-filled sheets

Run on 14 Dec 2026 with `google/gemini-3.5-flash-lite` (OpenRouter), temperature 0, AI
productivity **off** (the human sheets' productivity status is unknown).

```
.venv/bin/python scripts/calibration.py evaluate --live --repeats 1 --max-cost 0.50 \
    --report calibration/accuracy_results.md calibration/human_sheets/*.xlsx
```

**Method: leave-one-out.** Each sheet's human hours are hidden and the sheet is estimated using
calibration from the *other* sheet only. That sheet is then compared with the human figures.
Each sheet was estimated three times:
- **as a sheet**;
- **again as a sheet**, to check consistency;
- **as plain requirements text**, with the same content and no structure, to check consistency
  across formats.

The per-module raw results include client module names. They are kept in
`calibration/accuracy_results.md`, which git ignores, and not in this file.

## 1. Cost

| Run | AI calls | Cost (USD) | Time |
|---|---|---|---|
| School — sheet | 1 | 0.0089 | 7.7 s |
| School — sheet, repeat | 1 | 0.0072 | 8.3 s |
| School — text | 2 | 0.0090 | 11.5 s |
| Ramsden — sheet | 1 | 0.0110 | 9.2 s |
| Ramsden — sheet, repeat | 1 | 0.0086 | 9.4 s |
| Ramsden — text | 2 | 0.0158 | 14.8 s |
| **Total** | **8** | **0.0605** | — |

The approved limit was $0.50, and the script stops before any estimate that could exceed it.
Actual spend was 12% of the limit, and no other paid calls were made. A typical estimate costs
about $0.01 and takes 8–15 seconds.

## 2. Accuracy (sheet format, development hours)

| Measure | School | Ramsden |
|---|---|---|
| Human development hours | 415 | 519 |
| Bot (run 1 / run 2) | 532 / 503 | 888 / 1046 |
| Development total error | **+28% / +21%** | **+71% / +102%** |
| Median module error | 33% / 29% | 60% / 95% |
| Modules within ±25% of human | 8/25 / 10/25 | 5/30 / 2/30 |
| Modules over by >25% / under by >25% (run 1) | 11 / 6 | 25 / 0 |
| By technology (run 1) | Flutter +38%, Node +50%, React +2% | Python +42%, React +137% |

**Completeness and allocation.**
- **Modules:** every module was estimated in all four sheet runs (25/25 and 30/30), and none
  was missing.
- **Technology columns, School:** the bot left 9 of the 57 columns the human filled empty, and
  put hours in 5 columns the human left empty.
- **Technology columns, Ramsden:** the allocation was exact (0/52 missed, 0 extra).

**Supporting rows (sheet format; the bot's two runs shown as run 1 / run 2).**

| Row | School human → bot | Ramsden human → bot |
|---|---|---|
| Project setup | 44 → 40 / 42 | 12 → 32 / 36 |
| Database design | 10 → 12 / 12 | 8 → 18 / 16 |
| Deployment | 44 → 30 / 30 | 16 → 22 / 22 |

The Design, PM and QA rows are percentages of development (10/10/15%), so their error follows
the development error.

## 3. Consistency

| Check | School | Ramsden |
|---|---|---|
| Same sheet twice: development total | 532 vs 503 (−5%) | 888 vs 1046 (+18%) |
| Same sheet twice: median module difference | 0% (max 25%) | 16% (max 42%) |
| Sheet vs text: development total | 532 vs 282 | 888 vs 534 |
| Sheet vs text: modules | 25 vs 11 | 30 vs 20 |

- **Repeat runs.** Temperature 0 does not make this model deterministic. Repeats are fairly
  stable on School and vary noticeably on Ramsden. A resubmitted identical sheet returns the
  saved answer from the cache, so a user who sends the same sheet twice sees the same numbers.
  A *slightly edited* sheet, however, can move by up to about 18% for reasons unrelated to the
  edit.
- **Text versus sheet.** From plain text the AI merges features into fewer, larger modules and
  gives lower totals. Ramsden's text total (534, +3% against human) is close to the human figure
  only by coincidence: it comes from different modules, not better accuracy. Text and sheet
  estimates of the same project should therefore not be expected to agree.

## 4. Root causes

1. **The examples and the modules being estimated were not shown alike.** The module being
   estimated reached the AI with every sub-item's full detail: a median of 191 words for
   Ramsden and 106 for School. Each calibration example showed only its item names, a median of
   22–29 words. So a verbose project such as Ramsden (209 vs 89 words per module in the source)
   looked several times "bigger" than the examples, and its whole level was raised. Ramsden's
   human hours per module equal School's (median 14 h in both), yet the bot gave a median of
   26–32 h. It overestimated 25 of 30 modules and underestimated none.
2. **Small modules were hit hardest.** On Ramsden the bot never gave a module less than
   12–15 h, while humans sized small modules at 8–10 h. Modules of 14 h or less came out 2.1–2.5×
   the human figure; larger ones 1.4–1.8×.

   Within one project, however, longer descriptions really are bigger modules: human hours
   rise with description length (rank correlation +0.76 on Ramsden, +0.74 on School). The fix
   is therefore to compare by scope against examples written the same way, not to discount
   detail.
3. **The same pattern explains the per-technology errors.** Humans sized React modules
   similarly in both projects (median 8 h on School and 6 h on Ramsden), yet the bot gave
   Ramsden's React modules a median of 16 h (+137%), against +2% on School. Python had only
   School's Node work as its backend reference, and its error (+42%) shows the same raised
   level.
4. **One calibration sheet per test.** With only two sheets, each test learns from a single
   other project. These figures are therefore realistic for a *new, unfamiliar* project and
   pessimistic for School and Ramsden themselves. In production both sheets are used as
   calibration.
5. **The model is not deterministic** (§3), which adds up to about ±18% between runs on top of
   the bias.

The productivity model was not a factor: it is off. Even if Ramsden's human figures already
included the approved 70/30 AI reduction, that model lowers hours by at most about 12%, far less
than the gap.

## 5. What this means

- **School-like projects:** the total is +21–28%, and the React, Node and Flutter split is
  close. The result is usable as a first draft for review. Individual modules still need checking,
  because about two in five are within ±25%.
- **Ramsden-like projects**, with very detailed write-ups, a Python backend and a thin frontend:
  the estimate is 1.7–2× the human figure. Do not use it without review.
- **Overall:** the bot reliably delivers structure, completeness, technology allocation and
  formulas. Absolute hours are not yet reliable across project styles.

## 6. Recommended next steps

No hours, factors or rules were tuned to these two sheets; doing so would be overfitting. The
general fixes for the root causes are described in §8.

1. **Add more human-filled sheets**, especially ones with a Python backend and detailed
   write-ups. This is the largest lever.
   - Place them in `calibration/human_sheets/`.
   - Run `scripts/calibration.py build`.
   - Re-run this evaluation; with 4 or more sheets it costs about $0.05.
2. **Then test a calibration change** that ties hours to the human examples' scope rather than
   to description length. Keep it only if leave-one-out accuracy improves on sheets it was not
   tuned on.
3. **Optionally, reduce run-to-run variation** by estimating 3 times and taking the median per
   module. This costs about 3× (about $0.03 per sheet); decide after step 1.
4. **Measure manual time saved.** Record how long one manual estimate takes. The bot takes
   10–15 s plus review time, and each estimate records `elapsed_seconds`.

## 7. Limitations

- **Small sample:** two sheets, two projects, and one repeat each. The percentages describe
  these two projects only.
- **Productivity status unknown:** the human sheets may or may not include an AI-productivity
  reduction.
- **No manual timing:** time saved cannot be stated yet.
- **Text comparison is total-only:** module boundaries differ between the text and sheet
  formats, so modules cannot be matched.

## 8. Changes made after this evaluation (verified offline; accuracy not yet re-measured)

These are general fixes for the root causes in §4. None uses an hour cap, a reduction factor,
a project-specific rule or a value fitted to these two sheets.

| Root cause | Change | Where |
|---|---|---|
| Examples and target modules shown differently (§4.1) | One shared renderer for both, with item details and the same length limits. Measured offline: Ramsden target 191 words vs School examples 94 (was 22); School target 96 vs Ramsden examples 189 (was 29). | `models.module_text`, `engine`, `sheet_calibration` |
| Level raised by wording; small modules inflated (§4.1–4.2) | The AI must first record each module's scope (screens, operations, data entities, integrations, business rules, complexity) and then give hours that follow that scope. It is told that detailed wording about a standard feature adds little or no effort, and that reused patterns cost less. | `engine.SYSTEM_PROMPT`, answer schema |
| Reliance on example names; unfamiliar projects and technologies (§4.3–4.4) | Company norms computed from all human sheets for each role: the typical module, its middle range and its largest, plus a whole-module figure. They apply to any technology with the same role and to single-column sheets, and the AI is told how to proceed when a role has no examples. | `sheet_calibration.company_norms` |
| Few, large modules from text input (§3) | The text-to-features step keeps the requirements' own feature breakdown (never merging separately listed features) and each sub-item's detail, so text and sheet input reach the estimator in the same form. | `analyzer.FEATURE_PROMPT`, `analyzer._item` |
| Example selection | When examples must be shortened to fit, they are chosen evenly across the sheet's range of hours, so small and large modules are both represented within a fixed share (40%) of the input limit. | `sheet_calibration._spread` |

**Fixes from the first live Google Chat test (14 Dec 2026, 7 estimates):**

| Problem seen | Cause | Fix |
|---|---|---|
| The card's total disagreed with the sheet's own total (Demo 215 vs 232 h); no PM row on Demo, Lundvt or Pet Shack | The company template's "Analysis & Project Management" title was not recognised | Title added to the project-management row names (`sheet_layout.SUPPORT_LABELS`) |
| "Web Page Description" shown as a technology with 53 h; the page descriptions never reached the AI | A qualified description header was not recognised, and its word "web" matched a technology | Headers ending in description/details are description columns; a column holding sentences is never an hours column |
| Text request: 14 listed features merged into 4 modules; "50 retailer websites" got 45 h | The feature list merged a bulleted list; the estimate treated a quantity as one unit | Bulleted lists keep one module per feature and keep stated quantities; quantities multiply work (reuse lowers but never removes it) |
| PostgreSQL shown as a separate technology | The feature list made the database its own part | Databases, hosting and libraries belong to the part that uses them |

The sheet-reader fixes change nothing on the 7 sample sheets except these two problems (checked by
comparing the old and new reader). School and Ramsden came out close to the human figures in
Chat only because they are themselves in the calibration set, so they are not an independent
accuracy test.

The approved standards are unchanged: the supporting percentages, the productivity model (off
by default and applied once), the roles, the formulas and the sheet filling.

**Offline verification, without AI calls:**
- **Tests:** 121 pass, including new ones for identical rendering, the norms, the example size
  budget and range, older calibration files, the scope-before-hours schema and text sub-items.
- **Input size and cost:** every sample sheet (CRM, Demo, Pet Shack, School, Ramsden) and both
  test cases still fit one request, using 64–89 thousand of the 100 thousand-character limit.
  The worst case is about $0.03–0.04 per estimate, under the $0.10 cap.
- **Root cause:** confirmed from the first run's data, as reported in §4.

**Not yet verified:** whether accuracy and consistency actually improve. That needs one repeat
of the paid evaluation (6 estimates, about $0.06–0.10 expected, limit $0.50), which awaits
approval.
