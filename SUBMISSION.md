# 参赛说明：科研数据清洗与处理 Skill

- 赛事：玻尔挑战赛北化分站第二期（科研数据分析方向）
- 题目：科研数据清洗与处理（challenge-a0e888fa，截止 2026-12-27）
- GitHub 公开链接：见 GITHUB_URL.txt（第一行仓库 URL，第二行 SKILL.md；
  建仓后填入真实链接）
- 一句话方法：剖析陌生数据 → 确定性规则 R01–R13 清洗（缺失
  token/哨兵码置缺失、类型规范化、类别大小写合并、完全重复行删除；
  异常值/越界/取消退货等业务事件只标记不删除）→ 产出清洗表+
  数据字典/字段映射+规则表+前后影响报告+保留原始值的异常清单+
  日志/代码 → 独立逐单元格血缘审计 → 交付校验判定 status。
  不静默删改、不默认插补、全程不手抄数值。

## 好任务：它解决什么问题

科研数据清洗最常见的翻车不是没洗干净，而是洗得不可信：-200 哨兵码
当真实测量值、缺失被均值悄悄填上、异常值被截断、取消订单/退货被当
脏数据删掉、重复行删了不留清单、ID 前导零被数值化、清洗前后分布
变化说不清。基础 Agent 面对陌生 schema 容易凭感觉发挥、只交一张
清洗表。本 Skill 把「可信清洗」拆成可执行、可机器检查的步骤：
每条规则有条件/动作/受影响计数，每个实质变更保留原始值，
清洗表带 `_row_id`/`_flags` 可追溯，审计脚本独立复算行数对账与
逐单元格血缘——静默改一个值就会被抓出来。

## 好作品：怎么做到的

评分维度 → 实现对照（实际效果40/使用增益25/创新增益15/可靠体验10/
生态贡献10，另 GitHub 附加 5）：

| 维度 | 本包实现 |
|---|---|
| 完整性 | 每案例最低完整交付：cleaned.csv + data_dictionary.md/field_mapping.json + cleaning_rules.md/.json（缺失/异常/重复规则表）+ impact_report.md/.json（行数/缺失/每列分布前后）+ anomaly_list.csv + cleaning_log.json/.md（版本/hash/参数）+ report.md + profile 前后 + audit_report.json + 五份脚本 + result.json；validate_output.py 机械判定 ok/partial/no_data |
| 正确性 | audit.py 独立复算：行数对账（输入=清洗+删除重复）、删除行确为完全重复、逐单元格血缘（等值格式规范化或有异常清单条目，否则报错）、impact/规则计数复算、输入 sha256 核对 |
| 消灭转录 | clean.py 一条命令全管线（发现→剖析→清洗→审计复算→拷贝代码→填满全部 output_contract 字段→校验），result 永不为 null 字段、无需 Agent 手工补填/cp；计数/统计全部脚本计算，gain_metrics/checkpoints 留痕 |
| 规则与决策 | R01–R13 确定性规则表 + 决策原则（缺失是信息、异常是问题、取消/退货是业务事件、删除只用于完全重复）；开关 --impute/--keep-duplicates/--no-sentinel 对应题面/字典的显式政策 |
| 三案例适配 | Air Quality：分号+小数逗号+-200 哨兵+Date/Time 分列；Student：类别大小写合并、不臆造等级范围、二值不数值化；Online Retail+SQLite：取消单/负数量/零价/缺失客户/特殊货号只标记，ID 保字符串，多表自动选主表（题面点名优先、否则最大表）并在 warnings 记录 |
| 异常鲁棒性 | 宽/长表（长表按变量分组 IQR、形状保留）、中文列名/gb18030、全缺失/常数列保留报告、空输入 no_data、坏 case.json/嵌套目录/XLSX/编码/ragged 行容错、任何异常 partial+limits 仍产 result.json、0.5M 行级单遍处理（等值格式规范化聚合记日志不淹没异常清单） |
| 可复现 | 五份零依赖（标准库）脚本一并交付 output；日志含工具版本/Python 版本/输入 hash/参数；合成示例带期望产出说明 |

输入输出契约、规则表、精确命令序列见 SKILL.md；合成示例在
`examples/`（明确标注：合成数据，不是平台正式测试案例）。

复现命令：

```bash
python3 scripts/profile.py --self-test
python3 scripts/clean.py --self-test
python3 scripts/audit.py --self-test
python3 scripts/validate_output.py --self-test
python3 scripts/clean.py --data examples/example_wide.csv --out-dir /tmp/out_wide
python3 scripts/audit.py --data examples/example_wide.csv --output-dir /tmp/out_wide
```

