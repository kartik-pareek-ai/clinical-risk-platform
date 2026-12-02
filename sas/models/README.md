# SAS Model Scripts — Phase 2

CASL programs that run inside **SAS Studio** / **SAS Model Studio** on
your Viya environment. They train the Sepsis Early Warning champion model,
publish it to Model Manager, export ONNX/ASTORE artifacts, and produce
drift + feature-attribution reports.

| Script | Purpose |
|---|---|
| `sepsis_train.sas` | Train champion sepsis model on vitals+labs feature table, register in Model Manager |
| `sepsis_export_onnx.sas` | Export champion as ONNX for the Tier A hot path |
| `sepsis_drift_report.sas` | PSI/feature-drift report for champion-challenger monitoring |

Run order: `sepsis_train.sas` → `sepsis_export_onnx.sas` → deploy artifact
to the scoring worker's model volume (`ONNX_SEPSIS_MODEL_PATH`).

> Scripts land in Phase 2 once the Viya feature table contract is frozen.
