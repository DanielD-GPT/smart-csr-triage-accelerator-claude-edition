# Smart CSR accelerator handoff

**Status:** Local implementation verified; Azure deployment readiness not yet
established. No customer data was used, no resources were deployed, and no
live ServiceNow writes or email were sent. The deployment templates start in
shadow mode. Do not promote the application until the checks below are complete.

## What shipped

| Phase | Deliverable |
|---|---|
| 1–3 | Python 3.12 project and lockfiles, intake/output schemas, normalization and fingerprints, deterministic policy, version-pinned Foundry agents, fake classifier |
| 4 | OAuth Table API read sync, Azure AI Search index and scoped keyword/hybrid retrieval, ServiceNow mock, opt-in live tests |
| 5 | Session consumer, grouping and per-item audit, Cosmos state with optimistic concurrency, SQLite queue/state substitutes, invalid message quarantine and retry |
| 6 | ServiceNow creates and work notes, mapping check, guarded side effects, grouped note flush, Graph mailbox sender and local substitute |
| 7 | Entra group-gated reviewer, corrections with reasons and revision checks, CSV fallback, feedback export and manual promotion guide |
| 8 | Shadow reconciliation and false suppression signals, 20-case replay, report and confusion matrix, human-verified consecutive-day gate |
| 9 | Bicep dev/prod profiles, `azd` foundation, workflow host and JSON, intake API and archive, managed identities, diagnostics, alerts and workbook, cost and DR guidance |
| 10 | Docker and Compose, devcontainer and local tasks, OIDC GitHub and Azure Pipelines release templates, operating docs |
| 11 | Final safety regressions, local and infrastructure validation, this handoff |
| Console extension | One app with a P1-first reviewer queue and a read-only operations view; role-checked promotions and raw access, indexed decision pagination, audits, daily rollups, and CSV/Excel exports |
| Claude support | Opt-in, keyless Anthropic Messages API on Foundry; existing classification and escalation policy, account-scope worker access, and a synthetic live check for each configured model |

## Deployment-readiness checklist

