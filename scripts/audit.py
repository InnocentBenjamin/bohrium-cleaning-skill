#!/usr/bin/env python3
"""Independent cell-level audit of a cleaning delivery (stdlib only).

Usage:
    python3 audit.py --data <original> --output-dir /app/output [--table T]
                     [--out /app/output/audit_report.json]
    python3 audit.py --self-test

Recomputes from the ORIGINAL data (never trusting the cleaner's numbers):
- row reconciliation: input rows = cleaned rows + removed duplicate excess;
  every removed row is listed in anomaly_list.csv and really is an exact
  duplicate of an earlier row;
- cell lineage: every cleaned cell either equals the original, is an
  equal-value canonical form (numeric/datetime/whitespace/case), or has an
  anomaly_list entry preserving the original value. A silently changed
  cell is an ERROR;
- impact.json row/missing/anomaly counts match recomputation;
- field_mapping covers every source column exactly once; cleaned header
  matches the mapping; data_dictionary mentions every column;
- every rule_id used exists in cleaning_rules.json, rule counts match
  the cleaning log, and anomaly-list counts never exceed them (equal-value
  R03/R04 format normalisation is aggregated in the log, not listed);
  cleaning_log input sha256 matches the original file.

Exit 0 and {"ok": true} only when there are no errors. Warnings (flagged
outliers/business events) do not fail the audit — they are the point.
Fix errors at the source; never edit the audit to pass.
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (fmt_datetime, is_missing_token, parse_datetime,
                     parse_number, read_table, sha256_file)

REQUIRED = ["cleaned.csv", "data_dictionary.md", "field_mapping.json",
            "cleaning_rules.json", "impact.json", "anomaly_list.csv",
            "cleaning_log.json"]


def _equivalent(original, cleaned):
    """Equal-value canonical forms that need no anomaly entry."""
    if original == cleaned:
        return True
    if original.strip() == cleaned:
        return True
    if is_missing_token(original) and cleaned == "":
        return True
    a, b = parse_number(original), parse_number(cleaned)
    if a is not None and b is not None and a == b:
        return True
    da, db = parse_datetime(original), parse_datetime(cleaned)
    if da is not None and db is not None and da == db:
        return True
    if " ".join(original.split()).lower() == cleaned.lower():
        return True
    return False


def audit(data, output_dir, table=None):
    errors, warnings, checks = [], [], {}

    def check(name, ok, error=None):
        checks[name] = bool(ok)
        if not ok and error:
            errors.append(error)

    for name in REQUIRED:
        check(f"file_{name}",
              os.path.isfile(os.path.join(output_dir, name))
              and os.path.getsize(os.path.join(output_dir, name)) > 0,
              f"missing required file {name}")
    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings,
                "checks": checks}

    columns, rows, meta = read_table(data, table)
    mapping = json.load(open(os.path.join(output_dir, "field_mapping.json"),
                             encoding="utf-8"))
    impact = json.load(open(os.path.join(output_dir, "impact.json"),
                            encoding="utf-8"))
    rules = json.load(open(os.path.join(output_dir, "cleaning_rules.json"),
                           encoding="utf-8"))
    log = json.load(open(os.path.join(output_dir, "cleaning_log.json"),
                         encoding="utf-8"))

    check("mapping_covers_columns",
          [m["original"] for m in mapping] == columns,
          f"field_mapping originals {[m['original'] for m in mapping]} "
          f"!= source columns {columns}")
    dictionary = open(os.path.join(output_dir, "data_dictionary.md"),
                      encoding="utf-8").read()
    check("dictionary_covers_columns",
          all(c in dictionary for c in columns),
          "data_dictionary.md does not mention every source column")
    check("log_hash_matches",
          log.get("input", {}).get("sha256") == sha256_file(data),
          "cleaning_log.json input sha256 != original file sha256")

    with open(os.path.join(output_dir, "cleaned.csv"), newline="",
              encoding="utf-8") as f:
        cleaned_rows = list(csv.reader(f))
    header, body = cleaned_rows[0], cleaned_rows[1:]
    check("cleaned_header_matches_mapping",
          header == ["_row_id"] + [m["clean"] for m in mapping] + ["_flags"],
          f"cleaned.csv header {header} != mapping-derived header")
    kept_ids = []
    for r in body:
        try:
            kept_ids.append(int(r[0]))
        except (ValueError, IndexError):
            errors.append(f"cleaned.csv row without integer _row_id: {r[:2]}")
    check("row_ids_unique_in_range",
          len(set(kept_ids)) == len(kept_ids)
          and all(1 <= i <= len(rows) for i in kept_ids),
          "cleaned _row_id values are duplicated or out of range")
    removed_ids = sorted(set(range(1, len(rows) + 1)) - set(kept_ids))
    check("row_reconciliation",
          len(rows) == len(body) + len(removed_ids)
          and impact.get("rows_before") == len(rows)
          and impact.get("rows_after") == len(body)
          and impact.get("rows_removed_duplicate_excess") == len(removed_ids),
          f"rows do not reconcile: input={len(rows)} cleaned={len(body)} "
          f"removed={len(removed_ids)} impact={impact.get('rows_before')}/"
          f"{impact.get('rows_after')}/"
          f"{impact.get('rows_removed_duplicate_excess')}")

    with open(os.path.join(output_dir, "anomaly_list.csv"), newline="",
              encoding="utf-8") as f:
        anomalies = list(csv.DictReader(f))
    anomaly_cells = {(int(a["row_id"]), a["column"]) for a in anomalies
                     if a["row_id"].isdigit()}
    removed_listed = {int(a["row_id"]) for a in anomalies
                      if a["rule_id"] == "R07_duplicate_excess"
                      and a["action"] == "remove_row"}
    check("removed_rows_listed", set(removed_ids) == removed_listed,
          f"removed rows {removed_ids} != anomaly-listed removals "
          f"{sorted(removed_listed)}")
    # Removed rows must really be exact duplicates of an earlier row.
    seen = {}
    true_dups = set()
    for i, r in enumerate(rows, start=1):
        if tuple(r) in seen:
            true_dups.add(i)
        else:
            seen[tuple(r)] = i
    check("removed_rows_are_true_duplicates",
          set(removed_ids) <= true_dups,
          f"rows removed but not exact duplicates: "
          f"{sorted(set(removed_ids) - true_dups)}")

    # Cell lineage: no silent changes.
    silent = []
    body_by_id = {int(r[0]): r for r in body if r[0].isdigit()}
    for rid in kept_ids:
        original_row, cleaned_row = rows[rid - 1], body_by_id[rid]
        for j, col in enumerate(columns):
            orig, new = original_row[j], cleaned_row[1 + j]
            if _equivalent(orig, new):
                continue
            if (rid, col) in anomaly_cells:
                continue
            silent.append((rid, col, orig, new))
            if len(silent) >= 10:
                break
        if len(silent) >= 10:
            break
    check("no_silent_cell_changes", not silent,
          f"silently changed cells (row, column, original, cleaned): {silent}")

    # Impact recomputation.
    missing_after = sum(1 for r in body for v in r[1:-1] if v == "")
    check("impact_missing_after",
          impact.get("missing_total_after") == missing_after,
          f"impact missing_total_after={impact.get('missing_total_after')} "
          f"!= recomputed {missing_after}")
    check("impact_anomaly_entries",
          impact.get("anomaly_entries") == len(anomalies),
          f"impact anomaly_entries={impact.get('anomaly_entries')} "
          f"!= anomaly_list rows {len(anomalies)}")

    rule_ids = {r["rule_id"] for r in rules}
    used = Counter(a["rule_id"] for a in anomalies)
    check("rules_cover_used_ids", set(used) <= rule_ids,
          f"anomaly rule_ids not in cleaning_rules.json: "
          f"{sorted(set(used) - rule_ids)}")
    log_counts = log.get("impact_summary", {}).get("rule_counts", {})
    count_mismatch = {r["rule_id"]: (r.get("affected"),
                                     log_counts.get(r["rule_id"], 0))
                      for r in rules
                      if r.get("affected") != log_counts.get(r["rule_id"], 0)}
    check("rule_counts_match", not count_mismatch,
          f"rule affected counts != cleaning_log rule_counts: {count_mismatch}")
    over = {rid: (n, log_counts.get(rid, 0)) for rid, n in used.items()
            if n > log_counts.get(rid, 0)}
    check("anomaly_counts_within_rule_counts", not over,
          f"anomaly-list counts exceed logged rule counts: {over}")

    flagged = sum(1 for a in anomalies if a["action"] == "flag_only")
    if flagged:
        warnings.append(f"{flagged} flag-only anomalies (outliers/range/"
                        "business events) retained by design; see "
                        "anomaly_list.csv")
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "checks": checks,
            "meta": {"source": meta.get("source"),
                     "source_table": meta.get("source_table"),
                     "sha256": meta.get("sha256"),
                     "rows_before": len(rows), "rows_after": len(body),
                     "removed_duplicate_excess": len(removed_ids),
                     "anomaly_entries": len(anomalies)}}


def self_test():
    here = os.path.dirname(os.path.abspath(__file__))
    failures = []

    def check(name, cond, detail=""):
        print(f"[{'OK ' if cond else 'FAIL'}] {name} {detail if not cond else ''}")
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        data = os.path.join(tmp, "data.csv")
        open(data, "w", encoding="utf-8").write(
            "id,value,group\n1,10,A\n2,-200,B\n3,12,a\n3,12,a\n4,,B\n")
        out = os.path.join(tmp, "out")
        subprocess.run([sys.executable, os.path.join(here, "clean.py"),
                        "--data", data, "--out-dir", out],
                       check=True, capture_output=True)
        report = audit(data, out)
        check("clean_delivery_audits_ok", report["ok"] is True,
              str(report["errors"]))

        # Negative 1: silently change a cleaned cell -> audit must fail.
        path = os.path.join(out, "cleaned.csv")
        text = open(path, encoding="utf-8").read().replace("1,1,10,a", "1,1,999,a")
        open(path, "w", encoding="utf-8").write(text)
        report = audit(data, out)
        check("silent_change_caught", report["ok"] is False
              and any("silently" in e for e in report["errors"]),
              str(report["errors"]))

        # Negative 2: tamper impact counts -> audit must fail.
        subprocess.run([sys.executable, os.path.join(here, "clean.py"),
                        "--data", data, "--out-dir", out],
                       check=True, capture_output=True)
        impact_path = os.path.join(out, "impact.json")
        impact = json.load(open(impact_path, encoding="utf-8"))
        impact["rows_after"] += 5
        json.dump(impact, open(impact_path, "w", encoding="utf-8"))
        report = audit(data, out)
        check("tampered_impact_caught", report["ok"] is False,
              str(report["errors"]))

        # Negative 3: delete anomaly list -> audit must fail.
        os.remove(os.path.join(out, "anomaly_list.csv"))
        report = audit(data, out)
        check("missing_anomaly_list_caught", report["ok"] is False)
    print(f"self-test: {'all' if not failures else failures} checks behaved "
          "as expected")
    return 0 if not failures else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data")
    p.add_argument("--input", help="alias: input dir/file (data auto-found)")
    p.add_argument("--output-dir")
    p.add_argument("--output", help="alias of --output-dir")
    p.add_argument("--table")
    p.add_argument("--out")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    out_dir = args.output_dir or args.output
    data = args.data
    if not data and args.input:
        from _common import discover_input
        _, _, cands = discover_input(args.input)
        data = cands[0] if cands else None
    if not data or not out_dir:
        p.error("--data and --output-dir are required (or --self-test)")
    args.output_dir = out_dir
    try:
        report = audit(data, out_dir, args.table)
    except Exception as e:
        report = {"ok": False, "checks": {}, "warnings": [],
                  "errors": [f"audit could not run: {type(e).__name__}: {e}"]}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text + "\n")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
