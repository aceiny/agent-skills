# Operations: security, backups, configuration, containers, scaling, incidents

All commands that change a server or database are **proposed**, not run, unless the target is clearly local and the user asked.

## Security baseline

**Roles (least privilege)**
```sql
-- owner: owns objects, runs migrations; nobody logs in as it day to day
CREATE ROLE app_owner NOLOGIN;
-- migrator: logs in for deploys, member of owner
CREATE ROLE app_migrator LOGIN PASSWORD '...' IN ROLE app_owner;
-- runtime app: DML only
CREATE ROLE app_rw LOGIN PASSWORD '...';
-- analytics / support
CREATE ROLE app_ro LOGIN PASSWORD '...';

GRANT USAGE ON SCHEMA app TO app_rw, app_ro;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA app TO app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA app TO app_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO app_ro;
ALTER DEFAULT PRIVILEGES FOR ROLE app_owner IN SCHEMA app
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE app_owner IN SCHEMA app
  GRANT USAGE, SELECT ON SEQUENCES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE app_owner IN SCHEMA app
  GRANT SELECT ON TABLES TO app_ro;
```
(Objects created by `app_migrator` must be owned by `app_owner`: run `SET ROLE app_owner;` at the start of migrations, or `ALTER ... OWNER TO app_owner`.)

**Network & auth**
- `password_encryption = scram-sha-256`; `pg_hba.conf` with `scram-sha-256`, restricted to known networks; no `trust` outside local sockets on dev machines.
- TLS on (`ssl = on`); clients use `sslmode=verify-full` across untrusted networks.
- **Port 5432 never open to the internet.** Use a private network, VPN, or SSH tunnel (`ssh -L 5433:localhost:5432 user@server`). With Docker, don't publish the port, or bind it to `127.0.0.1:5432:5432`. Docker-published ports bypass host firewalls like `ufw`.
- Secrets in a secret manager or environment variables; rotate on staff changes.

**Data protection**
- RLS for tenant isolation; `pgaudit` where compliance requires it.
- Identify PII columns; minimize, mask in non-production copies, and define retention.
- Encrypted disks/volumes and encrypted backups.

## Backup & recovery

1. **Define RPO** (how much data you can lose) **and RTO** (how long you can be down).
2. Choose:
   | Need | Tool |
   |---|---|
   | Small DB, RPO of hours OK, portability | `pg_dump -Fc` on a schedule (+ `pg_dumpall --globals-only` for roles) |
   | Point-in-time recovery, RPO of minutes | physical backups + WAL archiving: **pgBackRest**, WAL-G or Barman |
   | Managed service | provider PITR + periodic logical export to another account/provider |
3. **3-2-1:** three copies, two media, one off-site (S3-compatible storage in another provider or region), encrypted.
4. **Restore drills:** restore to a scratch instance on a schedule, run sanity queries (row counts, latest timestamps), and record the actual restore time. **An untested backup is not a backup.**
5. Monitor: last successful backup age, WAL archive failures (`pg_stat_archiver`), backup size trend.

Example logical backup + restore test:
```bash
pg_dump -Fc -d "$DATABASE_URL" -f backup_$(date +%F).dump
pg_restore -l backup_$(date +%F).dump > /dev/null && echo "archive readable"
createdb restore_test && pg_restore -d restore_test --no-owner backup_$(date +%F).dump
```

## Containers (Docker, Docker Compose, Coolify and similar)
- Data on a **named volume** (or bind mount) for `/var/lib/postgresql/data` (check the path your image version expects), never only in the container filesystem.
- **Pin the major version** in the image tag (`postgres:17`, not `postgres:latest`). Changing the major version tag on an existing volume **won't start or will be unsafe**: upgrade with dump/restore, `pg_upgrade`, or logical replication to a new container.
- Set `shm_size` (e.g. `256mb`+) for parallel queries; set memory limits and tune `shared_buffers` to the container limit, not the host RAM.
- Use the platform's scheduled backups to S3-compatible storage **and** test restores; also keep an off-platform copy.
- Healthcheck: `pg_isready -U $POSTGRES_USER`.
- Several apps on one Postgres instance: one database and one role per app, connection limits per role (`ALTER ROLE app_rw CONNECTION LIMIT 50`), and a shared pooler.
- Moving from a native install to a container (or between servers): `pg_dumpall --globals-only` + per-database `pg_dump -Fc`, restore into the new instance, verify row counts, switch connection strings, keep the old instance read-only until verified.

