---
name: weekly-skill
description: Evidence-guided, reversible cleaning of published aggregate-table transcriptions with explicit sentinels, Decimal multi-rule unit conversion, QC flags, conservative primary-key/full-row duplicates, complete audit artifacts, independent verification, and a two-command workflow.
---

# 科研汇总表转录清洗

## 何时使用

用于官方 revision2 固定案例：已发表汇总表的转录，附数据字典、逐指标单位/QC规则和明确 cleaning workorder，并有注入的存储/编码故障。不是原始实验数据。**不要推断总体统计、填补缺失/无效源值、插值、盖帽或凭空纠错。**

正式 `task.md`、实际案例材料、数据字典、工单和 `output_contract` 永远优先于本文与 synthetic 示例。示例不是正式答案。

## 必要流程

1. 在 `/app/work` 工作，最终交付 `/app/output`。先实名读取 `/input/case.json`、`/input/task.md`、context 清单及实际表格/字典/工单；确认字段语义、主键、单位、QC界限和来源定位。不要根据文件名猜内容。
2. 先检查实际 `case.json` 是否明确给出机器可读的 `inputs`/`dictionary`/`rules`/`units`/`sentinels`/`workorder`。若给出，优先用 `run_workflow.py auto` 把这些**显式声明**翻译成严格规则（每条规则回指 case 字段；不猜测缺失策略/单位/主键），生成 `/app/work/auto_rules.json` 供复核。若 case 未声明足够信息、或声明多于一张表，则按实际工单和材料编写 `/app/work/rules.json`，并用 `--input` 明确选择实际输入。
3. 用两条正常命令完成流程：先 inspect，读实际材料；再 `auto`（有显式 case 规则时）或 `run --input ... --rules ...` 一次执行清洗、官方 contract finalize 与独立核验。清洗返回 0=success、2=带错误级遗留问题的 partial、1=失败；partial 也必须查看 issues，不得改成成功。核验返回非 0 时修复规则或输出来源，不要绕过核验。

```sh
python /skills/weekly-skill/resources/run_workflow.py inspect --case /input/case.json --task /input/task.md --context /app/work/context.json
python /skills/weekly-skill/resources/run_workflow.py auto --case /input/case.json --task /input/task.md --work-dir /app/work --output-dir /app/output
# 若 auto 因信息不足/多表而明确拒绝，再用显式规则：
python /skills/weekly-skill/resources/run_workflow.py run --input /app/work/source.csv --rules /app/work/rules.json \
  --case /input/case.json --task /input/task.md --output-dir /app/output
```

`auto` 只把 case 中明确给出的字段、规则、单位、sentinel、QC 界限、主键/列名归一化和日期格式转成严格规则；不会补默认缺失策略、不会猜单位或主键，也不会绕过核验。`run` 只串行调用既有清洗、finalize 和核验器；需要单独诊断时可继续直接调用 `clean_data.py`、`harbor_case.py`、`verify_cleaning.py`。若仍有未满足的 contract 字段会返回 1 并诚实保留 partial；字段有专门官方语义时必须先补充真实产物/绑定，不能用 PPI 文件名冒充。

## 规则速查

顶层只用：`renames`、`text_repairs`、`date_repairs`、`sentinels`、`numeric_fields`、`unit_conversions`、`cell_corrections`、`qc`、`duplicates`。执行顺序即此顺序。`input` 可显式指定编码/分隔符，也可用 `encoding:"auto"` + 有序 `encoding_candidates` 与 `delimiter:"auto"`；实际采用值记录在 `run.json.input.read_options`。

- 重命名：`from,to,reason,source`。
- 文本修复：`fields`，可选 `trim/collapse_whitespace/unicode(NFC|NFKC)/replacements`； replacements 是逐字精确映射，适用于明确乱码修复。
- 日期：`field,formats,output:"iso-date"`；无法唯一解析则保留并报错，不猜歧义日期。
- sentinel：`field,values`，精确 token 转为空；引擎拒绝把数值 0 声明为 sentinel。空值后续不可被单元格修正填入。
- 数值存储：`field,decimal_separator,thousands_separator,trim`，用 Decimal 规范化；坏值保留并标记错误。
- 单位：`field,from,to,factor,offset`，公式 `new=old*factor+offset`；可选 `unit_field,accepted_source_units,update_unit_field`。同一字段可有多条规则按观测单位匹配；未知观测单位不转换，同一单位命中不同公式则报歧义。全精度 Decimal，无静默舍入。
- 单元格修正：`row_id,field,from,to`；只有工单明确授权才写，期望原值不符则冲突并保留。
- QC：`field,min/max,include_min/include_max`；默认仅 flag，原值不删不改。
- 重复：`primary_key,keep:first|last`（默认）或 `scope:"full_row"`；只有组内整行完全等价才删除其余项。主键冲突与 NFKC/空白/大小写归一后的近似匹配均保留并 flag。`full_row` 不做近似匹配。

禁止顶层 `impute/interpolate/cap/winsorize` 等动作；未知规则段也会失败。没有证据就不要编写动作。

## 交付与复核

PPI 产物：`cleaned.csv`、原字节 `raw_snapshot.*`、`rules.json`、`changes.csv`、`issues.csv`、`duplicates.csv`、`quality.json/md`、`run.json`、`reproduce.py`、`result.json`，以及随结果附带的执行/核验代码。清洗表含连续 `row_id` 和 `source_row_id`；变更账目使用原始 source row id。

每账目保留字段、原值/前值、清洗值、理由、规则及证据定位、回退值与可逆信息。质量数字从实际输出重算。核验器检查哈希、行数/编号、授权变更、sentinel/0、重复处置、单位可逆、QC与质量表一致性。材料缺失、乱码、坏文件、未知单位、无效数值或主键冲突应失败或 partial，不伪装完整。

依赖：Python 3.10+；CSV/TSV 仅标准库；XLSX 需环境已有 openpyxl（pandas 版本也会记录但非必需）。版本写入 `run.json`。完整边界见 `README.md`。
