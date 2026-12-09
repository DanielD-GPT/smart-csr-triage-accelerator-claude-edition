# Operations runbook

## Intake, queues, and external effects

Track the stable intake item ID across the Logic Apps action, raw archive,
Service Bus message, worker decision, and ServiceNow create correlation. A
ServiceNow work note uses the existing ticket; don't assume an incident
update means that a note was accepted. Check polling history before blaming
the triage worker for an intake outage.

1. If DLQ depth is nonzero, inspect the dead-letter reason and the first
   failing stage without logging bodies. Quarantine schema-invalid traffic.
2. Resolve and verify the underlying dependency error before replay. Preserve
   canonical ID, UTC date, and session ID when redriving, and check queue
   duplicate detection. Record a replay decision and broker evidence.
3. If an effect is `claimed` or `uncertain`, reconcile the exact action
   against ServiceNow or Graph before allowing manual intervention. Do not
   resubmit a blind retry. Confirm a failed delivery cannot still complete
   before clearing any claim.
4. Pause intake and stop effect-enabled jobs if there is an unexpected write,
   sharp false-suppression increase, or possible abuse. Restore shadow mode
   and validate the run mode across every component before reopening intake.

## Controlled changes

Review rule, threshold, version pin or mapping changes in a PR. Run replay and
the required approval gates. Publish immutable model versions and restart the
worker after replacing a Key Vault pin secret. If necessary restore the
previous pin and app image while staying in shadow. During busy periods, track
queue age, throttling, Search/SN sync freshness, retry rates, eval sample sizes,
token counts, and cost by deployment. Do not loosen a suppression threshold
solely to reduce cost.
