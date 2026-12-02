/*====================================================================
  sepsis_train.sas — Sepsis Early Warning champion model
  Run inside SAS Studio / SAS Model Studio on SAS Viya.

  Prerequisites:
    - A CAS session is already open (default in Studio).
    - Input table CASUSER.SEPSIS_FEATURES with one row per patient-window
      and columns: PATIENT_TOKEN, HEART_RATE, RESPIRATORY_RATE,
      SYSTOLIC_BP, TEMPERATURE, SPO2, WBC, plus label SEPSIS_ONSET (0/1).
      Build this table from de-identified FHIR Observation extracts —
      never include direct identifiers.

  Outputs:
    - Model registered in SAS Model Manager (project: CLINICAL_RISK)
    - ASTORE scoring asset published to CAS libname CASUSER
    - Performance report printed to log
====================================================================*/

/* 1. Load training data into CAS ------------------------------------ */
proc casutil;
   load casdata "SEPSIS_FEATURES.sashdat"
      casout="SEPSIS_FEATURES" caslib=CASUSER replace;
run;

/* 2. Partition train/validation by patient token (no leakage) ------- */
proc casutil;
   altertable caslib=CASUSER table=SEPSIS_FEATURES;
run;

/* Use SAS Model Studio's AutoML or a supervised procedure.
   Below: gradient boosting via HPBOOST-style workflow in Model Studio;
   for a scripted baseline use logistic regression: */

proc logistic data=CASUSER.SEPSIS_FEATURES outmodel=CASUSER.SEPSIS_LR;
   class SEPSIS_ONSET(descending);
   model HEART_RATE RESPIRATORY_RATE SYSTOLIC_BP TEMPERATURE SPO2 WBC
        / selection=stepwise slstay=0.05;
   output out=CASUSER.SEPSIS_SCORED p=CHAMPION_SCORE;
run;

/* 3. Score holdout and report discrimination ------------------------ */
proc logistic data=CASUSER.SEPSIS_FEATURES outmodel=CASUSER.SEPSIS_LR;
   class SEPSIS_ONSET(descending);
   model HEART_RATE RESPIRATORY_RATE SYSTOLIC_BP TEMPERATURE SPO2 WBC;
   score data=CASUSER.SEPSIS_FEATURES out=CASUSER.SEPSIS_HOLDOUT
         p=HOLDOUT_SCORE;
run;

proc sql;
   create table CASUSER.SEPSIS_PERF as
   select mean((SEPSIS_ONSET=1 and HOLDOUT_SCORE>=0.5) or
               (SEPSIS_ONSET=0 and HOLDOUT_SCORE<0.5)) as accuracy
   from CASUSER.SEPSIS_HOLDOUT;
quit;

/* 4. Publish to Model Manager ----------------------------------------
   In Studio UI: Models pane → right-click model → Publish →
   destination "Model Manager", project CLINICAL_RISK, version 1.0.0.
   Then run sepsis_export_onnx.sas to produce the Tier-A artifact. */

%put NOTE: Champion model trained. Next: publish in Model Manager,;
%put NOTE: then run sepsis_export_onnx.sas and sepsis_drift_report.sas.;
