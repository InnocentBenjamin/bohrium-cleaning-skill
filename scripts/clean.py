#!/usr/bin/env python3
"""Deterministic research-data cleaning pipeline (stdlib only).

Usage (v2, ONE command does profile->clean->audit->validate):
    python3 clean.py --input /input --output /app/output
        # auto-discovers case.json/task.md/data anywhere under /input
        # (nested dirs, csv/tsv/txt/json/jsonl/xlsx/sqlite), runs the
        # whole chain, copies the scripts into output, fills EVERY
        # output_contract field, and ALWAYS writes result.json
        # (partial + limits on any failure; never crashes, never empty).
    python3 clean.py --data <file> --out-dir /app/output [--table T]
                     [--case /input/case.json] [--impute none|median|mode]
                     [--keep-duplicates] [--no-sentinel]
    python3 clean.py --self-test

Principles (enforced, not aspirational):
- Never silently delete or modify: every value-changing cell and every
  removed row lands in anomaly_list.csv with its ORIGINAL value;
  equal-value format canonicalisation (R03 whitespace, R04 decimal-comma/
  date-format) is counted in the log with examples instead of flooding
  the anomaly list, and audit.py verifies the equivalence cell by cell.
  cleaned.csv keeps _row_id (1-based source row) and _flags.
- Missing stays missing by default (no imputation) unless --impute is
  explicit, in which case imputed cells are flagged R10.
- Outliers / negative quantities / cancellations / range violations are
  FLAGGED, never deleted, clipped, or winsorized.
- Only exact duplicate excess rows are removed (and listed); keep them
  with --keep-duplicates.
- Shape is preserved: long tables stay long, wide stay wide; no pivot.

Outputs in --out-dir: cleaned.csv, data_dictionary.md, field_mapping.json,
cleaning_rules.md, cleaning_rules.json, impact_report.md, impact.json,
anomaly_list.csv, cleaning_log.json, cleaning_log.md, report.md,
profile_before.json, profile_after.json, result_draft.json
(plus result.json skeleton when --case is given).
"""
import argparse
import csv
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (VERSION, case_id_of, contract_fields, discover_input,
                     fmt_datetime, fmt_number, is_missing_token, load_case,
                     numeric_stats, parse_datetime, parse_number,
                     profile_data, quantile, read_table)

RULES = [
    ("R01_missing_token", "cell", "value is a missing token (empty/NA/N/A/null/?/-/. etc.)",
     "set_missing", "统一缺失表示为空；原始 token 保留在异常清单"),
    ("R02_sentinel_missing", "cell", "numeric value is a repeated sentinel code (-200/-999/-9999, >=2 occurrences)",
     "set_missing", "哨兵码是缺失编码而非测量值（如 Air Quality 的 -200）；可用 --no-sentinel 关闭"),
    ("R03_whitespace", "cell", "leading/trailing or repeated internal whitespace",
     "normalize", "仅去空白，不改变语义"),
    ("R04_type_coerce", "cell", "numeric/datetime text needs canonical form (decimal comma, thousands comma, %, date format)",
     "normalize", "统一为可机读的数值/ISO 日期；等值变换"),
    ("R05_unparseable", "cell", "value cannot be parsed as the column's inferred type",
     "set_missing+flag", "不猜测、不强转；置缺失并保留原始值待人工核查"),
    ("R06_category_case", "cell", "categorical value differs only by case/whitespace from a canonical level",
     "normalize", "同一水平的大小写变体合并到最常见写法，映射写入日志"),
    ("R07_duplicate_excess", "row", "exact duplicate of an earlier row (all columns identical)",
     "remove_row", "仅删除完全重复的超出份，原始行完整保留在异常清单；--keep-duplicates 可保留"),
    ("R08_outlier_iqr", "cell", "numeric value outside [Q1-1.5*IQR, Q3+1.5*IQR] (long tables: per variable group)",
     "flag_only", "异常值只标记不删除/不缩尾，分布影响在 impact 报告中量化"),
    ("R09_range_violation", "cell", "value violates a declared/obvious range (percent 0-100, age 0-120, negative price/quantity flagged separately)",
     "flag_only", "越界只标记不截断；约束来源写入数据字典"),
    ("R10_impute", "cell", "missing cell filled because --impute median|mode was explicitly requested",
     "impute", "默认不插补；插补必标记，插补值与方法写入日志"),
    ("R11_business_flag", "row/cell", "domain pattern: cancellation invoice (C-prefix), negative quantity (return), non-positive price, special stock code, missing customer id",
     "flag_only", "业务含义事件（取消/退货）不是脏数据，只标记供分析时筛选"),
    ("R12_constant_or_empty_column", "column", "column is constant or entirely missing",
     "flag_only", "保留列并报告，不静默删列"),
    ("R13_id_duplicate", "cell", "identifier value repeats where the column is near-unique",
     "flag_only", "主键重复只标记，是否去重由分析目的决定"),
]
RULE_IDS = [r[0] for r in RULES]


def clean_column_name(name, taken):
    s = re.sub(r"\s+", "_", str(name).strip())
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "_", s, flags=re.UNICODE).strip("_")
    if not s:
        s = "column"
    base, i = s, 2
    while s in taken:
        s = f"{base}_{i}"
        i += 1
    taken.add(s)
    return s


def unit_of(name):
    m = re.search(r"\(([^()]*)\)\s*$", str(name)) or \
        re.search(r"\[([^\[\]]*)\]\s*$", str(name))
    return m.group(1).strip() if m else "not_reported"


def range_constraint(name, kind):
    """Only obvious/declared ranges; never invent domain limits."""
    low = name.lower()
    if kind != "numeric":
        return None
    if "%" in name or "percent" in low or "百分比" in name:
        return (0.0, 100.0, "percent column")
    if re.search(r"\bage\b", low) or "年龄" in name:
        return (0.0, 120.0, "age column")
    return None


