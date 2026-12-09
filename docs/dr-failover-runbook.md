# Disaster recovery and failover

The production profile protects against supported single-zone failures. It does
not, by itself, fail the application over to another region. ServiceNow remains
the system of record. A regional failover requires a pre-approved standby
environment, quotas and model deployments, private DNS, partner ingress, and
access to the source systems from that region.

- **TODO(customer):** Set and test RPO/RTO, choose the secondary region,
  designate failover owners, and document who may approve effect resumption.
- **Before an outage:** Enable and test Cosmos continuous restore. If a
  secondary region is configured, exercise the Cosmos failover separately.
  Export deployment configuration and immutable image references, document agent
  versions and model substitutions, and test rebuilding Search from ServiceNow.
  Keep an independently retained intake archive and source checkpoints if
  regional recovery cannot tolerate primary-region raw blob loss. ZRS is
  zone-level redundancy, not a backup.
- **Declare and isolate:** Pause intake and scheduled jobs. Disable automated
  output by stopping effect-enabled workers and switching the standby to
  `shadow`. Do not run both sites in a write-enabled mode. Capture broker depth,
  settled IDs, the last SQL watermark, and any uncertain external writes.
- **Recover:** Restore Cosmos to a new account if required, grant data roles,
  and verify endpoints and DNS from the private runner. Rebuild Search,
  provision and pin approved agents, and test with synthetic traffic. Service
  Bus geo-disaster recovery that replicates metadata does not recover the
  queued messages. Use a configured supported data-replication feature or
  explicitly replay retained source events with original IDs and timestamps.
- **Reconcile:** Compare pending/claimed effects against ServiceNow correlation
  fields, journals, and sent items. Do not copy or reset ambiguous writes as
  pending. Replay in shadow first and review differences before considering
  assisted mode. Confirm the new queue, scopes and alerts before reopening intake.
- **Fail back:** Quiesce and reconcile again; switch routing only after smoke
  tests and human approval. Keep the standby and restore evidence until the
  retention window ends. Resource locks should be removed only under approved
  change control.
