# Synthetic triage examples

TODO(customer): Replace these illustrative examples and taxonomy labels with
approved, de-identified examples. This file is trusted, versioned agent guidance.
The expected signals below are not complete response objects.

| Class | Input and comparison evidence | Expected signals |
|---|---|---|
| Actionable | Nightly report-loader failed after connecting to its input; no similar candidate | Actionable, application / batch, application_support, priority 3, no duplicate |
| Noise | Demo monitor explicitly reports a successful health check with no error or user impact | Noise only; do not propose an incident |
| Misrouted CSR | A requester sends a product-return question to the batch-job support queue | Review; no guessed assignment group or ticket |
| Duplicate | Report-loader timeout matches a recent open `INC1001` for the same OEM and job; the item adds a second failure time | Actionable; duplicate_of `INC1001`; note the additional occurrence |
