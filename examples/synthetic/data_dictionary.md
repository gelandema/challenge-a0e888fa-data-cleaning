# Synthetic data dictionary (example only)

This is not an official case and contains no published results.

- `sample id`: transcription identifier; the workorder renames it to `sample_id`.
- `collected_on`: collection date stored as `YYYY/MM/DD`; normalize to ISO `YYYY-MM-DD`.
- `result`: aggregate numeric transcription. `-999` is a storage sentinel, not a measurement. `0` is a true zero. Nothing may be imputed.
- `unit`: source unit `mg/L`; the workorder explicitly defines conversion to `µg/mL` with factor `1`, offset `0`.
- `note`: synthetic explanatory text, not used for inference.
