/*====================================================================
  sepsis_drift_report.sas — champion/challenger drift report (Phase 1)
  Run weekly (or after each scoring-window batch lands in CAS) inside
  SAS Studio / SAS Model Studio with an open CAS session.

  Executable scope (this program):
    - Per-feature mean / std z-shift of CURRENT scored-window vitals
      vs the TRAINING baseline distribution.
    - Alert-rate delta: fraction of current scores with
      P_SEPSIS_ONSET1 >= 0.5 vs the training holdout rate.
    - Champion vs challenger side-by-side on the same window when a
      challenger model is supplied.

  NOT implemented here (use SAS Model Studio / Visual Analytics, which
  compute these natively on the same CAS tables):
    - Decile-bin PSI and KS statistics — the platform's
      GET /api/v1/drift/sepsis implements PSI in Python against
      models/sepsis_baseline.json; this SAS program complements it
      with distribution-shift summaries, not a duplicate PSI.

  Prerequisites:
    - CASUSER.SEPSIS_FEATURES      — training/baseline feature table
    - CASUSER.SEPSIS_SCORED_WINDOW — recent scored rows with the same
      vitals + P_SEPSIS_ONSET1 (produced by the scoring pipeline)
====================================================================*/

cas;

/* 1. Baseline vs current summary stats --------------------------------
   PROC MEANS on CAS tables; output datasets hold n/mean/std per group. */
proc means data=CASUSER.SEPSIS_FEATURES n mean std;
   var SPO2 SYSTOLIC_BP TEMPERATURE WBC;
   output out=CASUSER.DRIFT_BASELINE_STATS
          n=N mean=MEAN std=STD;
run;

proc means data=CASUSER.SEPSIS_SCORED_WINDOW n mean std;
   var SPO2 SYSTOLIC_BP TEMPERATURE WBC P_SEPSIS_ONSET1;
   output out=CASUSER.DRIFT_CURRENT_STATS
          n=N mean=MEAN std=STD;
run;

/* 2. z-shift per feature: (mean_current - mean_base) / std_base ------
   PROC MEANS output is in _NAME_/_TYPE_ long form with columns
   N / MEAN / STD; merge baseline and current on _NAME_ and compute
   (current mean - baseline mean) / baseline std for the four vitals. */
data CASUSER.DRIFT_ZSHIFT;
   merge CASUSER.DRIFT_BASELINE_STATS(in=b)
         CASUSER.DRIFT_CURRENT_STATS(in=c)
         by _NAME_;
   length SPO2_zshift SYSTOLIC_BP_zshift TEMPERATURE_zshift WBC_zshift 8;
   /* One row per variable: columns are N / MEAN / STD. */
   if b.N > 0 and c.N > 0 and b.STD > 0 then do;
      if _NAME_='SPO2'        then SPO2_zshift        = (c.MEAN - b.MEAN) / b.STD;
      if _NAME_='SYSTOLIC_BP' then SYSTOLIC_BP_zshift = (c.MEAN - b.MEAN) / b.STD;
      if _NAME_='TEMPERATURE' then TEMPERATURE_zshift = (c.MEAN - b.MEAN) / b.STD;
      if _NAME_='WBC'         then WBC_zshift         = (c.MEAN - b.MEAN) / b.STD;
   end;
   if _NAME_ not in ('SPO2','SYSTOLIC_BP','TEMPERATURE','WBC')
      or _NAME_='P_SEPSIS_ONSET1' then delete;
   keep _NAME_ SPO2_zshift SYSTOLIC_BP_zshift
        TEMPERATURE_zshift WBC_zshift;
run;

/* 3. Alert-rate delta -----------------------------------------------
   Baseline = holdout alert rate at p>=0.5; current = scored window. */
proc sql;
   create table CASUSER.DRIFT_ALERT_RATE as
   select 'baseline' as window_name,
          mean((SEPSIS_ONSET=1 and P_SEPSIS_ONSET1>=0.5) or
               (SEPSIS_ONSET=0 and P_SEPSIS_ONSET1<0.5)) as accuracy_at_0_5,
          mean(P_SEPSIS_ONSET1>=0.5) as alert_rate
   from CASUSER.SEPSIS_HOLDOUT
   union all
   select 'current',
          mean(P_SEPSIS_ONSET1>=0.5) as accuracy_at_0_5,
          mean(P_SEPSIS_ONSET1>=0.5) as alert_rate
   from CASUSER.SEPSIS_SCORED_WINDOW;
quit;

/* 4. Champion vs challenger (only when a challenger score column or
   table exists — otherwise skipped) ---------------------------------- */
%macro challenger_compare(challenger_table);
   proc sql;
      create table CASUSER.DRIFT_CHALLENGER as
      select avg(abs(c.P_CHALLENGER - h.P_SEPSIS_ONSET1)) as mean_abs_score_delta,
             count(*) as n_paired
      from &challenger_table c
      inner join CASUSER.SEPSIS_HOLDOUT h
        on c.PATIENT_TOKEN = h.PATIENT_TOKEN;
   quit;
%mend;
/* %challenger_compare(CASUSER.SEPSIS_CHALLENGER_SCORED);  -- uncomment when a challenger exists */

/* 5. Promotion rule ---------------------------------------------------
   A challenger is promoted ONLY via the model registry workflow
   (SAS Model Manager approval or POST /api/v1/admin/models/promote —
   see docs/PRODUCTION_GAP_ANALYSIS.md B3: that endpoint is planned,
   not yet implemented). This report never auto-promotes. */

%put NOTE: Drift report written to CASUSER.DRIFT_* tables.;
%put NOTE: PSI/KS deciles → use SAS Visual Analytics drift monitor or;
%put NOTE: the platform's GET /api/v1/drift/sepsis endpoint.;
