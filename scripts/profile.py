#!/usr/bin/env python3
"""Profile unknown-schema research data before cleaning (stdlib only).

Usage:
    python3 profile.py --data <csv|tsv|txt|json|jsonl|xlsx|db> [--table T] [--out profile.json]
    python3 profile.py --list-tables --data <db>
    python3 profile.py --self-test

Reports shape, per-column kind (identifier/datetime/numeric/categorical),
missing counts, duplicate excess rows, numeric mean/SD/median/Q1/Q3/min/max
plus negative/zero counts, categorical top levels, datetime range,
long-vs-wide shape, and repeated sentinel-code candidates (-200/-999...).
Profile first, always — never eyeball the schema.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import list_sqlite_tables, profile_data, read_table


def self_test():
    failures = []

    def check(name, cond, detail=""):
        print(f"[{'OK ' if cond else 'FAIL'}] {name} {detail if not cond else ''}")
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "wide.csv")
        open(p, "w", encoding="utf-8").write(
            "id,when,temp,group\n001,2026-01-01,20.5,A\n002,2026-01-02,-200,B\n"
            "003,2026-01-03,,A\n003,2026-01-03,,A\n")
        cols, rows, meta = read_table(p)
        prof = profile_data(cols, rows)
        check("wide_kinds", prof["kinds"] == {
            "id": "identifier", "when": "datetime",
            "temp": "numeric", "group": "categorical"}, str(prof["kinds"]))
        check("wide_missing_and_dup", prof["missing_total"] == 2
              and prof["duplicate_excess_rows"] == 1)
        check("wide_not_long", not prof["long_format"]["is_long"])

        p2 = os.path.join(tmp, "long.csv")
        open(p2, "w", encoding="utf-8").write(
            "sample,variable,value\ns1,temp,20\ns1,ph,7\ns2,temp,21\n")
        cols, rows, _ = read_table(p2)
        check("long_detected", profile_data(cols, rows)["long_format"]
              ["is_long"])

        db = os.path.join(tmp, "x.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE a (x INTEGER)")
        con.execute("CREATE TABLE b (y TEXT)")
        con.executemany("INSERT INTO a VALUES (?)", [(1,), (2,)])
        con.commit(); con.close()
        tables = list_sqlite_tables(db)
        check("sqlite_list_tables", [t["table"] for t in tables] == ["a", "b"]
              and tables[0]["rows"] == 2)
        cols, rows, meta = read_table(db)  # v2: auto-pick, never refuse
        check("sqlite_multitable_autopick_largest",
              meta["source_table"] == "a" and len(rows) == 2
              and "table_selection" in meta, str(meta))
        cols, rows, meta = read_table(db, "a")
        check("sqlite_extract", cols == ["x"] and len(rows) == 2
              and meta["source_table"] == "a")
    print(f"self-test: {'all' if not failures else failures} checks behaved "
          "as expected")
    return 0 if not failures else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data")
    p.add_argument("--table")
    p.add_argument("--out")
    p.add_argument("--list-tables", action="store_true")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not args.data:
        p.error("--data is required (or --self-test)")
    if args.list_tables:
        print(json.dumps(list_sqlite_tables(args.data),
                         ensure_ascii=False, indent=2))
        return 0
    try:
        columns, rows, meta = read_table(args.data, args.table)
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}",
                          "rows": 0, "columns": []}, ensure_ascii=False))
        return 1
    prof = profile_data(columns, rows)
    prof["meta"] = {k: meta.get(k) for k in
                    ("source", "sha256", "format", "encoding", "delimiter",
                     "source_table", "table_selection", "truncated_at") if meta.get(k) is not None}
    text = json.dumps(prof, ensure_ascii=False, indent=2)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
