# Migrations playbook (PostgreSQL first, MySQL notes at the end)

## Why "fast" DDL still causes outages: the lock queue
Most `ALTER TABLE` forms take an **ACCESS EXCLUSIVE** lock. Even if the change itself takes milliseconds, it must **wait** for every running transaction on that table, and **every new query queues behind it**. One long report plus one migration can block an entire app.

So start every migration that touches existing tables with:
```sql
SET lock_timeout = '5s';         -- give up instead of blocking traffic
SET statement_timeout = '15min'; -- adjust to the operation
```
Then retry in a quiet moment if it times out. Before running, check for long transactions (`scripts/health_checks.sql`, section "long-running").

## Lock & rewrite cheat sheet

| Operation | Lock | Rewrite / scan | Safe alternative |
|---|---|---|---|
| `CREATE INDEX` | SHARE (blocks writes) | builds index | `CREATE INDEX CONCURRENTLY` (no transaction) |
| `DROP INDEX` | ACCESS EXCLUSIVE | — | `DROP INDEX CONCURRENTLY` |
| `REINDEX` | blocks writes | rebuild | `REINDEX ... CONCURRENTLY` (PG12+) |
| `ADD COLUMN` (nullable, or constant/stable default) | ACCESS EXCLUSIVE, brief | none (PG11+) | OK with `lock_timeout` |
| `ADD COLUMN ... DEFAULT <volatile>` (`gen_random_uuid()`, `random()`, `clock_timestamp()`) | ACCESS EXCLUSIVE | **full rewrite** | add nullable → backfill in batches → set default |
| `ADD COLUMN ... NOT NULL` without default | — | **fails** if rows exist | add nullable → backfill → NOT NULL recipe |
| `ALTER COLUMN TYPE` | ACCESS EXCLUSIVE | **rewrite** (except e.g. widening `varchar(n)` or to `text`) | new column + dual write + backfill + swap |
| `ALTER COLUMN SET NOT NULL` | ACCESS EXCLUSIVE | full scan | CHECK `NOT VALID` → `VALIDATE` → `SET NOT NULL` (PG12+ skips scan) |
| `ADD CONSTRAINT ... CHECK` | ACCESS EXCLUSIVE | full scan | `NOT VALID`, then `VALIDATE CONSTRAINT` |
| `ADD CONSTRAINT ... FOREIGN KEY` | SHARE ROW EXCLUSIVE on **both** tables | full scan | `NOT VALID`, then `VALIDATE CONSTRAINT` |
| `ADD CONSTRAINT ... UNIQUE / PRIMARY KEY` | ACCESS EXCLUSIVE | builds index | `CREATE UNIQUE INDEX CONCURRENTLY` → `ADD CONSTRAINT ... USING INDEX` |
| `RENAME COLUMN / TABLE` | ACCESS EXCLUSIVE, brief | — | breaks running code → expand/contract |
| `DROP COLUMN` | ACCESS EXCLUSIVE, brief | none | stop using it in code first, deploy, then drop |
| `VACUUM FULL`, `CLUSTER` | ACCESS EXCLUSIVE | rewrite | `pg_repack` |
| `ALTER TYPE ... ADD VALUE` (enum) | brief | — | fine; can't use the new value in the same transaction on older versions |
| `TRUNCATE` | ACCESS EXCLUSIVE | — | almost never in a migration |

`VALIDATE CONSTRAINT` takes only SHARE UPDATE EXCLUSIVE, so reads and writes continue while it scans.

## Expand / contract recipes

Each numbered step is a **separate deploy** unless noted. App code must work with both the old and the new schema between steps.

### Rename a column (`users.name` → `users.full_name`)
1. Add `full_name` (nullable). App writes **both** columns, reads old.
2. Backfill `full_name` in batches.
3. App reads `full_name` (still writes both). Add NOT NULL via the recipe if needed.
4. App stops writing `name`. Mark it ignored in the ORM.
5. Drop `name`.
Shortcut for small apps with one instance and a maintenance window: a single `RENAME` deployed together with the code change. State the risk explicitly.

### Change a column type (`amount float` → `amount_cents bigint`)
Same as rename: new column → dual write (or trigger) → batched backfill → switch reads → stop old writes → drop old.

