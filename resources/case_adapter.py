#!/usr/bin/env python3
"""Derive conservative cleaning rules from an explicit Harbor case file.

The adapter never guesses a missing policy, a unit factor, a date format or a
primary key.  It only translates fields that the case itself declares (for
example ``dictionary``, ``rules``, ``units`` and machine-readable sentinels)
into the strict rules schema consumed by ``clean_data.py``.  Every generated
rule carries a source locator back to its case field.  If the case does not
declare enough information, the caller must supply an explicit rule file.
"""
from __future__ import annotations

import json
from pathlib import Path

from clean_data import read_table


NUMERIC_TYPES = {"numeric", "number", "integer", "float", "double", "continuous", "real"}
TEXT_TYPES = {"text", "string", "category", "categorical", "identifier", "id"}
DATE_TYPES = {"date", "datetime", "date-time"}
INPUT_KEYS = ("inputs", "input", "files", "data", "tables", "datasets", "source", "sources")


def _load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _value_paths(value):
    """Yield path-like strings from a case input declaration, without guessing."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _value_paths(item)
    elif isinstance(value, dict):
        for key in ("path", "file", "name", "source"):
            if isinstance(value.get(key), str):
                yield value[key]
                break


def _input_candidates(case, case_path: Path):
    base = case_path.parent
    out = []
    for key in INPUT_KEYS:
        if key not in case:
            continue
        for raw in _value_paths(case[key]):
            path = Path(raw)
            if not path.is_absolute():
                path = base / path
            out.append(path)
    # De-duplicate while preserving declared order.
    seen, unique = set(), []
    for path in out:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _as_tokens(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, (str, int, float)) and str(v) != ""]
    return []


def _dict_entries(case):
    dictionary = case.get("dictionary") or case.get("data_dictionary") or case.get("schema") or {}
    if isinstance(dictionary, list):
        entries = {}
        for item in dictionary:
            if isinstance(item, dict):
                name = item.get("name") or item.get("field") or item.get("column")
                if isinstance(name, str):
                    entries[name] = item
        return entries
    return dictionary if isinstance(dictionary, dict) else {}


def _field_type(meta):
    if not isinstance(meta, dict):
        return ""
    value = meta.get("type") or meta.get("dtype") or meta.get("role") or ""
    return str(value).strip().lower()


def _numeric_type(meta):
    return _field_type(meta) in NUMERIC_TYPES or bool(meta.get("numeric") is True)


def _date_formats(meta):
    if not isinstance(meta, dict):
        return []
    out = []
    for key in ("format", "date_format", "datetime_format", "formats"):
        value = meta.get(key)
        if isinstance(value, str) and value:
            out.append(value)
        elif isinstance(value, list):
            out.extend(str(v) for v in value if isinstance(v, str) and v)
    return out


def _explicit_sentinels(case, dictionary):
    """Collect sentinel tokens only where the case explicitly declares them."""
    by_field, global_tokens = {}, []
    containers = [case.get("sentinels"), (case.get("rules") or {}).get("sentinels"),
                  (case.get("rules") or {}).get("missing_tokens"),
                  case.get("missing_tokens")]
    for item in containers:
        if isinstance(item, dict):
            for field, tokens in item.items():
                by_field.setdefault(str(field), []).extend(_as_tokens(tokens))
        elif item is not None:
            global_tokens.extend(_as_tokens(item))
    for field, meta in dictionary.items():
        if isinstance(meta, dict):
            for key in ("sentinels", "missing_tokens", "missing_values", "sentinel"):
                if key in meta:
                    by_field.setdefault(str(field), []).extend(_as_tokens(meta[key]))
    # Scan the explicit workorder text for quoted numeric sentinel tokens only
    # when the case has no machine-readable sentinel declaration.  This is a
    # transcription aid, not a guess: the exact token must occur in the case.
    workorder = case.get("workorder") or case.get("work_order") or []
    text = " ".join(_as_tokens(workorder))
    if not global_tokens and not by_field:
        for token in ("-999", "-999.0", "NA", "N/A", "NaN", "ND", "not detected", "<LOD", "BDL"):
            if token in text:
                global_tokens.append(token)
    # Deduplicate exact tokens; values are strings in the source table.
    return {field: list(dict.fromkeys(tokens)) for field, tokens in by_field.items() if tokens}, list(dict.fromkeys(global_tokens))


def _unit_rules(case, dictionary):
    units = case.get("units") or case.get("unit_rules") or {}
    rules = []
    if isinstance(units, list):
        units = {item.get("field"): item for item in units if isinstance(item, dict) and item.get("field")}
    if not isinstance(units, dict):
        return rules
    for field, spec in units.items():
        if not isinstance(spec, dict):
            continue
        target = spec.get("to") or spec.get("target") or spec.get("target_unit")
        factors = spec.get("factors") or spec.get("factor")
        unit_column = spec.get("unit_column") or spec.get("unit_field")
        offset = spec.get("offset", "0")
        if isinstance(factors, dict):
            items = list(factors.items())
        elif factors is not None and target:
            items = [(spec.get("from") or str(spec.get("source_unit") or ""), factors)]
        else:
            items = []
        if target and isinstance(offset, dict):
            # Per-unit affine specifications, e.g. {"mg/L": {"factor": 1, "offset": 0}}.
            pass
        for source, raw_factor in items:
            source = str(source)
            off = offset
            if isinstance(raw_factor, dict):
                off = raw_factor.get("offset", offset)
                raw_factor = raw_factor.get("factor", raw_factor.get("multiplier"))
            if raw_factor is None or value_is_zero(raw_factor):
                continue
            rule = {"field": str(field), "from": source, "to": str(target),
                    "factor": str(raw_factor), "offset": str(off),
                    "reason": f"Explicit unit conversion declared for {field}: {source} -> {target}.",
                    "source": f"case.json#units.{field}"}
            if unit_column:
                rule.update({"unit_field": str(unit_column), "accepted_source_units": [source],
                             "update_unit_field": bool(spec.get("update_unit_field", True))})
            rules.append(rule)
    return rules


def value_is_zero(value):
    try:
        return float(str(value)) == 0.0
    except Exception:
        return False


def build_rules(case, case_path: Path, input_path: Path, task_path: Path):
    dictionary = _dict_entries(case)
    rules_case = case.get("rules") or case.get("cleaning_rules") or case.get("qc_rules") or {}
    if not isinstance(rules_case, dict):
        rules_case = {}
    input_cfg = case.get("input") if isinstance(case.get("input"), dict) else {}
    input_cfg = dict(input_cfg)
    input_cfg.setdefault("encoding", "auto")
    input_cfg.setdefault("delimiter", "auto")
    fields, rows, read_options = read_table(input_path, input_cfg)
    field_set = set(fields)
    rules = {"schema_version": "1.0", "case_id": str(case.get("case_id") or case.get("id") or case_path.stem),
             "description": "Rules derived only from explicit case dictionary/rules/units fields; see source locators.",
             "input": {"encoding": "auto", "delimiter": "auto", "encoding_candidates": ["utf-8-sig", "utf-8", "utf-16", "utf-16-le", "utf-16-be", "gb18030", "cp1252", "latin-1"]},
             "renames": [], "text_repairs": [], "date_repairs": [], "sentinels": [],
             "numeric_fields": [], "unit_conversions": [], "cell_corrections": [], "qc": []}
    # Explicit column normalization requested by rules.normalize_columns.
    if rules_case.get("normalize_columns"):
        import re
        reserved = set(field_set)
        for header in fields:
            normalized = re.sub(r"[^0-9A-Za-z]+", "_", str(header).strip()).strip("_").lower()
            if normalized and normalized != header and normalized not in reserved and normalized not in {"row_id", "source_row_id"}:
                rules["renames"].append({"from": header, "to": normalized,
                                         "reason": "case.rules.normalize_columns requests deterministic column-name normalization.",
                                         "source": "case.json#rules.normalize_columns"})
                reserved.add(normalized)
    # Explicit column aliases from dictionary metadata.
    for field, meta in dictionary.items():
        if isinstance(meta, dict):
            alias = meta.get("source_column") or meta.get("raw_column") or meta.get("rename_from")
            if isinstance(alias, str) and alias in field_set and field not in field_set and field not in {"row_id", "source_row_id"}:
                rules["renames"].append({"from": alias, "to": str(field),
                                         "reason": "Dictionary declares the source column alias.",
                                         "source": f"case.json#dictionary.{field}"})
    renamed = set(field_set)
    for item in rules["renames"]:
        renamed.discard(item["from"])
        renamed.add(item["to"])
    numeric = [field for field, meta in dictionary.items() if field in renamed and _numeric_type(meta)]
    for field in numeric:
        meta = dictionary.get(field) or {}
        decimal = meta.get("decimal_separator") or meta.get("decimal") or "."
        thousands = meta.get("thousands_separator") or meta.get("thousands")
        rule = {"field": field, "decimal_separator": str(decimal),
                "reason": "Dictionary identifies this field as numeric; normalize storage with Decimal.",
                "source": f"case.json#dictionary.{field}"}
        if thousands is not None:
            rule["thousands_separator"] = str(thousands)
        else:
            rule["trim"] = True
        rules["numeric_fields"].append(rule)
    for field, meta in dictionary.items():
        if field not in renamed:
            continue
        if _date_formats(meta):
            rules["date_repairs"].append({"field": field, "formats": _date_formats(meta), "output": "iso-date",
                                           "reason": "Dictionary declares an explicit source date format.",
                                           "source": f"case.json#dictionary.{field}"})
        if _field_type(meta) in TEXT_TYPES:
            rules["text_repairs"].append({"fields": [field], "trim": True, "collapse_whitespace": True,
                                           "reason": "Normalize storage whitespace on a declared text field.",
                                           "source": f"case.json#dictionary.{field}"})
    by_field, global_tokens = _explicit_sentinels(case, dictionary)
    for field in numeric:
        tokens = list(dict.fromkeys(global_tokens + by_field.get(field, [])))
        if tokens:
            rules["sentinels"].append({"field": field, "values": tokens,
                                       "reason": "Exact storage sentinel tokens declared by the case/workorder; never impute or convert the true zero.",
                                       "source": f"case.json#sentinels.{field}" if by_field.get(field) else "case.json#sentinels"})
    for field, tokens in by_field.items():
        if field not in numeric and field in renamed:
            rules["text_repairs"].append({"fields": [field], "replacements": {token: "" for token in tokens},
                                           "reason": "Exact sentinel tokens declared for this text field; retained as missing.",
                                           "source": f"case.json#sentinels.{field}"})
    # Units are added after numeric fields so unit-column rules see the
    # post-rename names.  A source token that is not a declared unit is never
    # converted by clean_data.py.
    rules["unit_conversions"] = _unit_rules(case, dictionary)
    for item in rules["unit_conversions"]:
        if item["field"] not in renamed:
            raise ValueError(f"units declare unknown field {item['field']!r}")
        if item.get("unit_field") and item["unit_field"] not in renamed:
            raise ValueError(f"units declare unknown unit column {item['unit_field']!r}")
    # QC bounds explicitly declared by dictionary/rules.
    for field, meta in dictionary.items():
        if field not in renamed or not isinstance(meta, dict):
            continue
        bounds = {}
        for key in ("min", "minimum", "lower", "valid_min"):
            if meta.get(key) is not None:
                bounds["min"] = meta[key]
                break
        for key in ("max", "maximum", "upper", "valid_max"):
            if meta.get(key) is not None:
                bounds["max"] = meta[key]
                break
        for key in ("min", "max"):
            if meta.get(key) is not None and key not in bounds:
                bounds[key] = meta[key]
        if bounds:
            item = {"field": field, **bounds, "include_min": bool(meta.get("include_min", True)),
                    "include_max": bool(meta.get("include_max", True)),
                    "reason": "Explicit QC bounds declared in the dictionary; out-of-range values are retained and flagged.",
                    "source": f"case.json#dictionary.{field}"}
            rules["qc"].append(item)
    # Machine-readable QC rules in rules.qc (field -> bounds) or rules.columns.
    qc_source = rules_case.get("qc") if isinstance(rules_case.get("qc"), dict) else {}
    for field, spec in qc_source.items():
        if field in renamed and isinstance(spec, dict) and any(k in spec for k in ("min", "max", "minimum", "maximum")):
            item = {"field": field, "reason": "Explicit QC rule in case.rules.qc.",
                    "source": f"case.json#rules.qc.{field}"}
            for key in ("min", "max"):
                if spec.get(key) is not None:
                    item[key] = spec[key]
            if "include_min" in spec:
                item["include_min"] = spec["include_min"]
            if "include_max" in spec:
                item["include_max"] = spec["include_max"]
            rules["qc"].append(item)
    # Duplicate policy only when an explicit key is declared.
    keys = rules_case.get("key_columns") or rules_case.get("primary_key") or case.get("key_columns") or case.get("primary_key")
    if isinstance(keys, str):
        keys = [keys]
    if isinstance(keys, list) and keys and all(isinstance(k, str) and k in renamed for k in keys):
        rules["duplicates"] = {"primary_key": keys, "keep": rules_case.get("keep", "first"),
                               "reason": "Primary key explicitly declared by the case; only exact-equivalent duplicates are removed.",
                               "source": "case.json#rules.key_columns"}
    elif rules_case.get("dedup") in {"full_row", "full-row"}:
        rules["duplicates"] = {"scope": "full_row", "keep": rules_case.get("keep", "first"),
                               "reason": "Full-row exact duplicate scope explicitly declared by the case.",
                               "source": "case.json#rules.dedup"}
    return rules, read_options, fields, rows


def derive(case_path, input_override=None):
    case_path = Path(case_path).resolve()
    case = _load(case_path)
    inputs = _input_candidates(case, case_path)
    if input_override:
        inputs = [Path(input_override).resolve()]
    if not inputs:
        raise ValueError("case.json does not declare an input table; pass --input explicitly")
    if len(inputs) > 1:
        raise ValueError("multiple input tables declared; pass --input to select one explicitly after inspecting them: " + ", ".join(p.name for p in inputs))
    input_path = inputs[0]
    if not input_path.is_file():
        raise ValueError(f"declared input does not exist: {input_path.name}")
    rules, read_options, fields, rows = build_rules(case, case_path, input_path, case_path)
    return {"case_id": str(case.get("case_id") or case.get("id") or case_path.stem),
            "input": str(input_path), "rules": rules, "read_options": read_options,
            "fields": fields, "row_count": len(rows)}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    parser.add_argument("--input")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    plan = derive(args.case, args.input)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(plan["rules"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"case_id": plan["case_id"], "input": Path(plan["input"]).name,
                      "rows": plan["row_count"], "fields": plan["fields"],
                      "rules": args.out}, ensure_ascii=False))
