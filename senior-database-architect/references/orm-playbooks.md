# ORM & migration tool playbooks

For each tool: where the schema lives, how to create a migration, how to **see the SQL** (so you can lint it), how to roll back, and the safety escape hatches. Commands can change between major versions: when a command fails, check `--help` for the installed version instead of guessing.

## Universal rules

- **`CREATE INDEX CONCURRENTLY` cannot run inside a transaction.** Many tools wrap each migration in one. Use the tool's opt-out (listed below), put the concurrent statement **alone** in its own migration, and test on a scratch database. If the tool has no opt-out, apply the statement out-of-band and record it the way the tool expects.
- **Renames are often generated as drop + add**, which loses data. Always read the generated SQL; rewrite it as `RENAME` (only if all running app code is updated in the same deploy) or use expand/contract.
- **Generated code is a draft.** Check defaults, nullability, FK `ON DELETE`, index names and data migrations by hand.
- **Never edit a migration that has run anywhere shared.** Create a new one.
- **Data migrations** (backfills) go in their own migration, batched, separate from schema changes.

---

## Prisma (Node/TS)
- **Schema:** `prisma/schema.prisma` (Prisma 6+/7 may also use `prisma.config.ts`). Migrations: `prisma/migrations/<timestamp>_<name>/migration.sql`.
- **Create without applying:** `npx prisma migrate dev --create-only --name <name>`, then edit `migration.sql`.
- **SQL to lint:** the generated `migration.sql` file itself.
- **Apply:** dev `npx prisma migrate dev`; deploy `npx prisma migrate deploy`. Status/drift: `npx prisma migrate status`.
- **Rollback:** no automatic down migrations. Write the reverse SQL yourself and keep it in the PR or a `down.sql` beside the migration; use `npx prisma migrate resolve --rolled-back <name>` after a failed migration.
- **Gotchas:**
  - `prisma db push` is for prototyping only; it skips migration history.
  - Add `@@index([fkField])` for relation scalar fields: PostgreSQL does not index foreign keys automatically.
  - Use `@map` / `@@map` to keep snake_case in the database with camelCase in the client.
  - Concurrent index: put it alone in a `--create-only` migration and test it on a scratch DB. If your version runs it inside a transaction and it fails, run the statement out-of-band and mark the migration applied with `npx prisma migrate resolve --applied <name>`.
  - `@updatedAt` is set by the client, not the database; raw SQL writes won't update it.

## Drizzle (Node/TS)
- **Schema:** TS files referenced by `schema` in `drizzle.config.*`. Migrations: the `out` folder (often `drizzle/` or `migrations/`).
- **Create:** `npx drizzle-kit generate --name <name>`; an empty custom migration for hand-written SQL: `npx drizzle-kit generate --custom --name <name>`.
- **SQL to lint:** the generated `.sql` file (statements are separated by `--> statement-breakpoint`).
- **Apply:** `npx drizzle-kit migrate` or the runtime `migrate()` helper. Consistency check: `npx drizzle-kit check`.
- **Gotchas:** `drizzle-kit push` bypasses migration files; never use it on shared databases. Renames are asked interactively; answer carefully. Add `index()` on FK columns explicitly.

## TypeORM (Node/TS)
- **Schema:** entity classes. Migrations: path set in the DataSource `migrations` option.
- **Create:** `npx typeorm migration:generate -d <datasource> <path>/<Name>`; empty: `migration:create`.
- **SQL to lint:** the `queryRunner.query("...")` strings in the generated file (copy them into a `.sql` file).
- **Apply / rollback:** `migration:run` / `migration:revert`; status `migration:show`.
- **Escape hatch:** DataSource option `migrationsTransactionMode` (`'all' | 'each' | 'none'`); some versions also support `transaction = false` on a migration class.
- **Gotchas:** `synchronize: true` must be off outside local dev.

## Knex (Node)
- **Create:** `npx knex migrate:make <name>`. **Apply / rollback:** `migrate:latest` / `migrate:rollback`.
- **SQL to lint:** call `.toString()` on builder statements or log them; raw `knex.raw` strings are the SQL.
- **Escape hatch:** `exports.config = { transaction: false };` in the migration file.

## Sequelize (Node)
- **Create:** `npx sequelize-cli migration:generate --name <name>`. **Apply / rollback:** `db:migrate` / `db:migrate:undo`.
- **Gotchas:** migrations are **not** transactional by default; wrap multi-step ones in `queryInterface.sequelize.transaction(...)`. Never use `sync({ alter: true })` or `sync({ force: true })` outside local dev.

## Django (Python)
- **Schema:** `models.py` per app. Migrations: `<app>/migrations/NNNN_name.py`.
- **Create:** `python manage.py makemigrations <app> --name <name>`; empty for data work: `makemigrations <app> --empty`.
- **SQL to lint:** `python manage.py sqlmigrate <app> <NNNN>`.
- **Apply / rollback:** `migrate`; roll back to a previous migration: `migrate <app> <NNNN_previous>`. Drift check: `makemigrations --check --dry-run`.
- **Escape hatches:** `atomic = False` on the `Migration` class; `AddIndexConcurrently` / `RemoveIndexConcurrently` from `django.contrib.postgres.operations`; `SeparateDatabaseAndState` to change state and SQL separately; `RunPython(forward, reverse_code=...)` for data, batched.
- **Gotchas:** `ForeignKey` creates an index automatically (`db_index=True`). Python-side `default=` isn't stored in the database; use `db_default` (Django 5.0+) when raw SQL writers exist. Removing a field: first stop using it in code, deploy, then drop.

