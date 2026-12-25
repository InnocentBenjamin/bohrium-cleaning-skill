#!/usr/bin/env python3
"""Shared zero-dependency IO / profiling helpers for the cleaning skill.

Stdlib only. Every script in this package imports this module from its own
directory, so copy all of scripts/ together when delivering code.
"""
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import statistics
from functools import lru_cache
from collections import Counter
from datetime import datetime

VERSION = "1.0.0"
MAX_ROWS = 2_000_000

MISSING_TOKENS = {"", "na", "n/a", "nan", "null", "none", "nil", "?",
                  "-", "--", ".", "missing", "unknown_missing", "缺失", "无数据"}
# Exact repeated sentinel values treated as missing codes (Air Quality -200).
SENTINEL_VALUES = {-200.0, -999.0, -9999.0, -99999.0}
ID_HINTS = ("id", "invoice", "stockcode", "stock_code", "customer",
            "编号", "代码", "单号", "学号")
DATETIME_HINTS = ("date", "time", "timestamp", "日期", "时间")
LONG_VAR_HINTS = ("variable", "measure", "indicator", "metric", "指标", "变量")
LONG_VALUE_HINTS = ("value", "reading", "result", "值", "数值", "测量值")
DT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
              "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
              "%d/%m/%Y %H:%M", "%d/%m/%Y", "%m/%d/%Y %H:%M", "%m/%d/%Y",
              "%d-%m-%Y %H.%M.%S", "%d-%m-%Y", "%Y-%m-%dT%H:%M:%S",
              "%Y-%m-%dT%H:%M", "%H:%M:%S", "%H:%M", "%H.%M.%S")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@lru_cache(maxsize=100000)
def is_missing_token(raw):
    return raw is None or str(raw).strip().lower() in MISSING_TOKENS


