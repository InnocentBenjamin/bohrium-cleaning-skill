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
import zipfile
import xml.etree.ElementTree as ET
from functools import lru_cache
from collections import Counter
from datetime import datetime, timedelta

VERSION = "2.0.0"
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
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16"), "utf-16"
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    # latin-1 never fails; last resort so a stray byte cannot crash a case.
    return data.decode("latin-1"), "latin-1-fallback"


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


def _unique_columns(columns, meta):
    """Dedupe blank/repeated headers (recorded, never silent)."""
    out, seen = [], {}
    for i, c in enumerate(columns):
        name = str(c).strip() or f"column_{i+1}"
        if name in seen:
            seen[name] += 1
            meta.setdefault("renamed_duplicate_headers", []).append(
                f"{name} -> {name}_{seen[name]}")
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        out.append(name)
    return out


_GENERIC_TABLE_NAMES = {"data", "table", "sheet", "sheet1", "main", "raw",
                        "input", "records", "dataset", "values", "results",
                        "output", "数据", "数据表", "表", "工作表", "原始数据"}


def _named_table_scores(names, hint):
    """Score table/sheet names explicitly mentioned in task/case text.

    Mention-aware (v5): a name inside a longer word does not count
    ("dataset" does not name table "data"); a generic name ("data",
    "sheet1", 数据表) counts only with table/sheet context or quotes, so
    "clean the data" does not hijack selection to a tiny table literally
    named "data"; a negated mention ("do not use raw_dump", "不要用X表")
    never counts. Higher score = stronger explicit mention.
    """
    if not hint:
        return {}
    clauses = [c for c in re.split(r"[.!?。；;\n]+", hint.lower()) if c.strip()]
    scores = {}
    for name in names:
        n = str(name).strip().lower()
        if not n:
            continue
        if re.search(r"[\u4e00-\u9fff]", n):
            pattern = re.escape(n)  # CJK has no word boundaries to anchor on
        else:
            pattern = r"(?<![\w])" + re.escape(n) + r"(?![\w])"
        for clause in clauses:
            for m in re.finditer(pattern, clause):
                before = clause[max(0, m.start() - 45):m.start()]
                after = clause[m.end():m.end() + 30]
                if re.search(r"\b(do not|don't|dont|never|not|ignore|"
                             r"skip|exclude|instead of)\b[^,;]{0,35}$",
                             before) or \
                        re.search(r"(不要|不用|不是|忽略|跳过|排除)"
                                  r"[^，。,;]{0,15}$", before) or \
                        re.match(r"\s+(is|was)\s+not\b", after) or \
                        re.match(r"\s*不是", after):
                    continue  # negated mention: explicitly not this one
                context = bool(re.search(
                    r"\b(table|sheet|tab)\b\s*$", before[-15:]) or
                    re.match(r"\s*(table|sheet|tab)\b", after) or
                    before.rstrip().endswith(("表", "工作表")) or
                    after.lstrip().startswith(("表", "工作表")) or
                    before.rstrip()[-1:] in ("`", "'", '"', "「", "《") or
                    after.lstrip()[:1] in ("`", "'", '"', "」", "》"))
                if n in _GENERIC_TABLE_NAMES and not context:
                    continue
                score = 2 + (2 if context else 0) + (1 if re.search(
                    r"\b(clean|use|using|main|primary|source)\b|"
                    r"清洗|使用|主表|清理", clause) else 0)
                if score > scores.get(name, 0):
                    scores[name] = score
    return scores


def _pick_table(tables, hint=""):
    """SQLite main-table choice that NEVER refuses: a table explicitly
    named in the task/case text wins (mention-aware, see
    _named_table_scores), else the largest table (rows, then columns).
    Returns (table, how). The choice + alternatives go in meta/warnings."""
    scores = _named_table_scores([t["table"] for t in tables], hint)
    if scores:
        best = max(tables, key=lambda t: (scores.get(t["table"], 0),
                                          t["rows"], len(t["columns"])))
        return best["table"], "named in task/case text"
    best = max(tables, key=lambda t: (t["rows"], len(t["columns"])))
    return best["table"], "largest table (rows, then columns)"


