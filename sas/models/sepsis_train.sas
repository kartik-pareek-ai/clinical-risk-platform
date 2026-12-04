/*====================================================================
  sepsis_train.sas — Sepsis Early Warning champion model (Phase 1 fix)
  Run inside SAS Studio / SAS Model Studio on SAS Viya with an open
  CAS session (default in Studio).

  CORRECTED CONTRACT:
    - SEPSIS_ONSET is the RESPONSE variable — left of MODEL, never in
      CLASS.
    - Exactly 4 predictors matching the serving contract
      [SPO2, SYSTOLIC_BP, TEMPERATURE, WBC]. HR/RR are NOT scored
      inputs; adding them produces a model the scorer cannot feed.
    - Patient-level TRAIN/VALIDATION partition — the previous revision
      re-fit and "scored" the same rows (leakage).
    - Holdout is scored by PROC PLM from the stored TRAIN model —
      never re-fit.

  Prerequisites:
    - CAS session open (default in Studio).
    - CASUSER.SEPSIS_FEATURES: one row per patient-window with columns
      PATIENT_TOKEN, SPO2, SYSTOLIC_BP, TEMPERATURE, WBC, SEPSIS_ONSET.
      Build from de-identified FHIR Observation extracts — no direct
      identifiers. See docs/DATA_PROVENANCE.md.

  Outputs:
    - CASUSER.SEPSIS_LR_MODEL     — stored model (PROC PLM restore)
    - CASUSER.SEPSIS_HOLDOUT      — validation scores (P_SEPSIS_ONSET1)
    - PROC LOGISTIC listing       — c-statistic sanity check on holdout

  NOTE: PROC PLM / PROC LOGISTIC CAS execution is version-dependent —
  validate this program once on the target Viya release before relying
  on it (docs/SAS_VIYA_ACCESS_SETUP.md tracks access).
====================================================================*/

/* 1. Ensure the feature table exists in CAS ------------------------- */
proc casutil;
   /* If SEPSIS_FEATURES.sashdat sits beside this program, upload it:
   load casdata "SEPSIS_FEATURES.sashdat"
      casout="SEPSIS_FEATURES" caslib=CASUSER replace;
   Otherwise the table is already published — verify with:
   contents casdata="SEPSIS_FEATURES" caslib=CASUSER; */
run;

/* cas; binds subsequent DATA/SQL/STAT steps to the default CAS
   session so they operate on CAS tables directly. */
cas;

/* 2. Patient-level partition ------------------------------------------
   MD5 digest of PATIENT_TOKEN → deterministic bucket. Every window of
   a patient lands in the same partition, so the holdout contains no
   record seen in training. ~80% TRAIN / ~20% VALIDATION. */
data CASUSER.SEPSIS_PARTITION;
   set CASUSER.SEPSIS_FEATURES;
   bucket = mod(abs(input(substr(md5(PATIENT_TOKEN),1,8),hex16.)),10);
   PARTITION = ifc(bucket < 8,'TRAIN','VALIDATION');
   drop bucket;
run;

/* 3. Fit champion model on TRAIN only ---------------------------------
   Response SEPSIS_ONSET with event='1' (the sepsis-onset class);
   four continuous vitals — no CLASS statement needed. The fitted
   model is STORED, not written to a legacy outmodel, so PROC PLM can
   score unseen data without refitting. */
proc logistic data=CASUSER.SEPSIS_PARTITION(where=(PARTITION='TRAIN'));
   model SEPSIS_ONSET(event='1') = SPO2 SYSTOLIC_BP TEMPERATURE WBC
        / selection=none;
   store out=CASUSER.SEPSIS_LR_MODEL;
run;

/* 4. Score the UNSEEN validation partition via PROC PLM --------------
   `predicted=` names the event-probability column explicitly. */
proc plm restore=CASUSER.SEPSIS_LR_MODEL;
   score data=CASUSER.SEPSIS_PARTITION(where=(PARTITION='VALIDATION'))
         out=CASUSER.SEPSIS_HOLDOUT
         predicted=P_SEPSIS_ONSET1;
run;

/* 5. Holdout discrimination -------------------------------------------
   A single-predictor logistic fit on the holdout score reports the
   c-statistic (AUC) in the PROC LOGISTIC output. CAUTION: if the
   estimated coefficient on P_SEPSIS_ONSET1 comes out NEGATIVE, the
   reported c is 1 − true AUC — check the coefficient sign before
   quoting the number. This is an evaluation fit on unseen data, not
   part of the champion model. */
proc logistic data=CASUSER.SEPSIS_HOLDOUT;
   model SEPSIS_ONSET(event='1') = P_SEPSIS_ONSET1;
run;

/* 6. Holdout summary stats -------------------------------------------- */
proc sql;
   create table CASUSER.SEPSIS_PERF as
   select count(*) as n,
          sum(SEPSIS_ONSET) as positives,
          mean(P_SEPSIS_ONSET1) as mean_p1,
          mean((SEPSIS_ONSET=1 and P_SEPSIS_ONSET1>=0.5) or
               (SEPSIS_ONSET=0 and P_SEPSIS_ONSET1<0.5)) as accuracy_at_0_5
   from CASUSER.SEPSIS_HOLDOUT;
quit;

/* 7. Publish to Model Manager ----------------------------------------
   In Studio UI: Models pane → publish the stored model →
   Model Manager, project CLINICAL_RISK, version 1.0.0.
   Then run sepsis_export_onnx.sas for the Tier-A artifact. */

%put NOTE: Champion trained on TRAIN partition only.;
%put NOTE: Validation scores in CASUSER.SEPSIS_HOLDOUT — verify the;
%put NOTE: partition counts look sane BEFORE publishing.;
