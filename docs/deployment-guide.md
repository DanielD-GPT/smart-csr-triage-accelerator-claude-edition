# Deployment guide

## Infrastructure and provider validation

The default `dev` parameters prioritize POC cost. The `prod` profile uses
zone-redundant Premium Service Bus and Container Apps, zone-redundant Cosmos
with continuous backup, three Search replicas, private service endpoints and
DNS, a purge-protected vault, and a delete lock. App instances use at least two
replicas in production. Zone support, quota, private DNS, egress, regional
model availability, and compatibility with customer Azure Policy all require
validation in the target Azure environment.

Run local template and policy checks before attempting either profile:

```powershell
.\scripts\verify-infra.ps1 -Policy   # Requires PSRule.Rules.Azure
```

The script compiles and lints both profiles and writes separate PSRule reports
under `reports/infra`. Unsuppressed failures fail CI. Review the
[suppression inventory](handoff-summary.md#psrule-exceptions) before release.
Production Container Apps ingress uses the environment's internal load
balancer and private DNS; dependent data services use Private Link. Verify
resolution and HTTPS from the private runner, and confirm the configured NAT
egress and NSGs fit your security policy. An old external Container Apps
environment cannot be converted in place: plan a replacement and use the
DR runbook. Do not remove resource locks to force an in-place conversion.

In the customer-approved subscription, create the target resource group
through the customer's normal process, then run both read-only previews.
Supply non-default parameters for the workload pass as well as the foundation
pass; otherwise the optional apps and model deployments are not evaluated.

```powershell
az deployment group what-if --subscription "<approved-subscription>" --resource-group "<dev-rg>" --parameters infra\main.dev.bicepparam
az deployment group what-if --subscription "<approved-subscription>" --resource-group "<prod-rg>" --parameters infra\main.prod.bicepparam
```

`azd provision` (or `azd up` with no services configured) uses the foundation
wrapper. Set `CSR_PROFILE=prod` in the azd environment for a prod foundation.
The image, app registrations, and model parameters are deliberately not
guessed. Deploy workloads in a second pass after the image and, for GPT, the
agent pins exist.

### Configure Claude on Foundry

Both profiles support `inference.mode=claude`. To use the release pipeline,
include `inference` in `CSR_OVERRIDES_JSON` (empty `escalationDeployment` means
primary only):

```json
{
  "inference": {
    "mode": "claude",
    "triageDeployment": "csr-sonnet",
    "escalationDeployment": "csr-opus"
  }
}
```

Use the same aliases in `modelDeployments` if deploying the models via Bicep:

```json
[
  {"deployment":"csr-sonnet","format":"Anthropic","name":"claude-sonnet-5-5","version":"2","sku":"GlobalStandard","capacity":1},
  {"deployment":"csr-opus","format":"Anthropic","name":"claude-opus-5-5","version":"2","sku":"GlobalStandard","capacity":1}
]
```

Confirm capacity, region, SKU, and the processing boundary; the values above
are examples, not deployment recommendations for every subscription. The
Claude model resource uses the preview deployment API documented in
[Microsoft's Claude IaC guide](https://learn.microsoft.com/en-us/azure/developer/ai/how-to/deploy-claude-foundry).
Verify it in the customer's subscription and confirm the required network
path, including private DNS for prod, before enabling intake.
**`TODO(customer)`:** Before any model provisioning, an authorized owner
must approve Anthropic Marketplace terms and supply the real
`claudeProviderData` fields `organizationName`, `countryCode` (two-letter
uppercase code) and `industry` (an approved lowercase value). Applying the
template can accept Marketplace terms. Keep attestation and preview output
in approved deployment tooling, not Git. Alternatively, have the owner
deploy approved aliases on the same Foundry account in the portal, then
configure `inference` without including those aliases in `modelDeployments`.
Bicep configures the worker account endpoint and inference role either way.
No GPT agent pins are published for Claude.

For the ordered validator below, put the model array in the approved
`--models` file and the Marketplace attestation object in a separate
`--claude-provider-data '<local-approved-attestation.json>'` file. Set the
process variables `LLM_MODE=claude`, `TRIAGE_MODEL_DEPLOYMENT`,
`ESCALATION_MODEL_DEPLOYMENT` (or `ENABLE_ESCALATION_MODEL=false`), and
`FOUNDRY_DEPLOYMENT_SKU` to match the approved model entries. The validator
uses the provisioned `CLAUDE_BASE_URL` output. For portal deployments you
aren't provisioning through this script, use the [live pytest check](#opt-in-verification)
directly. The caller needs **Cognitive Services User** on the Foundry account.

### Ordered deployment validator

Use an approved test resource group, Cloud Shell or a workstation with Azure
CLI and `azd`, and the repository's isolated Python 3.12 environment. Sign in
to both CLIs with authorized principals. For prod, use a runner that can
reach private Key Vault, Foundry, and Search endpoints. First prepare a JSON
array of approved model deployments. Each entry has `deployment`, `name`,
`version`, `sku`, and integer `capacity`, matching `modelDeployments` in the
Bicep template. Entries default to `format: OpenAI`; specify `format: Anthropic`
for Claude. Deployment aliases and SKUs must match the Foundry settings
in the process; the selected model versions must exist in the regional
catalog. Catalog presence is not a quota or capacity guarantee.

```bash
bash scripts/validate_deployment.sh \
  --subscription '<approved-subscription-guid>' \
  --resource-group '<existing-approved-rg>' --profile dev \
  --models '<path-to-approved-models.json>'
```

```powershell
.\scripts\validate_deployment.ps1 `
  --subscription '<approved-subscription-guid>' `
  --resource-group '<existing-approved-rg>' --profile dev `
  --models '<path-to-approved-models.json>'
```

By default this runs the model and region preflight and `az deployment group
what-if` only. Review the preview before rerunning with `--apply`. To show a
reviewable copy of the proposed resource changes, add `--what-if-report
reports/deployment-what-if.json` to the preview command. Treat these raw
provider results as deployment metadata; do not commit them. For prod, pass
approved `--secondary-region`, `--log-replica-region`, and
`--registry-replica-region` as applicable. `--location` overrides the resource
group's location for the resources; `azd` keeps the resource group's location.

`--apply` creates a uniquely named local `azd` environment and provisions the
foundation. It checks the resulting deployment and, for GPT, the Foundry project
deployments, then runs the three live pytest cases independently; skips are
failures, not passes. Set `SERVICENOW_MODE=live`, `SERVICENOW_URL`, and
`SERVICENOW_CLIENT_ID` in the process, and install the read-only OAuth secret
in the target vault. The operator needs rights to read the secrets and query
the data planes. The index and (GPT only) the published Foundry pin secret must
already exist, or add `--bootstrap` to create/update the index and publish any
required pins after provisioning. Grant the relevant data-plane roles first, and confirm
the Search schema and version changes are approved. No ServiceNow incident
changes or customer emails are sent by the validator.

The JSON report defaults to `reports/deployment-validation.json` (`--report`
overrides the destination); it records `PASS`, `FAIL`, or `PREVIEW ONLY` and
each step's result. Provider checks return nonzero on failure. The foundation
validator does not release a workload image or replace the separate
populated workload what-if, connector validation, and deployment gates.

## Release pipeline

Create protected `dev`/`prod` GitHub environments or `csr-dev`/`csr-prod`
Azure Pipelines environments. Require a human approver and constrain the
production environment to `main`. Create federated credentials per
environment; never share a deploy principal between dev and prod. Use a
private Linux runner for prod with private DNS, Docker, PowerShell and Azure
CLI. Register `csr-private` as the runner label or Azure Pipelines pool.

Set `AZURE_RESOURCE_GROUP` and `CSR_OVERRIDES_JSON` (non-secret ARM
values; see `infra/main.bicep`). Developer defaults assume configured GPT model
deployment names and Global Standard. Set the `inference` deployment aliases
for any custom values. In GitHub also set `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`; in Azure Pipelines configure the
matching `csr-<profile>-oidc` workload identity service connection.
`CSR_WORKFLOW_HOST` is optional and must be a preconfigured Standard workflow
host in the target resource group. Keep connectors disabled until verified.

GitHub workflow dispatch defaults to preview. Its apply path (and the Azure
Pipelines gated release) builds the requested commit, pushes a SHA-tagged
image, bootstraps the index and (GPT only) agent versions, and deploys a shadow revision.
Do not grant shell or runner access to untrusted PRs. Review the what-if
output and resolve PSRule findings before approving release. This pipeline
has not been run with customer credentials.

## Standard Logic Apps

Use the optional `infra/workflow-host.bicep` module for an approved Workflow
Service Plan, dedicated runtime storage, Azure Files share, and network. Do
not use the keyless raw intake storage as workflow runtime storage. A standard
Azure Files content mount uses a dedicated storage connection from a
Key Vault reference, not a literal connection string in Bicep or app settings.
For prod, attach the delegated runtime subnet, route content over the VNet,
and configure private endpoints and DNS for storage and the app/SCM endpoint
before deploying the ZIP from a private runner.

1. In `workflows/`, authorize a managed Office 365 connection for the shared
   mailbox and a SQL connection for the managed identity (Azure SQL) or the
   approved on-premises data gateway. Assign the system identity access to
   each API connection; select only one SQL feed. Grant only the approved
   read permissions using `infra/sql-reader.sql` as a starting point.
2. Set `MAIL_MANAGED_API_ID`, `MAIL_CONNECTION_ID`, `MAIL_CONNECTION_RUNTIME_URL`,
   `ALERT_MAILBOX_ADDRESS`, `SQL_MANAGED_API_ID`, `SQL_CONNECTION_ID`,
   `SQL_CONNECTION_RUNTIME_URL`, `CSR_SQL_SERVER`, `CSR_SQL_DATABASE`, and
   `CSR_SQL_TABLE`. Configure `CSR_ID_COLUMN`, `CSR_VERSION_COLUMN`,
   `CSR_UTC_COLUMN`, `CSR_SUBJECT_COLUMN`, `CSR_BODY_COLUMN`, `CSR_OEM_COLUMN`,
   and `CSR_JOB_COLUMN`. The SQL object must support the connector's
   row-version trigger. Use `MAIL_POLL_MINUTES=1` and `CSR_POLL_MINUTES=1`
   where supported; actual source-to-decision latency includes polling.
3. Set `INTAKE_URL` from the workload deployment and `INTAKE_AUDIENCE` to
   the registered intake API audience. Pass the workflow's system-assigned
   principal object ID into the app deployment. The API denies other callers.
4. Package the contents of `workflows/` (not the enclosing directory) and
   deploy via authorized ZIP deployment. Test one synthetic message and one
   SQL row update. Verify connector output field names, polling cadence,
   replay IDs, raw blob persistence, and one decision per intended revision.
   The workflow archives the received body and normalized source envelope;
   attachments and complete original MIME are not ingested.

## Set up the duplicate incident index

1. Configure [settings](../config/app_settings.template.env). Use a read-only
   ServiceNow application/OAuth principal for sync, with Table API access to the
   selected columns. Confirm timestamps are returned in UTC and OEM/job values
   are the same labels produced by intake, not display values or reference IDs.
2. With the Search Service Contributor identity, run
   `uv run --no-sync python scripts/create_search_index.py --apply`. The same
   command without `--apply` previews the schema locally.
3. Use a Search Index Data Contributor identity and run
   `uv run --no-sync python -m jobs.servicenow_sync`. Confirm open, closed and
   unknown state mapping. A failed page or batch makes the job exit nonzero.
4. Give the worker Search Index Data Reader. Keep vector search disabled until
   the `text-embedding-3-large` deployment, data handling, and cost are approved.
   The job scans an overlapping configured time window and upserts whole
   records. Serialize sync jobs. Use a new index name when changing the schema.

## Opt-in verification

Run on an authorized workstation or runner with network access to the endpoints,
Azure CLI credentials or the appropriate managed identity, and only approved
test data. Normal CI skips these tests. Set environment variables in the
process, not only in `.env`, for the opt-in below.

| Test | Required process variables in addition to `RUN_LIVE_TESTS=1` | Verifies |
|---|---|---|
| `test_foundry_live` (GPT) | `FOUNDRY_PROJECT_ENDPOINT`, `KEY_VAULT_URL`; configure pins and model settings per [model selection](model-selection.md) | Version-pinned GPT invocation and schema validation with a synthetic alert; may incur inference charges |
| `test_foundry_live` (Claude) | `LLM_MODE=claude`, `CLAUDE_BASE_URL`, `TRIAGE_MODEL_DEPLOYMENT`, and `ESCALATION_MODEL_DEPLOYMENT` if enabled | One Messages API call with a synthetic alert for each enabled Claude deployment, with strict triage result validation; may incur inference charges |
| `test_search_live` | `SEARCH_ENDPOINT`, `SEARCH_INDEX` | Index exists; Search data-plane permission and filter contract; no documents are written |
| `test_servicenow_live` | `SERVICENOW_MODE=live`, `SERVICENOW_URL`, `SERVICENOW_CLIENT_ID`, `KEY_VAULT_URL` | OAuth and a bounded Table API incident list read; no tickets are written |

```powershell
$env:RUN_LIVE_TESTS = '1'
.\.venv\Scripts\python.exe -m pytest -m live --no-cov -rs
Remove-Item Env:\RUN_LIVE_TESTS
```

`--no-cov` applies to this isolated opt-in subset only. The full offline suite
enforces the coverage gate. Do not use the test to authorize switching modes.
To check only the configured model provider, select
`tests/test_live.py::test_foundry_live` with the same flags and environment.

## Write and email integrations

Set the ServiceNow mapping and validate it with `python scripts/validate_mapping.py`.
Add `--live` only from an approved runner with access to the customer's
`sys_choice` table. Confirm assignment group IDs, dependent choice values,
the urgency/impact matrix and the expected incident ACLs with the instance
owner. Use a unique ServiceNow correlation field and configure an instance-side
rule to reject journal inserts on closed tickets; the worker's precheck cannot
close the race between the read and PATCH.

For review email, grant the application Microsoft Graph `Mail.Send` scoped to
one dedicated sender mailbox via Exchange Online RBAC for Applications (or the
organization's approved legacy application access policy). Independently
confirm it cannot send mail from any other mailbox. Set the shared review
inbox and the Entra-protected app origin. Emails link to the evidence instead
of transmitting intake text.

Never automatically retry a claimed or uncertain write/mail. Inspect the
record, the ServiceNow correlation field or journal, and mailbox sent items
before an operator resolves the state. Run `python -m jobs.flush_groups`
periodically to flush mature groups after a late-arrival grace period.

## Reviewer identity

Register a single-tenant Entra web app with the Container Apps callback
`https://<reviewer-host>/.auth/login/aad/callback` and require platform Easy
Auth on the reviewer. Configure the tenant-specific issuer and expected client
audience. Enable group claims and restrict application assignment to the three distinct
security groups in the [console user guide](console-user-guide.md#setup-and-retained-history). The reviewer denies missing or overage group claims;
for large memberships use the groups assigned to the app. Never expose the
reviewer container port directly or forward untrusted identity headers via
another ingress. Validate that only Azure's authentication layer can inject
the principal header. The local mock identity is not for deployment.
