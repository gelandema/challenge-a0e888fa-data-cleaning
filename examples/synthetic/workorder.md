# Synthetic cleaning workorder W-01 (example only)

1. Rename `sample id` to `sample_id`; trim sample IDs and surrounding numeric storage whitespace.
2. Normalize `collected_on` from `%Y/%m/%d` to ISO date, retaining unparseable values as errors.
3. Convert exact `result` token `-999` to missing. Never treat zero as missing and never fill missing values.
4. Normalize numeric decimal storage using Decimal. Convert `mg/L` to `µg/mL` as `cleaned = previous * 1 + 0`; update unit labels. Any other source unit is an error and remains unchanged.
5. Flag `result < 0` or `result > 10`; retain the value.
6. Primary key is `sample_id`. For exact primary-key duplicates whose complete normalized rows are equivalent, keep the first. Same-key conflicts and normalized-key near matches must be retained and flagged.

Evidence locator used in rules: `workorder.md#W-01 items 1-6` (synthetic).