@lru_cache(maxsize=200000)
def parse_number(raw):
    """Float or None. Handles decimal comma (1,5), thousands commas
    (1,234.5), trailing %, surrounding spaces. Never strips currency."""
    if raw is None:
        return None
    s = str(raw).strip()
    if s.lower() in MISSING_TOKENS:
        return None
    if s.endswith("%"):
        s = s[:-1].strip()
    if re.fullmatch(r"[+-]?\d+,\d+", s):          # decimal comma
        s = s.replace(",", ".")
    elif re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?", s):  # thousands
        s = s.replace(",", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def fmt_number(v):
    if v is None:
        return ""
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return repr(round(v, 10))


@lru_cache(maxsize=200000)
def parse_datetime(raw):
    """datetime or None; tries ISO first, then common research formats."""
    if raw is None:
        return None
    s = str(raw).strip()
    if s.lower() in MISSING_TOKENS:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", ""))
    except ValueError:
        pass
    for fmt in DT_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def fmt_datetime(dt):
    if dt.second:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if dt.hour or dt.minute:
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d")


TIME_ONLY = re.compile(r"^\d{1,2}[:.]\d{2}([:.]\d{2})?$")


def _decode(data):
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def list_sqlite_tables(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        out = []
        for (name,) in rows:
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')]
            n = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            out.append({"table": name, "columns": cols, "rows": n})
        return out
    finally:
        con.close()


def read_table(path, table=None):
    """Return (columns, rows, meta). Rows are lists of strings, verbatim
    (None -> ''). Supports CSV/TSV/semicolon/pipe, JSON/JSONL, SQLite."""
    ext = os.path.splitext(path)[1].lower()
    meta = {"source": os.path.basename(path), "path": str(path),
            "sha256": sha256_file(path), "format": ext.lstrip(".") or "csv"}
    if ext in (".db", ".sqlite", ".sqlite3"):
        tables = list_sqlite_tables(path)
        meta["tables"] = tables
        if not tables:
            return [], [], meta
        if table is None:
            if len(tables) == 1:
                table = tables[0]["table"]
            else:
                raise ValueError(
                    "SQLite has multiple tables "
                    f"{[t['table'] for t in tables]}; pass --table explicitly "
                    "(choose from the data dictionary, never guess)")
        meta["source_table"] = table
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            cur = con.execute(f'SELECT * FROM "{table}"')
            columns = [d[0] for d in cur.description]
            rows = []
            for r in cur:
                rows.append(["" if v is None else str(v) for v in r])
                if len(rows) >= MAX_ROWS:
                    meta["truncated_at"] = MAX_ROWS
                    break
        finally:
            con.close()
        meta.update(rows=len(rows), columns=columns)
        return columns, rows, meta

    with open(path, "rb") as f:
        text, enc = _decode(f.read())
    meta["encoding"] = enc
    if ext in (".json", ".jsonl"):
        records = []
        if ext == ".jsonl":
            records = [json.loads(l) for l in text.splitlines() if l.strip()]
        else:
            data = json.loads(text)
            records = data if isinstance(data, list) else data.get("records", [])
        columns = []
        for r in records:
            for k in r:
                if k not in columns:
                    columns.append(k)
        rows = [["" if r.get(c) is None else str(r.get(c, ""))
                 for c in columns] for r in records[:MAX_ROWS]]
        meta.update(rows=len(rows), columns=columns)
        return columns, rows, meta

    # Delimited text: sniff delimiter from the header line.
    first = text.splitlines()[0] if text.splitlines() else ""
    delim = max([",", ";", "\t", "|"], key=lambda d: first.count(d))
    if first.count(delim) == 0:
        delim = ","
    meta["delimiter"] = delim
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    all_rows = [r for r in reader]
    # Drop fully-empty trailing lines only; keep interior blanks as rows.
    while all_rows and all(not c.strip() for c in all_rows[-1]):
        all_rows.pop()
    if not all_rows:
        meta.update(rows=0, columns=[])
        return [], [], meta
    columns = [c.strip() for c in all_rows[0]]
    rows = []
    for r in all_rows[1:]:
        if len(r) < len(columns):
            r = r + [""] * (len(columns) - len(r))
        rows.append(r[:len(columns)])
        if len(rows) >= MAX_ROWS:
            meta["truncated_at"] = MAX_ROWS
            break
    meta.update(rows=len(rows), columns=columns)
    return columns, rows, meta


def quantile(sorted_vals, q):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def numeric_stats(vals):
    """vals: list of floats (non-missing). Sample SD (ddof=1)."""
    if not vals:
        return {"n": 0, "mean": None, "sd": None, "median": None,
                "q1": None, "q3": None, "min": None, "max": None}
    s = sorted(vals)
    return {"n": len(vals), "mean": round(statistics.fmean(vals), 6),
            "sd": round(statistics.stdev(vals), 6) if len(vals) > 1 else 0.0,
            "median": round(quantile(s, 0.5), 6),
            "q1": round(quantile(s, 0.25), 6),
            "q3": round(quantile(s, 0.75), 6),
            "min": s[0], "max": s[-1]}


def infer_kind(name, values):
    """identifier | datetime | numeric | categorical (deterministic)."""
    low = name.lower()
    nonmiss = [v for v in values if not is_missing_token(v)]
    if not nonmiss:
        return "categorical"
    sample = nonmiss[:2000]
    if any(h in low for h in ID_HINTS):
        return "identifier"
    # Leading-zero codes are identifiers, not numbers (00123 != 123).
    if any(re.fullmatch(r"0\d+", v.strip()) for v in sample):
        return "identifier"
    hinted = any(h in low for h in DATETIME_HINTS)
    if hinted:
        dt_ok = sum(1 for v in sample if parse_datetime(v) is not None)
        if dt_ok >= 0.8 * len(sample):
            return "datetime"
    num_ok = sum(1 for v in sample if parse_number(v) is not None)
    if num_ok >= 0.8 * len(sample):
        return "numeric"
    if not hinted:
        dt_ok = sum(1 for v in sample if parse_datetime(v) is not None)
        if dt_ok >= 0.8 * len(sample) and \
                any(re.search(r"[-/:]", v) for v in sample[:20]):
            return "datetime"
    return "categorical"


def detect_long(columns, kinds):
    """Long/tidy shape: a variable column + a numeric value column."""
    var = val = None
    for c in columns:
        low = c.lower()
        if var is None and any(h in low for h in LONG_VAR_HINTS):
            var = c
        if val is None and any(h in low for h in LONG_VALUE_HINTS) \
                and kinds.get(c) == "numeric":
            val = c
    return {"is_long": bool(var and val), "variable_column": var,
            "value_column": val}


def sentinel_columns(columns, rows, kinds):
    """Numeric columns where a sentinel code repeats (>=2 or >=1%)."""
    out = {}
    for j, c in enumerate(columns):
        if kinds.get(c) != "numeric":
            continue
        counts = Counter()
        for r in rows:
            v = parse_number(r[j])
            if v in SENTINEL_VALUES:
                counts[v] += 1
        hits = {v: n for v, n in counts.items()
                if n >= 2 or (rows and n / len(rows) >= 0.01)}
        if hits:
            out[c] = hits
    return out


def profile_data(columns, rows):
    """Full deterministic profile of a table (list-of-lists of strings)."""
    cols = {}
    kinds = {}
    for j, c in enumerate(columns):
        values = [r[j] for r in rows]
        kind = infer_kind(c, values)
        kinds[c] = kind
        missing = sum(1 for v in values if is_missing_token(v))
        entry = {"kind": kind, "missing": missing,
                 "missing_pct": round(100 * missing / len(rows), 3) if rows else 0.0,
                 "distinct": len({v.strip() for v in values
                                  if not is_missing_token(v)})}
        if kind == "numeric":
            nums = [parse_number(v) for v in values
                    if not is_missing_token(v)]
            entry["unparseable"] = sum(1 for v in nums if v is None)
            entry["stats"] = numeric_stats([v for v in nums if v is not None])
            entry["negative"] = sum(1 for v in nums if v is not None and v < 0)
            entry["zero"] = sum(1 for v in nums if v == 0)
        elif kind in ("categorical", "identifier"):
            levels = Counter(v.strip() for v in values
                             if not is_missing_token(v))
            entry["top_levels"] = levels.most_common(15)
            entry["levels_total"] = len(levels)
        elif kind == "datetime":
            dts = [parse_datetime(v) for v in values
                   if not is_missing_token(v)]
            entry["unparseable"] = sum(1 for v in dts if v is None)
            ok = [d for d in dts if d is not None]
            if ok and all(TIME_ONLY.match(v.strip()) for v in values
                          if not is_missing_token(v)):
                entry["min"] = min(ok).strftime("%H:%M:%S")
                entry["max"] = max(ok).strftime("%H:%M:%S")
            else:
                entry["min"] = fmt_datetime(min(ok)) if ok else None
                entry["max"] = fmt_datetime(max(ok)) if ok else None
        cols[c] = entry
    seen, dup_excess = set(), 0
    for r in rows:
        t = tuple(r)
        if t in seen:
            dup_excess += 1
        seen.add(t)
    return {"rows": len(rows), "columns": columns, "kinds": kinds,
            "column_profiles": cols, "duplicate_excess_rows": dup_excess,
            "missing_total": sum(c["missing"] for c in cols.values()),
            "long_format": detect_long(columns, kinds),
            "sentinel_candidates": {
                c: {fmt_number(k): v for k, v in hits.items()}
                for c, hits in sentinel_columns(columns, rows, kinds).items()}}


def contract_fields(case_path):
    """output_contract field names from case.json (all known shapes)."""
    if not case_path:
        return [], {}
    with open(case_path, encoding="utf-8") as f:
        case = json.load(f)
    contract = case.get("output_contract") or {}
    fields = []
    if isinstance(contract, dict):
        raw = contract.get("fields") or contract.get("required_fields")
        if isinstance(raw, list):
            fields = [str(x.get("name", x)) if isinstance(x, dict) else str(x)
                      for x in raw]
        else:
            fields = list(contract.keys())
    elif isinstance(contract, list):
        fields = [str(x.get("name", x)) if isinstance(x, dict) else str(x)
                  for x in contract]
    return fields, case
