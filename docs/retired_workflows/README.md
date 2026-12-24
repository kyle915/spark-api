# Retired One-Off GitHub Workflows

This archive holds **143 historical one-off backfills, brand-specific setup scripts, diagnostics, `.disabled` legacy deploy workflows, and scheduled jobs that no longer reach anyone** moved out of `.github/workflows/` so the GitHub Actions UI stays focused on active deploys, CI, scheduled crons (37; see [scheduled-jobs](../scheduled-jobs.md)), and reusable operational runbooks (27).

Because `docs/` is listed in both `.gcloudignore` and `.dockerignore`, files here add zero weight to Cloud Build uploads or Docker images.

Retired in December 2026 because the phone app is gone or the job had nothing to do: `recap-nudges`, `activation-autopilot`, `daily-payment-notifications`, `daily-recap-reminders`, `daily-new-gig-digest`, `sync-tenant-to-sheet-incremental`. Their endpoints still exist and are no longer started or watched.

To temporarily re-enable any archived workflow, move it back into `.github/workflows/` on a branch or run the underlying Django management command directly.
