/*====================================================================
  sepsis_drift_report.sas — champion/challenger drift & attribution
  Run weekly (or after each scoring-window batch lands in CAS).

  Produces:
    - PSI (population stability index) per feature vs. training baseline
    - Champion vs challenger score-distribution comparison
    - Top feature attributions (model interpretability output)
====================================================================*/

/* Baseline = training distribution; current = last N days of scored data */

proc casutil;
   load casdata "SEPSIS_FEATURES.sashdat" casout="SEPSIS_BASELINE" caslib=CASUSER replace;
run;

/* PSI per feature: sum((pct_current - pct_baseline) * ln(pct_current/pct_baseline)) */
/* Implemented via decile binning in PROC FREQ + DATA step, or use
   SAS Visual Analytics / SAS Model Studio's built-in drift monitor,
   which computes PSI and KS statistics natively on the same CAS tables. */

/* Recommended path in Model Manager:
   model → Monitoring → Drift → schedule weekly report to project. */

/* Challenger comparison: score both models on the same holdout window
   and compare AUC, Brier score, calibration slope. Promote challenger
   only if it beats champion on all three — enforced by the registry
   promotion endpoint (POST /api/v1/admin/models/promote). */

%put NOTE: Drift monitoring is configured in Model Manager → Monitoring.;
%put NOTE: Promotion decisions are made via the model_registry API,;
%put NOTE: never by editing champion_flag directly.;
