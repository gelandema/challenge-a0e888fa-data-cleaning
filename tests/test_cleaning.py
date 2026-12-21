#!/usr/bin/env python3
"""Executable positive/negative tests; every filesystem fixture is temporary."""
import copy
import csv
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "resources"))
import clean_data
import case_adapter
import verify_cleaning
import harbor_case

EXAMPLE = ROOT / "examples" / "synthetic"


def rows(path):
    with Path(path).open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class CleaningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cleaning-test-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def positive(self, name="positive"):
        output = self.root / name
        code = clean_data.clean(EXAMPLE / "input.csv", EXAMPLE / "rules.json", output)
        self.assertEqual(code, 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        return output

    def test_01_positive_complete_semantics_and_counts(self):
        output = self.positive()
        cleaned = rows(output / "cleaned.csv")
        by_source = {r["source_row_id"]: r for r in cleaned}
        self.assertEqual(by_source["1"]["result"], "")
        self.assertEqual(by_source["2"]["result"], "0")
        self.assertEqual(by_source["3"]["result"], "1.234567890123456789")
        self.assertEqual(by_source["3"]["unit"], "µg/mL")
        self.assertEqual(by_source["1"]["collected_on"], "2024-01-02")
        self.assertEqual(by_source["4"]["result"], "12.5")
        self.assertNotIn("6", by_source)
        self.assertIn("7", by_source)
        self.assertIn("8", by_source)
        quality = load(output / "quality.json")
        self.assertEqual(quality["input_rows"], 8)
        self.assertEqual(quality["output_rows"], 7)
        self.assertEqual(quality["sentinel_to_missing"], 1)
        self.assertEqual(quality["duplicates_removed"], 1)
        self.assertEqual(quality["near_duplicate_groups_flagged"], 1)
        self.assertEqual(quality["qc_flagged_rows"], 1)
        self.assertEqual(quality["fields"]["result"]["output_zero"], 1)
        result = load(output / "result.json")
        self.assertEqual(result["status"], "success")
        for name in ("raw_snapshot.csv", "rules.json", "changes.csv", "issues.csv", "duplicates.csv",
                     "quality.md", "run.json", "reproduce.py"):
            self.assertTrue((output / name).is_file(), name)

    def test_02_reproduce_recreates_and_verifies(self):
        output = self.positive()
        completed = subprocess.run([sys.executable, str(output / "reproduce.py")], cwd=output, check=False)
        self.assertEqual(completed.returncode, 0)
        reproduced = output / "reproduced"
        self.assertEqual((output / "cleaned.csv").read_bytes(), (reproduced / "cleaned.csv").read_bytes())
        self.assertEqual((output / "quality.json").read_bytes(), (reproduced / "quality.json").read_bytes())
        self.assertEqual((output / "changes.csv").read_bytes(), (reproduced / "changes.csv").read_bytes())

    def test_03_impute_rule_is_rejected(self):
        rules = load(EXAMPLE / "rules.json")
        rules["impute"] = [{"field": "result", "method": "mean"}]
        path = self.root / "bad-rules.json"
        dump(path, rules)
        code = clean_data.main(["--input", str(EXAMPLE / "input.csv"), "--rules", str(path),
                                "--output-dir", str(self.root / "impute")])
        self.assertEqual(code, 1)
        self.assertEqual(load(self.root / "impute" / "result.json")["status"], "failed")
        self.assertFalse((self.root / "impute" / "cleaned.csv").exists())

    def test_04_unknown_unit_is_partial_and_value_retained(self):
        source = self.root / "unknown.csv"
        table = rows(EXAMPLE / "input.csv")
        table[2]["unit"] = "mystery-unit"
        with source.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=table[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
        output = self.root / "unknown"
        code = clean_data.clean(source, EXAMPLE / "rules.json", output)
        self.assertEqual(code, 2)
        self.assertEqual(verify_cleaning.verify(output), 0)
        issue = [i for i in rows(output / "issues.csv") if i["issue_type"] == "unknown_unit"]
        self.assertEqual(len(issue), 1)
        changed = {r["source_row_id"]: r for r in rows(output / "cleaned.csv")}
        self.assertEqual(changed["3"]["result"], "1.234567890123456789")
        self.assertEqual(changed["3"]["unit"], "mystery-unit")
        self.assertEqual(load(output / "result.json")["status"], "partial")

    def test_05_duplicate_rule_without_keep_is_rejected(self):
        rules = load(EXAMPLE / "rules.json")
        del rules["duplicates"]["keep"]
        path = self.root / "no-keep.json"
        dump(path, rules)
        code = clean_data.main(["--input", str(EXAMPLE / "input.csv"), "--rules", str(path),
                                "--output-dir", str(self.root / "no-keep")])
        self.assertEqual(code, 1)
        self.assertIn("keep", load(self.root / "no-keep" / "result.json")["error"])

    def test_06_quality_table_tampering_is_rejected(self):
        output = self.positive()
        quality = load(output / "quality.json")
        quality["output_rows"] += 1
        dump(output / "quality.json", quality)
        with self.assertRaisesRegex(ValueError, "artifact hash|quality.json"):
            verify_cleaning.verify(output)

    def test_07_cleaned_value_tampering_is_rejected(self):
        output = self.positive()
        cleaned = rows(output / "cleaned.csv")
        cleaned[1]["result"] = "999"
        with (output / "cleaned.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=cleaned[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(cleaned)
        with self.assertRaisesRegex(ValueError, "artifact hash|unauthorized"):
            verify_cleaning.verify(output)

    def test_08_unauthorized_ledger_change_rejected_even_with_rehashed_file(self):
        output = self.positive()
        changes = rows(output / "changes.csv")
        target = next(c for c in changes if c["action"] == "unit_conversion" and c["previous_value"] != "0")
        target["cleaned_value"] = "987654321"
        with (output / "changes.csv").open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=changes[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(changes)
        run_path = output / "run.json"
        run = load(run_path)
        run["artifacts"]["changes.csv"] = {"sha256": hashlib.sha256((output / "changes.csv").read_bytes()).hexdigest(),
                                            "bytes": (output / "changes.csv").stat().st_size}
        dump(run_path, run)
        with self.assertRaisesRegex(ValueError, "unit conversion|ledger"):
            verify_cleaning.verify(output)

    def test_09_missing_source_cannot_be_filled_by_correction(self):
        rules = load(EXAMPLE / "rules.json")
        rules["cell_corrections"] = [{"row_id": 1, "field": "result", "from": "", "to": "4.2",
                                      "reason": "Deliberately invalid negative test.", "source": "negative-test"}]
        path = self.root / "correction.json"
        dump(path, rules)
        self.assertEqual(clean_data.main(["--input", str(EXAMPLE / "input.csv"), "--rules", str(path),
                                          "--output-dir", str(self.root / "filled")]), 1)
        self.assertFalse((self.root / "filled" / "cleaned.csv").exists())

    def test_10_tsv_and_optional_xlsx_roundtrip(self):
        rules = load(EXAMPLE / "rules.json")
        rules["input"]["delimiter"] = "\t"
        rule_path = self.root / "tsv-rules.json"
        dump(rule_path, rules)
        with EXAMPLE.joinpath("input.csv").open(encoding="utf-8", newline="") as f:
            matrix = list(csv.reader(f))
        tsv = self.root / "input.tsv"
        with tsv.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, delimiter="\t", lineterminator="\n")
            writer.writerows(matrix)
        out_tsv = self.root / "tsv"
        self.assertEqual(clean_data.clean(tsv, rule_path, out_tsv), 0)
        self.assertEqual(verify_cleaning.verify(out_tsv), 0)
        try:
            import openpyxl
        except ImportError:
            self.skipTest("optional openpyxl not installed; CSV/TSV assertions already passed")
        book = openpyxl.Workbook()
        sheet = book.active
        for row in matrix:
            sheet.append(row)
        xlsx = self.root / "input.xlsx"
        book.save(xlsx)
        book.close()
        rules["input"].pop("delimiter")
        xlsx_rules = self.root / "xlsx-rules.json"
        dump(xlsx_rules, rules)
        out_xlsx = self.root / "xlsx"
        self.assertEqual(clean_data.clean(xlsx, xlsx_rules, out_xlsx), 0)
        self.assertEqual(verify_cleaning.verify(out_xlsx), 0)
        self.assertEqual(hashlib.sha256(xlsx.read_bytes()).hexdigest(), load(out_xlsx / "run.json")["input"]["sha256"])

    def test_11_primary_key_conflict_is_partial_and_retained(self):
        table = rows(EXAMPLE / "input.csv")
        table[6]["sample id"] = "S007"
        table[7]["result"] = "3.50"
        source = self.root / "conflict.csv"
        with source.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=table[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
        output = self.root / "conflict"
        self.assertEqual(clean_data.clean(source, EXAMPLE / "rules.json", output), 2)
        self.assertEqual(verify_cleaning.verify(output), 0)
        self.assertEqual(len(rows(output / "cleaned.csv")), 7)
        issues = rows(output / "issues.csv")
        self.assertEqual(sum(i["issue_type"] == "primary_key_conflict" for i in issues), 2)
        self.assertEqual(sum(i["issue_type"] == "near_duplicate" for i in issues), 2)
        self.assertEqual(load(output / "quality.json")["duplicates_removed"], 1)

    def test_12_nonidentity_decimal_unit_conversion_is_reversible(self):
        source = self.root / "decimal.csv"
        source.write_text("id,value,unit\nA,1.234567890123456789,m\nB,0,m\n", encoding="utf-8")
        rules = {"schema_version": "1.0", "case_id": "decimal-nonidentity-conversion",
                 "numeric_fields": [{"field": "value", "reason": "Explicit decimal storage.", "source": "negative-fixture#decimal"}],
                 "unit_conversions": [{"field": "value", "unit_field": "unit", "from": "m", "to": "km",
                                       "factor": "0.001", "offset": "0.25", "reason": "Explicit nonidentity affine test conversion.",
                                       "source": "negative-fixture#affine"}]}
        rule_path = self.root / "decimal.json"
        dump(rule_path, rules)
        output = self.root / "decimal"
        self.assertEqual(clean_data.clean(source, rule_path, output), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        cleaned = rows(output / "cleaned.csv")
        self.assertEqual(cleaned[0]["value"], "0.251234567890123456789")
        self.assertEqual(cleaned[1]["value"], "0.250")
        self.assertEqual(cleaned[0]["unit"], "km")

    def test_13_actual_case_contract_binding_and_harbor_finalize(self):
        case = self.root / "case.json"
        task = self.root / "task.md"
        dump(case, {"case_id": "synthetic-contract", "output_contract": ["cleaned_data_path", "quality_report_path", "run_path"]})
        task.write_text("Synthetic contract test only; read the actual workorder.", encoding="utf-8")
        output = self.root / "contract"
        self.assertEqual(clean_data.clean(EXAMPLE / "input.csv", EXAMPLE / "rules.json", output, case_path=case), 0)
        self.assertEqual(harbor_case.finalize(case, task, output), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        result = load(output / "result.json")
        self.assertTrue(result["contract_complete"])
        self.assertEqual(result["case_id"], "synthetic-contract")
        self.assertEqual(result["cleaned_data_path"], "cleaned.csv")
        self.assertIn("case_sha256", result["input_provenance"])
        self.assertIn("task_sha256", result["input_provenance"])


    def test_14_multiple_unit_rules_do_not_cross_flag_unknown(self):
        source = self.root / "u.csv"
        source.write_text("id,value,unit\nA,1500,g\nB,2,kg\nC,,g\n", encoding="utf-8")
        rules = {"schema_version": "1.0", "case_id": "multi-unit-rules",
                 "unit_conversions": [
                     {"field": "value", "unit_field": "unit", "from": "g", "to": "kg", "factor": "0.001", "offset": "0", "reason": "Convert grams.", "source": "fixture#g"},
                     {"field": "value", "unit_field": "unit", "from": "kg", "to": "kg", "factor": "1", "offset": "0", "reason": "Keep kilograms.", "source": "fixture#kg"}]}
        rule_path = self.root / "u.json"; dump(rule_path, rules); output = self.root / "u"
        self.assertEqual(clean_data.clean(source, rule_path, output), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        cleaned = rows(output / "cleaned.csv")
        self.assertEqual([r["value"] for r in cleaned], ["1.500", "2", ""])
        self.assertFalse(any(i["issue_type"] == "unknown_unit" for i in rows(output / "issues.csv")))
        ambiguous = copy.deepcopy(rules); ambiguous["unit_conversions"][1]["from"] = "g"; ambiguous["unit_conversions"][1]["factor"] = "-1"; ambiguous["unit_conversions"][1]["to"] = "other"
        ambiguous_path = self.root / "ambiguous.json"; dump(ambiguous_path, ambiguous); out2 = self.root / "ambiguous"
        self.assertEqual(clean_data.clean(source, ambiguous_path, out2), 2)
        self.assertEqual(verify_cleaning.verify(out2), 0)
        self.assertTrue(any(i["issue_type"] == "ambiguous_unit_conversion" for i in rows(out2 / "issues.csv")))

    def test_15_auto_encoding_candidates_and_delimiter(self):
        source = self.root / "cp1252.csv"
        source.write_bytes("id;value;unit\r\nA;1;µm\r\nB;2;µm\r\n".encode("cp1252"))
        rules = {"schema_version": "1.0", "case_id": "auto-read", "input": {"encoding": "auto", "encoding_candidates": ["utf-8-sig", "cp1252"], "delimiter": "auto"}}
        rule_path = self.root / "auto.json"; dump(rule_path, rules); output = self.root / "auto"
        self.assertEqual(clean_data.clean(source, rule_path, output), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        run = load(output / "run.json"); self.assertEqual(run["input"]["read_options"], {"format": "csv", "encoding": "cp1252", "delimiter": ";", "sheet": None})
        self.assertEqual([r["unit"] for r in rows(output / "cleaned.csv")], ["µm", "µm"])

    def test_16_full_row_exact_duplicate_scope(self):
        source = self.root / "full.csv"
        source.write_text("id,value\nA,1\nA,2\nB,1\nA,1\n", encoding="utf-8")
        rules = {"schema_version": "1.0", "case_id": "full-row", "duplicates": {"scope": "full_row", "keep": "first", "reason": "Remove only byte-exact full-row repeats.", "source": "fixture#full-row"}}
        rule_path = self.root / "full.json"; dump(rule_path, rules); output = self.root / "full"
        self.assertEqual(clean_data.clean(source, rule_path, output), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        cleaned = rows(output / "cleaned.csv"); self.assertEqual(len(cleaned), 3)
        quality = load(output / "quality.json"); self.assertEqual(quality["exact_duplicate_groups"], 1); self.assertEqual(quality["near_duplicate_groups_flagged"], 0)
        self.assertEqual(len(rows(output / "duplicates.csv")), 2)

    def test_17_auto_case_adapter_and_utf16_audit(self):
        source = self.root / "data.csv"
        # UTF-16 LE with BOM: the automatic reader must not accept a NUL-laden
        # UTF-8 decode, and must audit the chosen decoding.
        source.write_bytes("id,value,unit,date\n A ,-999,mg/L,2024/01/02\nA,-999,mg/L,2024/01/02\nB,0,ug/mL,2024/01/04\n".encode("utf-16"))
        case = {"case_id": "synthetic-auto", "inputs": ["data.csv"],
                "dictionary": {"id": {"type": "text"}, "value": {"type": "numeric", "min": "0"},
                               "unit": {"type": "text"}, "date": {"type": "date", "format": "%Y/%m/%d"}},
                "rules": {"key_columns": ["id"]},
                "units": {"value": {"unit_column": "unit", "to": "ug/mL", "factors": {"mg/L": 1000, "ug/mL": 1}}},
                "sentinels": ["-999"], "workorder": ["deduplicate by id", "convert value to ug/mL"]}
        case_path = self.root / "case.json"; dump(case_path, case)
        plan = case_adapter.derive(case_path)
        self.assertEqual(plan["read_options"]["encoding"], "utf-16")
        self.assertEqual(plan["fields"], ["id", "value", "unit", "date"])
        rule_path = self.root / "auto.json"; dump(rule_path, plan["rules"])
        output = self.root / "auto"
        self.assertEqual(clean_data.clean(source, rule_path, output, case_path=case_path), 0)
        self.assertEqual(verify_cleaning.verify(output), 0)
        cleaned = rows(output / "cleaned.csv")
        self.assertEqual(len(cleaned), 2)
        self.assertEqual(cleaned[0]["value"], "")
        self.assertEqual(cleaned[0]["unit"], "ug/mL")
        self.assertEqual(cleaned[0]["id"], "A")
        self.assertEqual(cleaned[1]["value"], "0")
        self.assertEqual(cleaned[0]["date"], "2024-01-02")
        self.assertTrue(any(r["source_ref"] == "case.json#units.value" for r in rows(output / "changes.csv")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