## SQLAlchemy + Alembic (Python)
- **Schema:** SQLAlchemy models / `MetaData`. Migrations: `alembic/versions/`.
- **Create:** `alembic revision --autogenerate -m "<name>"`.
- **SQL to lint:** offline mode `alembic upgrade <prev>:<rev> --sql` (or `alembic upgrade head --sql`).
- **Apply / rollback:** `alembic upgrade head` / `alembic downgrade -1`. Drift check: `alembic check` (Alembic 1.9+).
- **Escape hatch:** concurrent index:
  ```python
  with op.get_context().autocommit_block():
      op.create_index("ix_orders_customer_id", "orders", ["customer_id"], postgresql_concurrently=True)
  ```
- **Gotchas:** autogenerate misses renames (shows drop + add), many server-default changes (enable `compare_server_default`), and some type changes. Always review the generated file.

## Rails / ActiveRecord (Ruby)
- **Schema:** `db/schema.rb` or `db/structure.sql`. Migrations: `db/migrate/`.
- **Create:** `bin/rails g migration <Name>`. **Apply / rollback:** `bin/rails db:migrate` / `db:rollback`.
- **SQL to lint:** run against a local DB and read the log, or diff `db/structure.sql`.
- **Escape hatches:** `disable_ddl_transaction!` + `add_index ..., algorithm: :concurrently`; `add_foreign_key ..., validate: false` then `validate_foreign_key` in a later migration; `add_check_constraint ..., validate: false` (Rails 6.1+).
- **Gotchas:** `add_reference` indexes by default. Before dropping a column, add it to `self.ignored_columns`, deploy, then drop. The `strong_migrations` gem enforces many of these rules automatically.

## Laravel (PHP)
- **Schema:** migrations are the source of truth: `database/migrations/`.
- **Create:** `php artisan make:migration <name>`. **Apply / rollback:** `php artisan migrate` / `migrate:rollback`.
- **SQL to lint:** `php artisan migrate --pretend`.
- **Escape hatch:** `public $withinTransaction = false;` on the migration class; raw `DB::statement('CREATE INDEX CONCURRENTLY ...')`.
- **Gotchas:** `foreignId()->constrained()` does **not** index the column on PostgreSQL; add `->index()`. `->change()` can rewrite the table.

## Doctrine (PHP / Symfony)
- **Create:** `bin/console doctrine:migrations:diff`. **SQL to lint:** `doctrine:migrations:migrate --dry-run --write-sql`. **Apply / rollback:** `migrate` / `migrate prev`.
- **Escape hatch:** override `isTransactional()` to return `false`.

## Entity Framework Core (.NET)
- **Create:** `dotnet ef migrations add <Name>`.
- **SQL to lint:** `dotnet ef migrations script <From> <To> --idempotent -o migration.sql`.
- **Apply / rollback:** `dotnet ef database update` / `dotnet ef database update <PreviousMigration>`.
- **Escape hatches:** `migrationBuilder.Sql("...", suppressTransaction: true)`; Npgsql `.IsCreatedConcurrently()` on an index.
- **Gotchas:** EF creates indexes on FKs by convention. Prefer deploying the idempotent script over running `database update` from app startup.

## Go: golang-migrate, goose, sqlc, GORM, Ent
- **golang-migrate:** `migrate create -ext sql -dir db/migrations -seq <name>` creates `up`/`down` SQL files; does not wrap a file in a transaction for you, so add `BEGIN; … COMMIT;` where you want one.
- **goose:** `goose create <name> sql`; annotate with `-- +goose NO TRANSACTION` for concurrent indexes.
- **sqlc:** reads schema from your migration folder; regenerate (`sqlc generate`) after schema changes and fix compile errors.
- **GORM:** `AutoMigrate` is for local dev only; use versioned SQL migrations for shared databases.
- **Ent:** use Atlas versioned migrations (`atlas migrate diff`), not auto-migration, in production.

## JVM: Flyway / Liquibase / Hibernate
- **Flyway:** `V<version>__<desc>.sql`; never edit applied files (checksums). `flyway info`, `flyway validate`. For a non-transactional script, use a script config file (`V12__x.sql.conf`) with `executeInTransaction=false`.
- **Liquibase:** changesets; `runInTransaction:false` on a changeset; preview SQL with `update-sql`.
- **Hibernate / Spring:** `spring.jpa.hibernate.ddl-auto=validate` (or `none`) outside local dev; let Flyway or Liquibase own the schema.

## Supabase
- **Create:** `supabase migration new <name>` or `supabase db diff -f <name>`. **Local reset/test:** `supabase db reset`.
- **Gotchas:** tables in exposed schemas (usually `public`) are reachable through the API, so **enable RLS and write policies for every such table**. `supabase db push` writes to the remote database: the user runs it.

## Raw SQL projects (no ORM)
- Keep numbered `up`/`down` files under version control. Use a runner (golang-migrate, dbmate, Flyway, sqitch) rather than applying by hand.