_XL_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XL_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _xlsx_sheets(path):
    """Stdlib XLSX reader -> [(sheet_name, rows-as-string-lists)].
    Handles shared/inline strings, booleans, numbers, Excel serial dates
    in date-styled cells. No openpyxl needed."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{_XL_NS}si"):
                shared.append("".join(t.text or "" for t in
                                      si.iter(f"{_XL_NS}t")))
        date_styles = set()
        if "xl/styles.xml" in names:
            try:
                st = ET.fromstring(z.read("xl/styles.xml"))
                fmts = {int(f.get("numFmtId")): (f.get("formatCode") or "")
                        for f in st.iter(f"{_XL_NS}numFmt")}
                xfs = st.find(f"{_XL_NS}cellXfs")
                if xfs is not None:
                    for i, xf in enumerate(xfs.findall(f"{_XL_NS}xf")):
                        fid = int(xf.get("numFmtId", 0))
                        code = fmts.get(fid, "")
                        if fid in range(14, 23) or fid in (27, 28, 57) or \
                                re.search(r"[ymdhs]", code) and \
                                not re.search(r"0\.0|#", code):
                            date_styles.add(i)
            except Exception:
                pass
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rr = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            for rel in rr:
                rels[rel.get("Id")] = rel.get("Target")
        sheets = []
        for sh in wb.iter(f"{_XL_NS}sheet"):
            target = rels.get(sh.get(f"{_XL_R}id"), "")
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in names:
                continue
            root = ET.fromstring(z.read(target))
            rows = []
            for row in root.iter(f"{_XL_NS}row"):
                cells, width = {}, 0
                for c in row.findall(f"{_XL_NS}c"):
                    ref = c.get("r", "")
                    col = 0
                    for ch in ref:
                        if ch.isalpha():
                            col = col * 26 + ord(ch.upper()) - 64
                        else:
                            break
                    idx = max(col - 1, 0)
                    width = max(width, idx + 1)
                    t = c.get("t")
                    v = c.find(f"{_XL_NS}v")
                    if t == "inlineStr":
                        val = "".join(x.text or "" for x in
                                      c.iter(f"{_XL_NS}t"))
                    elif v is None or v.text is None:
                        val = ""
                    elif t == "s":
                        i = int(float(v.text))
                        val = shared[i] if 0 <= i < len(shared) else ""
                    elif t == "b":
                        val = "TRUE" if v.text in ("1", "true") else "FALSE"
                    elif t in ("str", "e"):
                        val = v.text
                    else:
                        try:
                            num = float(v.text)
                        except ValueError:
                            val = v.text
                        else:
                            style = c.get("s")
                            if style is not None and \
                                    int(style) in date_styles and num > 0:
                                dt = datetime(1899, 12, 30) + \
                                    timedelta(days=num)
                                val = fmt_datetime(dt)
                            else:
                                val = fmt_number(num)
                    cells[idx] = val
                rows.append([cells.get(i, "") for i in range(width)])
                if len(rows) > MAX_ROWS:
                    break
            sheets.append((sh.get("name", target), rows))
        return sheets


def read_table(path, table=None, hint=""):
    """Return (columns, rows, meta). Rows are lists of strings, verbatim
    (None -> ''). Supports CSV/TSV/semicolon/pipe/TXT, JSON/JSONL, XLSX
    (stdlib), SQLite. Multi-table SQLite / multi-sheet XLSX auto-pick the
    main table/sheet and record the choice in meta — never refuse."""
    ext = os.path.splitext(path)[1].lower()
    meta = {"source": os.path.basename(path), "path": str(path),
            "sha256": sha256_file(path), "format": ext.lstrip(".") or "csv"}
    if ext in (".db", ".sqlite", ".sqlite3"):
        tables = list_sqlite_tables(path)
        meta["tables"] = tables
        if not tables:
            return [], [], meta
        if table is not None and table not in [t["table"] for t in tables]:
            exact = [t["table"] for t in tables
                     if t["table"].lower() == str(table).lower()]
            if exact:
                table = exact[0]
            else:
                picked, how = _pick_table(tables, hint)
                meta["table_selection"] = (
                    f"requested table '{table}' not found; auto-picked "
                    f"'{picked}' ({how}) from {[t['table'] for t in tables]}")
                table = picked
        if table is None:
            table, how = _pick_table(tables, hint)
            if len(tables) > 1:
                meta["table_selection"] = (
                    f"auto-picked '{table}' ({how}) from "
                    f"{[t['table'] for t in tables]}; other tables not "
                    "cleaned — re-run with --table to choose another")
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
        columns = _unique_columns(columns, meta)
        meta.update(rows=len(rows), columns=columns)
        return columns, rows, meta

    if ext in (".xlsx", ".xlsm"):
        sheets = _xlsx_sheets(path)
        meta["sheets"] = [{"sheet": n, "rows": max(len(r) - 1, 0)}
                          for n, r in sheets]
        if not sheets:
            return [], [], meta
        # --table selects a sheet by exact name (v5: previously ignored
        # for XLSX, so a named small sheet cleaned fine but the audit,
        # re-reading with --table, silently read the largest sheet).
        name = all_rows = None
        if table is not None:
            exact = [sh for sh in sheets
                     if sh[0].lower() == str(table).lower()]
            if exact:
                name, all_rows = exact[0]
                if len(sheets) > 1:
                    meta["table_selection"] = (
                        f"sheet '{name}' selected via --table from "
                        f"{[s[0] for s in sheets]}")
            else:
                meta["table_selection"] = (
                    f"requested sheet '{table}' not found in "
                    f"{[s[0] for s in sheets]}; fell back to "
                    "named/largest sheet")
        if name is None:
            scores = _named_table_scores([sh[0] for sh in sheets], hint)
            if scores:
                name, all_rows = max(
                    sheets, key=lambda sh: (scores.get(sh[0], 0),
                                            len(sh[1])))
                how = "named in task/case text"
            else:
                name, all_rows = max(sheets, key=lambda sh: len(sh[1]))
                how = "largest sheet"
            if len(sheets) > 1:
                meta["table_selection"] = (
                    (meta.get("table_selection") or "") +
                    f" auto-picked sheet '{name}' ({how}) from "
                    f"{[s[0] for s in sheets]}").strip()
        meta["source_table"] = name
        while all_rows and all(not c.strip() for c in all_rows[-1]):
            all_rows.pop()
        if not all_rows:
            meta.update(rows=0, columns=[])
            return [], [], meta
        columns = _unique_columns(all_rows[0], meta)
        rows = [(r + [""] * len(columns))[:len(columns)]
                for r in all_rows[1:1 + MAX_ROWS]]
        meta.update(rows=len(rows), columns=columns)
        return columns, rows, meta

    with open(path, "rb") as f:
        raw = f.read()
    if raw[:4] == b"PK\x03\x04":
        raise ValueError("file is a zip/xlsx archive without .xlsx "
                         "extension; rename or export to CSV")
    if raw[:4] == b"\xd0\xcf\x11\xe0":
        raise ValueError("legacy .xls (OLE) not readable stdlib-only; "
                         "export the sheet to CSV/XLSX")
    text, enc = _decode(raw)
    meta["encoding"] = enc
    if ext in (".json", ".jsonl") or text.lstrip()[:1] in "[{":
        try:
            if ext == ".jsonl":
                records = [json.loads(l) for l in text.splitlines()
                           if l.strip()]
            else:
                data = json.loads(text)
                if isinstance(data, list):
                    records = data
                elif isinstance(data, dict):
                    lists = [v for v in data.values()
                             if isinstance(v, list) and v and
                             isinstance(v[0], dict)]
                    if lists:
                        records = max(lists, key=len)
                    elif data and all(isinstance(v, list)
                                      for v in data.values()):
                        keys = list(data)
                        n = max(len(v) for v in data.values())
                        records = [{k: (data[k][i] if i < len(data[k])
                                        else None) for k in keys}
                                   for i in range(n)]
                    else:
                        records = [data]
                else:
                    records = [{"value": data}]
            if records and not isinstance(records[0], dict):
                records = [{"value": r} for r in records]
            columns = []
            for r in records:
                if isinstance(r, dict):
                    for k in r:
                        if k not in columns:
                            columns.append(k)
            def cell(v):
                if v is None:
                    return ""
                if isinstance(v, (dict, list)):
                    return json.dumps(v, ensure_ascii=False)
                return str(v)
            rows = [[cell(r.get(c)) if isinstance(r, dict) else ""
                     for c in columns] for r in records[:MAX_ROWS]]
            columns = _unique_columns(columns, meta)
            meta.update(rows=len(rows), columns=columns)
            return columns, rows, meta
        except (json.JSONDecodeError, ValueError):
            if ext in (".json", ".jsonl"):
                raise
            meta["json_parse_failed_fell_back_to_delimited"] = True

    # Delimited text: sniff delimiter from the first non-empty lines.
    lines = [l for l in text.splitlines() if l.strip()][:5]
    delim = max([",", ";", "\t", "|"], key=lambda d: sum(
        l.count(d) for l in lines))
    if not lines or sum(l.count(delim) for l in lines) == 0:
        delim = ","
    meta["delimiter"] = delim
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    all_rows = [r for r in reader]
    while all_rows and all(not c.strip() for c in all_rows[-1]):
        all_rows.pop()
    if not all_rows:
        meta.update(rows=0, columns=[])
        return [], [], meta
    columns = _unique_columns(all_rows[0], meta)
    rows, ragged = [], 0
    for r in all_rows[1:]:
        if len(r) != len(columns):
            ragged += 1
            r = (r + [""] * len(columns))[:len(columns)]
        rows.append(r)
        if len(rows) >= MAX_ROWS:
            meta["truncated_at"] = MAX_ROWS
            break
    if ragged:
        meta["ragged_rows_padded_or_truncated"] = ragged
    meta.update(rows=len(rows), columns=columns)
    return columns, rows, meta


DATA_EXTS = (".csv", ".tsv", ".txt", ".dat", ".json", ".jsonl", ".xlsx",
             ".xlsm", ".db", ".sqlite", ".sqlite3")


def discover_input(input_dir):
    """Recursively find case.json / task.md / data candidates under a
    directory (nested OK). Data ranked: mentioned-extension first is the
    caller's job; here largest plausible data file first, case/task and
    obvious non-data names excluded."""
    case_path = task_path = None
    candidates = []
    if os.path.isfile(input_dir):
        return None, None, [input_dir]
    for root, dirs, files in os.walk(input_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            path = os.path.join(root, name)
            low = name.lower()
            if low == "case.json" and case_path is None:
                case_path = path
            elif low == "task.md" and task_path is None:
                task_path = path
            elif low.endswith(DATA_EXTS) and low not in (
                    "result.json", "profile.json", "impact.json"):
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                candidates.append((path, size))
    candidates.sort(key=lambda x: -x[1])
    return case_path, task_path, [p for p, _ in candidates]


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


def load_case(case_path):
    """case.json dict, or {} on missing/bad JSON (never crash on it)."""
    if not case_path:
        return {}
    try:
        with open(case_path, "rb") as f:
            text, _ = _decode(f.read())
        case = json.loads(text)
        return case if isinstance(case, dict) else {"case": case}
    except Exception:
        return {}


def case_id_of(case, fallback="unknown"):
    for key in ("case_id", "id", "caseId", "name"):
        if isinstance(case, dict) and case.get(key):
            return str(case[key])
    if isinstance(case, dict):
        for v in case.values():
            if isinstance(v, dict):
                got = case_id_of(v, "")
                if got:
                    return got
    return fallback


def contract_fields(case_path):
    """output_contract field names from case.json (all known shapes).
    Bad/missing case.json -> ([], {}); caller degrades, never crashes."""
    if not case_path:
        return [], {}
    case = load_case(case_path)
    contract = case.get("output_contract") or case.get("contract") or {}
    fields = []
    if isinstance(contract, dict):
        raw = contract.get("fields") or contract.get("required_fields") \
            or contract.get("required")
        if isinstance(raw, list):
            fields = [str(x.get("name") or x.get("field") or x)
                      if isinstance(x, dict) else str(x) for x in raw]
        else:
            fields = [k for k in contract
                      if k not in ("type", "description", "format")]
    elif isinstance(contract, list):
        fields = [str(x.get("name") or x.get("field") or x)
                  if isinstance(x, dict) else str(x) for x in contract]
    # Dedupe, keep order.
    return list(dict.fromkeys(fields)), case
