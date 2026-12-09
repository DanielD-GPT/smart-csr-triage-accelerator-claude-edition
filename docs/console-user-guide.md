# Reviewer App and Operations Console

The two views run in the same Container App. The header shows the current run
mode and only the views available to your role. Console viewers land in
Operations Console; reviewers and admins land in Reviewer App.

```mermaid
flowchart LR
    SignIn[Entra sign-in] --> Gate{Assigned security group}
    Gate -->|Reviewer or admin| R[Reviewer App]
    Gate -->|Viewer| C[Operations Console]
    R <-->|Reviewer or admin| C
    R --> Q[Review Queue]
    R --> RR[My Recent Reviews]
    Q --> IR[Item Review]
    C --> D[Dashboard]
    C --> I[All Items]
    C --> S[Shadow vs Actual]
    C --> B[Bursts and Duplicates]
    C --> F[Feedback and Promotions]
    C --> A[Audit Trail]
    C --> ST[Settings]
    I --> ID[Item Detail]
    ID -->|Reviewer or admin| IR
    ID -->|Admin only| RAW[Download archived envelope]
```

## Reviewer App · `/review`

![Reviewer queue with synthetic shadow decisions](reviewer-app.png)

- **Review Queue:** P1 entries appear before other pending decisions. Follow
  the item link to examine the result and supporting evidence.
- **Item Review:** Inspect burst samples, candidate scores, model confidence,
  reasoning, and proposed ServiceNow fields. Choose **Agree**, **Correct**, or
  **Reject**, and provide a reason. To correct, select the intended action and
  its fields, including the duplicate target for a work note. In assisted or
  live mode, select **Authorize ServiceNow write** if this review should
  dispatch an eligible proposal. Without it, the review is recorded but does
  not authorize a write. In shadow, neither the original nor a corrected
  decision can authorize one.
- **My Recent Reviews:** View your own recorded reviews and effect outcomes.
  Review emails and the Operations Console link to the same `/review/items/{id}`.
- Export the filtered queue or recent reviews as CSV or Excel from the view.
  Reviewer exports omit free-form personal content.

## Operations Console · `/console`

![Operations Console dashboard with synthetic daily summaries](operations-console.png)

- **Dashboard:** Switch between daily and weekly views of the last 30 days
  of nightly summaries. Inspect source counts, action mix, P1s, rates,
  token estimates, and per-source latency percentiles. Latency uses worker
  processing time, 100 ms histogram buckets, and a 120-second overflow
  bucket; it is not source-to-decision latency. Estimated USD excludes
  infrastructure. Missing verified evaluation evidence is shown as missing,
  never as a pass. The gate uses the same criteria as `check_go_live.py`.
- **All Items:** Includes suppressed and coalesced decisions. Filter by dates,
  classification, mode, confidence, review, and reconciliation. Search
  indexed classification metadata or enter an exact ServiceNow ticket number;
  personal messages and attachments are not full-text indexed. Select a
  column heading to change sort order. Use **Next page** to continue.
- **Item Detail:** Inspect the recorded policy, proposed ServiceNow payload,
  matching rules and candidates, burst, model metadata, timings, review,
  and reconciliation. Shadow decisions use **Would have** language. Only
  admins see the exact unredacted proposal and downloadable archived
  envelope. Non-admins see structured evidence, with free-form text withheld
  rather than relying on incomplete name detection. The reviewer workspace
  provides working text with recognizable contact information redacted.
- **Shadow vs Actual:** Select correct, mismatch, missed noise, or potential
  false suppression. A potential false suppression is a review signal,
  not proof the automated decision was incorrect.
- **Bursts & Duplicates:** Review one leader per burst, its fingerprint,
  proposed action or ticket, member count, and observed time span.
- **Feedback & Promotions:** Corrections create rule and example candidates.
  Admins can approve or reject each candidate once with a reason. This
  stores a disposition only; the rule, prompt, and model never change
  automatically.
- **Audit Trail:** See access and decision events. Only admins see actor
  object IDs. Downloads and promotion decisions are auditable.
- **Settings:** Check read-only mode, thresholds, rule version, grouping
  window, model aliases and flags.

CSV and Excel use the same permissions and filters as the originating view.
Item-list exports cap a request at 5,000 rows; narrow the filters for larger
results. The feedback and audit views show and export a bounded recent slice.

## Setup and retained history

Set three distinct Entra security group object IDs and configure Easy Auth
to emit the groups assigned to this application: `REVIEWER_GROUP_ID`,
`CONSOLE_VIEWER_GROUP_ID`, and `CONSOLE_ADMIN_GROUP_ID`. IDs are server-side
configuration; UI visibility never grants a permission. Group overage
tokens without the required group claims do not grant access.

Old decisions appear in the default date-sorted list. After deploying the
updated database indexes, preview `python scripts/backfill_console.py YYYY-MM-DD`
for each retained UTC partition and run with `--apply` after review. Pass the
deployed `--retention-days` if it differs from 90. The script checks the ETag
and preserves the remaining item TTL. Classification filters, non-date
sorts and reviewer lists are complete only after this projection backfill.
Old records cannot retroactively expose unrecorded stage timings or model
versions. Verify Cosmos query latency and permissions against the target tier.

The nightly reconciliation job writes operational metrics. Use approved
daily evidence with `python scripts/check_go_live.py <directory> --publish-metrics`
to show verified evaluation results in the console. Operational summaries
do not fabricate labels or sign-offs.

The local Compose stack seeds synthetic decisions and daily metrics, and
defaults to the reviewer role. `LOCAL_CONSOLE_ROLE` is available only in the
local backend. The two screenshots use synthetic data.
