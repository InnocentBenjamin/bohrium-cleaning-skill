# research-data-cleaning

玻尔挑战赛北化分站第二期「科研数据清洗与处理」参赛 Skill 包（v2，
challenge-a0e888fa）。

一条命令把陌生 schema 的科研表格数据清洗成可审计的完整交付：
`python3 scripts/clean.py --input /input --output /app/output`
自动发现（嵌套目录、csv/tsv/txt/json/jsonl/xlsx/sqlite）→ 剖析 →
确定性规则 R01–R13 清洗 → 独立逐单元格血缘审计复算（静默改值即报错）
→ 拷贝代码 → 填满全部 output_contract 字段 → 交付校验。
任何异常都降级为 partial/no_data + limits 并仍产出契约完整的
result.json，绝不崩溃、绝不交白卷。原则：不静默删改（删行仅完全重复
超出份、异常/业务行删 0、删列 0，计数在 result/report 显性声明）、
保留原始值；缺失默认保留缺失（不插补）；`_row_id`/`_flags` 可追溯。

## 结构

- `SKILL.md` — Skill 本体（硬规则、最低完整交付、R01–R13 规则表、
  决策原则、result.json 映射与 status 判定表、异常处理、三固定案例
  陷阱、Harbor 精确命令序列、评分映射）
- `SUBMISSION.md` — 参赛说明（好任务/好作品/好效果、验证状态）
- `scripts/_common.py` — 零依赖共享层：CSV/TSV/分号/JSON/SQLite 读取
  （utf-8/gb18030、小数逗号）、类型推断、剖析（缺失/重复/分布/哨兵候选）
- `scripts/profile.py` — 清洗前剖析 / SQLite 列表示（多表自动选主表并记录）
- `scripts/clean.py` — 一条命令全管线（--input/--output：发现→剖析→
  清洗→审计→拷贝代码→填契约→校验，防崩兜底）；亦支持 --data 单文件模式
- `scripts/audit.py` — 独立审计：行数对账、逐单元格血缘（静默改值报错）、
  impact/规则计数复算、输入 hash 核对
- `scripts/validate_output.py` — 交付校验（文件齐全、result 字段与
  output_contract、audit ok、规则覆盖；不齐生成 partial_note.md）
- `examples/` — 合成示例：宽表（学生形）、长表、零售形 + 期望产出说明
  + result 模板（合成数据，不是平台正式测试案例）
- `LICENSE` — MIT

## 快速验证

```bash
python3 scripts/profile.py --self-test
python3 scripts/clean.py --self-test
python3 scripts/audit.py --self-test
python3 scripts/validate_output.py --self-test
mkdir -p /tmp/in_wide && cp examples/example_wide.csv /tmp/in_wide/
python3 scripts/clean.py --input /tmp/in_wide --output /tmp/out_wide
cat /tmp/out_wide/result.json
```

SQLite 多表/XLSX 多 sheet：优先题面点名的表/sheet，否则自动选最大者，
选择与其它表名写入 warnings（绝不拒绝运行）；`--table` 可手动指定。
XLSX 由纯标准库读取（共享字符串/内联字符串/日期样式），无需 openpyxl。

## 完整示例产出（每案例最低交付）

`cleaned.csv`（`_row_id`+清洗列+`_flags`）+ `data_dictionary.md` /
`field_mapping.json`（原名→清洗名、类型、单位、缺失/ distinct 前后、
约束、哨兵码）+ `cleaning_rules.md`/`.json`（R01–R13 缺失/异常/重复
规则表及受影响计数）+ `impact_report.md`/`impact.json`（行数/列数/
缺失前后、每列分布前后）+ `anomaly_list.csv`（每个变更/标记单元格
的原始值）+ `cleaning_log.json`/`.md`（版本、输入 hash、参数）+
`report.md` + `profile_before/after.json` + `audit_report.json` +
五份脚本代码 + `result.json`（全部 output_contract 字段 + case_id +
status/sources/uncertainty/change_records）。缺任一 ⇒ status=partial
并列 limits，由 validate_output.py 机械判定。

## 题面契约

固定 3 案例：Air Quality / Student Performance / Online Retail
（含 SQLite 形态），A/B 白板对照、3 案例×3 重复。Harbor 契约：
Skill 在 /skills/weekly-skill，输入 /input/case.json + task.md，
工作 /app/work，结果 /app/output；预算 64 请求/900 秒/16384 token；
资源至多 50 个 UTF-8 文本文件、单文件 500KB、总 2MB。
GITHUB_URL.txt 第一行仓库 URL、第二行 SKILL.md（建仓后填入真实链接）。
正式提交走 Playground CLI 并附本地智能体真实 trace（本包不含凭据）。
