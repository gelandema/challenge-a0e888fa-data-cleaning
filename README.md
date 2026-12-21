# Conservative scientific transcription cleaning Skill

公开仓库与提交入口见 `GITHUB_URL.txt`（当前为 `https://github.com/gelandema/challenge-a0e888fa-data-cleaning`）。实现面向官方 revision2：**已发表汇总表转录 + 明确注入故障 + 数据字典 + 单位/QC规则 + cleaning workorder**。不包含正式案例或预写答案，不做总体统计，不处理原始实验观测推断。

## 能力

- 严格读取 CSV/TSV：可显式指定编码/分隔符，也可用 `encoding:"auto"` + 有序 `encoding_candidates` 与 `delimiter:"auto"`；实际采用值写入 `run.json.input.read_options`。环境存在 openpyxl 时读取单 sheet 或显式指定 sheet 的 XLSX。原文件逐字节快照并记录 SHA-256。
- 仅用案例 `rules.json` 中明确授权且有证据定位的规则：字段重命名、精确文本/乱码映射、空白与 Unicode 存储归一、日期归一、十进制数值存储修复、sentinel 转缺失、Decimal factor+offset 单位转换、明确单元格修正、QC 上下限标记、确定性去重。
- 同一字段可声明多条单位规则；引擎按实际单位匹配，不再把其他规则的行误判为 `unknown_unit`。同一单位被不同公式同时接受时明确报 `ambiguous_unit_conversion`，不做任意选择。
- `duplicates.scope` 支持 `primary_key`（默认）或 `full_row`；后者无需主键，仅删除所有字段逐字相等的完全重复行，并同样写入 `duplicates.csv`/变更账。近似匹配与主键冲突仍保留并 flag。
- 每个变更记录源 row id、原字段/现字段、原始值/前值/清洗值、理由、规则引用、来源、回退值与机器可读可逆信息。
- 真 0 与缺失分离；拒绝数值 0 作为 sentinel。异常默认只 flag。近似重复与主键冲突均保留。只有明确主键或 `full_row` 范围、`first`/`last` keep 规则且整行完全等价才删除重复。
- `run_workflow.py` 把 inspect、clean、finalize、verify 压成两条正常命令；`auto` 只依据 case 中显式声明的 `dictionary`/`rules`/`units`/`sentinels`/`workorder` 生成可复核规则并回指字段，信息不足或多表时明确拒绝，不猜规则、不绕过核验。仍可单独调用每个工具。
- `reproduce.py` 使用结果内原快照、规则和执行代码重建到 `reproduced/` 并调用独立核验器。
- 核验器独立重放/授权每项账目，重建清洗表，重算 QC、重复组和质量数字，检查哈希、行数、连续编号、单位 Decimal 回算及未授权修改。

## 快速命令

本地开发目录中的最小 synthetic 正例（**示例，非正式结果**）：

```sh
python resources/clean_data.py --input examples/synthetic/input.csv --rules examples/synthetic/rules.json --output-dir output
python resources/verify_cleaning.py --output-dir output
python output/reproduce.py
```

实际 Harbor 运行时用 `run_workflow.py` 两条正常命令：先 `inspect`，阅读实际材料；若 case 明确给出机器可读的字段/规则/单位，直接用 `auto` 生成可复核规则并完成清洗、官方 contract finalize 与独立核验；若信息不足或 case 声明多张表，再显式选择输入并编写案例规则后用 `run`。不要把示例路径或示例规则复制成正式答案。

```sh
python resources/run_workflow.py inspect --case /input/case.json --task /input/task.md --context /app/work/context.json
python resources/run_workflow.py auto --case /input/case.json --task /input/task.md --work-dir /app/work --output-dir /app/output
# auto 明确拒绝时再用显式规则：
python resources/run_workflow.py run --input /app/work/source.csv --rules /app/work/rules.json \
  --case /input/case.json --task /input/task.md --output-dir /app/output
```

## 规则依据与顺序

`resources/rules.schema.json` 是辅助结构说明，运行时验证更严格。顶层为 `schema_version:"1.0"`、可选 `case_id/input/uncertainty` 和以下动作段：

