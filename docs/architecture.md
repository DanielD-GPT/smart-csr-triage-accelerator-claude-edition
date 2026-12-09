# Architecture

This design targets Azure Container Apps, but the local implementation requires
no Azure credentials. See the [README](../README.md) for what is implemented.

## Intake and search

Logic Apps Standard polls the alert mailbox and a read-only EQS view. The SQL
replica is preferred; a customer-managed on-premises data gateway is the fallback.
Persist the original in restricted blob storage before publishing the canonical
event. A queue message uses a stable source event ID as `item_id` and the error
fingerprint as its Service Bus `SessionId`. Do not send raw attachments to the
worker or to the model.

ServiceNow synchronization is a separate read-only feed for AI Search. Do not
feed the same ServiceNow incident back into the creation pipeline. Search should
include recently closed tickets. An open duplicate receives a work note; a
closed duplicate is referenced, never reopened.

## Grouping and audit

Process each session serially. The first alert opens the group and is triaged
without waiting for the window. Later alerts become evidence and are each
audited. The window runs from the first accepted item, not the most recent
member. CSRs and critical alerts bypass grouping. Expiry is enforced by
application timestamps; Cosmos TTL is only eventual cleanup. Group writes
require optimistic concurrency because scheduled flushes can overlap a worker.
The grouping eligibility check also bypasses force-review signals and alerts
missing OEM, job or a meaningful normalized error. Never fill missing metadata
with a shared placeholder for grouping. The fingerprint is SHA-256 over a compact
JSON array of normalized OEM, job, error tokens and source; encoding the field
boundaries avoids concatenation collisions. Use the same function at intake and
verification; changing it requires draining or versioning existing sessions.

Partition `groups` by `/fingerprint` for single-partition reads and conditional
writes. Partition `decisions` by UTC `/received_date` for daily reconciliation
and review queues. Use `item_id` as the document ID. A date partition is a POC
trade-off: if large daily volumes approach partition size or throughput limits,
shard by date and a stable hash of `item_id`. Set audit retention independently
of transient group retention.

## Decision policy

Rules match literal whole-word phrases, not arbitrary regular expressions. The
rule evaluation records the rule-set version and all matches, ordered by
precedence. Customer-specific patterns need validation against historical input
before enabling automated writes. Set priority hints only from trusted source
metadata, not user-supplied instructions.

| Highest applicable signal | Policy action |
|---|---|
| Inbound ServiceNow event | Review only; sync is read-only |
| Deterministic P1 | Create at P1 and review |
| Force-review rule | Review |
| Known-noise rule scoped to alert intake | Suppress and audit |
| Credible model P1 | Create at P1 and review |
| Verified, confident open duplicate with a work note | Add note to that incident |
| Verified closed duplicate with confident incident fields | Create, referencing the closed incident |
| Actionable with confident incident fields | Create |
| High-confidence noise without conflict or severity concerns | Suppress and audit |
| Unknown, conflicting or missing evidence | Review |

Model confidence is a routing signal, not a calibrated probability. Suppression
uses a higher threshold than other actions by default. Search must restrict
candidates by OEM, job and recency; the policy does not infer a duplicate from a
ticket number found in intake text or log messages.

## Run modes

| Mode | Store decisions | Review notification | ServiceNow changes |
|---|---|---|---|
| `shadow` (default) | Every item, including proposed payload | Never | Never, even after review |
| `assisted` | Every item | Send for items requiring approval | Only after a valid human approval of that payload |
| `live` | Every item | Send for escalated/review items | Apply policy, with both create and review for P1 |

Keep the run-mode check at the external effect boundary, not just in the policy
engine, so a replay, retry or reviewer action cannot bypass it. A transition
from shadow does not authorize replaying old shadow decisions. Azure identity,
private network settings, and permission grants must be validated in the
customer tenant before turning on any external effects.