## Configuration starting points (tune on evidence)

| Setting | Starting point | Why |
|---|---|---|
| `shared_buffers` | ~25% of RAM (container limit) | main cache |
| `effective_cache_size` | 50–75% of RAM | planner hint only |
| `work_mem` | 4–32MB | per sort/hash **per connection**; raise per role/session for reports |
| `maintenance_work_mem` | 256MB–1GB | index builds, vacuum |
| `random_page_cost` | 1.1 on SSD/NVMe | stops undervaluing indexes |
| `max_connections` | low (100–200) + **PgBouncer** | each connection costs memory |
| `idle_in_transaction_session_timeout` | 1–5min | stops stuck transactions blocking vacuum and DDL |
| `statement_timeout` | per role (e.g. 30s for app) | stops runaway queries |
| `log_min_duration_statement` | 250–1000ms | slow query log |
| `log_lock_waits`, `track_io_timing` | on | diagnostics |
| autovacuum on hot tables | `autovacuum_vacuum_scale_factor = 0.02–0.05` per table | big tables otherwise vacuum too rarely |
| `checkpoint_timeout` / `max_wal_size` | 15min / sized to avoid checkpoint warnings | smoother I/O |

PgBouncer transaction mode: session features (session-level prepared statements on older PgBouncer, `SET`, advisory locks, `LISTEN`) need care; many ORMs need a setting for this (e.g. Prisma `pgbouncer=true` on older versions).

## Scaling ladder (in this order)
1. Fix queries and indexes (`references/performance.md`).
2. Vertical scaling (RAM, faster disks).
3. Connection pooling.
4. Caching hot reads in the app (with clear invalidation).
5. Read replicas for reporting/read-heavy paths (handle replica lag in the app).
6. Partitioning for very large or time-based tables (retention, vacuum, pruning).
7. Sharding (e.g. Citus) only when a single primary truly can't keep up.

## Major version upgrades
Rehearse on a restored copy: `pg_upgrade --check`, then `pg_upgrade --link` (fast, needs a fallback plan), or logical replication to a new cluster for near-zero downtime. Afterwards run `ANALYZE` (or `vacuumdb --all --analyze-in-stages`) and update extensions.

## Incidents
Stabilize → diagnose → fix → write a short postmortem (timeline, root cause, fix, prevention). Use `scripts/health_checks.sql`.

| Symptom | Check | Action |
|---|---|---|
| **Disk full** | WAL size, inactive replication slots (`pg_replication_slots`), logs, temp files, bloat | drop dead slots, rotate logs, add space. **Never delete files in the data directory by hand.** |
| **Everything blocked** | blocking tree (`pg_blocking_pids`) | `pg_cancel_backend(pid)` first, `pg_terminate_backend(pid)` if needed; find the migration or long transaction at the root |
| **Too many connections** | `pg_stat_activity` by state/app; idle in transaction | pooler, `idle_in_transaction_session_timeout`, fix connection leaks |
| **Sudden slowness** | `pg_stat_statements` delta, plan changes, missing `ANALYZE` after bulk load, autovacuum not keeping up | `ANALYZE`, fix the regressed query, check recent deploys/migrations |
| **Wraparound warnings** | `age(datfrozenxid)`, oldest tables by `age(relfrozenxid)` | `VACUUM (FREEZE, VERBOSE)` on the oldest tables now; remove whatever blocks vacuum (old transactions, slots, prepared transactions) |
| **Replica lag** | `pg_stat_replication`, long queries on replica | tune `hot_standby_feedback` / `max_standby_streaming_delay`, kill long replica queries |
