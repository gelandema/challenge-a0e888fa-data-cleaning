#!/usr/bin/env python3
"""Independent verifier for clean_data.py outputs; never repairs the delivery.

It checks hashes, replays and authorizes every ledger action against explicit
rules, reconstructs cleaned rows, independently evaluates QC and duplicates,
checks Decimal unit reversibility, and recomputes both quality reports.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

CHANGE_FIELDS = ["change_id", "row_id", "field", "source_field", "action",
                 "original_value", "previous_value", "cleaned_value", "reason",
                 "rule_ref", "source_ref", "reversible", "reverse_value", "reversible_info"]
ISSUE_FIELDS = ["issue_id", "row_id", "field", "issue_type", "severity", "original_value",
                "cleaned_value", "reason", "rule_ref", "source_ref", "status"]
DUP_FIELDS = ["duplicate_group_id", "row_id", "primary_key", "group_kind", "disposition",
              "kept_row_id", "equivalence", "reason", "rule_ref", "source_ref"]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_csv(path, required):
    with Path(path).open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        if reader.fieldnames != required:
            raise ValueError(f"{Path(path).name}: unexpected header {reader.fieldnames!r}")
        return list(reader)


def strict_decimal(text):
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text):
        raise InvalidOperation(text)
    return Decimal(text)


def dec_text(value):
    return "0" if value == 0 else format(value, "f")


def normalized_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).strip().split()).casefold()


def read_raw(path, cfg):
    suffix = Path(path).suffix.lower()
    if suffix in {".csv", ".tsv"}:
        encoding = cfg.get("encoding", "utf-8-sig")
        candidates = (cfg.get("encoding_candidates") or ["utf-8-sig", "utf-8", "cp1252"]) if encoding == "auto" else ([encoding] if not cfg.get("encoding_candidates") else cfg["encoding_candidates"])
        raw = Path(path).read_bytes(); decoded = None
        for candidate in candidates:
            try:
                decoded = raw.decode(candidate); break
            except (UnicodeError, LookupError):
                pass
        if decoded is None:
            raise ValueError("snapshot cannot be decoded with the declared rule encodings")
        delimiter = cfg.get("delimiter", "\t" if suffix == ".tsv" else ",")
        if delimiter == "auto":
            delimiter = csv.Sniffer().sniff(decoded[:65536], delimiters=",\t;|").delimiter
        import io
        matrix = list(csv.reader(io.StringIO(decoded, newline=""), delimiter=delimiter, strict=True))
    elif suffix == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(path, read_only=True, data_only=False)
        sheet = book[cfg["sheet"]] if cfg.get("sheet") else book[book.sheetnames[0]]
        matrix = []
        for values in sheet.iter_rows(values_only=True):
            row = []
            for value in values:
                if value is None:
                    row.append("")
                elif isinstance(value, (dt.datetime, dt.date, dt.time)):
                    row.append(value.isoformat())
                elif isinstance(value, bool):
                    row.append("true" if value else "false")
                else:
                    row.append(str(value))
            matrix.append(row)
        book.close()
    else:
        raise ValueError("unsupported raw snapshot format")
    while matrix and not any(str(v).strip() for v in matrix[-1]):
        matrix.pop()
    fields = matrix[0]
    if any(len(row) != len(fields) for row in matrix[1:]):
        raise ValueError("raw snapshot row width mismatch")
    return fields, [dict(zip(fields, row)) for row in matrix[1:]]


def text_transform(value, rule):
    if rule.get("trim"):
        value = value.strip()
    if rule.get("collapse_whitespace"):
        value = " ".join(value.split())
    if rule.get("unicode"):
        value = unicodedata.normalize(rule["unicode"], value)
    return rule.get("replacements", {}).get(value, value)


def numeric_transform(value, rule):
    result = value.strip() if rule.get("trim") else value
    dec = rule.get("decimal_separator", ".")
    thousands = rule.get("thousands_separator")
    if thousands:
        mantissa = re.split(r"[eE]", result, maxsplit=1)[0]
        integer = mantissa.lstrip("+-").split(dec, 1)[0]
        if thousands in integer and not re.fullmatch(r"\d{1,3}(?:" + re.escape(thousands) + r"\d{3})+", integer):
            raise InvalidOperation(result)
        result = result.replace(thousands, "")
    if dec != ".":
        if result.count(dec) > 1:
            raise InvalidOperation(result)
        result = result.replace(dec, ".")
    number = strict_decimal(result)
    if not number.is_finite():
        raise InvalidOperation(result)
    return dec_text(number)


def ref_parts(ref):
    match = re.fullmatch(r"(renames|text_repairs|date_repairs|sentinels|numeric_fields|unit_conversions|cell_corrections)\[(\d+)\]", ref)
    return (match.group(1), int(match.group(2))) if match else (None, None)


def public(row, fields):
    return {f: row[f] for f in fields}


def quality(raw_count, cleaned, changes, issues, duplicates, rules):
    value_changes = [c for c in changes if c["field"] != "__row__" and c["previous_value"] != c["cleaned_value"]]
    actions, issue_counts = Counter(c["action"] for c in changes), Counter(i["issue_type"] for i in issues)
    fields = [f for f in cleaned[0] if f not in {"row_id", "source_row_id"}] if cleaned else []
    numeric = {r["field"] for r in rules.get("numeric_fields", [])} | {r["field"] for r in rules.get("unit_conversions", [])} | {r["field"] for r in rules.get("qc", [])}
    field_quality = {}
    for field in fields:
        values = [r[field] for r in cleaned]
        zeros = 0
        if field in numeric:
            for value in values:
                if value:
                    try:
                        zeros += int(strict_decimal(value) == 0)
                    except InvalidOperation:
                        pass
        field_quality[field] = {"output_missing": sum(v == "" for v in values), "output_zero": zeros,
                                "sentinel_to_missing": sum(c["field"] == field and c["action"] == "sentinel_to_missing" for c in changes),
                                "qc_out_of_bounds": sum(i["field"] == field and i["issue_type"] == "qc_out_of_bounds" for i in issues)}
    exact_groups = {d["duplicate_group_id"] for d in duplicates if d["group_kind"] in {"exact_primary_key", "exact_full_row"}}
    near_groups = {d["duplicate_group_id"] for d in duplicates if d["group_kind"] not in {"exact_primary_key", "exact_full_row"}}
    return {"schema_version": "1.0", "input_rows": raw_count, "output_rows": len(cleaned),
            "removed_rows": raw_count - len(cleaned), "ledger_entries": len(changes),
            "value_changes": len(value_changes), "rows_with_value_changes": len({c["row_id"] for c in value_changes}),
            "actions": dict(sorted(actions.items())), "issues": dict(sorted(issue_counts.items())),
            "issue_rows": len({i["row_id"] for i in issues}), "exact_duplicate_groups": len(exact_groups),
            "duplicates_removed": raw_count - len(cleaned), "near_duplicate_groups_flagged": len(near_groups),
            "near_duplicate_rows_flagged": issue_counts["near_duplicate"],
            "qc_flagged_rows": len({i["row_id"] for i in issues if i["issue_type"] == "qc_out_of_bounds"}),
            "sentinel_to_missing": actions["sentinel_to_missing"], "fields": field_quality}


def quality_md(q):
    lines = ["# Data quality report", "", "All counts below are recomputed from the emitted tables; no population statistics or imputation are performed.", "",
             "| Metric | Count |", "|---|---:|"]
    for key in ("input_rows", "output_rows", "removed_rows", "ledger_entries", "value_changes", "rows_with_value_changes",
                "issue_rows", "duplicates_removed", "exact_duplicate_groups", "near_duplicate_groups_flagged",
                "near_duplicate_rows_flagged", "qc_flagged_rows", "sentinel_to_missing"):
        lines.append(f"| {key} | {q[key]} |")
    lines += ["", "## Actions", "", "| Action | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in q["actions"].items()]
    lines += ["", "## Issues", "", "| Issue type | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in q["issues"].items()]
    lines += ["", "## Fields", "", "| Field | Missing | True zero | Sentinel→missing | QC flags |", "|---|---:|---:|---:|---:|"]
    for field, item in q["fields"].items():
        lines.append(f"| {field} | {item['output_missing']} | {item['output_zero']} | {item['sentinel_to_missing']} | {item['qc_out_of_bounds']} |")
    return "\n".join(lines) + "\n"


def verify(output_dir):
    output = Path(output_dir)
    run, rules, result = load_json(output / "run.json"), load_json(output / "rules.json"), load_json(output / "result.json")
    if run.get("status") == "failed" or result.get("status") == "failed":
        raise ValueError("failed runs are not valid complete cleaning deliveries")
    snapshot = output / run["input"]["snapshot"]
    if sha256(snapshot) != run["input"]["sha256"]:
        raise ValueError("raw snapshot hash mismatch")
    if hashlib.sha256((output / "rules.json").read_bytes()).hexdigest() != run["rules_sha256"]:
        raise ValueError("rules hash mismatch")
    for name, record in run["artifacts"].items():
        path = output / name
        if not path.is_file() or sha256(path) != record["sha256"] or path.stat().st_size != record["bytes"]:
            raise ValueError(f"artifact hash/size mismatch: {name}")
    raw_fields, raw_rows = read_raw(snapshot, rules.get("input", {}))
    if len(raw_rows) != run["input"]["rows"] or raw_fields != run["input"]["columns"]:
        raise ValueError("raw row count or columns disagree with run.json")
    with (output / "cleaned.csv").open(encoding="utf-8", newline="") as f:
        cleaned_reader = csv.DictReader(f, strict=True)
        cleaned = list(cleaned_reader)
        cleaned_header = cleaned_reader.fieldnames
    changes = load_csv(output / "changes.csv", CHANGE_FIELDS)
    issues = load_csv(output / "issues.csv", ISSUE_FIELDS)
    duplicates = load_csv(output / "duplicates.csv", DUP_FIELDS)
    states = {n: {"_id": n, "_raw": dict(raw), "_source": {f: f for f in raw_fields}, **raw}
              for n, raw in enumerate(raw_rows, 1)}
    fields = list(raw_fields)
    ledger_removals = set()
    unit_actions = 0
    for position, change in enumerate(changes, 1):
        if change["change_id"] != f"CHG-{position:06d}" or change["reversible"] != "true":
            raise ValueError("change IDs are discontinuous or reversibility was not recorded")
        try:
            row = states[int(change["row_id"])]
        except (KeyError, ValueError) as exc:
            raise ValueError("ledger row_id is invalid") from exc
        field, action, ref = change["field"], change["action"], change["rule_ref"]
        section, index = ref_parts(ref)
        if action == "remove_exact_duplicate":
            if ref != "duplicates" or field != "__row__" or change["cleaned_value"] != "":
                raise ValueError("unauthorized row deletion in ledger")
            before = json.dumps(public(row, fields), ensure_ascii=False, separators=(",", ":"))
            if change["previous_value"] != before:
                raise ValueError("deleted-row ledger payload mismatch")
            ledger_removals.add(row["_id"])
            continue
        if section is None or index >= len(rules.get(section, [])):
            raise ValueError(f"ledger has unknown rule source: {ref}")
        rule = rules[section][index]
        if change["reason"] != rule.get("reason") or change["source_ref"] != rule.get("source"):
            raise ValueError("ledger reason/source does not match cited rule")
        if action == "rename_column":
            if section != "renames" or rule["to"] != field or rule["from"] != change["source_field"]:
                raise ValueError("unauthorized rename")
            old = rule["from"]
            if old not in row or field in row:
                raise ValueError("rename replay state mismatch")
            previous = row[old]
            expected = previous
        else:
            if field not in row or change["previous_value"] != row[field]:
                raise ValueError(f"ledger previous_value mismatch at {change['change_id']}")
            previous = row[field]
            if change["source_field"] != row["_source"].get(field) or change["original_value"] != row["_raw"].get(row["_source"].get(field), ""):
                raise ValueError("ledger original/source field mismatch")
            if action == "text_repair":
                if section != "text_repairs" or field not in rule["fields"]:
                    raise ValueError("unauthorized text repair")
                expected = text_transform(previous, rule)
            elif action == "date_normalize":
                if section != "date_repairs" or rule["field"] != field:
                    raise ValueError("unauthorized date normalization")
                parsed = []
                for fmt in rule["formats"]:
                    try:
                        parsed.append(dt.datetime.strptime(previous, fmt).date())
                    except ValueError:
                        pass
                if len(set(parsed)) != 1:
                    raise ValueError("ambiguous/invalid date was changed")
                expected = parsed[0].isoformat()
            elif action == "sentinel_to_missing":
                if section != "sentinels" or rule["field"] != field or previous not in rule["values"]:
                    raise ValueError("unauthorized sentinel conversion")
                try:
                    if Decimal(previous) == 0:
                        raise ValueError("zero was treated as a sentinel")
                except InvalidOperation:
                    pass
                expected = ""
            elif action == "numeric_storage":
                if section != "numeric_fields" or rule["field"] != field:
                    raise ValueError("unauthorized numeric repair")
                expected = numeric_transform(previous, rule)
            elif action == "unit_conversion":
                if section != "unit_conversions" or rule["field"] != field:
                    raise ValueError("unauthorized unit conversion")
                factor, offset = Decimal(str(rule["factor"])), Decimal(str(rule["offset"]))
                unit_field = rule.get("unit_field")
                accepted = rule.get("accepted_source_units", [rule["from"]])
                if unit_field and row["_raw"].get(row["_source"][unit_field]) not in accepted and row[unit_field] not in accepted and row[unit_field] != rule["to"]:
                    raise ValueError("unit conversion from an unknown unit")
                with localcontext() as ctx:
                    ctx.prec = (len(strict_decimal(previous).as_tuple().digits) + len(factor.as_tuple().digits) + len(offset.as_tuple().digits)
                                + abs(strict_decimal(previous).as_tuple().exponent) + abs(factor.as_tuple().exponent) + abs(offset.as_tuple().exponent) + 32)
                    x, y = strict_decimal(previous), strict_decimal(change["cleaned_value"])
                    if y != x * factor + offset or (y - offset) / factor != x:
                        raise ValueError("unit conversion is not exactly reversible in Decimal arithmetic")
                    expected = dec_text(x * factor + offset)
                unit_actions += 1
            elif action == "unit_label":
                if section != "unit_conversions" or rule.get("unit_field") != field or change["cleaned_value"] != rule["to"]:
                    raise ValueError("unauthorized unit-label change")
                expected = rule["to"]
            elif action == "cell_correction":
                if section != "cell_corrections" or rule["field"] != field or rule["row_id"] != row["_id"] or previous != rule["from"]:
                    raise ValueError("unauthorized/conflicting cell correction")
                if previous == "" and rule["to"] != "":
                    raise ValueError("imputation found in cell corrections")
                expected = rule["to"]
            else:
                raise ValueError(f"unauthorized ledger action: {action}")
        if change["cleaned_value"] != expected or change["previous_value"] != previous or change["reverse_value"] != previous:
            raise ValueError(f"ledger cleaned/previous/reverse value mismatch at {change['change_id']}")
        if action == "rename_column":
            row[field] = row.pop(rule["from"])
            row["_source"][field] = row["_source"].pop(rule["from"])
            if rule["from"] in fields:
                fields[fields.index(rule["from"])] = field
        else:
            row[field] = expected
    # Independently derive all duplicate dispositions from the fully replayed state.
    expected_removed, expected_duplicate_rows = set(), []
    expected_conflicts, expected_near = set(), set()
    dup = rules.get("duplicates")
    if dup:
        full_row = dup.get("scope", "primary_key") == "full_row"
        keys = fields if full_row else dup["primary_key"]
        groups = defaultdict(list)
        for row in states.values():
            groups[tuple(row[k] for k in keys)].append(row)
        group_n = 0
        for key in sorted(groups):
            members = groups[key]
            if len(members) < 2:
                continue
            values = [public(row, fields) for row in members]
            if all(v == values[0] for v in values[1:]):
                group_n += 1
                keep = members[0] if dup["keep"] == "first" else members[-1]
                gid = f"DUP-{group_n:06d}"
                for member in members:
                    disposition = "kept" if member is keep else "removed_exact_equivalent"
                    if member is not keep:
                        expected_removed.add(member["_id"])
                    expected_duplicate_rows.append((gid, str(member["_id"]), "exact_full_row" if full_row else "exact_primary_key", disposition, str(keep["_id"])))
            elif not full_row:
                for member in members:
                    expected_conflicts.add((str(member["_id"]), keys[0]))
        if not full_row:
            near_groups = defaultdict(list)
            for row in states.values():
                near_groups[tuple(normalized_key(row[k]) for k in keys)].append(row)
            near_n = 0
            for key in sorted(near_groups):
                members = near_groups[key]
                if len(members) < 2 or all(public(r, fields) == public(members[0], fields) for r in members[1:]):
                    continue
                near_n += 1
                gid = f"NEAR-{near_n:06d}"
                for member in members:
                    expected_duplicate_rows.append((gid, str(member["_id"]), "normalized_primary_key_near_match", "flagged_retained", ""))
                    expected_near.add((str(member["_id"]), keys[0]))
    actual_duplicate_rows = [(d["duplicate_group_id"], d["row_id"], d["group_kind"], d["disposition"], d["kept_row_id"]) for d in duplicates]
    if sorted(actual_duplicate_rows) != sorted(expected_duplicate_rows):
        raise ValueError("duplicate disposition table does not match primary-key/keep rules")
    if ledger_removals != expected_removed or set(run["removed_source_row_ids"]) != expected_removed:
        raise ValueError("row removals are unauthorized or removal metadata is inconsistent")
    kept_ids = [n for n in range(1, len(raw_rows) + 1) if n not in expected_removed]
    if cleaned_header != ["row_id", "source_row_id"] + fields:
        raise ValueError("cleaned header differs from explicit renames")
    if len(cleaned) != len(kept_ids):
        raise ValueError("cleaned row count mismatch")
    for n, (actual, source_id) in enumerate(zip(cleaned, kept_ids), 1):
        if actual["row_id"] != str(n) or actual["source_row_id"] != str(source_id):
            raise ValueError("cleaned row_id/source_row_id continuity mismatch")
        expected = {"row_id": str(n), "source_row_id": str(source_id), **public(states[source_id], fields)}
        if actual != expected:
            raise ValueError(f"unauthorized cleaned-cell modification at output row {n}")
    # QC and conflict/near-duplicate issues are derived from values, not trusted logs.
    expected_qc = set()
    for rule in rules.get("qc", []):
        low = Decimal(str(rule["min"])) if rule.get("min") is not None else None
        high = Decimal(str(rule["max"])) if rule.get("max") is not None else None
        for row in states.values():
            value = row[rule["field"]]
            if not value:
                continue
            try:
                number = strict_decimal(value)
            except InvalidOperation:
                continue
            below = low is not None and (number < low if rule.get("include_min", True) else number <= low)
            above = high is not None and (number > high if rule.get("include_max", True) else number >= high)
            if below or above:
                expected_qc.add((str(row["_id"]), rule["field"]))
    actual_qc = {(i["row_id"], i["field"]) for i in issues if i["issue_type"] == "qc_out_of_bounds"}
    actual_conflicts = {(i["row_id"], i["field"]) for i in issues if i["issue_type"] == "primary_key_conflict"}
    actual_near = {(i["row_id"], i["field"]) for i in issues if i["issue_type"] == "near_duplicate"}
    if actual_qc != expected_qc or actual_conflicts != expected_conflicts or actual_near != expected_near:
        raise ValueError("QC/conflict/near-duplicate issues do not match independently derived flags")
    for index, issue in enumerate(issues, 1):
        if issue["issue_id"] != f"ISS-{index:06d}":
            raise ValueError("issue IDs are discontinuous")
        if issue["issue_type"] == "qc_out_of_bounds" and issue["original_value"] != issue["cleaned_value"]:
            raise ValueError("QC flag modified a source value")
    for rule in rules.get("sentinels", []):
        for token in rule["values"]:
            try:
                if Decimal(str(token)) == 0:
                    raise ValueError("rules illegally designate zero as missing")
            except InvalidOperation:
                pass
            if any(row[rule["field"]] == str(token) for row in cleaned):
                raise ValueError("declared sentinel remains in cleaned output")
    # Recalculate report counts only after all output tables pass structural checks.
    expected_quality = quality(len(raw_rows), cleaned, changes, issues, duplicates, rules)
    if load_json(output / "quality.json") != expected_quality:
        raise ValueError("quality.json counts do not match actual output tables")
    if (output / "quality.md").read_text(encoding="utf-8") != quality_md(expected_quality):
        raise ValueError("quality.md is inconsistent with recomputed counts")
    expected_status = "partial" if any(i["severity"] == "error" for i in issues) or result.get("unresolved_contract_fields") else "success"
    if run["status"] != ("partial" if any(i["severity"] == "error" for i in issues) else "success") or result["status"] != expected_status:
        raise ValueError("run/result status disagrees with error-severity issues")
    summary = {"status": "verified", "input_rows": len(raw_rows), "output_rows": len(cleaned),
               "ledger_entries": len(changes), "issues": len(issues), "unit_actions_checked": unit_actions,
               "artifacts_hashed": len(run["artifacts"])}
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        return verify(args.output_dir)
    except Exception as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
