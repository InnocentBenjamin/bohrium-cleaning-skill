# Expected output (synthetic examples, NOT platform cases)

Run:
    python3 scripts/clean.py --data examples/example_wide.csv --out-dir /tmp/out_wide
    python3 scripts/audit.py --data examples/example_wide.csv --output-dir /tmp/out_wide

example_wide.csv (7 rows): 1 exact-duplicate excess removed -> 6 rows;
G3 missing tokens NA/? set to missing (originals in anomaly_list.csv);
sex/school case variants merged (R06); age=150 flagged R09 range
violation and KEPT; student_id leading zeros preserved (identifier).
No imputation: missing stays missing.

example_long.csv: shape preserved (long stays long); temp=-200 sentinel
set to missing (R02, repeated-sentinel rule via >=1% share); temp=85.0
flagged R08 IQR outlier within the temp group only, value kept.

example_retail.csv: 0 rows removed. Cancellation invoice C581587,
negative quantity, missing CustomerID, POST stock code and zero price
are R11 business flags — retained, because they carry business meaning.

Every run produces: cleaned.csv (_row_id+_flags), data_dictionary.md,
field_mapping.json, cleaning_rules.md/.json, impact_report.md/.json,
anomaly_list.csv (original value of every value-changing cell), cleaning_log.json/.md,
report.md, profile_before/after.json, result_draft.json; then audit.py
must report ok:true and validate_output.py must recommend ok.
