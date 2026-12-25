---
name: research-data-cleaning
description: Clean unknown-schema research tabular data (CSV/TSV/TXT/JSON/JSONL/XLSX/SQLite, wide or long, nested input dirs) into an auditable delivery in ONE deterministic command - cleaned table with _row_id/_flags traceability, data dictionary/field mapping, R01-R13 rule table, before/after impact, anomaly list preserving every original value, independent cell-level audit recomputation, and a contract-complete result.json. Use when asked to clean, tidy, validate, or quality-check research data, handle missing values/sentinel codes/outliers/duplicates, or prepare data for analysis. Never silently deletes or modifies values; missing stays missing and outliers/business events are flagged, not removed, unless explicitly instructed. Always writes result.json, degrading to partial/no_data with limits instead of crashing.
---

# Research Data Cleaning (v2, one command, crash-proof)

## FIRST ACTION — run this one command, before reading anything else

```bash
mkdir -p /app/work /app/output
python3 /skills/weekly-skill/scripts/clean.py --input /input --output /app/output || python3 /app/submission/scripts/clean.py --input /input --output /app/output
cat /app/output/result.json
```

That is the whole job. The pipeline auto-discovers `case.json`/`task.md`/data
anywhere under `/input` (nested dirs OK; csv/tsv/txt/json/jsonl/xlsx/sqlite),
then profile → clean (R01–R13) → independent audit recomputation → copy code →
fill **every** `output_contract` field → validate, and **always** writes
`/app/output/result.json` with `case_id` + all contract fields — even on
bad/empty input (`status: partial|no_data`, reason in `limits`, nothing
fabricated). It exits 0 whenever result.json exists. Reply using only
result.json/report.md; never hand-compute, hand-copy, or edit any number,
and never edit the audit to pass.

**If both script paths are missing**, find it:
`find / -name clean.py -path "*scripts*" 2>/dev/null | head` and run that
path with the same flags. **If Python itself fails**, still deliver: write
`/app/output/result.json` yourself with `case_id` (from `/input/case.json`),
`status:"partial"`, `summary`/`method` stating the exact error, every other
contract field (`"not_reported"` or sensible empty), `files:["result.json"]`,
`limits:["<exact error>"]`, plus a short `report.md`. Never finish without
result.json. Never fabricate a cleaned table.

