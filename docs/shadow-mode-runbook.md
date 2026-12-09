# Shadow-mode runbook

1. Keep `RUN_MODE=shadow`. Observe ingestion, queue depth, decision mix, and
   DLQ. Review P1s, proposed suppressions, duplicate matches and uncertain inputs.
2. Run `python -m jobs.reconciliation` nightly. The nominal day is two UTC
   days ago, allowing a full 24-hour match window. Reconcile from a test
   ServiceNow instance before using approved production data. Similarity is
   evidence, not proof: confirm proposed duplicates against the journal and
   inspect potential false suppressions promptly. Missing evidence is not a pass.
3. Run `python eval/replay.py` for regression checks. Report output is under
   `reports/replay`. The synthetic fixture deliberately isolates policy and
   infrastructure behavior; it does not measure Foundry accuracy.
4. Export verified daily reports from approved labels to a secure directory,
   one `YYYY-MM-DD.json` per UTC day. Each report contains `validation_day`,
   `human_verified`, `false_suppressions`, and a `metrics` object keyed by metric
   name, with `{ "value": ..., "count": ... }` entries. Use authorized, audited
   reviewer sign-off; the boolean field is not a cryptographic signature.
5. Run `python scripts/check_go_live.py <report-directory>`. Hold shadow for the
   configured number of consecutive verified days. A green report only
   recommends approval for assisted mode. Confirm all approval, alerting,
   mapping and smoke-test steps before switching mode. Old shadow records
   cannot write to ServiceNow even after promotion.
