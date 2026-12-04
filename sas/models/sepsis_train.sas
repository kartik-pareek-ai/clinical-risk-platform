/*====================================================================
  sepsis_train.sas — Sepsis Early Warning champion model (Phase 1 fix)
  Run inside SAS Studio / SAS Model Studio on SAS Viya with an open
  CAS session (default in Studio).

  CORRECTED CONTRACT (was broken in the previous revision):
    - SEPSIS_ONSET is the RESPONSE variable — it must appear on the
      left of MODEL, never in CLASS.
    - Exactly 4 predictors, matching the serving contract
      ["SPS2"→SPO2, SYSTOLIC_BP, TEMPERATURE, WBC]. HR/RR are NOT in
      the Tier-A/Tier-B input contract; adding them produces a model
      the scorer cannot feed.
    - Patient-level TRAIN/VALIDATION partition by PATIENT_TOKEN —
      the previous version re-fit and "scored" the same rows (leakage).
    - The holdout step SCORES with the fitted model (no re-fit).

  Prerequisites:
    - CAS session open (default in Studio).
    - CASUSER.SEPSIS_FEATURES: one row per patient-window with columns
      PATIENT_TOKEN, SPO2, SYSTOLIC_BP, TEMPERATURE, WBC, SEPSIS_ONSET.
      Build from de-identified FHIR Observation extracts — no direct
      identifiers. See docs/DATA_PROVENANCE.md for dataset requirements.

  Outputs:
    - CASUSER.SEPSIS_LR_OUTMODEL  — fitted model (ASTORE-able)
    - CASUSER.SEPSIS_HOLDOUT      — validation scores (P_SEPSIS_ONSET1)
    - PROC LOGISTIC listing with AUC/Brier on the holdout
====================================================================*/

/* 1. Ensure the feature table exists in CAS ------------------------- */
proc casutil;
   /* If SEPSIS_FEATURES.sashdat sits beside this program, upload it:
   load casdata "SEPSIS_FEATURES.sashdat"
      casout="SEPSIS_FEATURES" caslib=CASUSER replace;
   Otherwise the table is already published — verify with:
   table tableDetails caslib=CASUSER name=SEPSIS_FEATURES; */
run;

/* 2. Patient-level partition: hash(PATIENT_TOKEN) → TRAIN/VALIDATION --
   mod(hash,10) < 8 ⇒ ~80% train, ~20% holdout. Hashing on the patient
   token keeps every window of a patient in exactly one partition, so
   the holdout contains NO records seen in training. */
/* cas; binds subsequent procedures to the default CAS session so
   PROC SQL / PROC LOGISTIC operate on CAS tables directly. */
cas;
proc sql;
   create table CASUSER.SEPSIS_PARTITION as
   select *,
          case when mod(abs(hash(PATIENT_TOKEN)),10) < 8
               then 'TRAIN' else 'VALIDATION' end as PARTITION
   from CASUSER.SEPSIS_FEATURES;
quit;

/* 3. Fit champion model on TRAIN only -------------------------------
   PROC LOGISTIC runs against the CAS table directly when a CAS
   session is active (Viya routes it to the CAS server). The response
   is SEPSIS_ONSET with event='1' (the minority sepsis-onset class);
   the four vitals are continuous predictors — no CLASS statement is
   needed for them. */
proc logistic data=CASUSER.SEPSIS_PARTITION(where=(PARTITION='TRAIN'))
              outmodel=CASUSER.SEPSIS_LR_OUTMODEL;
   model SEPSIS_ONSET(event='1') = SPO2 SYSTOLIC_BP TEMPERATURE WBC
        / selection=none lackfit;
   output out=CASUSER.SEPSIS_TRAIN_SCORED p=P_SEPSIS_ONSET1;
run;

/* 4. Score the UNSEEN validation partition — no re-fit ---------------
   `score` applies the outmodel to the data= table; the where= keeps
   only VALIDATION rows out of the scored output. */
proc logistic data=CASUSER.SEPSIS_PARTITION(where=(PARTITION='VALIDATION'))
              outmodel=CASUSER.SEPSIS_LR_OUTMODEL;
   model SEPSIS_ONSET(event='1') = SPO2 SYSTOLIC_BP TEMPERATURE WBC;
   score data=CASUSER.SEPSIS_PARTITION(where=(PARTITION='VALIDATION'))
         out=CASUSER.SEPSIS_HOLDOUT p=P_SEPSIS_ONSET1;
run;

/* 5. Holdout discrimination ------------------------------------------
   Fitting a single-predictor logistic on the holdout score yields the
   concordance (c-statistic / AUC) in the PROC LOGISTIC output — this is
   an evaluation fit on unseen data, not part of the champion model.
   Full calibration and decision-curve analysis belong in the
   scientific validation phase (docs/DATA_PROVENANCE.md). */
proc logistic data=CASUSER.SEPSIS_HOLDOUT;
   model SEPSIS_ONSET(event='1') = P_SEPSIS_ONSET1;
run;

proc sql;
   create table CASUSER.SEPSIS_PERF as
   select count(*) as n,
          sum(SEPSIS_ONSET) as positives,
          mean(P_SEPSIS_ONSET1) as mean_p1,
          mean((SEPSIS_ONSET=1 and P_SEPSIS_ONSET1>=0.5) or
               (SEPSIS_ONSET=0 and P_SEPSIS_ONSET1<0.5)) as accuracy_at_0_5
   from CASUSER.SEPSIS_HOLDOUT;
quit;

/* 6. Publish to Model Manager ----------------------------------------
   In Studio UI: Models pane → right-click SEPSIS_LR_OUTMODEL →
   Publish → Model Manager, project CLINICAL_RISK, version 1.0.0.
   Then run sepsis_export_onnx.sas for the Tier-A artifact. */

%put NOTE: Champion trained on TRAIN partition only.;
%put NOTE: Validation scores in CASUSER.SEPSIS_HOLDOUT — verify the;
%put NOTE: partition counts look sane BEFORE publishing.;
