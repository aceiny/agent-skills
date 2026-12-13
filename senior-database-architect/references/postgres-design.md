# PostgreSQL design defaults, patterns and review checklist

In an existing codebase, these defaults apply to **new** tables only when they don't conflict with the project's conventions. Otherwise follow the project and list the difference under "Recommendations".

## Type and key defaults

| Topic | Default | Notes |
|---|---|---|
| Primary key | `bigint GENERATED ALWAYS AS IDENTITY` | UUIDv7 (`uuidv7()` in PG18+, otherwise an extension or generated in the app) when IDs are public, created client-side, or merged across systems. Avoid random UUIDv4 keys on large, write-heavy tables (index locality). Prefer identity over `serial`. |
| Strings | `text` + `CHECK (char_length(col) <= n)` | `varchar(n)` works but has no performance advantage. |
| Case-insensitive unique (emails) | unique index on `lower(email)` or `citext` | |
| Time | `timestamptz` | Store UTC, convert at the edges. `date` for calendar dates; `tstzrange` for periods. |
| Money | `numeric(14,2)` or `bigint` minor units + `currency char(3)` | Never `real` / `double precision` / `float`. |
| Booleans | `boolean NOT NULL DEFAULT false` | Not `smallint` flags. |
| Fixed value sets | lookup table with FK, or `CHECK (status IN (...))` | Native `ENUM` only for sets that truly never change (values can't be removed easily). |
| Semi-structured | `jsonb` (never `json`) | If you filter, join or aggregate on a key regularly, make it a column. Validate shape with CHECK where possible. |
| Nullability | `NOT NULL` unless "unknown" is meaningful | |
| Foreign keys | always declared; **index the referencing column** | Choose `ON DELETE` deliberately: `RESTRICT` (default safe), `CASCADE` (owned children), `SET NULL` (optional links). |
| Audit columns | `created_at timestamptz NOT NULL DEFAULT now()`, `updated_at` maintained by trigger or ORM | |
| Soft delete | only if required: `deleted_at timestamptz` + partial unique indexes `WHERE deleted_at IS NULL` | An archive table is often simpler. |
| Naming | `snake_case`; pick singular or plural and stick to it; constraint prefixes `pk_ fk_ uq_ ck_ ix_` | Name constraints explicitly so migrations and errors are readable. |
| Schemas | `public` for small apps; separate schemas per bounded context or for `audit`, `analytics` | Set `search_path` explicitly for app roles. |

## Domain patterns

- **Multi-tenant SaaS:** `tenant_id NOT NULL` on every tenant-owned table; make it the leading column of composite indexes and unique keys (`UNIQUE (tenant_id, slug)`); enforce isolation with Row-Level Security policies using a session setting (e.g. `current_setting('app.tenant_id')`).
- **Audit trail:** append-only `audit_log(id, at, actor_id, action, entity, entity_id, before jsonb, after jsonb)`, partitioned by month, with no UPDATE/DELETE grants for the app role.
- **Surveys / forms / questionnaires:**
  `surveys → survey_versions → questions → question_options`; `respondents`; `responses(id, survey_version_id, respondent_id, submitted_at, …)`; `answers(response_id, question_id, option_id NULL, value_text NULL, value_numeric NULL)` in long format with a CHECK that the right value column is set. Version questionnaires instead of editing them after collection starts. Build wide reporting views or materialized views per survey for analysis and exports. Store collector/device/geo metadata on `responses`, not per answer.
- **Time series / events:** declarative partitioning by time (monthly or daily), BRIN index on the time column, retention by detaching and dropping old partitions. Consider TimescaleDB for heavy workloads.
- **Hierarchies:** adjacency list + recursive CTE for shallow trees; `ltree` or a closure table for deep or heavily queried trees.
- **Polymorphic associations** (`commentable_type` + `commentable_id`): avoid; they can't have FKs. Use one nullable FK per parent type with `CHECK (num_nonnulls(a_id, b_id) = 1)`, or separate join tables.
- **Many-to-many:** join table with composite PK `(a_id, b_id)` plus an index on `(b_id, a_id)`.
- **Status workflows:** status column + `status_changed_at`; history in a separate `*_status_history` table if transitions matter.
- **Analytics / BI:** star schema (facts + dimensions) in a separate schema or database; materialized views refreshed `CONCURRENTLY` (needs a unique index); move to a columnar engine (ClickHouse, DuckDB) when big scans dominate.
- **Search:** `tsvector` generated column + GIN index for full-text; `pg_trgm` GIN index for `ILIKE '%x%'` and fuzzy matching.
- **Queues in Postgres:** `SELECT ... FOR UPDATE SKIP LOCKED` with a partial index on pending jobs; fine up to moderate throughput.

## Review checklist

**Integrity**
- [ ] Every table has a primary key
- [ ] FKs declared for every relationship; `ON DELETE` chosen deliberately
- [ ] NOT NULL where absence isn't meaningful; CHECK constraints for ranges/enums
- [ ] UNIQUE on natural keys (email, slug, external IDs), tenant-scoped where relevant

**Types**
- [ ] No floats for money; no `timestamp` without time zone; no numbers/dates stored as text
- [ ] `jsonb` not used for data that is filtered or joined on regularly
- [ ] No comma-separated lists or arrays used as relationships

**Indexing**
- [ ] Every FK column indexed (Postgres doesn't do it automatically)
- [ ] Indexes match real query patterns; no duplicate or redundant (prefix-covered) indexes
- [ ] No unused indexes on write-heavy tables

**Modeling**
- [ ] No EAV for core business data; no polymorphic FKs
- [ ] No over-wide tables with groups of nullable columns that belong in their own table
- [ ] Naming consistent across tables, columns and constraints

**Security & data protection**
- [ ] App role is not owner/superuser; least privilege grants
- [ ] Tenant isolation enforced in the database (RLS) where multi-tenant
- [ ] PII identified; retention and deletion paths exist

**Code alignment** (existing projects)
- [ ] ORM models match the database (no drift)
- [ ] No schema-sync shortcuts in production config
- [ ] Migrations reversible or with documented manual rollback
