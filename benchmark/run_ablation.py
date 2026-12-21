#!/usr/bin/env python3
"""Measured capability ablation: baseline v1.0 public commit vs current work tree.

The script extracts the baseline resources/tests/examples from the public git
history, runs identical synthetic probes through both versions, and writes the
observed outcomes. It is an engineering ablation, not an official score.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIT = "git"


def git(repo, *args):
    return subprocess.run([GIT, "-C", str(repo), *args], check=True, capture_output=True)


def extract(repo, commit, dest):
    names = git(repo, "ls-tree", "-r", "--name-only", commit).stdout.decode("utf-8").splitlines()
    for name in names:
        if name.startswith(("resources/", "tests/", "examples/")):
            data = git(repo, "show", f"{commit}:{name}").stdout
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


def call(args, cwd=None, timeout=90):
    started = time.time()
    p = subprocess.run([sys.executable, *map(str, args)], cwd=cwd, text=True, capture_output=True, timeout=timeout)
    return {"return_code": p.returncode, "stdout": p.stdout.strip(), "stderr": p.stderr.strip(),
            "seconds": round(time.time() - started, 3)}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def scrub(value):
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"[A-Za-z]:[\\/]+Users[\\/]+[^\"'\r\n]*", "<TEMP>", value)
    return value


def clean_case(resources, data, rules, outdir):
    code = call([resources / "clean_data.py", "--input", data, "--rules", rules, "--output-dir", outdir])
    result = json.loads((outdir / "result.json").read_text(encoding="utf-8"))
    verify = call([resources / "verify_cleaning.py", "--output-dir", outdir])
    issues = []
    if (outdir / "issues.csv").is_file():
        with (outdir / "issues.csv").open(encoding="utf-8", newline="") as f:
            issues = list(csv.DictReader(f))
    return {"clean": code, "verify": verify, "status": result.get("status"), "error": result.get("error"),
            "unknown_unit_issues": sum(i.get("issue_type") == "unknown_unit" for i in issues),
            "ambiguous_unit_issues": sum(i.get("issue_type") == "ambiguous_unit_conversion" for i in issues)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-repo", default=str(ROOT.parent.parent / "publish"))
    parser.add_argument("--baseline-commit", default="64f5c68")
    parser.add_argument("--output", default=str(ROOT / "benchmark" / "results" / "ablation_v1_0_vs_v1_1.json"))
    args = parser.parse_args()
    repo = Path(args.baseline_repo).resolve()
    with tempfile.TemporaryDirectory(prefix="clean-ablation-") as td:
        temp = Path(td)
        baseline = temp / "baseline"
        extract(repo, args.baseline_commit, baseline)
        versions = {"baseline_v1_0": baseline / "resources", "optimized": ROOT / "resources"}
        probes = {}

        # Probe 1: multiple unit-conversion rules for one field must not cross-flag.
        source = temp / "multi-unit.csv"
        source.write_text("id,value,unit\nA,1500,g\nB,2,kg\nC,,g\n", encoding="utf-8")
        rules = {"schema_version": "1.0", "case_id": "ablation-multi-unit",
                 "unit_conversions": [
                     {"field": "value", "unit_field": "unit", "from": "g", "to": "kg", "factor": "0.001", "offset": "0", "reason": "Convert grams.", "source": "fixture#g"},
                     {"field": "value", "unit_field": "unit", "from": "kg", "to": "kg", "factor": "1", "offset": "0", "reason": "Keep kilograms.", "source": "fixture#kg"}]}
        rule_path = temp / "multi.json"; write_json(rule_path, rules)
        probes["multi_unit_rules"] = {}
        for name, resources in versions.items():
            probes["multi_unit_rules"][name] = clean_case(resources, source, rule_path, temp / ("out-multi-" + name))

        # Probe 2: explicit encoding candidates and auto delimiter on a cp1252 semicolon file.
        source2 = temp / "cp1252.csv"; source2.write_bytes("id;value;unit\r\nA;1;µm\r\nB;2;µm\r\n".encode("cp1252"))
        rules2 = {"schema_version": "1.0", "case_id": "ablation-auto-read",
                  "input": {"encoding": "auto", "encoding_candidates": ["utf-8-sig", "cp1252"], "delimiter": "auto"}}
        rule_path2 = temp / "auto.json"; write_json(rule_path2, rules2)
        probes["auto_encoding_delimiter"] = {}
        for name, resources in versions.items():
            probes["auto_encoding_delimiter"][name] = clean_case(resources, source2, rule_path2, temp / ("out-auto-" + name))

        # Probe 3: full-row exact duplicate scope without a primary key.
        source3 = temp / "full.csv"; source3.write_text("id,value\nA,1\nA,2\nB,1\nA,1\n", encoding="utf-8")
        rules3 = {"schema_version": "1.0", "case_id": "ablation-full-row",
                  "duplicates": {"scope": "full_row", "keep": "first", "reason": "Remove only byte-exact full-row repeats.", "source": "fixture#full-row"}}
        rule_path3 = temp / "full.json"; write_json(rule_path3, rules3)
        probes["full_row_duplicate_scope"] = {}
        for name, resources in versions.items():
            probes["full_row_duplicate_scope"][name] = clean_case(resources, source3, rule_path3, temp / ("out-full-" + name))

        # Probe 4: normal workflow command count, executed end-to-end on the synthetic example.
        case = temp / "case.json"; task = temp / "task.md"
        write_json(case, {"case_id": "synthetic-positive", "output_contract": ["cleaned_data_path", "quality_report_path", "run_path"]})
        task.write_text("Synthetic ablation case; not an official task.", encoding="utf-8")
        commands = {}
        out_b = temp / "workflow-baseline"; out_o = temp / "workflow-optimized"
        commands["baseline_v1_0"] = [
            [baseline / "resources" / "harbor_case.py", "inspect", "--case", case, "--task", task, "--out", temp / "context-b.json"],
            [baseline / "resources" / "clean_data.py", "--input", ROOT / "examples/synthetic/input.csv", "--rules", ROOT / "examples/synthetic/rules.json", "--output-dir", out_b, "--case", case],
            [baseline / "resources" / "harbor_case.py", "finalize", "--case", case, "--task", task, "--output-dir", out_b],
            [baseline / "resources" / "verify_cleaning.py", "--output-dir", out_b]]
        commands["optimized"] = [
            [ROOT / "resources" / "run_workflow.py", "inspect", "--case", case, "--task", task, "--context", temp / "context-o.json"],
            [ROOT / "resources" / "run_workflow.py", "run", "--input", ROOT / "examples/synthetic/input.csv", "--rules", ROOT / "examples/synthetic/rules.json", "--case", case, "--task", task, "--output-dir", out_o]]
        probes["workflow_commands"] = {}
        for name, command_list in commands.items():
            calls = [call(command) for command in command_list]
            probes["workflow_commands"][name] = {"commands": len(command_list), "return_codes": [c["return_code"] for c in calls],
                                                   "all_passed": all(c["return_code"] == 0 for c in calls),
                                                   "seconds": round(sum(c["seconds"] for c in calls), 3)}

        report = {"ablation": "cleaning v1.0 public commit vs current work tree", "baseline_commit": args.baseline_commit,
                  "probe_type": "local synthetic engineering ablation; not an official score or base-Agent comparison",
                  "probes": probes,
                  "summary": {"multi_unit_partial_to_success": probes["multi_unit_rules"]["baseline_v1_0"]["status"] + "->" + probes["multi_unit_rules"]["optimized"]["status"],
                              "auto_read_failed_to_success": probes["auto_encoding_delimiter"]["baseline_v1_0"]["status"] + "->" + probes["auto_encoding_delimiter"]["optimized"]["status"],
                              "full_row_absent_to_success": probes["full_row_duplicate_scope"]["baseline_v1_0"]["status"] + "->" + probes["full_row_duplicate_scope"]["optimized"]["status"],
                              "workflow_commands": str(probes["workflow_commands"]["baseline_v1_0"]["commands"]) + "->" + str(probes["workflow_commands"]["optimized"]["commands"])}}
        report = scrub(report)
        out = Path(args.output); out.parent.mkdir(parents=True, exist_ok=True); write_json(out, report)
        print(json.dumps({"output": str(out), "summary": report["summary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
