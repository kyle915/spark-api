#!/usr/bin/env bash
# Cloud Run / container entrypoint.
#
# Migrations and the Girl Beer recap-template repair run on deploy
# (Cloud Run Job `spark-api-migrate`, see deploy-cloud-run.yml) — not
# on every container boot. Scale-from-zero / min-instance replacement
# used to block on `migrate` + `repair_girl_beer_template` before
# hypercorn bound the port; that was the morning first-click stall.
#
# Opt back into boot-time migrate with RUN_MIGRATIONS_ON_BOOT=1
# (destructive rename you'd rather run by hand: leave at 0).
#
# `migrate-only` is the deploy job command: apply schema + Girl Beer
# repair, then exit. It is not a request-serving path.

set -euo pipefail

if [ -d /code/.venv/bin ]; then
  export PATH="/code/.venv/bin:$PATH"
elif [ -d .venv/bin ]; then
  export PATH="$(pwd)/.venv/bin:$PATH"
fi

if [ "${1:-}" = "migrate-only" ]; then
  echo ">>> entrypoint: migrate-only (deploy job)"
  python manage.py migrate --noinput
  echo ">>> entrypoint: migrations complete"
  echo ">>> entrypoint: repairing Girl Beer recap template (idempotent)"
  python manage.py repair_girl_beer_template --tenant-slug girl-beer || true
  echo ">>> entrypoint: Girl Beer template repair done"
  echo ">>> entrypoint: pivot retail row 2 confirmation repair (no email)"
  python manage.py repair_pivot_retail_row || true
  echo ">>> entrypoint: pivot retail row 2 repair done"
  echo ">>> entrypoint: ensuring Strength of Nature tenant & Event recap (idempotent)"
  python manage.py setup_strength_of_nature_checkin --apply || true
  echo ">>> entrypoint: Strength of Nature setup done"
  echo ">>> entrypoint: taking down retired Anvara/Kalshi public walk-up link(s) (idempotent)"
  python manage.py takedown_tenant_checkin \
    --revoke-code KA-FE8ZXR \
    --target kalshi \
    --target anvara \
    --before 2026-12-15T18:00:00Z \
    --apply || true
  echo ">>> entrypoint: Anvara/Kalshi walk-up takedown done"
  echo ">>> entrypoint: syncing American Ice schedule from EVENT CALENDAR (idempotent)"
  python manage.py sync_event_calendar_schedule \
    --tenant-slug american-ice \
    --sheet-id 1eNIuGiOqkLIwgF7al5LkGvwYtmNHrKoct4qu1UnYHMc \
    --tab-gid 907412432 \
    --before 2026-12-17T00:00:00Z \
    --apply || true
  echo ">>> entrypoint: American Ice schedule sync done"
  exit 0
fi

RUN_MIGRATIONS_ON_BOOT="${RUN_MIGRATIONS_ON_BOOT:-0}"

if [ "$RUN_MIGRATIONS_ON_BOOT" = "1" ]; then
  echo ">>> entrypoint: running migrations"
  python manage.py migrate --noinput
  echo ">>> entrypoint: migrations complete"
else
  echo ">>> entrypoint: RUN_MIGRATIONS_ON_BOOT=0, skipping migrate"
fi

# One-time, idempotent repair of the Girl Beer recap template so it matches the
# Connecteam export (adds the missing fields + renames the drifted labels).
# Off by default — the deploy job runs it. Set RUN_GIRL_BEER_REPAIR_ON_BOOT=1
# only if you need a one-off boot-time catch-up.
if [ "${RUN_GIRL_BEER_REPAIR_ON_BOOT:-0}" = "1" ]; then
  echo ">>> entrypoint: repairing Girl Beer recap template (idempotent)"
  python manage.py repair_girl_beer_template --tenant-slug girl-beer || true
  echo ">>> entrypoint: Girl Beer template repair done"
fi

# Optional boot-time HEIC→JPG sibling backfill. New uploads convert at upload
# time and historical siblings have already been backfilled, so this defaults
# to OFF (0) to keep container startup fast and avoid competing for CPU/DB
# connections during Cloud Run scale-outs. Opt back in with
# RUN_HEIC_BACKFILL_ON_BOOT=1 if you ever need a one-off catch-up.
if [ "${RUN_HEIC_BACKFILL_ON_BOOT:-0}" = "1" ]; then
  echo ">>> entrypoint: backfilling HEIC->JPG siblings in background (idempotent)"
  ( python manage.py backfill_heic_jpg_siblings --apply || true ) &
fi

# Run multiple Hypercorn workers so a heavy PDF export or report aggregation
# never serializes concurrent GraphQL requests on one asgiref sync thread.
# Override via WEB_CONCURRENCY in Cloud Run env vars without a code deploy.
WEB_CONCURRENCY="${WEB_CONCURRENCY:-2}"
echo ">>> entrypoint: starting hypercorn (workers=${WEB_CONCURRENCY})"
exec hypercorn config.asgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "$WEB_CONCURRENCY"
