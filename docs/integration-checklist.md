# Integration checklist

- **TODO(customer):** Provide the authorized Azure subscriptions and regions,
  production private DNS/VNet connectivity, provider registration, quotas,
  access reviews, and change-management approval.
- **TODO(customer):** Configure the ServiceNow test instance, separate scoped
  OAuth grants for read and write as needed, the unique correlation field,
  field values, assignment groups, ACLs, and closed-ticket journal protection.
- **TODO(customer):** Map the SQL server, database, table or supported
  read-only projection, stable IDs, row versions, and UTC timestamps. Choose
  the replica or on-premises gateway, not both. Confirm the trigger supports
  this object and can replay from a recorded watermark.
- **TODO(customer):** Confirm the alert mailbox still receives messages after
  the move to Application Insights, authorize the connector, and provide OEM,
  job, and error mapping for grouping and matching. Missing metadata fails
  closed to ungrouped/no duplicate retrieval.
- **TODO(customer):** Provision the shared review inbox and a dedicated
  Graph sender mailbox, and assign the reviewer security group.
- **TODO(customer):** Supply approved de-identified examples and a held-out
  label set. Approve retention, minimum per-metric evidence, grouping window,
  and success criteria. Confirm staffing for reviews and incident escalation.
- **TODO(customer):** Test all three opt-in live integrations, identity and
  network boundaries, actual trigger-to-decision latency, and the DR runbook
  in an approved test environment.
