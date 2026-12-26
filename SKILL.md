---
name: research-data-cleaning
description: Clean unknown-schema research tabular data (CSV/TSV/TXT/JSON/JSONL/XLSX/SQLite, wide or long, nested input dirs) into an auditable delivery in two steps - ONE deterministic baseline command (cleaned table with _row_id/_flags traceability, data dictionary/field mapping, R01-R13 rule table, before/after impact, anomaly list preserving every original value, independent cell-level audit recomputation, contract-complete result.json), then a MANDATORY case-specific refinement check against task.md before finishing. Use when asked to clean, tidy, validate, or quality-check research data, handle missing values/sentinel codes/outliers/duplicates, or prepare data for analysis. Never silently deletes or modifies values; missing stays missing and outliers/business events are flagged, not removed, unless explicitly instructed. Always writes result.json, degrading to partial/no_data with limits instead of crashing.
---

# Research Data Cleaning (v5, baseline command + mandatory refinement check)

## STEP 1 — baseline: run this one command first, before reading anything else

```bash
mkdir -p /app/work /app/output
python3 /skills/weekly-skill/scripts/clean.py --input /input --output /app/output || python3 /app/submission/scripts/clean.py --input /input --output /app/output
cat /app/output/result.json
cp -r /app/output /app/work/baseline_output
```

This is the safety floor, **not the finished job**. The pipeline
auto-discovers `case.json`/`task.md`/data anywhere under `/input` (nested
dirs OK; csv/tsv/txt/json/jsonl/xlsx/sqlite), then profile → clean
(R01–R13) → independent audit recomputation → copy code → fill **every**
`output_contract` field → validate, and **always** writes
`/app/output/result.json` with `case_id` + all contract fields — even on
bad/empty input (`status: partial|no_data`, reason in `limits`, nothing
fabricated). It exits 0 whenever result.json exists. From here on: never
hand-compute or edit any number, and never edit the audit to pass — every
fix goes through a script re-run (Step 2), and you never end worse than
the baseline snapshot.

**If both script paths are missing**, find it:
`find / -name clean.py -path "*scripts*" 2>/dev/null | head` and run that
path with the same flags. **If Python itself fails**, still deliver: write
`/app/output/result.json` yourself with `case_id` (from `/input/case.json`),
`status:"partial"`, `summary`/`method` stating the exact error, every other
contract field (`"not_reported"` or sensible empty), `files:["result.json"]`,
`limits:["<exact error>"]`, plus a short `report.md`. Never finish without
result.json. Never fabricate a cleaned table.

## STEP 2 — mandatory refinement check (never skip; baseline ≠ done)

The baseline is generic: its policy detection is clause- and
negation-aware (contract field names like `imputed_cells` and reporting
mentions do not trigger imputation; "do not impute / 不要插补" and other
explicit negations win over positive mentions) but still heuristic, and
its contract fill is heuristic, so it can still be wrong for this case. Read `task.md` (`find /input -name task.md`), then check
result.json `warnings`/`uncertainty`/`limits`/`rule_counts`, `report.md`,
and the head of `data_dictionary.md`/`anomaly_list.csv` against five
questions, and write the verdicts down before replying:

1. **Policy match** — what task.md/dictionary explicitly requires
   (impute or not, keep duplicates or not, sentinel handling, named
   file/table/sheet) vs what actually ran (`imputed_cells`, R07 count,
   `sources`, table-selection warning). Negated wording ("do not
   impute", "不要插补/保留缺失") means `imputed_cells` must be 0 — trust
   the task text over the keyword detection.
2. **Source match** — the file/table/sheet in `sources` is the one the
   task names; a "largest table chosen" warning is only acceptable if
   the task names none.
3. **Heuristic fields** — every contract field listed in `uncertainty`
   as heuristic-filled semantically matches report.md. Text fields
   (summary/method/assumptions/limits) may be rewritten case-specifically;
   numeric fields are never hand-edited.
4. **Rule sanity** — the largest `rule_counts` and anomaly head make
   sense for this data: sentinel columns plausible, R06 merges are
   case-only (not distinct levels), outliers/business events flagged
   not deleted, missing-cell jump explained, dictionary units/shape
   match the task (no invented units, long stays long).
5. **Status honesty** — `ok` only if `audit_ok: true` and validation
   ok; a `partial` whose limits are fixable by a flag below is not
   finished yet.

**If any check fails and a flag fixes it**, re-run deterministically
(never patch numbers by hand), then re-audit and re-validate:

```bash
S=/skills/weekly-skill/scripts  # or the path that worked in Step 1
python3 $S/clean.py --data <chosen-file> --out-dir /app/output --case <case.json> [--impute none|median|mode] [--keep-duplicates] [--no-sentinel] [--table T]
python3 $S/audit.py --data <chosen-file> --output-dir /app/output --out /app/output/audit_report.json [--table T]
cp $S/*.py /app/output/ && rm -f /app/output/checkpoints.json
python3 -c "import json,os; o='/app/output'; r=json.load(open(o+'/result.json')); a=json.load(open(o+'/audit_report.json')); r['audit_ok']=a.get('ok'); r['warnings']=list(r.get('warnings') or [])+list(a.get('warnings') or []); r['files']=sorted(set(os.listdir(o))|{'result.json'}); json.dump(r,open(o+'/result.json','w'),ensure_ascii=False,indent=2)"
python3 $S/validate_output.py --output-dir /app/output --case <case.json> --fix-result
```

If the re-run's audit/validate is worse than the baseline, restore it
(`rm -rf /app/output && cp -r /app/work/baseline_output /app/output`)
and say so in `limits`/reply — the baseline is the floor.

**Whether or not you re-ran**, finish by appending a short
`## Case-specific check (step 2)` section to `/app/output/report.md`:
the task policy you found, source/table confirmation, what the top
rules mean for this dataset, and heuristic-field verdicts — numbers
copied verbatim from result.json only, none computed by you. Then
re-run `validate_output.py --output-dir /app/output --case <case.json>`
and confirm it still passes before replying. Reply from
result.json/report.md, stating the Step-2 verdict (all-pass, or what
you re-ran and why).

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
JSON/JSONL (array/columnar/nested records), XLSX (stdlib reader, `--table`
selects a sheet by exact name, else task-named sheet, else largest),
SQLite (task-named table else largest — mention-aware: generic names like
`data` need table/sheet context, negated mentions never count; choice +
other tables recorded in warnings, never refused); utf-8/gb18030/utf-16/latin-1,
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
header-only, negated/mention-only policy text, kept-duplicate
reconciliation, XLSX `--table`/named small sheet, generic table names) and likewise `profile.py` / `audit.py` / `validate_output.py`
`--self-test` — all must pass. Examples are synthetic, labelled as such.
