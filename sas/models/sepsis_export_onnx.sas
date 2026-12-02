/*====================================================================
  sepsis_export_onnx.sas — export champion model for Tier-A hot path
  Run in SAS Studio after the model is registered in Model Manager.

  Produces an ONNX artifact + a JSON sidecar listing input feature
  names/order — the scoring worker requires this exact contract:
    inputs : ["heart_rate","respiratory_rate","systolic_bp",
              "temperature","spo2","wbc"]  (float32, batch dim)
    outputs: ["score"]  (float32 probability 0..1)
====================================================================*/

/* SAS Model Manager ONNX export is performed via the Models UI or the
   SAS REST Model Repository API. Scripted equivalent: */

/* Option A — UI (recommended):
   Models pane → sepsis champion → Export → format ONNX →
   save to a project folder, then download the .onnx + metadata.json. */

/* Option B — REST (curl from Studio task or any HTTP client):
   POST {viya}/modelRepository/models/{modelId}/export
   body: {"exportType":"ONNX","destination":{"uri":"/files/exports"}} */

/* After download, place artifacts on the scoring worker volume:
     /models/sepsis_champion.onnx
   and set ONNX_SEPSIS_MODEL_PATH=/models/sepsis_champion.onnx
   SCORING_ADAPTER=onnx

   Verify feature order in metadata.json matches _FEATURE_ORDER in
   backend/app/sas/onnx_runtime.py — reorder there if the export differs. */

%put NOTE: Export the champion via Model Manager UI (Models → Export → ONNX).;
%put NOTE: Mount the artifact at ONNX_SEPSIS_MODEL_PATH on the worker.;
