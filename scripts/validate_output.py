#!/usr/bin/env python3
"""Validate a finished /app/output cleaning delivery (stdlib only).

Usage:
    python3 validate_output.py --output-dir /app/output
    python3 validate_output.py --output-dir /app/output --case /input/case.json
    python3 validate_output.py --output-dir /app/output --case /input/case.json --fix-result
    python3 validate_output.py --self-test

Checks: required files (cleaned table, dictionary/mapping, rules table,
impact report, anomaly list, log, profiles, audit, code, report, result);
result.json carries case_id/status/sources/uncertainty/change_records plus
EVERY output_contract field from --case (never dropped/renamed, never null
without explanation); audit_report.json ok:true; impact_report carries
before/after row counts; cleaning_rules covers missing/anomaly/duplicate
rules. Status consistency: complete delivery may claim "ok"; anything
missing forces "partial" with explicit limits (partial_note.md written);
"no_data" is accepted only with a report instead of a cleaned table.
Exit 0 = complete; 1 = partial/inconsistent.
"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import contract_fields

REQUIRED_FILES = ["cleaned.csv", "data_dictionary.md", "field_mapping.json",
                  "cleaning_rules.md", "cleaning_rules.json",
                  "impact_report.md", "impact.json", "anomaly_list.csv",
                  "cleaning_log.json", "cleaning_log.md", "report.md",
                  "profile_before.json", "profile_after.json",
                  "audit_report.json", "result.json",
                  "_common.py", "profile.py", "clean.py", "audit.py",
                  "validate_output.py"]
RESULT_FIELDS = ["case_id", "status", "sources", "uncertainty",
                 "change_records"]


def validate(output_dir, case_path=None):
    checks, limits = {}, []

    def check(name, ok, limit=None):
        checks[name] = bool(ok)
        if not ok and limit:
            limits.append(limit)

    present = {n: os.path.isfile(os.path.join(output_dir, n))
               and os.path.getsize(os.path.join(output_dir, n)) > 0
               for n in REQUIRED_FILES}
    result = {}
    if present["result.json"]:
        try:
            result = json.load(open(os.path.join(output_dir, "result.json"),
                                    encoding="utf-8"))
            if not isinstance(result, dict):
                check("result_json_is_object", False,
                      "result.json is not a JSON object")
                result = {}
        except (OSError, json.JSONDecodeError) as e:
            check("result_json_parseable", False,
                  f"result.json unparseable: {e}")
    status = result.get("status")
    if status == "no_data":
        check("no_data_report_present",
              os.path.isfile(os.path.join(output_dir, "report.md")),
              "status no_data but no report.md explaining why")
        for field in RESULT_FIELDS:
            check(f"result_field_{field}", field in result,
                  f"result.json missing field {field!r}")
        all_ok = all(v is True for v in checks.values())
        return {"ok": all_ok,
                "status_recommendation": "no_data" if all_ok else "partial",
                "checks": checks, "limits": limits,
                "missing_files": [n for n, p in present.items() if not p]}

    for name in REQUIRED_FILES:
        check(f"file_{name}", present[name], f"missing required file {name}")
    for field in RESULT_FIELDS:
        check(f"result_field_{field}", field in result,
              f"result.json missing field {field!r}")
    fields, _ = contract_fields(case_path) if case_path else ([], {})
    for field in fields:
        check(f"contract_field_{field}", field in result,
              f"result.json dropped output_contract field {field!r}")
        if field in result and result[field] is None:
            check(f"contract_field_{field}_filled", False,
                  f"output_contract field {field!r} is null; fill it from "
                  "the deliverables or explain in uncertainty and downgrade")
    if present["audit_report.json"]:
        try:
            audit = json.load(open(os.path.join(output_dir,
                                                "audit_report.json"),
                                   encoding="utf-8"))
            check("audit_ok", audit.get("ok") is True,
                  "audit_report.json is not ok: true "
                  f"(errors: {audit.get('errors')})")
            check("result_audit_ok_matches",
                  result.get("audit_ok") in (True, audit.get("ok")),
                  "result.json audit_ok disagrees with audit_report.json")
        except (OSError, json.JSONDecodeError) as e:
            check("audit_ok", False, f"audit_report.json unparseable: {e}")
    if present["impact_report.md"]:
        text = open(os.path.join(output_dir, "impact_report.md"),
                    encoding="utf-8", errors="replace").read()
        check("impact_before_after", "->" in text and "rows" in text,
              "impact_report.md lacks before -> after row counts")
    if present["cleaning_rules.md"]:
        text = open(os.path.join(output_dir, "cleaning_rules.md"),
                    encoding="utf-8", errors="replace").read()
        check("rules_cover_missing_anomaly_duplicate",
              all(tok in text for tok in ("R01", "R07", "R08")),
              "cleaning_rules.md must cover missing (R01), duplicate (R07) "
              "and anomaly/outlier (R08) rules")
    if present["cleaned.csv"]:
        with open(os.path.join(output_dir, "cleaned.csv"),
                  encoding="utf-8", errors="replace") as f:
            header = f.readline()
        check("cleaned_traceability_columns",
              "_row_id" in header and "_flags" in header,
              "cleaned.csv lacks _row_id/_flags traceability columns")

    complete = all(v is True for v in checks.values())
    recommendation = "ok" if complete else "partial"
    if status == "ok" and recommendation != "ok":
        limits.append("result.json claims status ok but delivery is "
                      "incomplete; status must be partial with these limits")
    return {"ok": complete and status in ("ok", None),
            "status_recommendation": recommendation,
            "declared_status": status, "checks": checks, "limits": limits,
            "missing_files": [n for n, p in present.items() if not p]}


def _write_delivery(directory):
    os.makedirs(directory, exist_ok=True)
    files = {
        "cleaned.csv": "_row_id,value,_flags\n1,10,\n",
        "data_dictionary.md": "# Dictionary\nvalue numeric\n",
        "field_mapping.json": "[]\n",
        "cleaning_rules.md": "R01 missing R07 duplicate R08 outlier\n",
        "cleaning_rules.json": "[]\n",
        "impact_report.md": "- rows: 1 -> 1\n",
        "impact.json": "{}\n",
        "anomaly_list.csv": "row_id,column,original_value,cleaned_value,"
                            "rule_id,action,severity,note\n",
        "cleaning_log.json": "{}\n", "cleaning_log.md": "# Log\n",
        "report.md": "# Report\n",
        "profile_before.json": "{}\n", "profile_after.json": "{}\n",
        "audit_report.json": json.dumps({"ok": True, "errors": []}),
        "result.json": json.dumps({
            "case_id": "self-test", "status": "ok", "audit_ok": True,
            "sources": ["synthetic"], "uncertainty": "none",
            "change_records": []}),
        "_common.py": "# code\n", "profile.py": "# code\n",
        "clean.py": "# code\n", "audit.py": "# code\n",
        "validate_output.py": "# code\n",
    }
    for name, content in files.items():
        open(os.path.join(directory, name), "w", encoding="utf-8").write(content)


def self_test():
    failures = 0

    def run_case(name, mutate=None):
        nonlocal failures
        with tempfile.TemporaryDirectory() as tmp:
            _write_delivery(tmp)
            if mutate:
                mutate(tmp)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                rc = main(["--output-dir", tmp])
            report = json.loads(buf.getvalue())
            note = os.path.join(tmp, "partial_note.md")
            if mutate is None:
                good = rc == 0 and report["ok"] is True \
                    and report["status_recommendation"] == "ok" \
                    and not os.path.exists(note)
            else:
                good = rc == 1 and report["ok"] is False \
                    and report["status_recommendation"] == "partial" \
                    and os.path.isfile(note) and bool(report["limits"])
            failures += 0 if good else 1
            print(f"[{'OK ' if good else 'FAIL'}] {name}: rc={rc} "
                  f"recommendation={report['status_recommendation']}")

    def drop_field(d):
        p = os.path.join(d, "result.json")
        r = json.load(open(p, encoding="utf-8")); del r["uncertainty"]
        json.dump(r, open(p, "w", encoding="utf-8"))

    def audit_false(d):
        json.dump({"ok": False, "errors": ["planted"]},
                  open(os.path.join(d, "audit_report.json"), "w",
                       encoding="utf-8"))

    def missing_cleaned(d):
        os.remove(os.path.join(d, "cleaned.csv"))

    def rules_incomplete(d):
        open(os.path.join(d, "cleaning_rules.md"), "w",
             encoding="utf-8").write("only R01 here\n")

    def no_traceability(d):
        open(os.path.join(d, "cleaned.csv"), "w",
             encoding="utf-8").write("value\n10\n")

    run_case("complete_delivery_accepted")
    run_case("result_field_dropped", drop_field)
    run_case("audit_ok_false", audit_false)
    run_case("cleaned_csv_missing", missing_cleaned)
    run_case("rules_table_incomplete", rules_incomplete)
    run_case("traceability_columns_missing", no_traceability)
    print(f"self-test: {6 - failures}/6 cases behaved as expected")
    return 0 if failures == 0 else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-dir")
    p.add_argument("--output", help="alias of --output-dir")
    p.add_argument("--input", help="input dir: case.json auto-found inside")
    p.add_argument("--case", help="case.json for output_contract fields")
    p.add_argument("--fix-result", action="store_true",
                   help="patch result.json status/limits to match reality")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    args.output_dir = args.output_dir or args.output or "/app/output"
    if not args.case and args.input:
        from _common import discover_input
        args.case, _, _ = discover_input(args.input)
    try:
        report = validate(args.output_dir, args.case)
    except Exception as e:
        report = {"ok": False, "status_recommendation": "partial",
                  "checks": {}, "limits": [f"validator error: {e}"],
                  "missing_files": []}
    if report["status_recommendation"] == "partial":
        note = os.path.join(args.output_dir, "partial_note.md")
        with open(note, "w", encoding="utf-8") as f:
            f.write("# Partial delivery\n\nThis delivery is incomplete; "
                    "status must be `partial`. Limits:\n\n")
            for limit in report["limits"]:
                f.write(f"- {limit}\n")
        report["partial_note"] = note
        if args.fix_result:
            result_path = os.path.join(args.output_dir, "result.json")
            if os.path.isfile(result_path):
                result = json.load(open(result_path, encoding="utf-8"))
                result["status"] = "partial"
                result["limits"] = report["limits"]
                with open(result_path, "w", encoding="utf-8") as f:
                    json.dump(result, f, ensure_ascii=False, indent=2)
                report["result_patched"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