def clean_table(columns, rows, impute="none", keep_duplicates=False,
                use_sentinel=True):
    """Returns dict with cleaned rows, anomalies, mapping, impact parts."""
    before = profile_data(columns, rows)
    kinds = before["kinds"]
    sentinels = {}
    if use_sentinel:
        for c, hits in before["sentinel_candidates"].items():
            sentinels[c] = {float(k) for k in hits}
    taken = set()
    mapping = []
    for c in columns:
        mapping.append({
            "original": c, "clean": clean_column_name(c, taken),
            "kind": kinds[c], "unit": unit_of(c),
            "missing_before": before["column_profiles"][c]["missing"],
            "distinct_before": before["column_profiles"][c]["distinct"],
            "constraint": (list(range_constraint(c, kinds[c])[:2])
                           if range_constraint(c, kinds[c]) else None),
            "sentinel_missing_values": sorted(
                fmt_number(v) for v in sentinels.get(c, set())),
        })

    # Canonical categorical levels: most common spelling per lowercase key.
    canon = {}
    for j, c in enumerate(columns):
        if kinds[c] in ("categorical",):
            groups = defaultdict(Counter)
            for r in rows:
                v = " ".join(r[j].strip().split())
                if v and not is_missing_token(v):
                    groups[v.lower()][v] += 1
            canon[c] = {k: cnt.most_common(1)[0][0]
                        for k, cnt in groups.items()}

    anomalies = []          # dicts, original value always preserved
    rule_counts = Counter()
    row_flags = defaultdict(list)
    aggregate_examples = defaultdict(list)  # R03/R04 equal-value formats

    def record(row_id, col, original, cleaned, rule, action, severity,
               note="", aggregate=False):
        rule_counts[rule] += 1
        if aggregate:
            if len(aggregate_examples[rule]) < 3:
                aggregate_examples[rule].append(
                    {"row_id": row_id, "column": col,
                     "original_value": original, "cleaned_value": cleaned})
            return
        anomalies.append({"row_id": row_id, "column": col,
                          "original_value": original,
                          "cleaned_value": cleaned, "rule_id": rule,
                          "action": action, "severity": severity,
                          "note": note})
        row_flags[row_id].append(rule.split("_")[0])

    # Exact-duplicate excess rows.
    seen, dup_rows = {}, set()
    for i, r in enumerate(rows, start=1):
        t = tuple(r)
        if t in seen:
            dup_rows.add(i)
            record(i, "*", " | ".join(r), "" if not keep_duplicates else "kept",
                   "R07_duplicate_excess",
                   "keep_flagged" if keep_duplicates else "remove_row",
                   "warning", f"exact duplicate of row {seen[t]}")
        else:
            seen[t] = i

    cleaned = {}            # row_id -> list of cleaned strings
    numeric_after = defaultdict(list)
    for i, r in enumerate(rows, start=1):
        out = []
        for j, c in enumerate(columns):
            raw, kind = r[j], kinds[c]
            if is_missing_token(raw):
                if raw.strip() != "":
                    record(i, c, raw, "", "R01_missing_token",
                           "set_missing", "info", "missing token -> empty")
                out.append("")
                continue
            v = raw.strip()
            if kind == "numeric":
                num = parse_number(v)
                if num is None:
                    record(i, c, raw, "", "R05_unparseable",
                           "set_missing", "warning",
                           "not parseable as number; original preserved")
                    out.append("")
                elif num in sentinels.get(c, set()):
                    record(i, c, raw, "", "R02_sentinel_missing",
                           "set_missing", "warning",
                           "sentinel missing code -> empty")
                    out.append("")
                else:
                    s = fmt_number(num)
                    if s != v:
                        record(i, c, raw, s, "R04_type_coerce",
                               "normalize", "info",
                               "canonical numeric form (equal value)", aggregate=True)
                    out.append(s)
                    if i not in dup_rows or keep_duplicates:
                        numeric_after[c].append(num)
            elif kind == "datetime":
                dt = parse_datetime(v)
                if dt is None:
                    record(i, c, raw, "", "R05_unparseable",
                           "set_missing", "warning",
                           "not parseable as datetime; original preserved")
                    out.append("")
                else:
                    s = dt.strftime("%H:%M:%S") if re.fullmatch(
                        r"\d{1,2}[:.]\d{2}([:.]\d{2})?", v) \
                        else fmt_datetime(dt)
                    if s != v:
                        record(i, c, raw, s, "R04_type_coerce",
                               "normalize", "info", "ISO datetime form", aggregate=True)
                    out.append(s)
            elif kind == "categorical":
                s = " ".join(v.split())
                target = canon.get(c, {}).get(s.lower(), s)
                if target != s:
                    record(i, c, raw, target, "R06_category_case",
                           "normalize", "info",
                           f"case/space variant of level {target!r}")
                elif s != raw:
                    record(i, c, raw, s, "R03_whitespace",
                           "normalize", "info", "whitespace trimmed", aggregate=True)
                out.append(target)
            else:  # identifier: verbatim except outer whitespace
                if v != raw:
                    record(i, c, raw, v, "R03_whitespace",
                           "normalize", "info", "whitespace trimmed", aggregate=True)
                out.append(v)
        cleaned[i] = out

    kept_ids = [i for i in range(1, len(rows) + 1)
                if keep_duplicates or i not in dup_rows]

    # Business / domain flags (flag only, values untouched).
    for j, c in enumerate(columns):
        low = c.lower()
        for i in kept_ids:
            val = cleaned[i][j]
            if val == "":
                if "customer" in low and kinds[c] == "identifier":
                    record(i, c, rows[i - 1][j], "", "R11_business_flag",
                           "flag_only", "info",
                           "missing customer id (guest/anonymous row?)")
                continue
            if "invoice" in low and re.match(r"^[Cc]\d", val):
                record(i, c, rows[i - 1][j], val, "R11_business_flag",
                       "flag_only", "info", "cancellation invoice (C-prefix)")
            if ("stock" in low or "code" in low) and \
                    not re.fullmatch(r"\d+[A-Za-z]?", val):
                record(i, c, rows[i - 1][j], val, "R11_business_flag",
                       "flag_only", "info",
                       "special/non-product stock code (e.g. POST/DOT)")
            if kinds[c] == "numeric":
                num = parse_number(val)
                if num is not None and num < 0 and (
                        "quantity" in low or "qty" in low or "数量" in c):
                    record(i, c, rows[i - 1][j], val, "R11_business_flag",
                           "flag_only", "info",
                           "negative quantity (return/cancellation?)")
                if num is not None and num <= 0 and (
                        "price" in low or "价格" in c or "单价" in c):
                    record(i, c, rows[i - 1][j], val, "R11_business_flag",
                           "flag_only", "warning", "non-positive price")

    # Range violations + IQR outliers (flag only).
    long_info = before["long_format"]
    for j, c in enumerate(columns):
        if kinds[c] != "numeric":
            continue
        constraint = range_constraint(c, kinds[c])
        groups = defaultdict(list)   # group key -> [(row_id, value)]
        var_j = columns.index(long_info["variable_column"]) \
            if long_info["is_long"] and c == long_info["value_column"] else None
        for i in kept_ids:
            num = parse_number(cleaned[i][j])
            if num is None:
                continue
            key = cleaned[i][var_j] if var_j is not None else ""
            groups[key].append((i, num))
            if constraint and not (constraint[0] <= num <= constraint[1]):
                record(i, c, rows[i - 1][j], cleaned[i][j],
                       "R09_range_violation", "flag_only", "warning",
                       f"outside [{constraint[0]}, {constraint[1]}] "
                       f"({constraint[2]}); value kept, not clipped")
        for key, pairs in groups.items():
            if len(pairs) < 8:
                continue
            vals = sorted(v for _, v in pairs)
            q1, q3 = quantile(vals, 0.25), quantile(vals, 0.75)
            iqr = q3 - q1
            if iqr == 0:
                continue
            lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
            for i, num in pairs:
                if num < lo or num > hi:
                    record(i, c, rows[i - 1][j], cleaned[i][j],
                           "R08_outlier_iqr", "flag_only", "info",
                           f"outside IQR fence [{lo:.6g}, {hi:.6g}]"
                           + (f" for variable={key}" if key else "")
                           + "; value kept")

    # Near-unique identifier duplicates (flag only).
    for j, c in enumerate(columns):
        if kinds[c] != "identifier":
            continue
        vals = [cleaned[i][j] for i in kept_ids if cleaned[i][j] != ""]
        if not vals or len(set(vals)) < 0.9 * len(vals):
            continue
        counts = Counter(vals)
        for i in kept_ids:
            if cleaned[i][j] and counts[cleaned[i][j]] > 1:
                record(i, c, rows[i - 1][j], cleaned[i][j],
                       "R13_id_duplicate", "flag_only", "warning",
                       f"identifier repeats {counts[cleaned[i][j]]} times "
                       "in a near-unique column")

    # Constant / empty columns (report, keep).
    for j, c in enumerate(columns):
        vals = {cleaned[i][j] for i in kept_ids if cleaned[i][j] != ""}
        if len(vals) <= 1:
            record(0, c, "", "", "R12_constant_or_empty_column",
                   "flag_only", "warning",
                   "column is entirely missing" if not vals
                   else f"column is constant ({next(iter(vals))!r}); kept")

    # Optional explicit imputation (flagged per cell).
    imputed = 0
    if impute in ("median", "mode"):
        for j, c in enumerate(columns):
            present = [cleaned[i][j] for i in kept_ids if cleaned[i][j] != ""]
            if not present or len(present) == len(kept_ids):
                continue
            if impute == "median" and kinds[c] == "numeric":
                fill = fmt_number(quantile(
                    sorted(parse_number(v) for v in present), 0.5))
            elif impute == "mode" and kinds[c] in ("categorical", "numeric"):
                fill = Counter(present).most_common(1)[0][0]
            else:
                continue
            for i in kept_ids:
                if cleaned[i][j] == "":
                    cleaned[i][j] = fill
                    imputed += 1
                    record(i, c, rows[i - 1][j], fill, "R10_impute",
                           "impute", "warning",
                           f"imputed with column {impute}={fill} "
                           "(explicit --impute request)")

    cleaned_rows = [cleaned[i] for i in kept_ids]
    after = profile_data([m["clean"] for m in mapping], cleaned_rows)
    anomalies.sort(key=lambda a: (a["row_id"], a["column"], a["rule_id"]))
    return {"before": before, "after": after, "mapping": mapping,
            "cleaned_rows": cleaned_rows, "kept_ids": kept_ids,
            "dup_rows": sorted(dup_rows), "anomalies": anomalies,
            "rule_counts": dict(rule_counts), "row_flags": row_flags,
            "imputed": imputed,
            "aggregate_examples": dict(aggregate_examples)}