1. `renames`：逐列 `from/to`。
2. `text_repairs`：`fields`，可选 trim、collapse whitespace、NFC/NFKC 和精确 replacements。
3. `date_repairs`：仅对显式 formats 中无歧义的一个日期进行 ISO 归一。
4. `sentinels`：字段级精确 token 列表转为空，不填新值。
5. `numeric_fields`：显式小数点/千分位/trim；严格十进制规范化，坏值保留并报错。
6. `unit_conversions`：`new=old*factor+offset`；同一字段可按不同 `from`/`accepted_source_units` 声明多条规则，按观测单位匹配；非明确 accepted source unit 不转换。
7. `cell_corrections`：row id + 字段 + 精确期望 from/to；冲突保留，禁止空值变成非空值。
8. `qc`：越界值产生 warning，保留数值，不 cap。
9. `duplicates`：`primary_key`（默认）或 `full_row`，以及 first/last；完全等价才删，其余冲突/近似匹配保守标记。

除 `duplicates` 外，每项规则均要求非空 `reason` 和 `source`。`source` 应类似 `dictionary.md#field-result` 或 `workorder.md#item-4`，而不是“模型认为”。所有后段字段名使用重命名后的字段名。

## PPI 输出

| 文件 | 用途 |
|---|---|
| `cleaned.csv` | 可直接下游使用的表；`row_id` 连续，`source_row_id` 可追溯 |
| `raw_snapshot.*` | 未修改的输入字节副本 |
| `rules.json` | 本次实际案例规则原字节副本 |
| `changes.csv` | 单元格/重命名/删除的逐动作可逆账目 |
| `issues.csv` | QC、未知单位、无效存储、主键冲突、近似重复等未掩盖问题 |
| `duplicates.csv` | 保留、删除、近似标记的组级处置 |
| `quality.json`, `quality.md` | 由实际序列化输出重算的同一组计数 |
| `run.json` | 状态、输入/规则/核心输出哈希、行数、依赖版本、确定性说明 |
| `reproduce.py` + 随附脚本 | 从快照确定性复跑并核验 |
| `result.json` | case id、状态、来源、不确定性、PPI 路径及官方 contract 字段 |

`clean` 返回码：0 success；2 partial（有 error 级问题或 contract 未决）；1 失败。只有 warning 级 QC/近似重复可为 success，但不确定性仍列出。核验只返回 0 verified 或 1 rejected，不会自动修复交付。

## 负例与测试

```sh
python -m unittest discover -s tests -v
python resources/harbor_case.py selftest
python tests/check_submission.py
```

测试使用临时目录并自动清理，共 17 项，覆盖 sentinel/0、明确 mg/L→µg/mL、长小数、日期、QC、完全重复/近似重复、复跑、TSV/XLSX、自动编码/分隔符、UTF-16 检测与拒绝 NUL/替换字符、从显式 case 字段自动生成规则、多单位规则与歧义拒绝、full_row 去重，以及 impute 拒绝、未知单位、缺 keep、禁止补值、质量表/清洗表/账目篡改拒绝。`benchmark/results/ablation_v1_0_vs_v1_1.json` 记录公开基线提交 `64f5c68` 对当前树的本地合成消融：多单位规则 `partial→success`、自动读取 `failed→success`、full_row `failed→success`、正常命令 `4→2`；这是工程证据，不是官方分数或基础 Agent 对照。

开发环境实测 Python 3.12.14、pandas 3.1.2、openpyxl 3.1.5。pandas 仅为记录的可选生态依赖；核心 CSV/TSV 不依赖 pandas，XLSX 仅依赖 openpyxl。每次运行会重新记录实际版本。

## 限制与诚实失败

- 单表流程，不跨表推断键、不自动联网查单位、不做总体统计、模型、插补或出版图表。
- 单位换算完全依赖工单给出的 factor/offset；不是通用单位知识库。连续换算须写明确规则。极高精度由 Decimal 动态精度保护，不设置有效位舍入。
- 日期仅处理显式日期格式，不猜时区/日期时间；模糊日期、坏编码、列宽异常、公式/坏 XLSX、缺材料、权限不足会失败或留下 partial 错误。
- 近似重复仅指主键经 NFKC、去首尾/折叠空白、casefold 后相同；不是模糊相似度算法，不会自动合并科学记录。
- 删除的完全等价重复仍在原快照、changes 和 duplicates 中可恢复；QC 不删行。质量报告不做推断性统计。
- 公开仓库为 `https://github.com/gelandema/challenge-a0e888fa-data-cleaning`；本地工作副本与公开仓库通过提交同步。`GITHUB_URL.txt` 不是本地占位文件。
