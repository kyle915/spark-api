# Retired One-Off GitHub Workflows

This archive holds **137 historical one-off backfills, brand-specific setup scripts, diagnostics, and `.disabled` legacy deploy workflows** moved out of `.github/workflows/` so the GitHub Actions UI stays focused on active deploys, CI, scheduled crons (51), and reusable operational runbooks (27).

Because `docs/` is listed in both `.gcloudignore` and `.dockerignore`, files here add zero weight to Cloud Build uploads or Docker images.

To temporarily re-enable any archived workflow, move it back into `.github/workflows/` on a branch or run the underlying Django management command directly.