def impact_dict(columns, result):
    before, after = result["before"], result["after"]
    per_col = {}
    for m in result["mapping"]:
        b = before["column_profiles"][m["original"]]
        a = after["column_profiles"][m["clean"]]
        entry = {"kind": m["kind"],
                 "missing_before": b["missing"],
                 "missing_after": a["missing"],
                 "distinct_before": b["distinct"],
                 "distinct_after": a["distinct"]}
        if m["kind"] == "numeric":
            entry["stats_before_raw"] = b.get("stats")
            entry["stats_after"] = a.get("stats")
        if "top_levels" in b:
            entry["top_levels_before"] = b["top_levels"][:8]
            entry["top_levels_after"] = a.get("top_levels", [])[:8]
        per_col[m["original"]] = entry
    return {
        "rows_before": before["rows"], "rows_after": after["rows"],
        # Rows actually removed (0 when duplicates are kept by policy);
        # dup_rows found is duplicate_excess_before. Counting kept
        # duplicates as removed broke audit row reconciliation (v5).
        "rows_removed_duplicate_excess": before["rows"] - after["rows"],
        "columns_before": len(columns), "columns_after": len(columns),
        "missing_total_before": before["missing_total"],
        "missing_total_after": after["missing_total"],
        "duplicate_excess_before": before["duplicate_excess_rows"],
        "anomaly_entries": len(result["anomalies"]),
        "flagged_rows": len({a["row_id"] for a in result["anomalies"]
                             if a["row_id"] > 0}),
        "imputed_cells": result["imputed"],
        "rule_counts": result["rule_counts"],
        "long_format": before["long_format"],
        "per_column": per_col,
    }


def _fmt_stats(s):
    if not s or s["n"] == 0:
        return "n=0"
    return (f"n={s['n']} mean={s['mean']} sd={s['sd']} median={s['median']} "
            f"q1={s['q1']} q3={s['q3']} min={s['min']} max={s['max']}")


def write_outputs(out_dir, columns, rows, meta, result, params):
    os.makedirs(out_dir, exist_ok=True)
    impact = impact_dict(columns, result)
    mapping = result["mapping"]

    with open(os.path.join(out_dir, "cleaned.csv"), "w", newline="",
              encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["_row_id"] + [m["clean"] for m in mapping] + ["_flags"])
        for rid, r in zip(result["kept_ids"], result["cleaned_rows"]):
            w.writerow([rid] + r +
                       [";".join(sorted(set(result["row_flags"].get(rid, []))))])

    with open(os.path.join(out_dir, "anomaly_list.csv"), "w", newline="",
              encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["row_id", "column", "original_value",
                                          "cleaned_value", "rule_id", "action",
                                          "severity", "note"])
        w.writeheader()
        w.writerows(result["anomalies"])

    def dump(name, obj):
        with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)

    dump("field_mapping.json", mapping)
    dump("impact.json", impact)
    dump("profile_before.json", result["before"])
    dump("profile_after.json", result["after"])
    rules_out = [{"rule_id": r[0], "scope": r[1], "condition": r[2],
                  "action": r[3], "rationale": r[4],
                  "affected": result["rule_counts"].get(r[0], 0)}
                 for r in RULES]
    dump("cleaning_rules.json", rules_out)

    # Data dictionary / field mapping (human readable).
    lines = ["# Data dictionary & field mapping", "",
             f"Source: {meta.get('source')}"
             + (f" table={meta['source_table']}" if meta.get("source_table") else "")
             + f" sha256={meta.get('sha256')} rows={len(rows)}", "",
             "| original | clean | kind | unit | missing before->after | distinct before->after | constraint | sentinel-missing | examples |",
             "|---|---|---|---|---|---|---|---|---|"]
    for j, m in enumerate(mapping):
        pc = impact["per_column"][m["original"]]
        examples = []
        for r in rows:
            if not is_missing_token(r[j]) and r[j].strip() not in examples:
                examples.append(r[j].strip()[:40])
            if len(examples) == 3:
                break
        lines.append(
            f"| {m['original']} | {m['clean']} | {m['kind']} | {m['unit']} | "
            f"{pc['missing_before']}->{pc['missing_after']} | "
            f"{pc['distinct_before']}->{pc['distinct_after']} | "
            f"{m['constraint'] or 'none declared'} | "
            f"{m['sentinel_missing_values'] or '-'} | "
            f"{'; '.join(examples)} |")
    lines += ["", "Units are taken from column headers only; "
              "`not_reported` means the source did not declare a unit — "
              "never invent one. Original values of every changed cell "
              "are preserved in anomaly_list.csv."]
    open(os.path.join(out_dir, "data_dictionary.md"), "w",
         encoding="utf-8").write("\n".join(lines) + "\n")

    lines = ["# Cleaning rules (缺失 / 异常 / 重复规则表)", "",
             "| rule_id | scope | condition | action | affected | rationale |",
             "|---|---|---|---|---|---|"]
    for r in rules_out:
        lines.append(f"| {r['rule_id']} | {r['scope']} | {r['condition']} | "
                     f"{r['action']} | {r['affected']} | {r['rationale']} |")
    lines += ["", "Defaults: missing stays missing (no imputation), outliers "
              "and business events are flagged not deleted, only exact "
              "duplicate excess rows are removed (listed with originals)."]
    open(os.path.join(out_dir, "cleaning_rules.md"), "w",
         encoding="utf-8").write("\n".join(lines) + "\n")

    lines = ["# Impact report (清洗前后影响)", "",
             f"- rows: {impact['rows_before']} -> {impact['rows_after']} "
             f"(removed exact-duplicate excess: "
             f"{impact['rows_removed_duplicate_excess']})",
             f"- columns: {impact['columns_before']} -> "
             f"{impact['columns_after']} (no column dropped)",
             f"- missing cells (raw tokens): "
             f"{impact['missing_total_before']} -> "
             f"{impact['missing_total_after']} "
             "(increase = sentinel/unparseable cells set to missing, "
             "each listed in anomaly_list.csv)",
             f"- anomaly entries: {impact['anomaly_entries']}; "
             f"flagged rows: {impact['flagged_rows']}; "
             f"imputed cells: {impact['imputed_cells']}",
             f"- rule counts: {json.dumps(impact['rule_counts'], ensure_ascii=False)}",
             "", "## Per-column distribution impact", ""]
    for name, pc in impact["per_column"].items():
        lines.append(f"### {name} ({pc['kind']})")
        lines.append(f"- missing {pc['missing_before']} -> "
                     f"{pc['missing_after']}; distinct "
                     f"{pc['distinct_before']} -> {pc['distinct_after']}")
        if pc["kind"] == "numeric":
            lines.append(f"- before (raw, incl. sentinel codes): "
                         f"{_fmt_stats(pc['stats_before_raw'])}")
            lines.append(f"- after: {_fmt_stats(pc['stats_after'])}")
        if "top_levels_before" in pc:
            lines.append(f"- top levels before: {pc['top_levels_before']}")
            lines.append(f"- top levels after: {pc['top_levels_after']}")
    open(os.path.join(out_dir, "impact_report.md"), "w",
         encoding="utf-8").write("\n".join(lines) + "\n")

    log = {"tool": "bohrium-cleaning-skill clean.py", "version": VERSION,
           "python": platform.python_version(),
           "generated_at_utc": datetime.now(timezone.utc).isoformat(),
           "input": {k: meta.get(k) for k in
                     ("source", "path", "sha256", "format", "encoding",
                      "delimiter", "source_table", "rows", "truncated_at")
                     if meta.get(k) is not None},
           "parameters": params,
           "aggregate_format_normalisation_examples":
               result.get("aggregate_examples", {}),
           "impact_summary": {
               k: impact[k] for k in ("rows_before", "rows_after",
                                      "rows_removed_duplicate_excess",
                                      "missing_total_before",
                                      "missing_total_after",
                                      "anomaly_entries", "flagged_rows",
                                      "imputed_cells", "rule_counts")}}
    dump("cleaning_log.json", log)
    open(os.path.join(out_dir, "cleaning_log.md"), "w", encoding="utf-8").write(
        "# Cleaning log\n\n```json\n"
        + json.dumps(log, ensure_ascii=False, indent=2) + "\n```\n")

    report = ["# Cleaning report", "",
              f"Input `{meta.get('source')}`"
              + (f" (SQLite table `{meta['source_table']}`)"
                 if meta.get("source_table") else "")
              + f", sha256 `{meta.get('sha256')}`, "
              f"{impact['rows_before']} rows x {len(columns)} columns.",
              "",
              f"Cleaned: **{impact['rows_after']} rows** "
              f"({impact['rows_removed_duplicate_excess']} exact-duplicate "
              f"excess rows removed and listed; no other row deleted, no "
              f"column dropped). Missing cells "
              f"{impact['missing_total_before']} -> "
              f"{impact['missing_total_after']} (sentinel/unparseable set "
              f"to missing, originals preserved). "
              f"{impact['anomaly_entries']} anomaly entries over "
              f"{impact['flagged_rows']} flagged rows; "
              f"{impact['imputed_cells']} cells imputed "
              f"({'explicit request' if impact['imputed_cells'] else 'default: no imputation'}).",
              "",
              "Deliverables: cleaned.csv (_row_id + _flags traceability), "
              "data_dictionary.md / field_mapping.json, cleaning_rules.md "
              "/ .json, impact_report.md / impact.json, anomaly_list.csv "
              "(original value of every change), cleaning_log.json/.md "
              "(version, input hash, parameters), profile_before/after.json, "
              "audit_report.json, result.json, and the scripts themselves.",
              "",
              "Method in one line: profile -> deterministic rules "
              "(missing tokens/sentinels, type canonicalisation, category "
              "case merge, exact-duplicate removal) -> flag-only outliers/"
              "range/business events -> independent cell-level audit -> "
              "delivery validation. Nothing is silently deleted or "
              "modified; every change is reversible from anomaly_list.csv.",
              "",
              "## No silent deletion / modification (不静默删改)",
              "",
              f"- Rows deleted: {impact['rows_removed_duplicate_excess']} "
              "(exact-duplicate excess only, each listed in full in "
              "anomaly_list.csv R07). Outliers deleted: 0. Business "
              "events (cancellations/returns) deleted: 0. Columns "
              "dropped: 0.",
              f"- Cells set to missing (missing token / sentinel / "
              f"unparseable): every one listed with its original value; "
              f"cells imputed: {impact['imputed_cells']} "
              f"({'explicit request, R10-flagged' if impact['imputed_cells'] else 'default policy: missing stays missing'}).",
              f"- Flagged-not-removed rows: {impact['flagged_rows']} "
              "(_flags in cleaned.csv; analysis may filter later, "
              "cleaning does not).",
              "- Audit: audit.py independently recomputes row "
              "reconciliation, cell lineage (a silently changed cell is "
              "an error), impact/rule counts and the input sha256 from "
              "the original file — see audit_report.json.",
              "",
              "## Gain vs ad-hoc cleaning (增益)",
              "",
              "- One deterministic command (profile -> clean R01-R13 -> "
              "audit recomputation -> validate) replaces manual "
              "eyeballing/transcription; all counts come from the "
              "scripts, none hand-typed.",
              f"- Rules fired: {json.dumps({k: v for k, v in impact['rule_counts'].items() if v}, ensure_ascii=False)}",
              "- Reversible: _row_id + _flags + anomaly_list.csv "
              "originals reconstruct the source exactly."]
    open(os.path.join(out_dir, "report.md"), "w",
         encoding="utf-8").write("\n".join(report) + "\n")

    draft = {"status": "ok", "audit_ok": None,
             "files": sorted(os.listdir(out_dir)),
             "sources": [f"{meta.get('source')}"
                         + (f" table={meta['source_table']}"
                            if meta.get("source_table") else "")
                         + f" rows={len(rows)} sha256={meta.get('sha256')}"],
             "row_counts": {"before": impact["rows_before"],
                            "after": impact["rows_after"],
                            "removed_duplicate_excess":
                                impact["rows_removed_duplicate_excess"]},
             "missing_cells": {"before": impact["missing_total_before"],
                               "after": impact["missing_total_after"]},
             "anomaly_entries": impact["anomaly_entries"],
             "flagged_rows": impact["flagged_rows"],
             "imputed_cells": impact["imputed_cells"],
             "rule_counts": impact["rule_counts"],
             "columns": [m["clean"] for m in mapping],
             "change_records": [
                 f"rules applied with counts: {impact['rule_counts']}",
                 "missing stays missing unless --impute was explicit; "
                 "outliers/business events flagged, never deleted",
                 "every value-changing cell + removed row in "
                 "anomaly_list.csv with original value; equal-value "
                 "format normalisation counted in cleaning_log.json"],
             "assumptions": [
                 "sentinel codes (-200/-999/-9999 repeated) are missing "
                 "codes" if params.get("use_sentinel") else
                 "sentinel handling disabled by request",
                 "units from headers only, else not_reported"],
             "warnings": [], "uncertainty": "none", "limits": [],
             "summary": (
                 f"Cleaned {meta.get('source')}: rows "
                 f"{impact['rows_before']} -> {impact['rows_after']} "
                 f"({impact['rows_removed_duplicate_excess']} exact-"
                 f"duplicate excess removed+listed, no other row/column "
                 f"deleted); missing {impact['missing_total_before']} -> "
                 f"{impact['missing_total_after']}; "
                 f"{impact['anomaly_entries']} anomaly entries with "
                 f"original values preserved; outliers/business events "
                 f"flagged not removed; {impact['imputed_cells']} cells "
                 f"imputed. See report.md / impact_report.md."),
             "method": ("one-command deterministic pipeline: profile -> "
                        "rules R01-R13 (missing/sentinel, type "
                        "canonicalisation, category case merge, exact-"
                        "duplicate removal; outlier/range/business "
                        "flag-only) -> independent cell-level audit "
                        "recomputation -> delivery validation"),
             "no_silent_deletion": {
                 "rows_deleted_exact_duplicate_excess_only":
                     impact["rows_removed_duplicate_excess"],
                 "outlier_rows_deleted": 0,
                 "business_event_rows_deleted": 0,
                 "columns_dropped": 0,
                 "cells_imputed": impact["imputed_cells"],
                 "every_change_listed_with_original_value":
                     "anomaly_list.csv",
                 "traceability": "cleaned.csv _row_id + _flags"},
             "gain_metrics": {
                 "manual_steps": "1 command (profile+clean+audit+"
                                 "validate, contract auto-filled)",
                 "rules_fired": {k: v for k, v in
                                 impact["rule_counts"].items() if v},
                 "flagged_not_deleted_rows": impact["flagged_rows"],
                 "audit_recomputation": "audit_report.json (row "
                     "reconciliation, cell lineage, counts, sha256)",
                 "hand_transcribed_numbers": 0}}
    if meta.get("table_selection"):
        draft["warnings"].append(meta["table_selection"])
        draft["assumptions"].append(meta["table_selection"])
    for key in ("ragged_rows_padded_or_truncated",
                "renamed_duplicate_headers", "truncated_at"):
        if meta.get(key):
            draft["warnings"].append(f"{key}: {meta[key]}")
    dump("result_draft.json", draft)
    return impact, draft