## 好效果：验证状态（如实写）

已实测（2026-12-25 本地运行）：
- 四脚本 `--self-test` 全过：profile 7 项（宽/长识别、SQLite 列表示/
  多表自动选主表（题面点名优先、否则最大表）并在 warnings 记录/抽表）；clean 21 项（Air 形分号+小数逗号+-200 哨兵+
  重复删除+Time 列、Student 形大小写合并+缺失保留、Retail 形业务
  标记不删、长表形状保留+分组异常、SQLite+显式插补标记、开关生效、
  空输入 no_data、14 类产物齐全）；audit 4 项（正例通过、静默改值/
  篡改 impact/删异常清单三个负例均被抓）；validate 6 项（完整交付
  接受、删字段/audit 假/缺清洗表/规则不全/无追溯列五个负例均判
  partial 并生成 partial_note.md）。
- 三形状合成数据全流程（profile→clean --case→audit→拷贝代码→补
  result→validate --case）：宽表 Air 形 301 行（哨兵 244 格置缺失、
  重复删 1 行）、长表 242 行（分组 IQR 异常）、SQLite Retail 形
  500 行（业务标记 565 条、零删除），三者 audit ok、validate 判 ok，
  output_contract 字段无一丢失。
- examples 三例（宽/长/零售）与 expected_output.md 逐项核对一致。
- 规模测试：20 万行零售形数据 clean 约 10 秒、audit 约 3 秒
  （本地实测），外推 Online Retail 全量约半分钟级，远在 900 秒预算内。
- 边界：空文件走 no_data 报告不崩溃；中文列名保留；全缺失列保留并
  R12 报告；包内无任何真实凭据（仅占位 GITHUB_URL）。

v2 追加实测（2026-12-25）：四脚本 self-test 全过（clean 新增负例：嵌套
输入+坏 case.json+GBK+ragged+重复表头、空输入目录 partial、多表 SQLite
自动选表、XLSX 标准库读取、仅表头 no_data 契约非 null）；三形态一条
命令端到端（Air 嵌套目录/Student/SQLite 多表 Retail 2 万行）均 status
ok、audit ok、22 个交付文件；负例组（空目录/坏 case/仅表头/二进制垃圾/
zip 伪装）全部仍产 result.json+report.md 且退出码 0；50 万行零售形
全链（含审计复算）约 29 秒。

未验证 / 待确认：
- 尚未在平台固定 3 案例真实数据上运行（本地无该数据）；SKILL.md 已
  按 Harbor 契约写明绝对路径命令序列与三案例陷阱，规则为确定性
  规则并允许按数据字典用开关覆盖。
- GitHub 仓库尚未创建，GITHUB_URL.txt 第一行为占位，建仓后替换为
  真实公开链接（协调员处理）；正式提交与 trace 由协调员走
  Playground CLI，本包不含凭据、不含提交动作。

版本：v5（2026-12-26，在 v4 政策修复之上定点修显式选择与审计对账：
保留重复时 impact 的 removed 计数改为实际删除行数（此前把保留的重复
计为已删除，审计行数对账必挂、status 被降 partial）；XLSX 的 --table
真正按表名选 sheet（此前被忽略，题面点名小表时清洗与审计读的不是
同一张表）；SQLite/XLSX 点名匹配改为提及感知——通用表名 data 需有
table/sheet 上下文才算点名（"clean the data" 不再劫持到名为 data 的
小表）、否定提及（do not use X）不算点名、子串不算点名；clean 自检
新增 5 项，文件数仍 15、GitHub 不变）。v4（2026-12-26，定点修政策误触发：政策检测改为分句+否定感知
——case.json 契约字段名 imputed_cells、"报告插补数量"等提及不再误触发
插补，"do not impute/不要插补/保留缺失"等否定政策优先于肯定提及，
"do not keep duplicates"不再误判保留重复，"model"不再误判众数，
显式声明哨兵码为真实值时自动关哨兵规则；clean 自检新增 9 项政策
负例/正例，文件数仍 15、GitHub 不变）。v3（2026-12-26，v1 得分 73、v2 得分 71 后定点修：一条命令只作
安全打底并快照，强制第二步精修核对——按 task.md 核对政策/数据源/
启发式字段/规则合理性/status，关键词政策误触发（如「不要插补」被
误判为要求插补）时用显式开关确定性重跑+复审+复验，变差则恢复
打底版；不堆新功能，文件数仍 15、GitHub 不变）。v2（2026-12-25）：
一条命令全管线+防崩兜底+输入容错+增益显性化。方法学复用已验证的
可视化 v2 包（make-spec/审计对齐/validate status 判定打法），适配
清洗题契约。
