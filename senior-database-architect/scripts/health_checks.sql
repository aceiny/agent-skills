-- health_checks.sql — read-only operational health report for PostgreSQL 13+
-- Run:  psql "$DATABASE_URL" -X -f health_checks.sql
-- Some sections need pg_stat_statements; they are skipped with an error message if it's missing
-- (ON_ERROR_STOP is off, so the rest of the report still runs).

\pset pager off
\set ON_ERROR_STOP off
SET statement_timeout = '60s';
SET default_transaction_read_only = on;

\echo '== Connections by state'
SELECT state, count(*) AS connections, max(now() - state_change) AS longest_in_state
FROM pg_stat_activity WHERE backend_type = 'client backend'
GROUP BY state ORDER BY connections DESC;
SELECT current_setting('max_connections')::int AS max_connections,
       (SELECT count(*) FROM pg_stat_activity) AS current_total;

\echo '== Connections by application / user'
SELECT usename, application_name, client_addr, count(*) AS connections
FROM pg_stat_activity WHERE backend_type = 'client backend'
GROUP BY 1, 2, 3 ORDER BY connections DESC LIMIT 20;

\echo '== Long-running queries and transactions (> 1 min)'
SELECT pid, usename, application_name, state,
       now() - xact_start AS xact_age, now() - query_start AS query_age,
       wait_event_type, wait_event, left(query, 150) AS query
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND xact_start IS NOT NULL AND now() - xact_start > interval '1 minute'
ORDER BY xact_start;

\echo '== Idle in transaction (blocks vacuum and DDL)'
SELECT pid, usename, application_name, now() - state_change AS idle_for, left(query, 150) AS last_query
FROM pg_stat_activity WHERE state LIKE 'idle in transaction%' ORDER BY state_change;

\echo '== Blocking tree (who blocks whom)'
SELECT blocked.pid AS blocked_pid, left(blocked.query, 100) AS blocked_query,
       now() - blocked.query_start AS waiting_for,
       blocking.pid AS blocking_pid, blocking.state AS blocking_state, left(blocking.query, 100) AS blocking_query
FROM pg_stat_activity blocked
JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid) ON true
JOIN pg_stat_activity blocking ON blocking.pid = b.pid
ORDER BY waiting_for DESC;

\echo '== Cache hit ratio (aim for > 99% on OLTP)'
SELECT datname,
       round(100.0 * blks_hit / nullif(blks_hit + blks_read, 0), 2) AS cache_hit_pct,
       xact_commit, xact_rollback, deadlocks, temp_files, pg_size_pretty(temp_bytes) AS temp_bytes
FROM pg_stat_database WHERE datname = current_database();

\echo '== Dead tuples and vacuum status (top 20)'
SELECT schemaname, relname, n_live_tup, n_dead_tup,
       round(100.0 * n_dead_tup / nullif(n_live_tup + n_dead_tup, 0), 1) AS dead_pct,
       last_vacuum, last_autovacuum, last_analyze, last_autoanalyze
FROM pg_stat_user_tables ORDER BY n_dead_tup DESC LIMIT 20;

\echo '== Tables read mostly by sequential scans (possible missing indexes)'
SELECT schemaname, relname, seq_scan, seq_tup_read, idx_scan,
       pg_size_pretty(pg_relation_size(relid)) AS size
FROM pg_stat_user_tables
WHERE seq_scan > 0 AND pg_relation_size(relid) > 50 * 1024 * 1024
ORDER BY seq_tup_read DESC LIMIT 20;

\echo '== Unused indexes (since stats reset; excludes unique/PK)'
SELECT s.schemaname, s.relname AS table, s.indexrelname AS index, s.idx_scan,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS size
FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0 AND NOT i.indisunique AND NOT i.indisprimary
ORDER BY pg_relation_size(s.indexrelid) DESC LIMIT 30;
SELECT stats_reset FROM pg_stat_database WHERE datname = current_database();

\echo '== Largest tables and indexes'
SELECT relname, relkind, pg_size_pretty(pg_total_relation_size(oid)) AS total
FROM pg_class WHERE relkind IN ('r','i','m','p') AND relnamespace NOT IN (SELECT oid FROM pg_namespace WHERE nspname IN ('pg_catalog','information_schema'))
ORDER BY pg_total_relation_size(oid) DESC LIMIT 20;

\echo '== Transaction ID wraparound (age > 1 billion needs attention; 2 billion is the hard limit)'
SELECT datname, age(datfrozenxid) AS xid_age,
       round(100.0 * age(datfrozenxid) / 2000000000, 1) AS pct_to_limit
FROM pg_database ORDER BY xid_age DESC;
SELECT c.oid::regclass AS table, age(c.relfrozenxid) AS xid_age
FROM pg_class c WHERE c.relkind IN ('r','m','t') ORDER BY age(c.relfrozenxid) DESC LIMIT 10;

\echo '== Replication slots (inactive slots retain WAL and can fill the disk)'
SELECT slot_name, slot_type, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal
FROM pg_replication_slots;

\echo '== Replication lag (on primary)'
SELECT client_addr, state, sync_state,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)) AS replay_lag_bytes,
       replay_lag
FROM pg_stat_replication;

\echo '== WAL archiving (backups)'
SELECT archived_count, last_archived_time, failed_count, last_failed_time, last_failed_wal
FROM pg_stat_archiver;

\echo '== Key settings'
SELECT name, setting, unit, source
FROM pg_settings
WHERE name IN ('shared_buffers','effective_cache_size','work_mem','maintenance_work_mem','max_connections',
               'random_page_cost','statement_timeout','lock_timeout','idle_in_transaction_session_timeout',
               'log_min_duration_statement','autovacuum','autovacuum_vacuum_scale_factor','max_wal_size',
               'checkpoint_timeout','wal_level','archive_mode','shared_preload_libraries','ssl','password_encryption')
ORDER BY name;

\echo '== Top queries by total time (needs pg_stat_statements)'
SELECT round(total_exec_time) AS total_ms, calls, round(mean_exec_time::numeric, 2) AS mean_ms, rows,
       left(regexp_replace(query, '\s+', ' ', 'g'), 160) AS query
FROM pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY total_exec_time DESC LIMIT 15;

RESET default_transaction_read_only;