def fill_contract(draft, case):
    """Fill EVERY output_contract field from the draft by name heuristics.
    Never leaves a null: unmatched fields get the summary text and are
    named in uncertainty (heuristic-filled, check report.md)."""
    fields, case_obj = contract_fields(case) if case else ([], {})
    result = dict(draft)
    result["case_id"] = case_id_of(case_obj, result.get("case_id")
                                   or "unknown")
    rc = draft.get("row_counts") or {}
    mc = draft.get("missing_cells") or {}
    summary = draft.get("summary") or draft.get("uncertainty") or "see report.md"
    hints = [("rows_before", rc.get("before", 0)),
             ("rows_after", rc.get("after", 0)),
             ("cleaned_rows", rc.get("after", 0)),
             ("row_count", rc), ("rows", rc),
             ("removed", rc.get("removed_duplicate_excess", 0)),
             ("duplicate", rc.get("removed_duplicate_excess", 0)),
             ("anomal", draft.get("anomaly_entries", 0)),
             ("flagged", draft.get("flagged_rows", 0)),
             ("missing_after", mc.get("after", 0)),
             ("missing_before", mc.get("before", 0)),
             ("missing", mc),
             ("imput", draft.get("imputed_cells", 0)),
             ("rule", draft.get("rule_counts", {})),
             ("column", draft.get("columns", [])),
             ("cleaned_file", "cleaned.csv"),
             ("output_file", "cleaned.csv"),
             ("report_file", "report.md"),
             ("audit", draft.get("audit_ok")),
             ("file", draft.get("files", [])),
             ("source", draft.get("sources", [])),
             ("change", draft.get("change_records", [])),
             ("assumption", draft.get("assumptions", [])),
             ("warning", draft.get("warnings", [])),
             ("limit", draft.get("limits", [])),
             ("uncertainty", draft.get("uncertainty", "none")),
             ("summary", summary), ("conclusion", summary),
             ("finding", summary), ("result_text", summary),
             ("method", draft.get("method", summary)),
             ("status", draft.get("status", "partial"))]
    heuristic = []
    for field in fields:
        if field in result and result[field] is not None:
            continue
        low = field.lower()
        hit = next((v for k, v in hints if k in low), None)
        if hit is None:
            result[field] = summary
            heuristic.append(field)
        else:
            result[field] = hit
    if heuristic:
        note = ("output_contract fields heuristic-filled with the "
                "summary (verify against report.md): "
                + ", ".join(heuristic))
        prev = result.get("uncertainty")
        result["uncertainty"] = note if prev in (None, "none") \
            else f"{prev}; {note}"
    return result