| Check | Status | Evidence or next action |
|---|---|---|
| Python lint, types, schemas and offline tests | **Done** | 288 passed, 3 opt-in live tests skipped. Repository: 92.57% line and 82.64% branch coverage. Policy: 100% line and branch coverage. |
| Policy and normalization mutation tests | **Done** | Cosmic Ray killed 240 of 258 mutants (93.02%); no timeouts. CI runs mutations weekly or on demand. |
| Reviewer App and Operations Console | **Done** | Role, privacy, audit, exports and pagination verified offline; see [console user guide](console-user-guide.md) for views, screenshots and history backfill |
| Native end-to-end shadow replay | **Done** | HTTP smoke and all 20 replay cases passed across separate local services; the mock counted zero ServiceNow write requests and the worker/reviewer emitted no mail events |
| Bicep build and lint; PSRule for Azure 1.47.0 | **Done** | Both foundation profiles build and lint, with **0 unsuppressed findings each**; see exceptions below |
| Blocking infrastructure and Compose CI | **Done** | Both CI systems call shared scripts; Docker-in-Docker also has a devcontainer CI job |
| Hosted Compose and Codespaces execution | **Needs customer input** | Run the workflows in the destination repository or in Codespaces; there is no Docker runtime on the workstation used for this handoff |
| Ordered deployment validation wrappers | **Done** | Bash and PowerShell entry points; mocked sequencing, target binding, and skipped-live-test rejection verified |
| Region, quotas and replication | **Needs customer input** | Choose the subscription and regions, approve exact SKUs and models, and resolve or accept both prod regional exceptions |
| Claude Marketplace and model setup | **Needs customer input** | Approve the terms, hosting version, and processing scope; confirm aliases and quota. If provisioning Claude through Bicep, provide organization attestation. See [Claude deployment](deployment-guide.md#configure-claude-on-foundry). |
| Network, identity, integrations and approvals | **Needs customer input** | Approve private DNS and egress, runner access, the three Entra groups, OAuth, connector mappings, action groups and release approvers |
| Provider what-if and provisioning | **Needs Azure environment** | Run the validator in the approved dev and prod resource groups; also run a workload preview with the app parameters populated |
| Foundry, AI Search and ServiceNow live tests | **Needs Azure environment** | Run all three opt-in tests from the authorized runner and retain the JSON validation report; in Claude mode the Foundry test checks each configured deployment |
| Console history and production role verification | **Needs Azure environment** | Apply Cosmos indexes, backfill retained partitions, check Easy Auth roles and admin-only raw access, and publish verified dashboard evidence |
| Diagnostics, connectors, effect boundaries and DR | **Needs Azure environment** | Verify audit log delivery, queue scaling and settlement, private ingress, SQL and mailbox triggers, Graph mailbox scope, and restore/rollback |
| Shadow quality and promotion | **Needs customer input** | Supply approved labels, verify real latency and accuracy, and sign off on the 14-day evidence gate |

### PSRule exceptions

The policy gate evaluates the expanded foundation templates. Dev now uses
ZRS raw storage and seven-day continuous Cosmos backup. Prod has explicit
Key Vault and Service Bus audit categories, NSGs, explicit subnet egress,
and an internal Container Apps environment with private DNS. Static policy
checks do not prove provider deployment or log delivery.

With the worker and reviewer enabled in a synthetic workload preview,
PSRule also flags the one-replica dev workloads and the reviewer ingress
in both profiles (three findings in dev, one in prod). The findings are
identical for GPT and Claude. Review them in the workload-specific release
gate; the zero-findings results above apply to the foundation profiles.

The only exceptions are in [exceptions.Rule.yaml](../.ps-rule/exceptions.Rule.yaml).
Dev exceptions match resources tagged `environment=dev`; the two prod
exceptions match only their resource's Bicep-controlled `prod-pending`
replica tag. Providing an approved region removes that suppression from
the corresponding resource.

| Profile | Rule | Reason |
|---|---|---|
| Dev | `Azure.Log.Replication` | Single-region ingestion avoids duplicate workspace costs. |
| Dev | `Azure.KeyVault.Firewall` | Entra RBAC over public HTTPS avoids a private runner. |
| Dev | `Azure.Storage.Firewall` | Entra RBAC over public HTTPS avoids Private Link costs. |
| Dev | `Azure.Cosmos.AvailabilityZone` | Single-region serverless preserves the POC price point and broader region choice. |
| Dev | `Azure.Cosmos.PublicAccess` | Entra-only access avoids a private endpoint. |
| Dev | `Azure.Search.QuerySLA` | One Basic replica avoids paid query capacity. |
| Dev | `Azure.Search.IndexSLA` | One Basic replica avoids paid indexing capacity. |
| Dev | `Azure.ACR.GeoReplica` | Disposable test images do not require cross-region storage. |
| Dev | `Azure.ACR.MinSku` | Basic avoids Premium registry charges. |
| Dev | `Azure.ACR.ExportPolicy` | Disabling export requires private Premium ACR. |
| Dev | `Azure.AI.PublicAccess` | Entra-only access allows a low-cost public POC. |
| Dev | `Azure.AI.PrivateEndpoints` | The POC avoids private endpoint and runner costs. |
| Dev | `Azure.ContainerApp.AvailabilityZone` | The POC avoids the zonal VNet workload footprint. |
| Dev | `Azure.ContainerApp.PublicAccess` | Entra-protected HTTPS lets invited POC reviewers connect without a private runner. |
| Prod | `Azure.Log.Replication` | Customer must choose a supported paired workspace region and confirm diagnostic data residency. |
| Prod | `Azure.ACR.GeoReplica` | Customer must choose a replica region that meets residency, RTO, and budget. |

## Customer items marked in source

| File | Line(s) | Supply or confirm |
|---|---|---|
| [app_settings.template.env](../config/app_settings.template.env) | 5 | Alert grouping window |
| [app_settings.template.env](../config/app_settings.template.env) | 24, 27, 32, 37, 40, 45 | Claude account endpoint; deployment names and access, GPT reasoning effort, project and vault endpoints, identity, data-residency SKU |
| [app_settings.template.env](../config/app_settings.template.env) | 48 | Search endpoint and incident index |
| [app_settings.template.env](../config/app_settings.template.env) | 55, 59 | ServiceNow OAuth settings, fields, states and visibility |
| [app_settings.template.env](../config/app_settings.template.env) | 73 | Service Bus and Cosmos endpoints |
| [app_settings.template.env](../config/app_settings.template.env) | 80 | Dedicated sender and shared inbox; reviewer URL |
| [app_settings.template.env](../config/app_settings.template.env) | 84, 86, 88 | `REVIEWER_GROUP_ID`, `CONSOLE_VIEWER_GROUP_ID`, and `CONSOLE_ADMIN_GROUP_ID`; configure distinct Entra object IDs |
| [app_settings.template.env](../config/app_settings.template.env) | 92 | Approved input and output token prices per 1,000 tokens |
| [rules.yaml](../config/rules.yaml) | 3 | Approved severity, review and noise patterns |
| [servicenow_mapping.yaml](../config/servicenow_mapping.yaml) | 1 | Incident field and priority mapping |
| [success_criteria.yaml](../config/success_criteria.yaml) | 1, 14 | Thresholds, evidence sample sizes and alert p95 target |
| [triage_examples.md](../data/examples/triage_examples.md) | 3 | Approved de-identified examples and taxonomy |
| [main.bicep](../infra/main.bicep) | 41, 43, 45, 47, 53 | Cosmos, workspace and registry replica regions, permitted model versions, immutable image reference |
| [main.bicep](../infra/main.bicep) | 51 | Approved Anthropic Marketplace organization attestation, only for IaC model provisioning |
| [main.bicep](../infra/main.bicep) | 55, 58, 60 | Reviewer app registration and the three Entra group object IDs |
| [main.bicep](../infra/main.bicep) | 74, 77 | Intake app registration, workflow principal, vault reference |
| [main.bicep](../infra/main.bicep) | 79, 82 | ServiceNow origin and client ID, operations action groups |
| [exceptions.Rule.yaml](../.ps-rule/exceptions.Rule.yaml) | 27, 39 | Approve supported workspace and registry replication regions |
| [workflow-host.bicep](../infra/workflow-host.bicep) | 5, 7, 9, 11, 13 | Workflow Service Plan, runtime storage reference, file share, managed identity, private subnet |
| [sql-reader.sql](../infra/sql-reader.sql) | 1 | SQL identity and object names |
| [integration-checklist.md](integration-checklist.md) | 3, 6, 9, 13, 17, 19, 22 | Subscription/network, ServiceNow, SQL, mailbox, reviewer, historical labels, and external verification |
| [cost-estimate.md](cost-estimate.md) | 22 | Usage assumptions and budgets |
| [dr-failover-runbook.md](dr-failover-runbook.md) | 9 | Recovery objectives, secondary region and decision owners |

## Before deployment or promotion

1. Select the approved subscription, target regions, and private release
   runner. Run the Bash or PowerShell validator in preview mode using the
   [deployment guide](deployment-guide.md). Review provider what-if, PSRule
   exceptions, exact SKUs, regional zones, model capacity and network requirements
   before adding `--apply`. No target was selected implicitly.
2. Set up Entra identities, private DNS/egress, runtime connectors and ServiceNow
   ACLs. Verify the Azure scaler sees queue depth, publish the Search index and
   GPT agent versions (if used), and exercise queue settlement, Cosmos partition queries,
   diagnostic categories, workbook queries, and alert delivery.
3. Run Compose on a Docker host and verify both CI templates in the customer's
   repo. In an approved Azure shadow environment, run `test_foundry_live`,
   `test_search_live`, and `test_servicenow_live` as documented in the
   [deployment guide](deployment-guide.md). Also test the two managed
   connectors, Easy Auth, Graph mailbox scope, ServiceNow write mappings against
   a test instance, restore and rollback. Record trigger-to-decision latency.
4. Collect held-out metrics and verified shadow results. The automated match
   can flag likely false suppressions but cannot prove work-note application;
   verify this with the ServiceNow journal. The 14-day gate is advisory and
   never switches modes. Keep audit-grade evidence and get approval to promote.

## Implementation limits

- Local SQL is exercised as a synthetic connector envelope, not by running an
  Azure SQL engine or the on-premises gateway. The connector signature and
  polling behavior need a live authorization and synthetic source trial.
  Mail archiving captures the selected envelope and body, not MIME or attachment bytes.
- The original review remains in the decision record; new correction
  candidates and promotion dispositions also use `review_feedback`.
  Historical records require projection backfill for classification filters
  and non-date sorting. Operational charts do not substitute for verified
  evaluation labels. Live Cosmos queries and role boundaries need tenant testing.
- Journal note and email APIs do not expose a common exactly-once transaction
  with Cosmos. Claimed and uncertain effects need manual reconciliation.
  Late group arrivals after the flush grace window remain separately audited;
  they do not generate a second consolidated note automatically.
- The replay uses fixtures and keyword retrieval, not historical customer data
  or a live model. App Insights integration has been verified only locally;
  validate ingestion and diagnostics coverage for each applicable resource.
- `azd` provisions the foundation; the protected release pipeline promotes a
  SHA-tagged image and bootstraps the index and agents. It does not create
  the customer's Entra registrations, connection authorizations, or approvals.
