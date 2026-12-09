# Foundry models and inference providers

The primary model handles routine classification. The optional escalation
model uses a separate deployment for low confidence,
possible P1, ambiguous duplicates, or explicit uncertainty. Both use the same
versioned instructions and contract. The model recommends actions; the local
policy controls actions. If the second model disagrees about a possible P1, send
the item to review.

| `LLM_MODE` | Inference | Deployment configuration |
| --- | --- | --- |
| `fake` | Local deterministic fixtures | Default for Compose and offline tests; not allowed in the Azure worker |
| `foundry` | GPT via Foundry Agent Service and OpenAI Responses | Default Azure profile; version-pinned agents and Key Vault pins |
| `claude` | Anthropic Messages API on Microsoft Foundry | Account endpoint and deployment aliases; no agent publication or pin secret |

Measure quality, end-to-end latency, escalation rate, and cost on the same
approved labeled set before changing providers. Model IDs and SKUs must be
available to the customer's subscription in their chosen region.

## Claude on Foundry

Start by benchmarking Azure-hosted `claude-sonnet-5-5` for triage and
`claude-opus-5-5` for escalation. For a lower-cost comparison, benchmark
`claude-haiku-5-5` for triage and Sonnet for escalation. These are candidates,
not required deployments or claims of equivalent quality.

1. Confirm the subscription's Marketplace eligibility and obtain explicit
   approval for the offer, hosting version, processing scope, and quota.
   Select version `2` (hosted on Azure) and a model that supports
   [JSON structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
   on Foundry. Use `GlobalStandard` only if global processing is approved.
   `DataZoneStandard` for eligible Claude models is the **US** data zone;
   do not infer an EU processing boundary from the Foundry resource region.
2. Deploy via the [deployment guide](deployment-guide.md#configure-claude-on-foundry)
   or create the deployments on the accelerator's Foundry account in the
   [Foundry portal](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-claude).
   Use distinct aliases, for example `csr-sonnet` and `csr-opus`.
3. Give the worker and authorized smoke-test identity **Cognitive Services User**
   on the Foundry **account**. Use managed identity in Azure and authorized
   Entra credentials for local verification. Configure the worker (or the
   live test's process environment) with:

   ```dotenv
   RUN_MODE=shadow
   LLM_MODE=claude
   CLAUDE_BASE_URL=https://<foundry-account>.services.ai.azure.com/anthropic
   TRIAGE_MODEL_DEPLOYMENT=csr-sonnet
   ESCALATION_MODEL_DEPLOYMENT=csr-opus
   ENABLE_ESCALATION_MODEL=true
   ```

   The endpoint is **not** the project URL. The `model` field sent to Claude is
   the deployment alias, not necessarily the catalog model ID. Set
   `ENABLE_ESCALATION_MODEL=false` to use one deployment. OpenAI reasoning
   effort settings do not apply to Claude.
4. Run the [live inference test](deployment-guide.md#opt-in-verification)
   against each configured deployment before admitting customer data. Measure
   cold and warm latency against `MODEL_BUDGET_SECONDS` (20 seconds by
   default, shared by both stages and the validation retry).

Claude uses the same checked-in instructions, examples, and triage result
contract as GPT. It records the deployment alias, the instruction hash, and
token counts; there is no agent version. Invalid triage JSON or an unsupplied
duplicate ticket gets one retry per stage. Provider errors, incomplete replies,
and exhausted retries route to review under the existing policy. The
dashboard's configured cost per token is an estimate, not a provider bill.

## Publishing GPT agents

The default GPT deployment **names** are `gpt-6-luna` and `gpt-6.1-sol`.
Choose compatible GPT models that support strict structured output and the
configured reasoning efforts.

Run the following from the repository root in an authorized environment. The
worker identity is different from the identity that publishes agent versions.
Give the publisher agent-management and Key Vault secret-write rights. Give the
worker permission to invoke the agent and read the named pin secret only.

1. Use the [settings template](../config/app_settings.template.env) to configure
   the Foundry project endpoint, deployment names, expected SKU, and Key Vault.
2. `uv run --no-sync python scripts/create_agent.py` computes the release hashes
   locally. It does not connect to Azure or publish anything.
3. `uv run --no-sync python scripts/create_agent.py --preflight` verifies that
   the named deployments exist in the target project and use the expected SKU.
   Check customer quota and residency separately before provisioning deployments.
4. `uv run --no-sync python scripts/create_agent.py --apply` creates or reuses
   immutable agent versions and stores the exact names, IDs, and versions in
   one Key Vault secret. Serialize publishing runs for each environment.
5. Restart the worker when updating the pin secret; it only reads pins on
   startup. Start in shadow and verify with approved synthetic inputs before
   sending customer data. Live model invocation is not yet verified.

Both adapters skip sender addresses, attachment references, and raw blob
locations. It bounds subject/body evidence and treats ticket excerpts as
untrusted as well. This does not make the evidence anonymous; get approval for
its processing and retention. The GPT adapter requests no Responses storage.
Do not infer identical data handling for Claude from that GPT setting; review
the [Foundry partner model terms](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-from-partners)
for the selected offering. Both adapters record inference metadata, not prompts
or completions, on spans. Keep SDK content tracing disabled.
