/*====================================================================
  sepsis_export_onnx.sas — export champion model for Tier-A hot path
  Run in SAS Studio after the model is registered in Model Manager.

  Produces an ONNX artifact + a JSON sidecar listing input feature
  names/order — the Tier-A scorer requires this exact contract
  (dmcas_scoreinputs.json, confirmed from the Model Manager export):
    inputs : ONE float32 tensor of shape [N,4], columns in order
             ["SPO2","SYSTOLIC_BP","TEMPERATURE","WBC"]
             (exactly 4 features — separate scalar inputs will fail)
    outputs: must include an [N,2] probability matrix (column 1 =
             P(SEPSIS_ONSET=1)); or, if the graph has exactly one
             output, that single value per request row.
             Multiple separate scalar outputs fail at scoring time.
  Fallback priors when vitals are incomplete: 0.974 / 0.026.
  NOTE: train/publish ONLY these 4 vitals — a 6-feature export loads but
  fails at scoring time (input width mismatch).
====================================================================*/

/* SAS Model Manager ONNX export is performed via the Models UI or the
   SAS REST Model Repository API. Scripted equivalent: */

/* Option A — UI (recommended):
   Models pane → sepsis champion → Export → format ONNX →
   save to a project folder, then download the .onnx + metadata.json. */

/* Option B — REST (curl from Studio task or any HTTP client):
   POST {viya}/modelRepository/models/{modelId}/export
   body: {"exportType":"ONNX","destination":{"uri":"/files/exports"}} */

/* After download, place the artifact at models/sepsis_tier_a.onnx in
   the repo (gitignored) BEFORE `docker compose build` — the Dockerfile
   ships only models/*.onnx into the image at /models/.

   The scorer input contract is exactly 4 float32 features in the order
   above — verify metadata.json matches before building. */

/* Verify the stored item-store model is restorable before exporting --
   PROC LOGISTIC STORE writes an item store in a SAS-engine library,
   NOT a CAS table, so CASUTIL CONTENTS cannot see it. A zero-row
   PROC PLM SCORE is the cheapest existence/restore check. */
proc plm restore=SASMODELS.SEPSIS_LR_MODEL;
   score data=CASUSER.SEPSIS_FEATURES(obs=0)
         out=WORK._model_check
         predicted=P_SEPSIS_ONSET1 / ilink;
run;

%put NOTE: If the restore above succeeded, the champion is intact.;
%put NOTE: Confirm nvars=4 [SPO2,SYSTOLIC_BP,TEMPERATURE,WBC] matches;
%put NOTE: the ONNX export metadata before shipping the artifact.;

%put NOTE: Export the champion via Model Manager UI (Models → Export → ONNX).;
%put NOTE: Mount the artifact at ONNX_SEPSIS_MODEL_PATH on the worker.;
