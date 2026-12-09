# Responsibility matrix

The accelerator covers roughly 80% of the reusable engineering. The remaining
integration effort varies with customer policies, connector setup and data.

| Work | Accelerator | Deployment team / customer |
|---|---|---|
| App and tests | Python core, local adapters and mocks, policy and harness | Validate real use cases and extend policy where approved |
| Azure | Profiles, identities, network and diagnostics definitions, CI templates | Own subscription, policy, approvals, deployments, quota, private runner and real monitoring |
| Source integration | Workflow and API patterns, canonical schema | Authorize connections and map mailbox and replica data |
| ServiceNow and Graph | Configurable mapping, API clients and guardrails | Approve identity and ACLs, verify fields and mail scope |
| Change and evaluation | Shadow runbook, replay and readiness gate | Own labels, sign-off, operating SLAs, incident response and ongoing review |
