#!/usr/bin/env python3
"""Two-command wrapper: inspect the actual case; clean, finalize and verify in one run.

The wrapper only sequences the existing CLI tools. It does not choose rules,
relax verification, or invent dynamic output-contract fields.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def call(args):
    return subprocess.run([sys.executable, *map(str, args)]).returncode


def inspect(args):
    return call([HERE / "harbor_case.py", "inspect", "--case", args.case, "--task", args.task, "--out", args.context])


def auto(args):
    """Translate explicit case fields into strict rules, then run and verify."""
    from case_adapter import derive
    plan = derive(args.case, getattr(args, "input", None))
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    rules_path = work_dir / "auto_rules.json"
    rules_path.write_text(json.dumps(plan["rules"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta = {"case_id": plan["case_id"], "input": Path(plan["input"]).name,
            "fields": plan["fields"], "rows": plan["row_count"], "read_options": plan["read_options"],
            "auto_rules": rules_path.name, "policy": "Only explicit case declarations were translated; no implicit missing/outlier policy was invented."}
    (work_dir / "auto_plan.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"stage": "auto_rules", **meta}, ensure_ascii=False))
    args.input, args.rules = plan["input"], str(rules_path)
    return run(args)


def run(args):
    started = time.time()
    clean_code = call([HERE / "clean_data.py", "--input", args.input, "--rules", args.rules,
                       "--output-dir", args.output_dir, "--case", args.case])
    if clean_code == 1:
        print(json.dumps({"status": "failed", "stage": "clean", "return_code": 1,
                          "seconds": round(time.time() - started, 3)}, ensure_ascii=False))
        return 1
    finalize_code = call([HERE / "harbor_case.py", "finalize", "--case", args.case,
                          "--task", args.task, "--output-dir", args.output_dir])
    verify_code = call([HERE / "verify_cleaning.py", "--output-dir", args.output_dir])
    if clean_code == 0 and finalize_code == 0 and verify_code == 0:
        status = "success"
    elif clean_code == 2 and finalize_code == 0 and verify_code == 0:
        status = "partial_with_errors_retained"
    else:
        status = "incomplete_or_failed"
    result_code = 0 if status == "success" else (2 if status == "partial_with_errors_retained" else 1)
    print(json.dumps({"status": status, "clean_return_code": clean_code,
                      "finalize_return_code": finalize_code, "verify_return_code": verify_code,
                      "seconds": round(time.time() - started, 3)}, ensure_ascii=False))
    return result_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p1 = sub.add_parser("inspect", help="Read the actual case/task and write context.json")
    p1.add_argument("--case", required=True)
    p1.add_argument("--task", required=True)
    p1.add_argument("--context", required=True)
    p2 = sub.add_parser("run", help="Clean, finalize the official contract, and independently verify")
    p2.add_argument("--input", required=True)
    p2.add_argument("--rules", required=True)
    p2.add_argument("--case", required=True)
    p2.add_argument("--task", required=True)
    p2.add_argument("--output-dir", required=True)
    p3 = sub.add_parser("auto", help="Derive rules from explicit case fields, then clean/finalize/verify")
    p3.add_argument("--case", required=True)
    p3.add_argument("--task", required=True)
    p3.add_argument("--work-dir", required=True)
    p3.add_argument("--output-dir", required=True)
    p3.add_argument("--input", help="explicit input override when the case declares several tables")
    args = parser.parse_args()
    if args.command == "inspect":
        code = inspect(args)
    elif args.command == "auto":
        code = auto(args)
    else:
        code = run(args)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