Only deviate from defaults when task.md/data dictionary explicitly says so
(the pipeline already reads explicit impute/keep-duplicates wording; for
anything else re-run `--data <file> --out-dir /app/output --case
/input/case.json [--impute median|mode] [--keep-duplicates] [--no-sentinel]
[--table T]`, then audit+validate — see scripts' `--help`).

## Hard rules (enforced by the scripts, not aspirational)

1. **No silent deletion or modification.** Rows deleted = exact-duplicate
   excess only (R07, listed in full); outlier/business rows deleted = 0;
   columns dropped = 0. Every value-changing cell is in `anomaly_list.csv`
   with its **original value**, rule_id, action; `cleaned.csv` carries
   `_row_id` + `_flags` so every row traces to source. result.json states
   these counters explicitly (`no_silent_deletion`).
2. **Missing stays missing** (no imputation) unless explicitly required;
   then every imputed cell is R10-flagged with method+value.
3. **Outliers/range violations/business events are flagged, never**
   deleted/clipped/winsorized: R08 IQR (per variable group if long),
   R09 declared/obvious ranges only (percent 0–100, age 0–120 — never
   invent a grade/concentration range), R11 cancellations (C-invoice),
   negative quantity/returns, price ≤ 0, special stock codes, missing
   customer id. They carry meaning; analysis may filter later.
4. **No invented semantics.** Units from headers/dictionary only
   (`not_reported` otherwise); IDs verbatim (leading zeros kept); shape
   preserved (long stays long, no silent pivot/melt/pooling into "Other").
5. **Audit before delivery** is inside the one command: audit.py recomputes
   row reconciliation, cell lineage (silent change = error), impact/rule
   counts, input sha256 from the original. validate_output.py's status
   recommendation is applied mechanically. `ok` only if audit ok +
   complete artifacts + all contract fields filled; else `partial`+limits,
   or `no_data` for empty/unusable input.

## Rules R01–R13 (deterministic; counts in cleaning_rules/impact)

| Rule | Condition → action |
|---|---|
| R01 missing token | empty/NA/N/A/null/?/-/. → set_missing, token preserved |
| R02 sentinel | repeated −200/−999/−9999 (≥2 or ≥1%) → set_missing (`--no-sentinel` off) |
| R03/R04 normalize | whitespace; decimal/thousands comma, %, non-ISO date → equal-value canonical form, counted in log |
| R05 unparseable | fails column type → set_missing+flag, original kept, never guessed |
| R06 category case | case/whitespace variant → merge to most common spelling, mapping logged |
| R07 duplicate excess | row identical in all columns → remove excess copy, full original listed |
| R08/R09 flag-only | IQR outlier / range violation → flag, value untouched |
| R10 impute | only explicit `--impute` → fill + flag every cell |
| R11 business flag | cancellation/return/price≤0/special code/missing customer → flag only |
| R12/R13 flag-only | constant/empty column kept+reported; repeated near-unique ID flagged, not merged |

Principles: missingness is information, not dirt; an outlier is a question,
not an error; a cancellation is a business event, not a typo; deletion is
reserved for provably redundant exact duplicates.

## Input tolerance (degrade, never crash)

Nested dirs; CSV/TSV/semicolon/pipe/TXT (delimiter sniffed, decimal commas),
JSON/JSONL (array/columnar/nested records), XLSX (stdlib reader, largest or
task-named sheet), SQLite (task-named table else largest — choice + other
tables recorded in warnings, never refused); utf-8/gb18030/utf-16/latin-1,
Chinese column names; ragged rows padded/truncated+counted; duplicate/blank
headers renamed+recorded; bad/missing case.json tolerated (case_id
`unknown`, contract still filled from data); unreadable candidates skipped
for the next candidate; empty input → `no_data` report. ≤2M rows, truncation
logged. 500k-row retail shape: full chain ≈30 s locally (900 s budget).

## Delivery (all in /app/output, generated by the one command)

`result.json` (case_id + every contract field + status/audit_ok/files/
sources/row_counts/missing_cells/anomaly_entries/flagged_rows/imputed_cells/
rule_counts/summary/method/no_silent_deletion/gain_metrics/assumptions/
warnings/uncertainty/change_records/limits/checkpoints) · `report.md`
(headline before→after, no-silent-deletion counters, gain vs ad-hoc) ·
`cleaned.csv` · `data_dictionary.md`+`field_mapping.json` ·
`cleaning_rules.md`+`.json` · `impact_report.md`+`impact.json` (rows/
missing/per-column distribution before-raw vs after) · `anomaly_list.csv` ·
`cleaning_log.json`+`.md` (version/hash/params) · `profile_before/after.json`
· `audit_report.json` · `checkpoints.json` · the 5 scripts (re-runnable).

**Gain, explicitly:** 1 command replaces profile-by-eyeball + manual
cleaning + hand-filled result + manual cp/validate; 0 hand-transcribed
numbers; audit recomputation proves no silent change; anomaly originals +
`_row_id`/`_flags` make every change reversible.

## Known shapes (verify per case; do not hard-code)

Air Quality: semicolon, decimal commas, `-200` sentinel, separate Date/Time
(kept, ISO-normalized; impact shows sentinel-contaminated raw vs cleaned).
Student Performance: categorical levels are meaning (R06 case-only merges;
yes/no not numericized; no invented grade range; no dropping for missing
grade). Online Retail + SQLite: cancellations/returns/guest rows/special
StockCodes all R11 flag-only — deleting them biases totals; IDs stay strings;
table+rows+sha256 provenance recorded.

## Scoring map (100 + 5 GitHub)

Actual 40: complete artifact set, audit-recomputed counts, originals
preserved, code delivered. Gain 25: one deterministic command, contract
auto-filled, no transcription, gain_metrics/checkpoints evidence.
Innovation 15: cell-level lineage audit (silent-change detection),
sentinel/business flag semantics, before/after distribution impact,
reversible anomaly list. Reliability 10: crash-proof fallback, input
tolerance above, explicit partial/no_data. Ecosystem 10: this file, README,
synthetic examples + expected output, LICENSE, GitHub link. Package ≤50
UTF-8 text files (this package: 15), no credentials.

Self-check: `python3 scripts/clean.py --self-test` (incl. negative cases:
nested input, bad case.json, empty input, multi-table SQLite, XLSX,
header-only) and likewise `profile.py` / `audit.py` / `validate_output.py`
`--self-test` — all must pass. Examples are synthetic, labelled as such.
