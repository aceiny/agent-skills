# Performance triage

## 1. Find the real query
- **From the ORM:** enable query logging (Django `django.db.backends` logger or `connection.queries`; SQLAlchemy `echo=True`; Prisma `log: ['query']`; Rails log / `.to_sql`; Laravel `DB::listen` or `->toSql()`; EF Core `LogTo` / `ToQueryString()`; TypeORM `logging: true`).
- **From the database:** `pg_stat_statements` (needs `shared_preload_libraries = 'pg_stat_statements'` and `CREATE EXTENSION pg_stat_statements`):
```sql
SELECT round(total_exec_time) AS total_ms, calls, round(mean_exec_time::numeric, 2) AS mean_ms,
       rows, round(100 * shared_blks_hit / nullif(shared_blks_hit + shared_blks_read, 0), 1) AS hit_pct,
       left(query, 200) AS query
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 20;
```
Rank by **total** time first (many fast calls can cost more than one slow one), then by mean.
- **Slow log:** `log_min_duration_statement = '500ms'`; `auto_explain` for plans of slow statements.

## 2. Get the plan
```sql
EXPLAIN (ANALYZE, BUFFERS, VERBOSE, SETTINGS) <query>;
```
`ANALYZE` **executes** the query. For INSERT/UPDATE/DELETE: `BEGIN; EXPLAIN ANALYZE ...; ROLLBACK;`. Run on a production-sized copy or replica, with realistic parameters.

## 3. Read the plan

| Symptom in plan | Likely cause | Fix |
|---|---|---|
| Seq Scan on a big table returning few rows | missing or unusable index | add index; avoid functions on the column or add an expression index |
| `rows=` estimate far from actual (10× or more) | stale or insufficient statistics | `ANALYZE table`; raise `default_statistics_target` for the column; `CREATE STATISTICS` for correlated columns |
| Nested Loop with a large outer side | bad estimate or missing join index | fix stats; index the join column |
| `Sort Method: external merge` / Hash `Batches > 1` | not enough memory for the operation | index providing the order; higher `work_mem` for that session/role |
| `Rows Removed by Filter` very large | index doesn't match the predicate | composite or partial index |
| Index Scan with many `Heap Fetches` | visibility map not up to date | vacuum more often; covering index with `INCLUDE` |
| High `shared read` vs `hit` | data not in cache | smaller working set (indexes, partitioning), more RAM |
| Time dominated by `Limit` + large `OFFSET` | offset pagination | keyset pagination |

## 4. Index rules
- B-tree composite order: **equality columns first, then range, then sort**. `WHERE tenant_id = ? AND created_at > ? ORDER BY created_at` → `(tenant_id, created_at)`.
- `INCLUDE (cols)` for index-only scans of hot read paths.
- Partial indexes for hot subsets: `WHERE status = 'pending'`, `WHERE deleted_at IS NULL`.
- Expression indexes: `lower(email)`, `(payload->>'type')`, `date_trunc('day', created_at)` (only with immutable functions).
- GIN for `jsonb` (`jsonb_path_ops` for containment), arrays and full-text; `pg_trgm` GIN for `ILIKE '%x%'`; BRIN for huge append-only time-ordered tables; GiST for ranges, geo and exclusion constraints.
- Every index slows writes and uses space. Find unused ones (`scripts/health_checks.sql`) after a representative period, including month-end jobs, before dropping.
- In production: `CREATE INDEX CONCURRENTLY`; check for leftover `INVALID` indexes if it fails.

## 5. Query rules
- **Keyset pagination:** `WHERE (created_at, id) < ($last_created_at, $last_id) ORDER BY created_at DESC, id DESC LIMIT 20` with an index on `(created_at, id)`.
- `EXISTS` instead of `IN (subquery)` or `COUNT(*) > 0` for existence checks.
- Don't wrap indexed columns in functions in `WHERE` (`date(created_at) = ...` → range on `created_at`).
- Select only the columns you need; avoid `SELECT *` in hot paths (prevents index-only scans, moves more data).
- Avoid `OR` across different columns in hot queries; use `UNION ALL` or separate indexes.
- Batch writes: multi-row `INSERT`, `COPY` for bulk loads, `INSERT ... ON CONFLICT` for upserts.
- Exact `COUNT(*)` on huge tables is slow; use estimates (`pg_class.reltuples`) or cached counters when exactness isn't needed.

## 6. N+1 in ORMs (the most common app-side cause)
Symptom: one query for the list plus one per row. Fixes:

| ORM | Eager-loading fix |
|---|---|
| Django | `select_related()` (FK/one-to-one, join), `prefetch_related()` (reverse/many) |
| SQLAlchemy | `selectinload()`, `joinedload()`; `lazy="raise"` to catch accidental lazy loads |
| Rails | `includes()`, `preload()`, `eager_load()`; Bullet gem to detect |
| Laravel | `with()`, `load()`; `Model::preventLazyLoading()` in dev |
| Prisma | `include` / `select` with relations, or batch with `findMany({ where: { id: { in: ids } } })` |
| TypeORM | `relations` option or `leftJoinAndSelect` |
| EF Core | `Include()` / `ThenInclude()`; `AsSplitQuery()` for large graphs |
| GORM | `Preload()` / `Joins()` |

Also check: ORM-generated `COUNT` queries for pagination, missing `LIMIT`, loading full rows to read one field, and transactions held open across network calls.

## 7. Prove it
Show the plan and timing before and after, on the same data. Note any write overhead added (new indexes) and what to monitor.
