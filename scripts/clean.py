#!/usr/bin/env python3
"""Deterministic research-data cleaning pipeline (stdlib only).

Usage:
    python3 clean.py --data <csv|tsv|json|db> --out-dir /app/output
                     [--table T] [--case /input/case.json]
                     [--impute none|median|mode] [--keep-duplicates]
                     [--no-sentinel] [--rules extra_rules.json]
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
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (VERSION, contract_fields, fmt_datetime, fmt_number,
                     is_missing_token, numeric_stats, parse_datetime,
                     parse_number, profile_data, quantile, read_table)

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
        "rows_removed_duplicate_excess": len(result["dup_rows"]),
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
              "modified; every change is reversible from anomaly_list.csv."]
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
             "warnings": [], "uncertainty": "none", "limits": []}
    dump("result_draft.json", draft)
    return impact, draft


def fill_contract(draft, case):
    """Heuristic-fill output_contract fields from the draft by name.
    Unmatched fields stay null and are named in uncertainty — the agent
    must fill them from the deliverables, never drop them."""
    fields, case_obj = contract_fields(case) if case else ([], {})
    result = dict(draft)
    result["case_id"] = case_obj.get("case_id") or case_obj.get("id") \
        or "<from case.json>"
    hints = [("rows_before", draft["row_counts"]["before"]),
             ("rows_after", draft["row_counts"]["after"]),
             ("cleaned_rows", draft["row_counts"]["after"]),
             ("removed", draft["row_counts"]["removed_duplicate_excess"]),
             ("duplicate", draft["row_counts"]["removed_duplicate_excess"]),
             ("anomal", draft["anomaly_entries"]),
             ("missing_after", draft["missing_cells"]["after"]),
             ("missing_before", draft["missing_cells"]["before"]),
             ("missing", draft["missing_cells"]),
             ("imput", draft["imputed_cells"]),
             ("rule", draft["rule_counts"]),
             ("column", draft["columns"]),
             ("file", draft["files"]),
             ("source", draft["sources"]),
             ("change", draft["change_records"]),
             ("assumption", draft["assumptions"]),
             ("warning", draft["warnings"]),
             ("uncertainty", draft["uncertainty"]),
             ("status", draft["status"])]
    unfilled = []
    for field in fields:
        if field in result:
            continue
        low = field.lower()
        hit = next((v for k, v in hints if k in low), None)
        if hit is None:
            result[field] = None
            unfilled.append(field)
        else:
            result[field] = hit
    if unfilled:
        result["uncertainty"] = (
            "output_contract fields needing agent fill from deliverables: "
            + ", ".join(unfilled))
    return result


def run(data, out_dir, table=None, case=None, impute="none",
        keep_duplicates=False, use_sentinel=True):
    columns, rows, meta = read_table(data, table)
    if not columns or not rows:
        # Honest degradation: report + no_data result, never a crash and
        # never a fabricated cleaned table.
        os.makedirs(out_dir, exist_ok=True)
        reason = ("input has no columns (empty file/table)" if not columns
                  else f"input has columns {columns} but zero data rows")
        open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8").write(
            f"# Cleaning report\n\nNo cleaned table was produced: {reason}. "
            f"Source `{meta.get('source')}`"
            + (f" table `{meta['source_table']}`"
               if meta.get("source_table") else "")
            + f", sha256 `{meta.get('sha256')}`.\n")
        draft = {"status": "no_data", "audit_ok": None, "files": ["report.md"],
                 "sources": [f"{meta.get('source')} rows={len(rows)} "
                             f"sha256={meta.get('sha256')}"],
                 "change_records": [], "assumptions": [], "warnings": [],
                 "uncertainty": reason, "limits": [reason]}
        with open(os.path.join(out_dir, "result_draft.json"), "w",
                  encoding="utf-8") as f:
            json.dump(draft, f, ensure_ascii=False, indent=2)
        if case:
            res = fill_contract(draft, case)
            res["status"] = "no_data"
            with open(os.path.join(out_dir, "result.json"), "w",
                      encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=2)
        return {"status": "no_data", "rows_before": len(rows),
                "rows_after": 0, "rows_removed_duplicate_excess": 0,
                "missing_total_before": 0, "missing_total_after": 0,
                "anomaly_entries": 0, "flagged_rows": 0,
                "imputed_cells": 0, "rule_counts": {}}
    params = {"impute": impute, "keep_duplicates": keep_duplicates,
              "use_sentinel": use_sentinel, "table": table}
    result = clean_table(columns, rows, impute, keep_duplicates, use_sentinel)
    impact, draft = write_outputs(out_dir, columns, rows, meta, result, params)
    if case:
        res = fill_contract(draft, case)
        with open(os.path.join(out_dir, "result.json"), "w",
                  encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
    return impact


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
    total_note = "all" if not failures else f"failures={failures}"
    print(f"self-test: {total_note} checks behaved as expected")
    return 0 if not failures else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data")
    p.add_argument("--out-dir")
    p.add_argument("--table")
    p.add_argument("--case", help="case.json: also write result.json skeleton")
    p.add_argument("--impute", choices=["none", "median", "mode"],
                   default="none")
    p.add_argument("--keep-duplicates", action="store_true")
    p.add_argument("--no-sentinel", action="store_true")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.data or not args.out_dir:
        p.error("--data and --out-dir are required (or --self-test)")
    impact = run(args.data, args.out_dir, args.table, args.case, args.impute,
                 args.keep_duplicates, not args.no_sentinel)
    print(json.dumps({k: impact[k] for k in
                      ("rows_before", "rows_after",
                       "rows_removed_duplicate_excess",
                       "missing_total_before", "missing_total_after",
                       "anomaly_entries", "flagged_rows", "imputed_cells",
                       "rule_counts")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
