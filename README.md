# EQS Smart CSR Triage Accelerator — Claude Edition

> **Handoff disclaimer:** This is a reference implementation for controlled
> evaluation, not a supported product, production approval, or a warranty.
> No live Azure deployment or customer integration has been validated as part
> of this handoff. **Start in shadow mode.** Do not enable ServiceNow writes or
> email until the customer has approved security, data handling, operational
> readiness, and evaluation results. The adopter owns deployment and operation.

Enable Anthropic Messages inference on Microsoft Foundry with
[`LLM_MODE=claude`](docs/deployment-guide.md#configure-claude-on-foundry).
GPT and the local fixture mode remain available.

## 1. Purpose and scope

Triage alert-mailbox events and EQS customer service requests (CSRs). The
accelerator classifies each case, checks for an existing incident, and records
a proposed action with supporting evidence. **ServiceNow remains the system
of record.** Fraud handling, root-cause diagnosis, automated code changes, and
Power BI reporting are outside scope.

## 2. What is included

- Logic Apps Standard workflow templates, authenticated intake, raw envelope
  archive, session-aware worker, and per-item audit and replay.
- Deterministic triage rules, Claude Messages or GPT inference on Microsoft
  Foundry, AI Search duplicate retrieval, and guarded ServiceNow and Graph
  integrations.
- One Entra-protected app with Reviewer App and Operations Console views,
  redacted exports, reconciliation, and manual promotion dispositions.
- Bicep profiles, GitHub Actions and Azure Pipelines templates, isolated local
  development, synthetic fixtures, and operational runbooks.

See the [handoff summary](docs/handoff-summary.md) for what was verified and
what still requires customer input or an Azure environment.

## 3. Architecture and data flow

```mermaid
flowchart LR
    Sources["Alert mailbox / EQS CSR replica"] --> Logic["Logic Apps Standard"]
    Logic --> Intake["Authenticated intake API"]
    Intake --> Raw["Blob: raw envelope"]
    Intake --> Bus["Service Bus: triage-items, sessions"]
    Bus --> Worker["Python worker / Container Apps"]
    SN["ServiceNow"] --> Sync["Read-only sync job"] --> Search["AI Search incident index"]
    Search --> Worker
    Worker --> Foundry["Foundry: Claude Messages or GPT agents"]
    Worker --> Cosmos["Cosmos DB: decisions, groups, feedback, audit, metrics"]
    Worker -->|"Live or approved assisted"| SN
    Worker -->|"Authorized assisted or live only"| Mail["Shared review mailbox"]
    Cosmos --> UI["Reviewer App / Operations Console"]
    SN --> Reconcile["Nightly reconciliation"] --> Cosmos
```

The worker commits a decision before settling the delivery and uses a stable
fingerprint for burst grouping. The [architecture guide](docs/architecture.md)
describes the trust boundaries, processing flow, and persistence model.

## 4. Repository map

| Path | Use |
|---|---|
| [src/triage](src/triage), [src/integrations](src/integrations) | Core decision logic and external adapters |
| [src/reviewer_app](src/reviewer_app), [src/jobs](src/jobs) | Both app views; intake, sync, reconciliation, and group flush |
| [config](config), [schemas](schemas), [prompts](prompts) | Configuration templates, contracts, and agent instructions |
| [infra](infra), [workflows](workflows), [azure.yaml](azure.yaml) | Bicep, Logic Apps Standard, and `azd` foundation entry point |
| [tests](tests), [eval](eval), [data](data) | Tests, replay, and synthetic samples only |
| [scripts](scripts), [docs](docs) | Setup, release validation, backfill, and runbooks |

## 5. Prerequisites and customer inputs

- **Local:** Python 3.12 and Git; Docker with Compose v2 for the local stack.
  Windows automation wrappers use PowerShell 7.
- **Azure:** An approved subscription and resource groups, allowed regions,
  Azure CLI and Azure Developer CLI, provider registrations and quota.
  Production release requires a private Linux runner with Docker, PowerShell,
  Azure CLI, and private DNS and egress access.
- **Identity:** Approved workload identities, release federation, intake and
  reviewer app registrations, and three distinct reviewer/console group IDs.
- **Integrations:** Approved mailbox and SQL sources, a test ServiceNow
  instance and read-only OAuth access, and an approved model/SKU/version list.

Use the [integration checklist](docs/integration-checklist.md) and resolve the
`TODO(customer)` entries in the [handoff summary](docs/handoff-summary.md).

## 6. Local quick start

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe tasks.py setup
.\.venv\Scripts\python.exe tasks.py lint
.\.venv\Scripts\python.exe tasks.py test
.\.venv\Scripts\python.exe tasks.py replay
```

On Linux/macOS, substitute `python3.12 -m venv .venv` and `.venv/bin/python`.

```console
docker compose up --wait --build
docker compose exec -T worker python scripts/seed_sample.py
```

Open `http://127.0.0.1:8000/review` or `http://127.0.0.1:8000/console`; the
intake API is on loopback port `8001`. The stack seeds synthetic decisions,
defaults to `RUN_MODE=shadow` and `LLM_MODE=fake`, and mocks the cloud
integrations. Use `docker compose down` to stop without deleting local state.
On Linux or Codespaces, `bash scripts/verify-compose.sh` runs the containerized
smoke test and replay in an isolated Compose project. Never feed real customer
data to the local stack.

## 7. Configuration, secrets, and data

Start with the [app settings template](config/app_settings.template.env),
[ServiceNow mapping](config/servicenow_mapping.yaml), and
[success criteria](config/success_criteria.yaml). Keep environment values in
approved deployment settings, not in this repository. Do not commit credentials,
tenant or subscription IDs, instance URLs, deployment output, exports, or
customer payloads. Use Azure Key Vault for ServiceNow OAuth credentials and the
reviewer authentication secret. Prefer managed identity and least privilege.

Before customer testing, agree on retention for decision records, the raw
archive, audit, and metrics. Validate private access and ensure only authorized
admins can read raw content. See the [security guide](docs/security.md).

## 8. Azure deployment, step by step

1. **Approve the target.** Choose the `dev` or `prod` profile, existing
   resource group, and supported region. Review the private networking,
   [PSRule exceptions](docs/handoff-summary.md#psrule-exceptions), and costs.
   Verify model availability and capacity. The production profile is a
   starting point, not a production safety certification.
2. **Prepare the release principal and runner.** Sign in to Azure CLI and
   `azd` using authorized identities. Grant scoped deployment and data-plane
   access. Prepare a local JSON file of approved Foundry deployments
   (`deployment`, `name`, `version`, `sku`, and numeric `capacity`). Verify
   the aliases and SKU against the runtime settings; see
   [model selection](docs/model-selection.md). For Claude, follow the
   [Claude configuration and Marketplace approval steps](docs/deployment-guide.md#configure-claude-on-foundry).
3. **Run the preview.** Substitute approved values in the PowerShell example.
   The command is read-only against Azure without `--apply`. On Linux,
   the equivalent is [validate_deployment.sh](scripts/validate_deployment.sh).

   ```powershell
   .\scripts\validate_deployment.ps1 `
     --subscription '<approved-subscription-guid>' `
     --resource-group '<existing-approved-resource-group>' `
     --profile dev `
     --models '<local-approved-models-file>' `
     --what-if-report 'reports\deployment-what-if.json'
   ```

4. **Create and verify the foundation.** After approval, use the same
   validator with `--apply` to run `azd provision` and post-provision checks.
   It also runs the opt-in Azure live tests. The Search index and (GPT only) agent pins
   must already exist, or use `--bootstrap` if the bootstrap changes are
   approved. Make the scoped ServiceNow secret available in the target vault
   and supply the ServiceNow read-only process settings for the live test.
   See the [ordered validation procedure](docs/deployment-guide.md#ordered-deployment-validator)
   for the two-pass requirements and reports.
5. **Preview and release the workload.** Configure the protected environment
   in section 9. On `main`, run **Deploy in shadow mode** with `apply=false`
   and inspect the preview. After approval, run with `apply=true`. The
   release script provisions resources incrementally, pushes a commit-tagged
   image, bootstraps the index and any GPT agent pins, runs a populated workload
   preview, and releases a shadow revision. The foundation wrapper alone
   does not release the app image.
6. **Enable approved intake and verify shadow operation.** Configure and test
   connectors, assign Entra groups, exercise end-to-end intake with a
   synthetic payload, and inspect decisions, audit events, and reconciliation.
   Confirm zero ServiceNow writes and zero review emails before admitting
   approved evaluation data.

Use the [deployment guide](docs/deployment-guide.md) for exact commands,
required roles, connector settings, and production runner restrictions.

## 9. GitHub Actions and Azure Pipelines

Set up protected GitHub environments named `dev` and `prod`. Restrict
production to `main`, require approval, and register the `csr-private` label
on the private production runner. Use separate federated Entra principals for
each environment. The [GitHub deploy workflow](.github/workflows/deploy.yml)
reads these **environment variables** from GitHub Actions configuration:

| Variable | What to set |
|---|---|
| `AZURE_CLIENT_ID` | Federated release principal's application/client ID |
| `AZURE_TENANT_ID` | Approved Entra tenant ID |
| `AZURE_SUBSCRIPTION_ID` | Approved target subscription ID |
| `AZURE_RESOURCE_GROUP` | Existing target resource group |
| `CSR_OVERRIDES_JSON` | Non-secret Bicep overrides: approved model deployments, reviewer group IDs and configuration, and optionally intake and monitoring settings |
| `CSR_WORKFLOW_HOST` | Optional name of a preconfigured Logic Apps Standard host in the target resource group |

For an apply run, the release script requires the reviewer client and three
group IDs, `reviewerSecretUri` (a Key Vault secret URI, not a secret value),
and the approved ServiceNow origin and client ID. Use `intakeApiClientId`
and `workflowPrincipalId` when enabling the intake app. Set `modelDeployments`
unless approved compatible deployments are already present.

**No GitHub Actions secret is required by the supplied deploy workflow.**
`azure/login` uses OIDC; do not create an Azure client secret for it. Keep
runtime secrets in Key Vault. For [Azure Pipelines](azure-pipelines.yml), use
the corresponding protected `csr-dev`/`csr-prod` environments, workload
identity service connections, and environment-specific variables.

## 10. Verification and CI gates

Run Ruff, strict mypy, schema export verification, the complete offline test
suite, and the 20-case replay. Policy branch coverage must be 100%; `triage`
must achieve at least 90%, and the repository and other packages at least 80%,
with no regression against the [coverage baseline](config/coverage_baseline.json).

The [CI workflow](.github/workflows/ci.yml) includes Python checks, a Compose
smoke-and-replay job, a devcontainer job, and Bicep and PSRule validation.
[Mutation checks](.github/workflows/mutation.yml) run weekly or manually.
The local handoff checks passed 257 tests (three live tests skipped), and both
Bicep profiles had zero unsuppressed PSRule findings. The native shadow replay
recorded no writes or emails. Hosted Compose and the three Azure live checks
are separate verification gates, not implied by the local results.

## 11. Source and integration setup

- **Logic Apps:** Authorize the shared mailbox connection and one SQL source.
  Verify the row-version trigger, managed identity access, and the intake API's
  tenant, audience, and allowed principal. Start with
  [the workflow templates](workflows) and an approved test source.
- **ServiceNow and Search:** Use a read-only OAuth principal in shadow mode.
  Confirm field and state mapping, UTC timestamps, and deduplication semantics.
  Validate the Search index and its synchronization before reviewing duplicate
  recommendations. Do not provision production write permissions until approved.
- **Graph:** Use a dedicated approved sender with Exchange application scope
  restricted to the intended mailbox. Test scoped permissions separately; no
  Graph email is sent in shadow.

Follow the integration sections of the [deployment guide](docs/deployment-guide.md).

## 12. Reviewer App and Operations Console

| Role | Access |
|---|---|
| `REVIEWER_GROUP_ID` | Review queue, corrections, and Operations Console |
| `CONSOLE_VIEWER_GROUP_ID` | Read-only Operations Console |
| `CONSOLE_ADMIN_GROUP_ID` | Both views, raw-envelope access, and rule/example promotion disposition |

Role checks run server-side. The console records proposed actions,
reconciliation, bursts, and audit events. Approval of a rule/example candidate
does not edit rules or prompts. See the [console user guide](docs/console-user-guide.md)
for screenshots, CSV/Excel exports, and the retained-history index backfill.

## 13. Shadow, assisted, and live

- **Shadow:** Record what would have happened; no ServiceNow write or review
  email is dispatched. Old shadow records remain non-writable after a mode change.
- **Assisted:** For eligible decisions, an authorized reviewer can approve a
  write explicitly. Validate run-mode and effect controls first.
- **Live:** Eligible writes may execute per policy. Enable only under a
  separately approved change and with a tested rollback path.

Reconcile daily and verify actual outcomes. The default 14-day evidence gate is
advisory; it never switches modes. The [shadow-mode runbook](docs/shadow-mode-runbook.md)
describes acceptance evidence and approval.

## 14. Operations, rollback, and recovery

Monitor queue age and DLQ, ingestion and Search freshness, uncertain effects,
and false suppressions. Preserve canonical IDs when replaying resolved failures.
Never blindly retry claimed or uncertain writes; reconcile with ServiceNow
journals or Graph sent items first. Pause intake and return components to
shadow if effects are unexpected. Verify alert delivery and restore/rollback
before promotion. See the [operations runbook](docs/operations-runbook.md) and
[disaster recovery runbook](docs/dr-failover-runbook.md).

## 15. Cost, limitations, and ownership

Costs depend on volume, model, quota, retention, region, replication, and
private networking. The [cost estimate](docs/cost-estimate.md) is a planning
example, not a quote. The [responsibility matrix](docs/responsibility-matrix.md)
separates reusable engineering from customer and operator responsibilities.

Connector fidelity, production performance, model accuracy, exact effect
semantics across systems, and security boundaries require customer validation.
The [handoff summary](docs/handoff-summary.md) is the authoritative checklist
for what is still outstanding.

## 16. License and usage

No open-source license is included. This README does not grant a license to
use or redistribute the accelerator. Obtain the repository owner's written
authorization for any use, modification, deployment, or distribution beyond
permissions already granted to you. Keep the repository private unless the
rights holder expressly authorizes a different distribution. Third-party
dependencies remain subject to their own license terms.