### Add NOT NULL to a big table
```sql
SET lock_timeout = '5s';
ALTER TABLE orders ADD CONSTRAINT ck_orders_customer_id_nn CHECK (customer_id IS NOT NULL) NOT VALID;
-- separate migration / transaction:
ALTER TABLE orders VALIDATE CONSTRAINT ck_orders_customer_id_nn;
ALTER TABLE orders ALTER COLUMN customer_id SET NOT NULL;   -- PG12+: no scan, uses the valid CHECK
ALTER TABLE orders DROP CONSTRAINT ck_orders_customer_id_nn;
```

### Add a foreign key
```sql
SET lock_timeout = '5s';
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_customer_id ON orders (customer_id);  -- own migration, no transaction
ALTER TABLE orders ADD CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES customers (id) NOT VALID;
ALTER TABLE orders VALIDATE CONSTRAINT fk_orders_customer;  -- separate migration
```

### Add a unique constraint
```sql
CREATE UNIQUE INDEX CONCURRENTLY uq_users_email ON users (lower(email));  -- expression index: keep as index
-- for a plain column you can promote it:
CREATE UNIQUE INDEX CONCURRENTLY uq_users_username ON users (username);
ALTER TABLE users ADD CONSTRAINT uq_users_username UNIQUE USING INDEX uq_users_username;
```
Check for duplicates first: `SELECT username, count(*) FROM users GROUP BY 1 HAVING count(*) > 1;`

### Drop a column or table
1. Remove all reads and writes in code (and ORM ignore-list it). Deploy.
2. Wait at least one full release cycle; check logs and `pg_stat_user_tables` for activity on a table.
3. Drop. Take a backup or `CREATE TABLE ... AS` copy first if the data might be needed.

### Split a table / move data
New table → dual write → backfill → switch reads → stop old writes → drop old columns. Validate row counts and checksums between steps.

## Batched backfill template (PG11+, commits per batch)
```sql
CREATE OR REPLACE PROCEDURE backfill_orders_amount_cents(batch_size int DEFAULT 5000)
LANGUAGE plpgsql AS $$
DECLARE
  last_id bigint := 0;
  max_id  bigint;
BEGIN
  SELECT coalesce(max(id), 0) INTO max_id FROM orders;
  WHILE last_id < max_id LOOP
    UPDATE orders
       SET amount_cents = round(amount * 100)::bigint
     WHERE id > last_id AND id <= last_id + batch_size
       AND amount_cents IS NULL;
    last_id := last_id + batch_size;
    COMMIT;                 -- releases locks, lets autovacuum keep up
    PERFORM pg_sleep(0.05); -- throttle
  END LOOP;
END $$;

CALL backfill_orders_amount_cents();   -- must be called outside an explicit transaction
DROP PROCEDURE backfill_orders_amount_cents(int);
```
For ORM-based backfills, iterate by primary key ranges in the app, commit per batch, make it idempotent and resumable, and log progress.

## Deploy ordering

| Change | Migration runs | App release |
|---|---|---|
| Add table / nullable column / index | **before** the code that uses it | after |
| Add NOT NULL / constraint | after all writers set the value | — |
| Remove column / table | **after** the code stops using it | before |
| Rename / type change | expand/contract over several releases | interleaved |

## Rollback rules
- Every migration has a down path or a written manual rollback.
- Destructive steps (drop, type change) can't be rolled back by code: back up the data first.
- Rolling back the app must still work against the new schema; that's why expand/contract exists.

## MySQL / MariaDB notes
- DDL is **not transactional**: a failed multi-statement migration leaves a half-applied state. Keep one DDL per migration.
- Prefer `ALGORITHM=INSTANT` (MySQL 8.0+, e.g. adding columns) or `ALGORITHM=INPLACE, LOCK=NONE`; the statement fails instead of silently locking if the algorithm isn't possible.
- Large tables: `gh-ost` or `pt-online-schema-change`.
- InnoDB creates an index for foreign keys automatically.
- Use `utf8mb4`, and `DATETIME`/`TIMESTAMP` with an explicit time-zone policy (store UTC).
