## Standing Guardrails
- **Zero Django DB migrations by default:** Never create or run new Django migrations unless Kyle explicitly approves; keep bugfixes and features schema-migration-free whenever possible.
- **Mandatory "What's New" notes:** Whenever a user- or staff-visible backend feature or notable fix ships, ensure a corresponding entry is added to `spark-front-client/src/layout/whatsNew.ts` (with `whatsNewBadge.ts` and `whatsNew.test.ts` updated; keep internal ops/BA/OCR items in `staffOnly: true` entries).
- **Deploy branch & runtime:** `develop` deploys via GitHub Actions to Cloud Run service `spark-api-new` (`GCP spark-479222`, `min-instances=0`). Live client GraphQL endpoint is `https://api.igniteproductions.co/api/v615204/graphql/clients` (not `/api/v1/graphql/clients`). Verify live revisions with `{ serverInfo { revision databaseOk } }` (the field is `revision`, not `version`).

## Django ORM & Query Invariants
- **Singular vs. plural reverse `related_name` trap:** `CustomRecap.event` defines **singular** `related_name="custom_recap"`, while `Recap.event` defines **plural** `related_name="recaps"`. Never filter `Event.objects` with `custom_recaps__...`.
- **Prefer `Exists(...)` over multi-table reverse joins + `.distinct()`:** When checking whether an `Event` has approved custom or legacy recaps, use `Exists(CustomRecap.objects.filter(event_id=OuterRef("pk"), ...)) | Exists(Recap.objects.filter(event_id=OuterRef("pk"), ...))`. This avoids reverse-`related_name` typos, cartesian join fan-out, and PostgreSQL `SELECT DISTINCT` over `TextField`/`ArrayField` columns, while keeping predicates atomic per recap row.
- **No eager `QuerySet` truthiness checks:** Never write `if not qs:` on a Django `QuerySet` before calling `.values(...).annotate(...)` — `bool(qs)` fires an extra un-grouped `SELECT *`. Use `None` as the sentinel and check `if qs is None:`.
- **Schema & model column traps:** BA clock-in/clock-out punches live on `ambassadors.models.Attendance` (`source__name__in=("clock_in", "clock_out")`, `clock_time`), NOT `events.models.AmbassadorEvent`. `CustomRecap` has no `account_spend_amount` column (only legacy `Recap` does; custom recaps store spend in `CustomFieldValue`).
- **Report cache domains (`recaps/report_cache.py`):** Scope `tenant_data_stamp(tenant_id, domain=...)` to the narrowest domain (`"core_recaps"` or `"shelf_readings"`, reserving `"all"` for full rollups) so unrelated high-churn tables do not bust hot dashboard caches.
- **Always compile new ORM queries in unit tests:** Whenever adding or editing a Django ORM query, add a fast unit test that calls `qs.query.get_compiler("default").as_sql()` (runs locally in `<1s` with `DATABASE_URL=sqlite:///:memory:` to catch `FieldError`s before deploy) AND a `@pytest.mark.django_db(transaction=True)` test for the 10-shard PostgreSQL CI suite.

## Testing & GraphQL Tooling
- **Local unit & SQL-compilation tests (no local Postgres needed):**
  `DATABASE_URL=sqlite:///:memory: SECRET_KEY=test-secret DEBUG=True ALLOWED_HOSTS=localhost uv run pytest --noconftest <test_path>` (pass `--noconftest` to bypass `events/tests/conftest.py`'s Postgres `ArrayField` migration fixture on SQLite).
- **PostgreSQL 10-shard CI test pitfalls:**
  - `settings.GS_BUCKET_NAME` is `""` in CI, so `utils.private_media.media_url()` returns `None`; explicitly set `settings.GS_BUCKET_NAME = "spark-test-bucket"` in tests exercising photo/media URLs (`get_photo_wall`, `pinnedPhotoRefs`, etc.).
  - `CustomRecapTemplate.event_type` is `NOT NULL` in PostgreSQL (`event_type=...` is mandatory in test fixtures), and pure pytest classes must use `@pytest.fixture(autouse=True) def setup(self, db):` rather than unittest `def setUp(self):`.
- **Linting:** `uv run ruff check <changed_files>` before committing.
- **`AmbassadorsGraphQLTestCase` conventions:**
  - Attach test users to a tenant with `self.create_tenanted_user(user=..., tenant=...)` — never assign `user.tenant = ...` (`User.tenant` has no setter).
  - Execute GraphQL mutations in async tests via `await self._execute_mutation(...)` (not `self.execute_graphql`).
- **Exporting `schema_clients.graphql`:** `strawberry` CLI's optional `typer` extra is not installed in `.venv`. Export via Python instead:
  `DJANGO_SETTINGS_MODULE=config.settings SECRET_KEY=test-secret DEBUG=True DATABASE_URL=sqlite:///:memory: ALLOWED_HOSTS=localhost uv run python -c "import django; django.setup(); from config.schema_client import schema_clients; open('schema_clients.graphql', 'w').write(schema_clients.as_str() + '\n')"`
  Copy the updated `schema_clients.graphql` into `spark-front-client/schema_clients.graphql` and run `npx relay-compiler` whenever client schema fields change.
