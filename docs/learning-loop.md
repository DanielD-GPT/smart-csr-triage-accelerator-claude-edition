# Promote reviewer feedback

Approvals and corrections are versioned on the decision itself. Run
`python scripts/promote_examples.py` from a trusted runner to export approved
corrected labels from the latest 1,000 decisions. The export excludes intake
text and reviewer names, but IDs must still stay in the customer's workspace.

1. A reviewer selects recurring corrections and prepares de-identified examples.
2. The service owner evaluates candidate rules against approved held-out data,
   including P1 and near-miss cases. Never lower guardrails based on one batch.
3. Use a pull request to update the versioned rules or few-shot examples. Review
   the replay report, bump the rule version if changed, and release agent pins
   through the normal approval process.
4. Publish only approved de-identified guidance and links to the approved version
   in the customer Azure DevOps Wiki. Do not copy raw feedback or export files.
   The accelerator never modifies rules or the Wiki automatically.
