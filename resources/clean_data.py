#!/usr/bin/env python3
"""Rule-driven, reversible cleaning for published aggregate-table transcriptions.

The rules are case-specific evidence, not learned defaults. The engine never
imputes, interpolates, caps, infers population statistics, or deletes near
matches. Standard library handles CSV/TSV; openpyxl is optional for XLSX.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import decimal
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

SCHEMA_VERSION = "1.0"
CHANGE_FIELDS = ["change_id", "row_id", "field", "source_field", "action",
                 "original_value", "previous_value", "cleaned_value", "reason",
                 "rule_ref", "source_ref", "reversible", "reverse_value",
                 "reversible_info"]
ISSUE_FIELDS = ["issue_id", "row_id", "field", "issue_type", "severity",
                "original_value", "cleaned_value", "reason", "rule_ref",
                "source_ref", "status"]
DUP_FIELDS = ["duplicate_group_id", "row_id", "primary_key", "group_kind",
              "disposition", "kept_row_id", "equivalence", "reason",
              "rule_ref", "source_ref"]
FORBIDDEN = {"impute", "imputation", "interpolate", "interpolation", "cap",
             "capping", "winsorize", "auto_correct"}


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path: Path, value) -> None:
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_csv(path: Path, fields, rows) -> None:
    with Path(path).open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n", extrasaction="raise")
        writer.writeheader()
        writer.writerows(rows)


def decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value, "f")


def decimal_places(value: Decimal) -> int:
    return max(80, len(value.as_tuple().digits) * 2 + abs(value.as_tuple().exponent) + 16)


def parse_decimal_strict(text: str):
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text):
        raise InvalidOperation(text)
    return Decimal(text)


def normalize_key_part(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).strip().split()).casefold()


def _stringify_xlsx(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, float):
        # str uses Python's shortest round-trip representation; no arithmetic is done.
        return str(value)
    return str(value)


def _looks_utf16(raw: bytes) -> bool:
    if raw[:2] in {b"\xff\xfe", b"\xfe\xff"}:
        return True
    sample = raw[:8192]
    if len(sample) < 4:
        return False
    even = sample[0::2]
    odd = sample[1::2]
    even_nuls = sum(b == 0 for b in even) / max(1, len(even))
    odd_nuls = sum(b == 0 for b in odd) / max(1, len(odd))
    return max(even_nuls, odd_nuls) >= 0.20 and abs(even_nuls - odd_nuls) >= 0.20


def read_table(path: Path, input_rules=None):
    """Return (fieldnames, list-of-string-dicts, read_options), rejecting ambiguous/bad input."""
    path = Path(path)
    cfg = input_rules or {}
    if not path.is_file():
        raise ValueError(f"input is not a readable file: {path.name}")
    suffix = path.suffix.lower()
    meta = {"format": suffix.lstrip("."), "encoding": None, "delimiter": None, "sheet": None}
    if suffix in {".csv", ".tsv"}:
        encoding = cfg.get("encoding", "utf-8-sig")
        if encoding == "auto":
            candidates = cfg.get("encoding_candidates", ["utf-8-sig", "utf-8", "utf-16", "gb18030", "cp1252", "latin-1"])
        elif cfg.get("encoding_candidates") is not None:
            candidates = cfg["encoding_candidates"]
        else:
            candidates = [encoding]
        if not isinstance(candidates, list) or not candidates or any(not isinstance(e, str) or not e for e in candidates):
            raise ValueError("input.encoding_candidates must be a non-empty ordered list of encodings")
        raw_bytes = path.read_bytes()
        decoded = chosen = None
        failures = []
        for candidate in candidates:
            lowered = candidate.lower().replace("_", "-")
            if lowered in {"utf-16", "utf-16-le", "utf-16-be", "utf16", "utf16-le", "utf16-be"} and not _looks_utf16(raw_bytes):
                failures.append(f"{candidate}: skipped because the byte pattern is not UTF-16")
                continue
            try:
                decoded = raw_bytes.decode(candidate)
                # Post-decode audit: replacement characters or embedded NULs
                # indicate a wrong/lossy decoding candidate, not a clean table.
                if "\ufffd" in decoded or "\x00" in decoded:
                    failures.append(f"{candidate}: decoded text contains replacement/NUL characters")
                    continue
                chosen = candidate
                break
            except (UnicodeError, LookupError) as exc:
                failures.append(f"{candidate}: {exc}")
        if decoded is None:
            raise ValueError("cannot decode delimited input with declared encoding candidates: " + "; ".join(failures))
        delimiter = cfg.get("delimiter", "\t" if suffix == ".tsv" else ",")
        if delimiter == "auto":
            try:
                delimiter = csv.Sniffer().sniff(decoded[:65536], delimiters=",\t;|").delimiter
            except csv.Error as exc:
                raise ValueError("input.delimiter='auto' could not identify comma/tab/semicolon/pipe; declare it explicitly") from exc
        if delimiter not in {",", "\t", ";", "|"}:
            raise ValueError("input.delimiter must be one of comma, tab, semicolon, pipe, or auto")
        try:
            reader = csv.reader(io.StringIO(decoded, newline=""), delimiter=delimiter, strict=True)
            matrix = list(reader)
        except csv.Error as exc:
            raise ValueError(f"cannot parse delimited input strictly: {exc}") from exc
        meta.update({"encoding": chosen, "delimiter": delimiter})
    elif suffix == ".xlsx":
        try:
            import openpyxl
        except ImportError as exc:
            raise ValueError("XLSX requires the optional openpyxl dependency") from exc
        try:
            book = openpyxl.load_workbook(path, read_only=True, data_only=False)
            if cfg.get("sheet"):
                if cfg["sheet"] not in book.sheetnames:
                    raise ValueError(f"worksheet not found: {cfg['sheet']}")
                sheet = book[cfg["sheet"]]
            else:
                if len(book.sheetnames) != 1:
                    raise ValueError("multi-sheet XLSX requires explicit input.sheet")
                sheet = book[book.sheetnames[0]]
            meta["sheet"] = sheet.title
            matrix = [[_stringify_xlsx(v) for v in row] for row in sheet.iter_rows(values_only=True)]
            book.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"cannot parse XLSX input: {exc}") from exc
    else:
        raise ValueError("supported input extensions: .csv, .tsv, .xlsx")
    while matrix and not any(str(v).strip() for v in matrix[-1]):
        matrix.pop()
    if not matrix:
        raise ValueError("input table is empty; no header exists")
    fields = matrix[0]
    if any(not isinstance(x, str) or not x for x in fields):
        raise ValueError("all input headers must be non-empty text")
    if len(set(fields)) != len(fields):
        raise ValueError("input headers must be unique")
    if "row_id" in fields or "source_row_id" in fields:
        raise ValueError("row_id and source_row_id are reserved output columns")
    width = len(fields)
    rows = []
    for number, values in enumerate(matrix[1:], 2):
        if len(values) != width:
            raise ValueError(f"row {number} has {len(values)} cells; expected {width}")
        rows.append(dict(zip(fields, values)))
    return fields, rows, meta


def validate_rules(rules, fields):
    if not isinstance(rules, dict) or rules.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("rules.schema_version must be '1.0'")
    lowered = {str(k).lower() for k in rules}
    forbidden = lowered & FORBIDDEN
    if forbidden:
        raise ValueError("forbidden non-conservative operations requested: " + ", ".join(sorted(forbidden)))
    known = {"schema_version", "case_id", "description", "input", "renames", "text_repairs",
             "date_repairs", "sentinels", "numeric_fields", "unit_conversions",
             "cell_corrections", "qc", "duplicates", "uncertainty"}
    unknown = set(rules) - known
    if unknown:
        raise ValueError("unknown rule sections (refusing silent behavior): " + ", ".join(sorted(unknown)))
    for section in known - {"schema_version", "case_id", "description", "input", "duplicates", "uncertainty"}:
        if section in rules and not isinstance(rules[section], list):
            raise ValueError(f"{section} must be a list")
    current = list(fields)
    for i, rule in enumerate(rules.get("renames", [])):
        old, new = rule.get("from"), rule.get("to")
        if old not in current or not new or new in current or new in {"row_id", "source_row_id"}:
            raise ValueError(f"renames[{i}] is invalid or creates a collision")
        current[current.index(old)] = new
    available = set(current)
    refs = []
    for section, singular in (("text_repairs", "fields"), ("sentinels", "field"),
                              ("numeric_fields", "field"), ("unit_conversions", "field"),
                              ("date_repairs", "field"), ("qc", "field")):
        for i, rule in enumerate(rules.get(section, [])):
            names = rule.get(singular)
            names = names if isinstance(names, list) else [names]
            refs.extend((section, i, name) for name in names)
            if section == "unit_conversions" and rule.get("unit_field"):
                refs.append((section, i, rule["unit_field"]))
    for i, rule in enumerate(rules.get("cell_corrections", [])):
        refs.append(("cell_corrections", i, rule.get("field")))
    for section, i, name in refs:
        if name not in available:
            raise ValueError(f"{section}[{i}] references unknown post-rename field {name!r}")
    for i, rule in enumerate(rules.get("text_repairs", [])):
        replacements = rule.get("replacements", {})
        if isinstance(replacements, dict) and "" in replacements and replacements[""] != "":
            raise ValueError(f"text_repairs[{i}] cannot replace missing source text with a value")
    for i, rule in enumerate(rules.get("sentinels", [])):
        if not isinstance(rule.get("values"), list) or not rule["values"]:
            raise ValueError(f"sentinels[{i}].values must be a non-empty exact-token list")
        for token in rule["values"]:
            try:
                if Decimal(str(token)) == 0:
                    raise ValueError("zero can never be declared a missing-value sentinel")
            except InvalidOperation:
                pass
    for i, rule in enumerate(rules.get("unit_conversions", [])):
        try:
            factor, offset = Decimal(str(rule["factor"])), Decimal(str(rule["offset"]))
        except (KeyError, InvalidOperation) as exc:
            raise ValueError(f"unit_conversions[{i}] requires decimal factor and offset") from exc
        if not factor.is_finite() or not offset.is_finite() or factor == 0:
            raise ValueError(f"unit_conversions[{i}] factor must be finite/nonzero and offset finite")
        if not rule.get("from") or not rule.get("to"):
            raise ValueError(f"unit_conversions[{i}] requires explicit from/to units")
    for i, rule in enumerate(rules.get("cell_corrections", [])):
        if "from" not in rule or "to" not in rule or not isinstance(rule.get("row_id"), int):
            raise ValueError(f"cell_corrections[{i}] requires integer row_id and exact from/to")
        if rule["from"] == "" and rule["to"] != "":
            raise ValueError("cell corrections cannot turn missing source values into invented values")
    dup = rules.get("duplicates", {})
    if dup:
        scope = dup.get("scope", "primary_key")
        if scope not in {"primary_key", "full_row"}:
            raise ValueError("duplicates.scope must be primary_key or full_row")
        if scope == "primary_key":
            keys = dup.get("primary_key")
            if not isinstance(keys, list) or not keys or any(k not in available for k in keys):
                raise ValueError("duplicates.primary_key must name explicit post-rename fields")
        elif dup.get("primary_key"):
            raise ValueError("duplicates.scope='full_row' must not also declare primary_key")
        if dup.get("keep") not in {"first", "last"}:
            raise ValueError("duplicate removal requires deterministic duplicates.keep='first' or 'last'")
        if any(k in dup for k in ("impute", "fuzzy_delete", "delete_all")):
            raise ValueError("only exact-equivalent duplicate removal is supported")
    for section in ("renames", "text_repairs", "date_repairs", "sentinels", "numeric_fields",
                    "unit_conversions", "cell_corrections", "qc"):
        for i, rule in enumerate(rules.get(section, [])):
            if not rule.get("reason") or not rule.get("source"):
                raise ValueError(f"{section}[{i}] requires reason and evidence source")
    if dup and (not dup.get("reason") or not dup.get("source")):
        raise ValueError("duplicates requires reason and evidence source")
    return current


class Cleaner:
    def __init__(self, rules, fields, raw_rows):
        self.rules = rules
        self.fields = list(fields)
        self.rows = []
        for n, raw in enumerate(raw_rows, 1):
            self.rows.append({"_id": n, "_raw": dict(raw), "_source": {f: f for f in fields}, **raw})
        self.changes = []
        self.issues = []
        self.duplicates = []
        self.fatal_issue = False

    def public(self, row):
        return {f: row[f] for f in self.fields}

    def issue(self, row, field, kind, severity, original, cleaned, reason, ref, source, status="open"):
        self.issues.append({"issue_id": f"ISS-{len(self.issues)+1:06d}", "row_id": str(row["_id"]),
                            "field": field, "issue_type": kind, "severity": severity,
                            "original_value": original, "cleaned_value": cleaned,
                            "reason": reason, "rule_ref": ref, "source_ref": source, "status": status})
        if severity == "error":
            self.fatal_issue = True

    def change(self, row, field, previous, cleaned, action, rule, ref, reverse_info=None):
        source_field = row.get("_source", {}).get(field, field)
        info = reverse_info if reverse_info is not None else {"operation": "restore_previous"}
        self.changes.append({"change_id": f"CHG-{len(self.changes)+1:06d}", "row_id": str(row["_id"]),
                             "field": field, "source_field": source_field, "action": action,
                             "original_value": row["_raw"].get(source_field, ""),
                             "previous_value": previous, "cleaned_value": cleaned,
                             "reason": rule.get("reason", "explicit rule"), "rule_ref": ref,
                             "source_ref": rule.get("source", "rules.json"), "reversible": "true",
                             "reverse_value": previous, "reversible_info": json.dumps(info, ensure_ascii=False, separators=(",", ":"))})
        if field != "__row__":
            row[field] = cleaned

    def apply_renames(self):
        for i, rule in enumerate(self.rules.get("renames", [])):
            old, new = rule["from"], rule["to"]
            for row in self.rows:
                value = row[old]
                self.changes.append({"change_id": f"CHG-{len(self.changes)+1:06d}", "row_id": str(row["_id"]),
                                     "field": new, "source_field": old, "action": "rename_column",
                                     "original_value": value, "previous_value": value, "cleaned_value": value,
                                     "reason": rule["reason"], "rule_ref": f"renames[{i}]", "source_ref": rule["source"],
                                     "reversible": "true", "reverse_value": value,
                                     "reversible_info": json.dumps({"rename_back": old}, ensure_ascii=False, separators=(",", ":"))})
                row[new] = value
                row["_source"][new] = row["_source"].pop(old)
                del row[old]
            self.fields[self.fields.index(old)] = new

    def transform_text(self, value, rule):
        result = value
        if rule.get("trim"):
            result = result.strip()
        if rule.get("collapse_whitespace"):
            result = " ".join(result.split())
        if rule.get("unicode"):
            if rule["unicode"] not in {"NFC", "NFKC"}:
                raise ValueError("text repair unicode must be NFC or NFKC")
            result = unicodedata.normalize(rule["unicode"], result)
        replacements = rule.get("replacements", {})
        if not isinstance(replacements, dict):
            raise ValueError("text repair replacements must be an exact-string map")
        result = replacements.get(result, result)
        return result

    def apply_text(self):
        for i, rule in enumerate(self.rules.get("text_repairs", [])):
            for field in rule["fields"]:
                for row in self.rows:
                    old = row[field]
                    new = self.transform_text(old, rule)
                    if new != old:
                        self.change(row, field, old, new, "text_repair", rule, f"text_repairs[{i}]")

    def apply_dates(self):
        for i, rule in enumerate(self.rules.get("date_repairs", [])):
            formats = rule.get("formats")
            if not isinstance(formats, list) or not formats or rule.get("output", "iso-date") != "iso-date":
                raise ValueError(f"date_repairs[{i}] requires explicit formats and output='iso-date'")
            field = rule["field"]
            for row in self.rows:
                old = row[field]
                if old == "":
                    continue
                parsed = []
                for fmt in formats:
                    try:
                        parsed.append(dt.datetime.strptime(old, fmt).date())
                    except ValueError:
                        pass
                if len(set(parsed)) != 1:
                    self.issue(row, field, "invalid_or_ambiguous_date", "error", old, old,
                               "No unique date matches the explicit workorder formats; value retained.",
                               f"date_repairs[{i}]", rule["source"])
                    continue
                new = parsed[0].isoformat()
                if new != old:
                    self.change(row, field, old, new, "date_normalize", rule, f"date_repairs[{i}]",
                                {"input_formats": formats, "reverse_value": old})

    def apply_sentinels(self):
        for i, rule in enumerate(self.rules.get("sentinels", [])):
            field = rule["field"]
            for row in self.rows:
                old = row[field]
                if old in rule["values"]:
                    self.change(row, field, old, "", "sentinel_to_missing", rule, f"sentinels[{i}]",
                                {"operation": "restore_explicit_sentinel", "sentinel": old})

    def numeric_parse(self, value, rule):
        result = value.strip() if rule.get("trim") else value
        dec = rule.get("decimal_separator", ".")
        thousands = rule.get("thousands_separator")
        if not isinstance(dec, str) or len(dec) != 1 or thousands == dec:
            raise ValueError("numeric decimal/thousands separators are invalid")
        if thousands:
            if not isinstance(thousands, str) or len(thousands) != 1:
                raise ValueError("numeric thousands_separator must be one character")
            mantissa = re.split(r"[eE]", result, maxsplit=1)[0]
            unsigned = mantissa.lstrip("+-")
            integer = unsigned.split(dec, 1)[0]
            if thousands in integer and not re.fullmatch(r"\d{1,3}(?:" + re.escape(thousands) + r"\d{3})+", integer):
                raise InvalidOperation(result)
            result = result.replace(thousands, "")
        if dec != ".":
            if result.count(dec) > 1:
                raise InvalidOperation(result)
            result = result.replace(dec, ".")
        return parse_decimal_strict(result)

    def apply_numeric(self):
        for i, rule in enumerate(self.rules.get("numeric_fields", [])):
            field = rule["field"]
            for row in self.rows:
                old = row[field]
                if old == "":
                    continue
                try:
                    value = self.numeric_parse(old, rule)
                    if not value.is_finite():
                        raise InvalidOperation(old)
                    new = decimal_text(value)
                except InvalidOperation:
                    self.issue(row, field, "invalid_numeric_storage", "error", old, old,
                               "Value does not match the explicit numeric storage rule; retained without imputation.",
                               f"numeric_fields[{i}]", rule["source"])
                    continue
                if new != old:
                    self.change(row, field, old, new, "numeric_storage", rule, f"numeric_fields[{i}]",
                                {"decimal_value": old, "operation": "restore_previous_storage"})

    def apply_units(self):
        indexed = list(enumerate(self.rules.get("unit_conversions", [])))
        by_field = {}
        for i, rule in indexed:
            by_field.setdefault(rule["field"], []).append((i, rule))
        for field, field_rules in by_field.items():
            for row in self.rows:
                old = row[field]
                matching = []
                for i, rule in field_rules:
                    unit_field = rule.get("unit_field")
                    accepted = list(rule.get("accepted_source_units", [rule["from"]]))
                    if rule["from"] not in accepted:
                        accepted = [rule["from"]] + accepted
                    if not unit_field or row[unit_field] in accepted:
                        matching.append((i, rule))
                if not matching:
                    i, rule = field_rules[0]
                    unit_field = rule.get("unit_field")
                    observed = row.get(unit_field, "") if unit_field else ""
                    self.issue(row, field, "unknown_unit", "error", old, old,
                               f"Observed unit {observed!r} is not accepted by any declared conversion rule for {field}; no conversion performed.",
                               f"unit_conversions[{i}]", rule["source"])
                    continue
                signatures = {(r["from"], r["to"], str(r["factor"]), str(r["offset"]), r.get("unit_field")) for _, r in matching}
                if len(signatures) > 1:
                    i, rule = matching[0]
                    self.issue(row, field, "ambiguous_unit_conversion", "error", old, old,
                               f"Multiple unit-conversion rules for {field} accept the observed unit with different formulas; no conversion performed.",
                               f"unit_conversions[{i}]", rule["source"])
                    continue
                i, rule = matching[0]
                unit_field = rule.get("unit_field")
                factor, offset = Decimal(str(rule["factor"])), Decimal(str(rule["offset"]))
                ref = f"unit_conversions[{i}]"
                if old == "":
                    if unit_field and rule.get("update_unit_field", True) and row[unit_field] != rule["to"]:
                        self.change(row, unit_field, row[unit_field], rule["to"], "unit_label", rule, ref)
                    continue
                try:
                    value = parse_decimal_strict(old)
                    with localcontext() as ctx:
                        ctx.prec = (len(value.as_tuple().digits) + len(factor.as_tuple().digits) + len(offset.as_tuple().digits)
                                    + abs(value.as_tuple().exponent) + abs(factor.as_tuple().exponent) + abs(offset.as_tuple().exponent) + 32)
                        converted = value * factor + offset
                        new = decimal_text(converted)
                except InvalidOperation:
                    self.issue(row, field, "unit_conversion_blocked", "error", old, old,
                               "Unit conversion requires a canonical finite numeric value; original retained.", ref, rule["source"])
                    continue
                info = {"formula": "cleaned=previous*factor+offset", "factor": str(rule["factor"]),
                        "offset": str(rule["offset"]), "reverse": "previous=(cleaned-offset)/factor",
                        "previous_numeric": old, "from": rule["from"], "to": rule["to"]}
                if new != old:
                    self.change(row, field, old, new, "unit_conversion", rule, ref, info)
                else:
                    # Even an identity conversion must leave a reversible calculation trace.
                    self.change(row, field, old, new, "unit_conversion", rule, ref, info)
                if unit_field and rule.get("update_unit_field", True) and row[unit_field] != rule["to"]:
                    self.change(row, unit_field, row[unit_field], rule["to"], "unit_label", rule, ref)

    def apply_corrections(self):
        by_id = {row["_id"]: row for row in self.rows}
        for i, rule in enumerate(self.rules.get("cell_corrections", [])):
            row = by_id.get(rule["row_id"])
            ref = f"cell_corrections[{i}]"
            if row is None:
                raise ValueError(f"{ref} references missing source row_id {rule['row_id']}")
            field, old = rule["field"], row[rule["field"]]
            if old != rule["from"]:
                self.issue(row, field, "cell_correction_conflict", "error", old, old,
                           f"Expected exact previous value {rule['from']!r}; found {old!r}. Correction refused.", ref, rule["source"])
            elif old == "" and rule["to"] != "":
                self.issue(row, field, "imputation_refused", "error", old, old,
                           "A missing source value cannot be filled by a cell correction.", ref, rule["source"])
            elif old != rule["to"]:
                self.change(row, field, old, rule["to"], "cell_correction", rule, ref,
                            {"operation": "restore_explicit_previous_value"})

    def apply_qc(self):
        for i, rule in enumerate(self.rules.get("qc", [])):
            field = rule["field"]
            try:
                low = Decimal(str(rule["min"])) if rule.get("min") is not None else None
                high = Decimal(str(rule["max"])) if rule.get("max") is not None else None
            except InvalidOperation as exc:
                raise ValueError(f"qc[{i}] bounds must be decimal") from exc
            if low is None and high is None:
                raise ValueError(f"qc[{i}] requires at least one bound")
            for row in self.rows:
                value = row[field]
                if value == "":
                    continue
                try:
                    number = parse_decimal_strict(value)
                except InvalidOperation:
                    self.issue(row, field, "qc_not_evaluable", "error", value, value,
                               "QC bounds require a finite numeric value; no value change.", f"qc[{i}]", rule["source"])
                    continue
                below = low is not None and (number < low if rule.get("include_min", True) else number <= low)
                above = high is not None and (number > high if rule.get("include_max", True) else number >= high)
                if below or above:
                    self.issue(row, field, "qc_out_of_bounds", "warning", value, value,
                               rule["reason"] + " Flag only: value retained, not deleted, capped, or imputed.",
                               f"qc[{i}]", rule["source"], "flagged")

    def apply_duplicates(self):
        rule = self.rules.get("duplicates")
        if not rule:
            return
        if rule.get("scope", "primary_key") == "full_row":
            groups = defaultdict(list)
            for row in self.rows:
                groups[tuple(row[field] for field in self.fields)].append(row)
            removed = set()
            groups_out = 0
            for key in sorted(groups):
                members = groups[key]
                if len(members) < 2:
                    continue
                groups_out += 1
                keep = members[0] if rule["keep"] == "first" else members[-1]
                gid = f"DUP-{groups_out:06d}"
                key_dict = dict(zip(self.fields, key))
                for row in members:
                    dispose = "kept" if row is keep else "removed_exact_equivalent"
                    self.duplicates.append({"duplicate_group_id": gid, "row_id": str(row["_id"]),
                                            "primary_key": json.dumps(key_dict, ensure_ascii=False, separators=(",", ":")),
                                            "group_kind": "exact_full_row", "disposition": dispose,
                                            "kept_row_id": str(keep["_id"]), "equivalence": "all_fields_equivalent",
                                            "reason": rule["reason"], "rule_ref": "duplicates", "source_ref": rule["source"]})
                    if row is not keep:
                        removed.add(row["_id"])
                        before = json.dumps(self.public(row), ensure_ascii=False, separators=(",", ":"))
                        self.change(row, "__row__", before, "", "remove_exact_duplicate", rule, "duplicates",
                                    {"operation": "restore_full_row", "row": self.public(row)})
            self.rows = [row for row in self.rows if row["_id"] not in removed]
            self.removed_ids = removed
            return
        keys = rule["primary_key"]
        groups = defaultdict(list)
        for row in self.rows:
            groups[tuple(row[k] for k in keys)].append(row)
        removed = set()
        exact_group = 0
        for key in sorted(groups):
            members = groups[key]
            if len(members) < 2:
                continue
            public = [self.public(row) for row in members]
            if all(item == public[0] for item in public[1:]):
                exact_group += 1
                keep = members[0] if rule["keep"] == "first" else members[-1]
                gid = f"DUP-{exact_group:06d}"
                for row in members:
                    dispose = "kept" if row is keep else "removed_exact_equivalent"
                    self.duplicates.append({"duplicate_group_id": gid, "row_id": str(row["_id"]),
                                            "primary_key": json.dumps(dict(zip(keys, key)), ensure_ascii=False, separators=(",", ":")),
                                            "group_kind": "exact_primary_key", "disposition": dispose,
                                            "kept_row_id": str(keep["_id"]), "equivalence": "all_fields_equivalent",
                                            "reason": rule["reason"], "rule_ref": "duplicates", "source_ref": rule["source"]})
                    if row is not keep:
                        removed.add(row["_id"])
                        before = json.dumps(self.public(row), ensure_ascii=False, separators=(",", ":"))
                        self.change(row, "__row__", before, "", "remove_exact_duplicate", rule, "duplicates",
                                    {"operation": "restore_full_row", "row": self.public(row)})
            else:
                for row in members:
                    self.issue(row, keys[0], "primary_key_conflict", "error", json.dumps(key, ensure_ascii=False),
                               json.dumps(key, ensure_ascii=False),
                               "Same primary key has non-equivalent fields; all rows retained for human review.",
                               "duplicates", rule["source"], "flagged")
        near_groups = defaultdict(list)
        for row in self.rows:
            near_groups[tuple(normalize_key_part(row[k]) for k in keys)].append(row)
        near_group = 0
        for key in sorted(near_groups):
            members = near_groups[key]
            if len(members) < 2:
                continue
            # Exact-equivalent groups are already resolved; only surviving/conflicting near matches are flags.
            if all(item == self.public(members[0]) for item in [self.public(r) for r in members[1:]]):
                continue
            near_group += 1
            gid = f"NEAR-{near_group:06d}"
            for row in members:
                self.duplicates.append({"duplicate_group_id": gid, "row_id": str(row["_id"]),
                                        "primary_key": json.dumps(dict(zip(keys, tuple(row[k] for k in keys))), ensure_ascii=False, separators=(",", ":")),
                                        "group_kind": "normalized_primary_key_near_match", "disposition": "flagged_retained",
                                        "kept_row_id": "", "equivalence": "not_assumed_equivalent",
                                        "reason": "Conservative normalized-key near match; no deletion. " + rule["reason"],
                                        "rule_ref": "duplicates", "source_ref": rule["source"]})
                self.issue(row, keys[0], "near_duplicate", "warning", json.dumps(tuple(row[k] for k in keys), ensure_ascii=False),
                           json.dumps(tuple(row[k] for k in keys), ensure_ascii=False),
                           "Normalized primary keys match but rows are not proven equivalent; retained and flagged.",
                           "duplicates", rule["source"], "flagged")
        self.rows = [row for row in self.rows if row["_id"] not in removed]
        self.removed_ids = removed


def numeric_fields(rules):
    return set(rules.get("numeric_fields", []) and [r["field"] for r in rules.get("numeric_fields", [])]) | {
        r["field"] for r in rules.get("unit_conversions", [])} | {r["field"] for r in rules.get("qc", [])}


def quality_from_outputs(raw_count, cleaned, changes, issues, duplicates, rules):
    value_changes = [c for c in changes if c["field"] != "__row__" and c["previous_value"] != c["cleaned_value"]]
    counts = Counter(c["action"] for c in changes)
    issue_counts = Counter(i["issue_type"] for i in issues)
    fields = [f for f in cleaned[0] if f not in {"row_id", "source_row_id"}] if cleaned else []
    numeric = numeric_fields(rules)
    field_quality = {}
    for field in fields:
        values = [r[field] for r in cleaned]
        zeros = 0
        if field in numeric:
            for value in values:
                if value:
                    try:
                        zeros += int(parse_decimal_strict(value) == 0)
                    except InvalidOperation:
                        pass
        field_quality[field] = {"output_missing": sum(v == "" for v in values), "output_zero": zeros,
                                "sentinel_to_missing": sum(c["field"] == field and c["action"] == "sentinel_to_missing" for c in changes),
                                "qc_out_of_bounds": sum(i["field"] == field and i["issue_type"] == "qc_out_of_bounds" for i in issues)}
    duplicate_groups = {d["duplicate_group_id"] for d in duplicates if d["group_kind"] in {"exact_primary_key", "exact_full_row"}}
    near_groups = {d["duplicate_group_id"] for d in duplicates if d["group_kind"] not in {"exact_primary_key", "exact_full_row"}}
    return {"schema_version": "1.0", "input_rows": raw_count, "output_rows": len(cleaned),
            "removed_rows": raw_count - len(cleaned), "ledger_entries": len(changes),
            "value_changes": len(value_changes), "rows_with_value_changes": len({c["row_id"] for c in value_changes}),
            "actions": dict(sorted(counts.items())), "issues": dict(sorted(issue_counts.items())),
            "issue_rows": len({i["row_id"] for i in issues}),
            "exact_duplicate_groups": len(duplicate_groups), "duplicates_removed": raw_count - len(cleaned),
            "near_duplicate_groups_flagged": len(near_groups), "near_duplicate_rows_flagged": issue_counts["near_duplicate"],
            "qc_flagged_rows": len({i["row_id"] for i in issues if i["issue_type"] == "qc_out_of_bounds"}),
            "sentinel_to_missing": counts["sentinel_to_missing"], "fields": field_quality}


def quality_markdown(q):
    lines = ["# Data quality report", "", "All counts below are recomputed from the emitted tables; no population statistics or imputation are performed.", "",
             "| Metric | Count |", "|---|---:|"]
    for key in ("input_rows", "output_rows", "removed_rows", "ledger_entries", "value_changes",
                "rows_with_value_changes", "issue_rows", "duplicates_removed", "exact_duplicate_groups",
                "near_duplicate_groups_flagged", "near_duplicate_rows_flagged", "qc_flagged_rows", "sentinel_to_missing"):
        lines.append(f"| {key} | {q[key]} |")
    lines += ["", "## Actions", "", "| Action | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in q["actions"].items()]
    lines += ["", "## Issues", "", "| Issue type | Count |", "|---|---:|"]
    lines += [f"| {k} | {v} |" for k, v in q["issues"].items()]
    lines += ["", "## Fields", "", "| Field | Missing | True zero | Sentinel→missing | QC flags |", "|---|---:|---:|---:|---:|"]
    for field, item in q["fields"].items():
        lines.append(f"| {field} | {item['output_missing']} | {item['output_zero']} | {item['sentinel_to_missing']} | {item['qc_out_of_bounds']} |")
    return "\n".join(lines) + "\n"


def contract_fields(contract):
    if contract is None:
        return []
    if isinstance(contract, list):
        return [x if isinstance(x, str) else x.get("name") for x in contract if isinstance(x, str) or isinstance(x, dict) and x.get("name")]
    if not isinstance(contract, dict):
        return []
    for key in ("fields", "properties", "outputs"):
        if key in contract:
            return contract_fields(contract[key])
    for key in ("required", "required_fields"):
        if isinstance(contract.get(key), list):
            return contract_fields(contract[key])
    metadata = {"title", "description", "type", "version", "$schema", "additionalProperties"}
    return [k for k in contract if k not in metadata]


def artifact_link(result, name, output):
    artifacts = result.get("artifacts")
    if isinstance(artifacts, dict) and name in artifacts:
        value = artifacts[name]
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for key in ("path", "file", "relative_path"):
                if isinstance(value.get(key), str):
                    return value[key]
    stems = [name]
    for suffix in ("_path", "_file", "_output", "_artifact"):
        if name.endswith(suffix):
            stems.append(name[:-len(suffix)])
    for stem in stems:
        for ext in (".md", ".json", ".jsonl", ".txt", ".csv", ".py"):
            candidate = output / (stem + ext)
            if candidate.is_file() and candidate.name != "result.json":
                return candidate.name
    return None


REPRODUCE = '''#!/usr/bin/env python3
"""Recreate and independently verify outputs from the bundled exact raw snapshot."""
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parent
snapshot = next(root.glob("raw_snapshot.*"))
destination = root / "reproduced"
command = [sys.executable, str(root / "clean_data.py"), "--input", str(snapshot),
           "--rules", str(root / "rules.json"), "--output-dir", str(destination),
           "--case-id", "reproduction"]
raise SystemExit(subprocess.call(command) or subprocess.call(
    [sys.executable, str(root / "verify_cleaning.py"), "--output-dir", str(destination)]))
'''


def dependency_versions():
    result = {"python": sys.version.split()[0], "platform": platform.platform()}
    for name in ("pandas", "openpyxl"):
        try:
            module = __import__(name)
            result[name] = module.__version__
        except ImportError:
            result[name] = "not installed (optional)"
    return result


def clean(input_path, rules_path, output_dir, case_path=None, case_id=None):
    input_path, rules_path, output_dir = Path(input_path), Path(rules_path), Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    rules_bytes = rules_path.read_bytes()
    rules = json.loads(rules_bytes.decode("utf-8-sig"))
    fields, raw, read_options = read_table(input_path, rules.get("input", {}))
    output_fields = validate_rules(rules, fields)
    case = read_json(Path(case_path)) if case_path else {}
    actual_case_id = str(case.get("case_id", case.get("id", case_id or rules.get("case_id", "local-cleaning"))))
    if not actual_case_id:
        raise ValueError("case_id must not be empty")
    snapshot = output_dir / ("raw_snapshot" + input_path.suffix.lower())
    shutil.copyfile(input_path, snapshot)
    (output_dir / "rules.json").write_bytes(rules_bytes)
    cleaner = Cleaner(rules, fields, raw)
    cleaner.apply_renames()
    cleaner.apply_text()
    cleaner.apply_dates()
    cleaner.apply_sentinels()
    cleaner.apply_numeric()
    cleaner.apply_units()
    cleaner.apply_corrections()
    cleaner.apply_qc()
    cleaner.apply_duplicates()
    removed = getattr(cleaner, "removed_ids", set())
    cleaned = [{"row_id": str(n), "source_row_id": str(row["_id"]), **cleaner.public(row)}
               for n, row in enumerate(cleaner.rows, 1)]
    cleaned_path = output_dir / "cleaned.csv"
    write_csv(cleaned_path, ["row_id", "source_row_id"] + output_fields, cleaned)
    write_csv(output_dir / "changes.csv", CHANGE_FIELDS, cleaner.changes)
    write_csv(output_dir / "issues.csv", ISSUE_FIELDS, cleaner.issues)
    write_csv(output_dir / "duplicates.csv", DUP_FIELDS, cleaner.duplicates)
    # Counts are computed by reading every actual serialized output, not from plans.
    def emitted_rows(name):
        with (output_dir / name).open(encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    emitted_cleaned = emitted_rows("cleaned.csv")
    emitted_changes = emitted_rows("changes.csv")
    emitted_issues = emitted_rows("issues.csv")
    emitted_duplicates = emitted_rows("duplicates.csv")
    quality = quality_from_outputs(len(raw), emitted_cleaned, emitted_changes, emitted_issues, emitted_duplicates, rules)
    write_json(output_dir / "quality.json", quality)
    (output_dir / "quality.md").write_text(quality_markdown(quality), encoding="utf-8")
    (output_dir / "reproduce.py").write_text(REPRODUCE, encoding="utf-8")
    shutil.copyfile(Path(__file__), output_dir / "clean_data.py")
    verifier = Path(__file__).with_name("verify_cleaning.py")
    if verifier.is_file():
        shutil.copyfile(verifier, output_dir / "verify_cleaning.py")
    status = "partial" if cleaner.fatal_issue else "success"
    uncertainty = list(rules.get("uncertainty", []))
    if status == "partial":
        uncertainty.append("One or more error-severity issues remain; affected source values were retained and require review.")
    if cleaner.issues:
        uncertainty.append("QC anomalies and/or duplicate/validity flags are retained in issues.csv; they are not silently resolved.")
    core_names = [snapshot.name, "rules.json", "cleaned.csv", "changes.csv", "issues.csv", "duplicates.csv",
                  "quality.json", "quality.md", "reproduce.py", "clean_data.py"]
    if (output_dir / "verify_cleaning.py").is_file():
        core_names.append("verify_cleaning.py")
    run = {"schema_version": "1.0", "case_id": actual_case_id, "status": status,
           "started_utc": started, "finished_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
           "input": {"original_name": input_path.name, "sha256": sha256(snapshot), "rows": len(raw),
                     "columns": fields, "snapshot": snapshot.name, "format": input_path.suffix.lower().lstrip("."),
                     "read_options": read_options},
           "rules_sha256": hashlib.sha256(rules_bytes).hexdigest(), "removed_source_row_ids": sorted(removed),
           "dependencies": dependency_versions(), "random_seed": None,
           "determinism": "No random operations. Decimal arithmetic is explicit; ledger and output ordering are deterministic.",
           "artifacts": {name: {"sha256": sha256(output_dir / name), "bytes": (output_dir / name).stat().st_size} for name in core_names}}
    write_json(output_dir / "run.json", run)
    result = {"case_id": actual_case_id, "status": status, "pipeline_status": "rule-driven cleaning completed; see issues and uncertainty",
              "cleaned_data_path": "cleaned.csv", "raw_snapshot_path": snapshot.name, "rules_path": "rules.json",
              "changes_path": "changes.csv", "issues_path": "issues.csv", "duplicates_path": "duplicates.csv",
              "quality_path": "quality.json", "quality_report_path": "quality.md", "run_path": "run.json",
              "reproduce_path": "reproduce.py", "sources": sorted({c["source_ref"] for c in cleaner.changes} | {i["source_ref"] for i in cleaner.issues}),
              "uncertainty": uncertainty, "quality_summary": {k: quality[k] for k in ("input_rows", "output_rows", "value_changes", "duplicates_removed", "qc_flagged_rows")}}
    fields_contract = contract_fields(case.get("output_contract"))
    unresolved = []
    for name in fields_contract:
        if result.get(name) is None:
            linked = artifact_link(result, name, output_dir)
            result[name] = linked
            if linked is None:
                unresolved.append(name)
    if unresolved and result["status"] != "failed":
        result["status"] = "partial"
        result["uncertainty"].append("Unresolved official output_contract fields: " + ", ".join(unresolved))
    files = sorted(p for p in output_dir.iterdir() if p.is_file() and p.name != "result.json")
    result["artifacts"] = [{"path": p.name, "bytes": p.stat().st_size, "sha256": sha256(p)} for p in files]
    result["output_contract_fields"] = fields_contract
    result["unresolved_contract_fields"] = unresolved
    result["contract_complete"] = not unresolved
    if case_path:
        result["input_provenance"] = {"case_sha256": sha256(Path(case_path)), "case_path_name": Path(case_path).name}
    write_json(output_dir / "result.json", result)
    return 0 if status == "success" and not unresolved else 2


def write_failure(output_dir, message, case_id="local-cleaning"):
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    failure = {"case_id": case_id, "status": "failed", "error": str(message),
               "uncertainty": ["Cleaning stopped honestly; no complete cleaned result is claimed."],
               "finished_utc": dt.datetime.now(dt.timezone.utc).isoformat()}
    write_json(output / "run.json", failure)
    write_json(output / "result.json", failure)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--rules", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--case", help="optional actual case.json for output_contract binding")
    parser.add_argument("--case-id")
    args = parser.parse_args(argv)
    try:
        code = clean(args.input, args.rules, args.output_dir, args.case, args.case_id)
    except Exception as exc:
        write_failure(args.output_dir, str(exc), args.case_id or "local-cleaning")
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"status": "success" if code == 0 else "partial", "output_dir": str(Path(args.output_dir))}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
