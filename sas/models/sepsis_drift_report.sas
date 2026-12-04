/*====================================================================
  sepsis_drift_report.sas — champion/challenger drift report (Phase 1)
  Run weekly (or after each scoring-window batch lands in CAS) inside
  SAS Studio / SAS Model Studio with an open CAS session.

  Executable scope (this program):
    - Per-feature mean / std z-shift of CURRENT scored-window vitals
      vs the TRAINING baseline distribution.
    - Alert-rate delta: fraction of current scores with
      P_SEPSIS_ONSET1 >= 0.5 vs the training holdout rate.
    - Champion vs challenger side-by-side on the same
      patient+window when a challenger model is supplied.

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
    - CASUSER.SEPSIS_HOLDOUT       — validation scores from
      sepsis_train.sas (needed for the baseline alert rate)

  NOTE: stats are computed in PROC SQL (AVG/STD are portable across
  SAS and CAS SQL) rather than PROC MEANS long-form output, whose
  schema differs by version. Validate once on the target Viya release
  (docs/SAS_VIYA_ACCESS_SETUP.md tracks access).
====================================================================*/

cas;

/* 1. Baseline vs current summary stats --------------------------------
   One wide row per table: N plus mean/std for each scored variable.
   STD() is the sample standard deviation. */
proc sql;
   create table CASUSER.DRIFT_BASELINE_STATS as
   select count(*) as n,
          avg(SPO2)           as spo2_mean,
          std(SPO2)           as spo2_std,
          avg(SYSTOLIC_BP)    as sysbp_mean,
          std(SYSTOLIC_BP)    as sysbp_std,
          avg(TEMPERATURE)    as temp_mean,
          std(TEMPERATURE)    as temp_std,
          avg(WBC)            as wbc_mean,
          std(WBC)            as wbc_std
   from CASUSER.SEPSIS_FEATURES;
quit;

proc sql;
   create table CASUSER.DRIFT_CURRENT_STATS as
   select count(*) as n,
          avg(SPO2)           as spo2_mean,
          std(SPO2)           as spo2_std,
          avg(SYSTOLIC_BP)    as sysbp_mean,
          std(SYSTOLIC_BP)    as sysbp_std,
          avg(TEMPERATURE)    as temp_mean,
          std(TEMPERATURE)    as temp_std,
          avg(WBC)            as wbc_mean,
          std(WBC)            as wbc_std
   from CASUSER.SEPSIS_SCORED_WINDOW;
quit;

/* 2. z-shift per feature: (mean_current - mean_base) / std_base ------
   Cross join the two one-row stat tables and emit one row per vital. */
data CASUSER.DRIFT_ZSHIFT;
   set CASUSER.DRIFT_BASELINE_STATS(
         rename=(n=base_n spo2_mean=base_spo2_mean
                 spo2_std=base_spo2_std sysbp_mean=base_sysbp_mean
                 sysbp_std=base_sysbp_std temp_mean=base_temp_mean
                 temp_std=base_temp_std wbc_mean=base_wbc_mean
                 wbc_std=base_wbc_std));
   set CASUSER.DRIFT_CURRENT_STATS(
         rename=(n=cur_n spo2_mean=cur_spo2_mean
                 spo2_std=cur_spo2_std sysbp_mean=cur_sysbp_mean
                 sysbp_std=cur_sysbp_std temp_mean=cur_temp_mean
                 temp_std=cur_temp_std wbc_mean=cur_wbc_mean
                 wbc_std=cur_wbc_std));
   length feature $32 zshift 8;
   if base_n>0 and cur_n>0 then do;
      feature='SPO2';
      zshift = (cur_spo2_mean - base_spo2_mean) / base_spo2_std;
      output;
      feature='SYSTOLIC_BP';
      zshift = (cur_sysbp_mean - base_sysbp_mean) / base_sysbp_std;
      output;
      feature='TEMPERATURE';
      zshift = (cur_temp_mean - base_temp_mean) / base_temp_std;
      output;
      feature='WBC';
      zshift = (cur_wbc_mean - base_wbc_mean) / base_wbc_std;
      output;
   end;
   drop base_n cur_n;
run;

/* 3. Alert-rate delta -----------------------------------------------
   Baseline = holdout alert rate at p>=0.5; current = scored window.
   accuracy_at_0_5 is reported ONLY for the baseline (labels exist in
   SEPSIS_HOLDOUT); the current window has no labels in this contract,
   so its accuracy stays missing rather than silently reusing the
   alert rate under a misleading column name. */
proc sql;
   create table CASUSER.DRIFT_ALERT_RATE as
   select 'baseline' as window_name,
          mean((SEPSIS_ONSET=1 and P_SEPSIS_ONSET1>=0.5) or
               (SEPSIS_ONSET=0 and P_SEPSIS_ONSET1<0.5))
              as accuracy_at_0_5,
          mean(P_SEPSIS_ONSET1>=0.5) as alert_rate
   from CASUSER.SEPSIS_HOLDOUT
   union all
   select 'current' as window_name,
          . as accuracy_at_0_5,
          mean(P_SEPSIS_ONSET1>=0.5) as alert_rate
   from CASUSER.SEPSIS_SCORED_WINDOW;
quit;

/* 4. Champion vs challenger (only when a challenger score table
   exists — otherwise skipped) ----------------------------------------
   Scores are paired on the FULL comparison key: PATIENT_TOKEN plus
   WINDOW_ID (the same patient can contribute multiple scoring
   windows). A PATIENT_TOKEN-only join would fan out into a
   cross-product and inflate n_paired / corrupt mean_abs_score_delta.
   WINDOW_ID is part of the SEPSIS_FEATURES contract (see
   sepsis_train.sas prerequisites); SEPSIS_HOLDOUT inherits it from
   the scored partition. The challenger table must carry P_CHALLENGER,
   PATIENT_TOKEN and WINDOW_ID. If WINDOW_ID is absent the join
   fails loudly — add the column upstream rather than relaxing the
   key (a token-only join silently corrupts the metric). */
%macro challenger_compare(challenger_table);
   proc sql;
      create table CASUSER.DRIFT_CHALLENGER as
      select avg(abs(c.P_CHALLENGER - h.P_SEPSIS_ONSET1))
              as mean_abs_score_delta,
             count(*) as n_paired
      from &challenger_table c
      inner join CASUSER.SEPSIS_HOLDOUT h
        on c.PATIENT_TOKEN = h.PATIENT_TOKEN
       and c.WINDOW_ID      = h.WINDOW_ID;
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
