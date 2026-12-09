# Cost estimate

Planning assumptions only, not a price quote: one US region, 2,000 alerts and
100 CSRs per day; 30% of that volume uses the primary model after deterministic
rules and grouping; 1,200 input and 250 output tokens per classified item; 5%
escalate. That yields about 19,000 primary and 950 escalation calls per month,
or about 23M primary input and 4.7M primary output tokens. Vector search is off.

| Dev cost driver | Indicative monthly planning allowance |
|---|---:|
| Standard Service Bus and Basic AI Search | $100 |
| Logic Apps Standard runtime and connector operations | $155 |
| Container Apps, jobs, and Basic registry | $45 |
| Serverless Cosmos, raw storage, and Key Vault | $25 |
| Monitoring ingestion and retention | $35 |
| Model inference | $65 |
| **Planning total** | **$425** |

These are budget allocations, not verified market rates. Use the
[Azure Pricing Calculator](https://azure.microsoft.com/pricing/calculator/)
with your region, agreement, SKU capacity, Log Analytics volume, and approved
model rates. TODO(customer): replace assumptions with measured volumes and
approve budgets. Production adds Premium Service Bus, ACR, Search replicas,
provisioned Cosmos, minimum replicas, and Private Link. Do not use the dev
estimate for production or a second region.
