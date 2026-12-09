# Security

ServiceNow remains authoritative. Local mocks are for synthetic data, not a
test environment for sensitive data. Azure starts in shadow mode. An assisted
write must use the approved decision and payload revision. Live corrections
cannot silently rewrite an already-created ticket. An uncertain outbound
effect is quarantined instead of blindly retried.

| Identity | Intended access |
|---|---|
| Logic Apps runtime principal | Approved source connectors and authenticated intake only |
| Intake API identity | Queue sender and raw blob contributor |
| Worker identity | Queue receiver, Cosmos decisions/groups, Search read, Foundry inference, Key Vault pins; outbound scopes only after approval |
| Sync identity | Read-only ServiceNow secret, Search index data contributor, optional approved embedding deployment |
| Reviewer identity | Cosmos decisions and approved output actions, gated by Easy Auth and Entra group |
| Jobs identity | Cosmos reconciliation and groups, customer-approved ServiceNow access |
| Release identity | OIDC federation; deployment, registry push and authorized Foundry/Search/Key Vault bootstrap operations |

Use narrowly scoped data roles and separate deployment identities per
environment. Verify the configured vault scope prevents unused access to
unrelated secrets. Restrict Graph to the dedicated mailbox using Exchange
application RBAC; granting unscoped `Mail.Send` can defeat the restriction.
Supply OAuth credentials through Key Vault and never in deploy overrides.

Raw email/CSR envelope data, model evidence, decision records and exports can
contain PII. Limit storage, business users, retention and administrative
access. Do not put PII into rule files or CI logs. The model never gets raw
attachments or sender metadata. Input delimiters, candidate allowlists,
schema validation, operational policy and a human queue reduce the impact of
prompt injection; they do not prove model output is safe. Keep diagnostic
content capture off and review telemetry for unintended PII. Serve raw content
as escaped text only; do not make blob references downloadable publicly.

For private environments, use a private release runner, private client DNS
and controlled outbound access. Validate Easy Auth ingress and ServiceNow
ACLs before granting production identities access.