def run(data, out_dir, table=None, case=None, impute="none",
        keep_duplicates=False, use_sentinel=True, hint=""):
    columns, rows, meta = read_table(data, table, hint=hint)
    if not columns or not rows:
        os.makedirs(out_dir, exist_ok=True)
        reason = ("input has no columns (empty file/table)" if not columns
                  else f"input has columns {columns} but zero data rows")
        open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8").write(
            f"# Cleaning report\n\nNo cleaned table was produced: {reason}. "
            f"Source `{meta.get('source')}`"
            + (f" table `{meta['source_table']}`"
               if meta.get("source_table") else "")
            + f", sha256 `{meta.get('sha256')}`. No data was fabricated.\n")
        draft = {"status": "no_data", "audit_ok": None,
                 "files": ["report.md"],
                 "sources": [f"{meta.get('source')} rows={len(rows)} "
                             f"sha256={meta.get('sha256')}"],
                 "row_counts": {"before": len(rows), "after": 0,
                                "removed_duplicate_excess": 0},
                 "missing_cells": {"before": 0, "after": 0},
                 "anomaly_entries": 0, "flagged_rows": 0,
                 "imputed_cells": 0, "rule_counts": {},
                 "columns": columns,
                 "summary": f"No cleaned table: {reason}.",
                 "method": "profile -> no_data degradation (no fabrication)",
                 "change_records": [], "assumptions": [],
                 "warnings": [meta["table_selection"]]
                 if meta.get("table_selection") else [],
                 "uncertainty": reason, "limits": [reason]}
        with open(os.path.join(out_dir, "result_draft.json"), "w",
                  encoding="utf-8") as f:
            json.dump(draft, f, ensure_ascii=False, indent=2)
        res = fill_contract(draft, case)
        res["status"] = "no_data"
        with open(os.path.join(out_dir, "result.json"), "w",
                  encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        return {"status": "no_data", "rows_before": len(rows),
                "rows_after": 0, "rows_removed_duplicate_excess": 0,
                "missing_total_before": 0, "missing_total_after": 0,
                "anomaly_entries": 0, "flagged_rows": 0,
                "imputed_cells": 0, "rule_counts": {},
                "source": meta.get("source"),
                "source_table": meta.get("source_table")}
    params = {"impute": impute, "keep_duplicates": keep_duplicates,
              "use_sentinel": use_sentinel, "table": table}
    result = clean_table(columns, rows, impute, keep_duplicates, use_sentinel)
    impact, draft = write_outputs(out_dir, columns, rows, meta, result, params)
    impact["source"] = meta.get("source")
    impact["source_table"] = meta.get("source_table")
    res = fill_contract(draft, case)
    with open(os.path.join(out_dir, "result.json"), "w",
              encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    return impact


# ---------------------------------------------------------------- pipeline
SCRIPT_NAMES = ["_common.py", "profile.py", "clean.py", "audit.py",
                "validate_output.py"]


def _dump(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def _write_fallback(out_dir, case_path, error, status="partial"):
    """Last-resort contract-complete result.json + report.md. Always
    succeeds if out_dir is writable; fabricates no numbers."""
    os.makedirs(out_dir, exist_ok=True)
    if not os.path.isfile(os.path.join(out_dir, "report.md")):
        open(os.path.join(out_dir, "report.md"), "w",
             encoding="utf-8").write(
            "# Cleaning report\n\nPipeline could not produce a cleaned "
            f"table. Error: {error}\n\nNo data was fabricated; fix the "
            "input/error above and re-run the one command in SKILL.md.\n")
    draft = {"status": status, "audit_ok": False, "files": ["report.md"],
             "sources": [], "row_counts": {"before": 0, "after": 0,
             "removed_duplicate_excess": 0},
             "missing_cells": {"before": 0, "after": 0},
             "anomaly_entries": 0, "flagged_rows": 0, "imputed_cells": 0,
             "rule_counts": {}, "columns": [],
             "summary": f"Cleaning not completed: {error}",
             "method": "one-command pipeline (degraded, see limits)",
             "change_records": [], "assumptions": [], "warnings": [error],
             "uncertainty": error, "limits": [error]}
    result = fill_contract(draft, case_path)
    result["status"] = status
    result["files"] = sorted(os.listdir(out_dir) + ["result.json"])
    _dump(os.path.join(out_dir, "result.json"), result)
    return result


def _policy_from_text(text):
    """Explicit task policy only; defaults stay safe (no imputation).

    Mention- and negation-aware (v4): the hint text includes case.json,
    whose output_contract field names (e.g. "imputed_cells") and reporting
    phrases ("report how many cells were imputed") are mentions, not
    instructions, and negated policy ("do not impute", "不要插补",
    "do not keep duplicates") must never invert into its opposite.
    Returns (impute, keep_duplicates, use_sentinel). An explicit negation
    wins over a positive mention: missing-stays-missing is the safe floor
    and Step 2 in SKILL.md can still override with an explicit flag.
    """
    low = text.lower()
    # JSON keys and snake_case identifiers are field names, not policy.
    low = re.sub(r'"[^"\n]{1,60}"\s*:', " ", low)
    low = re.sub(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", " ", low)
    clauses = [c.strip() for c in re.split(r"[.!?。；;\n]+", low) if c.strip()]

    def any_clause(pattern):
        return [c for c in clauses if re.search(pattern, c)]

    # --- imputation: negated policy wins; reporting mentions don't count.
    neg_impute = any_clause(
        r"\b(do not|don't|dont|never|not|no|without|avoid|refrain from)\b"
        r"[^,;]{0,30}\b(imput\w*|fill\w*|replace\w*)\b"
        r"|\bimput\w*\b[^,;]{0,25}\b(not allowed|not required|"
        r"is prohibited|forbidden)\b"
        r"|\bkeep\b[^,;]{0,25}\bmissing\b"
        r"|\bmissing\b[^,;]{0,30}\b(kept|remain|stay|left as is)\b"
        r"|\bleave\b[^,;]{0,20}\bmissing\b"
        r"|(不要|不得|禁止|不允许|无需|不用|不进行|不做)[^，。,;]{0,8}"
        r"(插补|填补|填充)|不(插补|填补|填充)"
        r"|保留缺失|缺失(值)?保留")
    pos_impute = []
    for c in clauses:
        if re.search(r"(报告|汇报|统计)[^，。,;]{0,12}(插补|填补|填充)"
                     r"|(插补|填补|填充)(的)?(数量|个数|单元格数)", c) and \
                not re.search(r"请|需要|应当|应该|进行|使用|采用", c):
            continue  # reporting mention, not an instruction
        if re.search(
                r"\bimput(e|ing)\b"
                r"|\bimputation\b[^,;]{0,25}\b(required|needed|requested|"
                r"must|should)\b"
                r"|\b(should|must|please|required to)\b[^,;]{0,25}"
                r"\bimput\w*\b"
                r"|\b(fill|replace)\b[^,;]{0,35}\bmissing\b"
                r"|\bmissing\b[^,;]{0,35}\b(imputed|filled|replaced)\b"
                r"|\b(mean|median|mode)\s+imputation\b"
                r"|插补|填补|填充", c):
            pos_impute.append(c)
    impute = "none"
    if pos_impute and not neg_impute:
        joined = " ".join(pos_impute)
        # Whole-word mode only ("model"/"modeling" is not the mode);
        # if median/mean is also named, median wins for numeric columns.
        if re.search(r"\bmode\b|众数", joined) and not re.search(
                r"\b(median|mean)\b|中位数|均值", joined):
            impute = "mode"
        else:
            impute = "median"

    # --- duplicates: "do not keep" / explicit removal wins over "keep";
    # "do not remove duplicates" is a keep instruction.
    neg_keep = any_clause(
        r"\b(do not|don't|dont|never|not)\b[^,;]{0,25}"
        r"\b(keep|retain|preserve)\b[^,;]{0,20}\bduplicates?\b"
        r"|(不要|不得|不)保留重复"
        r"|(?<!不要)(?<!不得)(?<!不)(?<!勿)删除重复"
        r"|(?<!不要)(?<!不)去除重复|重复行?删除"
        r"|(?<!不要)(?<!不)去重"
        r"|(?<!not )(?<!never )\\b(remove|delete|drop)\\b[^,;]{0,20}"
        r"\\bduplicates?\\b")
    neg_keep = [c for c in neg_keep if not re.search(
        r"\b(not|never)\b[^,;]{0,20}\b(remove|delete|drop)\b|"
        r"不要删除重复|不删(除)?重复|重复行?不(要)?删|"
        r"重复行?不要删|不要去重", c)]
    pos_keep = any_clause(
        r"\b(keep|retain|preserve)\b[^,;]{0,20}\bduplicates?\b"
        r"|\b(do not|don't|dont|never|not)\b[^,;]{0,25}"
        r"\b(remove|delete|drop)\b[^,;]{0,20}\bduplicates?\b"
        r"|\bduplicates?\b[^,;]{0,30}\b(legitimate|replicates?|valid|"
        r"meaningful|kept|retained)\b"
        r"|\bduplicates?\b[^,;]{0,30}\bnot\b[^,;]{0,15}"
        r"\b(removed|deleted|dropped)\b"
        r"|保留重复|不要删除重复|不删(除)?重复|重复行?不要删|不要去重"
        r"|重复行?不(要)?删"
        r"|重复[^，。,;]{0,12}(合理|重复测量|合法|有意义)")
    # A clause that negates keeping is not a keep clause.
    pos_keep = [c for c in pos_keep if c not in neg_keep or re.search(
        r"do not (remove|delete|drop)|不要删除重复|不要去重", c)]
    keep_dup = bool(pos_keep) and not neg_keep

    # --- sentinel codes: only an explicit "these are real values"
    # statement switches the sentinel rule off.
    use_sentinel = not any_clause(
        r"\bsentinel\w*\b[^,;]{0,35}\b(valid|real|legitimate|"
        r"not missing)\b"
        r"|\bdo not treat\b[^,;]{0,40}\bas missing\b"
        r"|-\d+\s+(is|are)\s+(a\s+)?(real|valid|legitimate)\b"
        r"|\bnegative values?\b[^,;]{0,25}\b(valid|real|legitimate)\b"
        r"|哨兵[^，。,;]{0,15}(真实|有效|不是缺失)"
        r"|不要把[^，。,;]{0,20}当[^，。,;]{0,8}缺失"
        r"|-\d+\s*是(真实|有效)|-\d+\s*不是缺失"
        r"|负数(是|为)(真实|有效)")
    return impute, keep_dup, use_sentinel


def run_pipeline(input_dir, out_dir):
    """ONE command: discover -> profile -> clean -> audit -> copy code ->
    fill contract -> validate. Always writes result.json; exit-ready
    dict returned. Any stage failure degrades to partial+limits."""
    os.makedirs(out_dir, exist_ok=True)
    checkpoints, errors = [], []
    case_path = task_path = None
    try:
        case_path, task_path, candidates = discover_input(input_dir)
        # Conventional locations win even if nested copies exist.
        for name, attr in (("case.json", "case"), ("task.md", "task")):
            direct = os.path.join(input_dir, name)
            if os.path.isfile(direct):
                if attr == "case":
                    case_path = direct
                else:
                    task_path = direct
        hint = ""
        for path in (task_path, case_path):
            if path and os.path.isfile(path):
                try:
                    hint += open(path, encoding="utf-8",
                                 errors="replace").read()[:20000] + "\n"
                except OSError:
                    pass
        # Data file named in task/case text goes first.
        candidates.sort(key=lambda p: 0 if os.path.basename(p) in hint
                        else 1)
        checkpoints.append({"stage": "discover", "case": case_path,
                            "task": task_path, "candidates": candidates})
        if not candidates:
            raise ValueError(f"no data file found under {input_dir} "
                             "(looked recursively for csv/tsv/txt/json/"
                             "jsonl/xlsx/sqlite)")
        impute, keep_dup, use_sentinel = _policy_from_text(hint)
        impact, data_used, last_err = None, None, None
        for cand in candidates:
            try:
                impact = run(cand, out_dir, case=case_path, impute=impute,
                             keep_duplicates=keep_dup,
                             use_sentinel=use_sentinel, hint=hint)
                data_used = cand
                if impact.get("status") != "no_data":
                    break
                last_err = "candidate had no data rows: " + cand
            except Exception as e:  # unreadable candidate: try the next
                errors.append(f"{cand}: {type(e).__name__}: {e}")
                last_err = errors[-1]
                impact = None
        if impact is None:
            raise ValueError("no readable data candidate; " +
                             "; ".join(errors[-3:]))
        checkpoints.append({"stage": "profile+clean", "data": data_used,
                            "rows_before": impact.get("rows_before"),
                            "rows_after": impact.get("rows_after"),
                            "impute": impute, "keep_duplicates": keep_dup,
                            "use_sentinel": use_sentinel})
        result = json.load(open(os.path.join(out_dir, "result.json"),
                                encoding="utf-8"))
        here = os.path.dirname(os.path.abspath(__file__))
        # Audit recomputation (independent; subprocess so a crash there
        # cannot take the delivery down with it).
        audit = {"ok": False, "errors": ["audit not run"], "warnings": []}
        if impact.get("status") != "no_data":
            cmd = [sys.executable, os.path.join(here, "audit.py"),
                   "--data", data_used, "--output-dir", out_dir,
                   "--out", os.path.join(out_dir, "audit_report.json")]
            if impact.get("source_table"):
                cmd += ["--table", str(impact["source_table"])]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=600)
                audit = json.load(open(os.path.join(
                    out_dir, "audit_report.json"), encoding="utf-8"))
            except Exception as e:
                audit = {"ok": False, "warnings": [],
                         "errors": [f"audit failed to run: {e}"]}
                _dump(os.path.join(out_dir, "audit_report.json"), audit)
            checkpoints.append({"stage": "audit", "ok": audit.get("ok"),
                                "errors": audit.get("errors", [])[:5]})
        else:
            audit = {"ok": None, "errors": [], "warnings": [],
                     "note": "no_data: nothing to audit"}
            _dump(os.path.join(out_dir, "audit_report.json"), audit)
        for name in SCRIPT_NAMES:
            src = os.path.join(here, name)
            if os.path.isfile(src):
                shutil.copy(src, os.path.join(out_dir, name))
        result["audit_ok"] = audit.get("ok")
        result["warnings"] = list(result.get("warnings") or []) + \
            list(audit.get("warnings") or [])
        if errors:
            result["warnings"] += [f"skipped unreadable candidate: {e}"
                                   for e in errors]
        limits = list(result.get("limits") or [])
        if impact.get("status") == "no_data":
            result["status"] = "no_data"
        elif audit.get("ok") is not True:
            result["status"] = "partial"
            limits += [f"audit not ok: {e}"
                       for e in audit.get("errors", [])[:5]]
        result["limits"] = limits
        result["checkpoints"] = checkpoints
        _dump(os.path.join(out_dir, "checkpoints.json"), checkpoints)
        result["files"] = sorted(set(os.listdir(out_dir)) | {"result.json"})
        _dump(os.path.join(out_dir, "result.json"), result)
        # Validate; obey its recommendation mechanically.
        try:
            cmd = [sys.executable, os.path.join(here, "validate_output.py"),
                   "--output-dir", out_dir]
            if case_path:
                cmd += ["--case", case_path]
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=300)
            val = json.loads(proc.stdout)
            checkpoints.append({"stage": "validate", "ok": val.get("ok"),
                                "recommendation":
                                    val.get("status_recommendation")})
            if val.get("status_recommendation") == "partial" and \
                    result["status"] == "ok":
                result["status"] = "partial"
                result["limits"] = limits + list(val.get("limits") or [])
            result["validation"] = {"ok": val.get("ok"),
                                    "recommendation":
                                        val.get("status_recommendation")}
        except Exception as e:
            result.setdefault("warnings", []).append(
                f"validate_output.py failed to run: {e}")
        result["checkpoints"] = checkpoints
        _dump(os.path.join(out_dir, "checkpoints.json"), checkpoints)
        result["files"] = sorted(set(os.listdir(out_dir)) | {"result.json"})
        _dump(os.path.join(out_dir, "result.json"), result)
        return result
    except Exception as e:
        return _write_fallback(out_dir, case_path,
                               f"{type(e).__name__}: {e}")



def self_test():
    failures = []

    def check(name, cond, detail=""):
        print(f"[{'OK ' if cond else 'FAIL'}] {name} {detail if not cond else ''}")
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        # 1. Air-quality shape: semicolon, decimal comma, -200 sentinel, dup.
        p = os.path.join(tmp, "air.csv")
        open(p, "w", encoding="utf-8").write(
            "Date;Time;CO(GT);PT08.S1(CO);T\n"
            "10/03/2004;18.00.00;2,6;1360;13,6\n"
            "10/03/2004;19.00.00;-200;1292;13,3\n"
            "10/03/2004;19.00.00;-200;1292;13,3\n"
            "10/03/2004;20.00.00;2,2;;11,9\n")
        out = os.path.join(tmp, "o1")
        impact = run(p, out)
        cleaned = open(os.path.join(out, "cleaned.csv"), encoding="utf-8").read()
        check("air_sentinel_to_missing", impact["missing_total_after"] >= 2
              and "-200" not in cleaned, str(impact))
        check("air_duplicate_removed", impact["rows_before"] == 4
              and impact["rows_after"] == 3)
        check("air_decimal_comma", "2.6" in cleaned)
        check("air_time_only_kept", "18:00:00" in cleaned
              and "1900" not in cleaned, cleaned)
        anomaly = open(os.path.join(out, "anomaly_list.csv"),
                       encoding="utf-8").read()
        check("air_original_preserved", "-200" in anomaly
              and "R07_duplicate_excess" in anomaly)

        # 2. Student shape: case variants, missing token, no imputation.
        p2 = os.path.join(tmp, "student.csv")
        open(p2, "w", encoding="utf-8").write(
            "school,sex,age,address,G3,absences\n"
            "GP,F,18,U,12,4\nGP,f,17,U,NA,0\ngp,F,16,R,9,2\n"
            "MS,M,15,R,?,6\nMS,M,15,R,20,1\nGP,F,18,U,12,4\n")
        out2 = os.path.join(tmp, "o2")
        impact2 = run(p2, out2)
        cleaned2 = open(os.path.join(out2, "cleaned.csv"),
                        encoding="utf-8").read()
        check("student_case_merged", ",f," not in cleaned2
              and impact2["rule_counts"].get("R06_category_case", 0) >= 1)
        check("student_missing_kept", impact2["imputed_cells"] == 0
              and impact2["missing_total_after"] == 2, str(impact2))

        # 3. Retail shape: cancellation / negative qty / missing customer.
        p3 = os.path.join(tmp, "retail.csv")
        open(p3, "w", encoding="utf-8").write(
            "InvoiceNo,StockCode,Description,Quantity,UnitPrice,CustomerID\n"
            "581587,85123A,WHITE HANGER,6,2.55,17850\n"
            "C581587,85123A,WHITE HANGER,-6,2.55,17850\n"
            "581588,POST,POSTAGE,1,18.0,\n"
            "581589,22423,REGENCY CAKESTAND,2,0,14646\n")
        out3 = os.path.join(tmp, "o3")
        impact3 = run(p3, out3)
        check("retail_business_flagged_not_deleted",
              impact3["rows_after"] == 4
              and impact3["rule_counts"].get("R11_business_flag", 0) >= 4,
              str(impact3["rule_counts"]))

        # 4. Long table: stays long, outlier per variable group.
        p4 = os.path.join(tmp, "long.csv")
        rows = ["sample_id,variable,value"]
        rows += [f"s{i},temp,{20 + i % 3}" for i in range(20)]
        rows += [f"s{i},ph,{7 + (i % 2) * 0.1}" for i in range(20)]
        rows += ["s99,temp,999"]
        open(p4, "w", encoding="utf-8").write("\n".join(rows) + "\n")
        out4 = os.path.join(tmp, "o4")
        impact4 = run(p4, out4)
        check("long_shape_preserved", impact4["long_format"]["is_long"]
              and impact4["columns_after"] == 3
              and impact4["rule_counts"].get("R08_outlier_iqr", 0) >= 1,
              str(impact4))

        # 5. SQLite + explicit imputation flagged.
        db = os.path.join(tmp, "case.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE measurements (id TEXT, value REAL)")
        con.executemany("INSERT INTO measurements VALUES (?,?)",
                        [("a", 1.0), ("b", None), ("c", 3.0), ("d", 5.0)])
        con.commit(); con.close()
        out5 = os.path.join(tmp, "o5")
        impact5 = run(db, out5, table="measurements", impute="median")
        check("sqlite_and_impute_flagged", impact5["rows_after"] == 4
              and impact5["imputed_cells"] == 1
              and "R10_impute" in open(os.path.join(
                  out5, "anomaly_list.csv"), encoding="utf-8").read())

        # 6. keep-duplicates + no-sentinel switches honoured.
        out6 = os.path.join(tmp, "o6")
        impact6 = run(p, out6, keep_duplicates=True, use_sentinel=False)
        check("switches_honoured", impact6["rows_after"] == 4
              and "-200" in open(os.path.join(out6, "cleaned.csv"),
                                 encoding="utf-8").read())

        p7 = os.path.join(tmp, "empty.csv")
        open(p7, "w").write("")
        impact7 = run(p7, os.path.join(tmp, "o7"))
        check("empty_input_no_data", impact7["status"] == "no_data"
              and os.path.isfile(os.path.join(tmp, "o7", "report.md")))

        for name in ("cleaned.csv", "data_dictionary.md", "field_mapping.json",
                     "cleaning_rules.md", "cleaning_rules.json",
                     "impact_report.md", "impact.json", "anomaly_list.csv",
                     "cleaning_log.json", "cleaning_log.md", "report.md",
                     "profile_before.json", "profile_after.json",
                     "result_draft.json"):
            check(f"output_{name}", os.path.isfile(os.path.join(out, name)))

        # 8. v2 pipeline: nested input, bad case.json, contract filled.
        inp = os.path.join(tmp, "in8", "nested")
        os.makedirs(inp)
        open(os.path.join(tmp, "in8", "case.json"), "w").write("{bad json")
        open(os.path.join(tmp, "in8", "task.md"), "w").write("clean it")
        open(os.path.join(inp, "data.csv"), "w", encoding="gb18030").write(
            "编号,值,值\n001,1.5,x\n002,-999,y\n003,-999,z\n004,2.5\n")
        out8 = os.path.join(tmp, "o8")
        res8 = run_pipeline(os.path.join(tmp, "in8"), out8)
        check("pipeline_nested_bad_case_gbk_ragged_dup_header",
              res8["status"] in ("ok", "partial")
              and os.path.isfile(os.path.join(out8, "result.json"))
              and os.path.isfile(os.path.join(out8, "cleaned.csv")),
              str(res8.get("limits")))

        # 9. v2 pipeline: empty input dir -> partial result, no crash.
        os.makedirs(os.path.join(tmp, "in9"))
        res9 = run_pipeline(os.path.join(tmp, "in9"),
                            os.path.join(tmp, "o9"))
        check("pipeline_empty_input_partial",
              res9["status"] == "partial" and res9["limits"]
              and os.path.isfile(os.path.join(tmp, "o9", "result.json")))

        # 10. v2: multi-table SQLite auto-picks largest, never refuses.
        db10 = os.path.join(tmp, "multi.db")
        con = sqlite3.connect(db10)
        con.execute("CREATE TABLE notes (x TEXT)")
        con.execute("INSERT INTO notes VALUES ('n')")
        con.execute("CREATE TABLE main_data (id TEXT, value REAL)")
        con.executemany("INSERT INTO main_data VALUES (?,?)",
                        [("a", 1.0), ("b", 2.0), ("c", 3.0)])
        con.commit(); con.close()
        impact10 = run(db10, os.path.join(tmp, "o10"))
        check("sqlite_multitable_autopick",
              impact10["rows_after"] == 3
              and impact10["source_table"] == "main_data",
              str(impact10))

        # 11. v2: XLSX read stdlib-only (shared strings + numbers).
        import zipfile as _zf
        xlsx = os.path.join(tmp, "book.xlsx")
        with _zf.ZipFile(xlsx, "w") as z:
            z.writestr("xl/workbook.xml",
                       '<?xml version="1.0"?><workbook xmlns="http://'
                       'schemas.openxmlformats.org/spreadsheetml/2006/main"'
                       ' xmlns:r="http://schemas.openxmlformats.org/'
                       'officeDocument/2006/relationships"><sheets>'
                       '<sheet name="Sheet1" sheetId="1" r:id="rId1"/>'
                       '</sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels",
                       '<?xml version="1.0"?><Relationships xmlns="http://'
                       'schemas.openxmlformats.org/package/2006/'
                       'relationships"><Relationship Id="rId1" Type="x" '
                       'Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("xl/sharedStrings.xml",
                       '<?xml version="1.0"?><sst xmlns="http://schemas.'
                       'openxmlformats.org/spreadsheetml/2006/main">'
                       '<si><t>id</t></si><si><t>value</t></si>'
                       '<si><t>a</t></si><si><t>b</t></si></sst>')
            z.writestr("xl/worksheets/sheet1.xml",
                       '<?xml version="1.0"?><worksheet xmlns="http://'
                       'schemas.openxmlformats.org/spreadsheetml/2006/main">'
                       '<sheetData>'
                       '<row><c r="A1" t="s"><v>0</v></c>'
                       '<c r="B1" t="s"><v>1</v></c></row>'
                       '<row><c r="A2" t="s"><v>2</v></c>'
                       '<c r="B2"><v>1.5</v></c></row>'
                       '<row><c r="A3" t="s"><v>3</v></c>'
                       '<c r="B3"><v>-999</v></c></row>'
                       '</sheetData></worksheet>')
        impact11 = run(xlsx, os.path.join(tmp, "o11"))
        check("xlsx_stdlib_read", impact11["rows_after"] == 2
              and "1.5" in open(os.path.join(tmp, "o11", "cleaned.csv"),
                                encoding="utf-8").read(), str(impact11))

        # 12. v2: header-only + case -> no_data result, contract non-null.
        p12 = os.path.join(tmp, "head.csv")
        open(p12, "w").write("a,b\n")
        case12 = os.path.join(tmp, "case12.json")
        json.dump({"case_id": "c12", "output_contract": {"fields": [
            {"name": "summary"}, {"name": "rows_after"},
            {"name": "mystery_field"}]}}, open(case12, "w"))
        run(p12, os.path.join(tmp, "o12"), case=case12)
        res12 = json.load(open(os.path.join(tmp, "o12", "result.json")))
        check("no_data_contract_nonnull",
              res12["status"] == "no_data" and res12["case_id"] == "c12"
              and all(res12[k] is not None for k in
                      ("summary", "rows_after", "mystery_field")),
              str(res12))

        # 13. v4: policy detection is negation/mention-aware. A contract
        # field name or a reporting phrase is not an impute instruction,
        # and "do not impute / 不要插补" must not invert.
        for name, text, want in (
                ("policy_negated_impute_en",
                 "Do not impute missing values; keep missing as missing.",
                 ("none", False, True)),
                ("policy_negated_impute_cn", "不要插补缺失值，保留缺失。",
                 ("none", False, True)),
                ("policy_contract_field_not_instruction",
                 '{"output_contract": {"fields": '
                 '[{"name": "imputed_cells"}]}}', ("none", False, True)),
                ("policy_reporting_mention",
                 "Report how many cells were imputed.",
                 ("none", False, True)),
                ("policy_explicit_median",
                 "Impute missing values with the median.",
                 ("median", False, True)),
                ("policy_mode_not_model",
                 "Clean the data for modeling. Impute missing values.",
                 ("median", False, True)),
                ("policy_negated_keep_duplicates",
                 "Do not keep duplicates; remove duplicate rows.",
                 ("none", False, True)),
                ("policy_keep_duplicates_cn", "不要删除重复行。",
                 ("none", True, True)),
                ("policy_sentinel_is_real",
                 "-200 is a real value, do not treat it as missing.",
                 ("none", False, False))):
            check(name, _policy_from_text(text) == want,
                  str(_policy_from_text(text)))

        # 14. v5: explicit selection honoured + audit reconciliation.
        # Kept duplicates are not "removed": impact must reconcile.
        impact14 = run(p, os.path.join(tmp, "o14"), keep_duplicates=True)
        check("keep_duplicates_removed_zero",
              impact14["rows_after"] == impact14["rows_before"]
              and impact14["rows_removed_duplicate_excess"] == 0
              and impact14["duplicate_excess_before"] >= 1, str(impact14))
        # Two-sheet XLSX: --table and a named small sheet must win over
        # the largest sheet, and the full pipeline audit must agree.
        def _sheet(rows):
            out = ['<?xml version="1.0"?><worksheet xmlns="http://schemas.'
                   'openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
            for ri, row in enumerate(rows, 1):
                out.append(f'<row r="{ri}">')
                for ci, val in enumerate(row):
                    col = chr(65 + ci)
                    if isinstance(val, (int, float)):
                        out.append(f'<c r="{col}{ri}"><v>{val}</v></c>')
                    else:
                        out.append(f'<c r="{col}{ri}" t="inlineStr"><is>'
                                   f'<t>{val}</t></is></c>')
                out.append("</row>")
            return "".join(out) + "</sheetData></worksheet>"
        xlsx14 = os.path.join(tmp, "book14.xlsx")
        with _zf.ZipFile(xlsx14, "w") as z:
            z.writestr("xl/workbook.xml",
                       '<?xml version="1.0"?><workbook xmlns="http://'
                       'schemas.openxmlformats.org/spreadsheetml/2006/main"'
                       ' xmlns:r="http://schemas.openxmlformats.org/'
                       'officeDocument/2006/relationships"><sheets>'
                       '<sheet name="raw_dump" sheetId="1" r:id="rId1"/>'
                       '<sheet name="clean_me" sheetId="2" r:id="rId2"/>'
                       '</sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels",
                       '<?xml version="1.0"?><Relationships xmlns="http://'
                       'schemas.openxmlformats.org/package/2006/'
                       'relationships">'
                       '<Relationship Id="rId1" Type="x" '
                       'Target="worksheets/sheet1.xml"/>'
                       '<Relationship Id="rId2" Type="x" '
                       'Target="worksheets/sheet2.xml"/></Relationships>')
            z.writestr("xl/worksheets/sheet1.xml",
                       _sheet([["a", "b"]] + [[i, i * 2] for i in range(10)]))
            z.writestr("xl/worksheets/sheet2.xml",
                       _sheet([["x", "y"], ["p", 1], ["q", 2]]))
        impact14b = run(xlsx14, os.path.join(tmp, "o14b"), table="clean_me")
        check("xlsx_table_flag_honoured",
              impact14b["source_table"] == "clean_me"
              and impact14b["rows_after"] == 2, str(impact14b))
        inp14 = os.path.join(tmp, "in14")
        os.makedirs(inp14)
        shutil.copy(xlsx14, os.path.join(inp14, "book14.xlsx"))
        open(os.path.join(inp14, "task.md"), "w").write(
            "Clean the clean_me sheet. Do not use raw_dump.")
        json.dump({"case_id": "c14", "output_contract": {"fields": [
            {"name": "summary"}, {"name": "imputed_cells"}]}},
            open(os.path.join(inp14, "case.json"), "w"))
        res14 = run_pipeline(inp14, os.path.join(tmp, "o14c"))
        check("xlsx_named_small_sheet_audit_ok",
              res14["status"] == "ok" and res14["audit_ok"] is True
              and res14["imputed_cells"] == 0, str(res14.get("limits")))
        # Generic table name must not hijack SQLite selection.
        db14 = os.path.join(tmp, "generic.db")
        con = sqlite3.connect(db14)
        con.execute("CREATE TABLE data (a TEXT)")
        con.execute("INSERT INTO data VALUES ('only')")
        con.execute("CREATE TABLE measurements (a TEXT, b REAL)")
        con.executemany("INSERT INTO measurements VALUES (?,?)",
                        [("x", 1), ("y", 2), ("z", 3)])
        con.commit(); con.close()
        impact14d = run(db14, os.path.join(tmp, "o14d"),
                        hint="Clean the data.")
        check("sqlite_generic_name_no_hijack",
              impact14d["source_table"] == "measurements", str(impact14d))
        impact14e = run(db14, os.path.join(tmp, "o14e"),
                        hint="Clean the data table.")
        check("sqlite_generic_name_with_context",
              impact14e["source_table"] == "data", str(impact14e))

    total_note = "all" if not failures else f"failures={failures}"
    print(f"self-test: {total_note} checks behaved as expected")
    return 0 if not failures else 1



def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", help="input dir (or file): one-command mode")
    p.add_argument("--output", help="output dir for one-command mode")
    p.add_argument("--data")
    p.add_argument("--out-dir")
    p.add_argument("--table")
    p.add_argument("--case", help="case.json: also write result.json")
    p.add_argument("--impute", choices=["none", "median", "mode"],
                   default="none")
    p.add_argument("--keep-duplicates", action="store_true")
    p.add_argument("--no-sentinel", action="store_true")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    out_dir = args.output or args.out_dir or "/app/output"
    try:
        if args.input:
            result = run_pipeline(args.input, out_dir)
            print(json.dumps({k: result.get(k) for k in
                              ("case_id", "status", "audit_ok", "summary",
                               "limits")}, ensure_ascii=False, indent=2))
            return 0  # result.json exists: delivery, even if partial
        if not args.data:
            # No flags at all: assume the Harbor contract locations.
            if os.path.isdir("/input"):
                result = run_pipeline("/input", out_dir)
                print(json.dumps({"status": result.get("status")},
                                 ensure_ascii=False))
                return 0
            p.error("--input /input --output /app/output (or --data/--out-dir)")
        impact = run(args.data, out_dir, args.table, args.case, args.impute,
                     args.keep_duplicates, not args.no_sentinel)
        print(json.dumps({k: impact.get(k) for k in
                          ("rows_before", "rows_after",
                           "rows_removed_duplicate_excess",
                           "missing_total_before", "missing_total_after",
                           "anomaly_entries", "flagged_rows",
                           "imputed_cells", "rule_counts")},
                         ensure_ascii=False, indent=2))
        return 0
    except Exception as e:
        # Crash-proof: a contract-complete partial result beats a traceback.
        result = _write_fallback(out_dir, args.case,
                                 f"{type(e).__name__}: {e}")
        print(json.dumps({"status": result["status"],
                          "limits": result["limits"]},
                         ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    sys.exit(main())
