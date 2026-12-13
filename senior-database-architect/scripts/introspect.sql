-- introspect.sql — read-only schema snapshot and design findings for PostgreSQL 12+
-- Run:  psql "$DATABASE_URL" -X -f introspect.sql
-- Safe on production: SELECTs on catalogs only, inside a READ ONLY transaction.
-- Scope: all non-system schemas. Large catalogs: add  AND n.nspname = 'public'  filters.

\pset pager off
\pset null '∅'
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '60s';

\echo '== 1. Server'
SELECT version() AS version, current_database() AS database, current_user AS connected_as,
       pg_size_pretty(pg_database_size(current_database())) AS db_size;

\echo '== 2. Tables (largest first)'
SELECT n.nspname AS schema, c.relname AS table,
       c.reltuples::bigint AS est_rows,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
       pg_size_pretty(pg_indexes_size(c.oid)) AS index_size,
       CASE c.relkind WHEN 'p' THEN 'partitioned' ELSE '' END AS kind
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
  AND NOT c.relispartition
ORDER BY pg_total_relation_size(c.oid) DESC
LIMIT 100;

\echo '== 3. Columns'
SELECT c.table_schema AS schema, c.table_name AS table, c.column_name AS column,
       c.data_type || COALESCE('(' || c.character_maximum_length || ')', '') AS type,
       c.is_nullable AS nullable, c.column_default AS default_value, c.is_identity AS identity
FROM information_schema.columns c
WHERE c.table_schema NOT IN ('pg_catalog','information_schema')
ORDER BY 1, 2, c.ordinal_position;

\echo '== 4. Constraints (PK / FK / UNIQUE / CHECK)'
SELECT n.nspname AS schema, t.relname AS table, con.conname AS name,
       CASE con.contype WHEN 'p' THEN 'PK' WHEN 'f' THEN 'FK' WHEN 'u' THEN 'UNIQUE' WHEN 'c' THEN 'CHECK' WHEN 'x' THEN 'EXCLUDE' END AS type,
       pg_get_constraintdef(con.oid) AS definition, con.convalidated AS validated
FROM pg_constraint con
JOIN pg_class t ON t.oid = con.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname NOT IN ('pg_catalog','information_schema')
ORDER BY 1, 2, 4, 3;

\echo '== 5. Indexes'
SELECT schemaname AS schema, tablename AS table, indexname AS index, indexdef AS definition
FROM pg_indexes
WHERE schemaname NOT IN ('pg_catalog','information_schema')
ORDER BY 1, 2, 3;

\echo '== 6. Enums, views, functions, triggers, extensions'
SELECT n.nspname AS schema, t.typname AS enum, string_agg(e.enumlabel, ', ' ORDER BY e.enumsortorder) AS values
FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid JOIN pg_namespace n ON n.oid = t.typnamespace
GROUP BY 1, 2 ORDER BY 1, 2;
SELECT schemaname AS schema, viewname AS view FROM pg_views WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1, 2;
SELECT schemaname AS schema, matviewname AS materialized_view FROM pg_matviews ORDER BY 1, 2;
SELECT event_object_schema AS schema, event_object_table AS table, trigger_name, action_timing, string_agg(event_manipulation, ',') AS events
FROM information_schema.triggers GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3;
SELECT extname, extversion FROM pg_extension ORDER BY 1;

\echo '== 7. Row-level security status'
SELECT n.nspname AS schema, c.relname AS table, c.relrowsecurity AS rls_enabled, c.relforcerowsecurity AS rls_forced,
       (SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) AS policies
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
ORDER BY 1, 2;

\echo '=================== FINDINGS ==================='

\echo '== F1. Tables without a primary key'
SELECT n.nspname AS schema, c.relname AS table
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
  AND NOT EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conrelid = c.oid AND con.contype = 'p')
ORDER BY 1, 2;

\echo '== F2. Foreign keys without a supporting index (leading columns)'
SELECT n.nspname AS schema, c.relname AS table, con.conname AS fk,
       pg_get_constraintdef(con.oid) AS definition,
       format('CREATE INDEX CONCURRENTLY %I ON %I.%I (%s);',
              left('ix_' || c.relname || '_' || string_agg(a.attname, '_' ORDER BY k.ord), 63),
              n.nspname, c.relname, string_agg(quote_ident(a.attname), ', ' ORDER BY k.ord)) AS suggested_fix
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
WHERE con.contype = 'f'
  AND NOT EXISTS (
    SELECT 1 FROM pg_index i
    WHERE i.indrelid = con.conrelid
      AND (i.indkey::int2[])[0:array_length(con.conkey, 1) - 1] @> con.conkey
      AND (i.indkey::int2[])[0:array_length(con.conkey, 1) - 1] <@ con.conkey)
GROUP BY n.nspname, c.relname, con.conname, con.oid
ORDER BY 1, 2;

\echo '== F3. Money-like columns stored as floating point'
SELECT table_schema AS schema, table_name AS table, column_name AS column, data_type
FROM information_schema.columns
WHERE table_schema NOT IN ('pg_catalog','information_schema')
  AND (table_schema, table_name) IN (SELECT table_schema, table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE')
  AND data_type IN ('real','double precision')
  AND column_name ~* '(price|amount|cost|total|balance|fee|salary|revenue|tax|discount|budget)'
ORDER BY 1, 2, 3;

\echo '== F4. Timestamps without time zone'
SELECT table_schema AS schema, table_name AS table, column_name AS column
FROM information_schema.columns
WHERE table_schema NOT IN ('pg_catalog','information_schema')
  AND (table_schema, table_name) IN (SELECT table_schema, table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE') AND data_type = 'timestamp without time zone'
ORDER BY 1, 2, 3;

\echo '== F5. json (not jsonb) columns'
SELECT table_schema AS schema, table_name AS table, column_name AS column
FROM information_schema.columns
WHERE table_schema NOT IN ('pg_catalog','information_schema')
  AND (table_schema, table_name) IN (SELECT table_schema, table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE') AND data_type = 'json'
ORDER BY 1, 2, 3;

\echo '== F6. Likely FK columns (name ends in _id) without a foreign key'
SELECT c.table_schema AS schema, c.table_name AS table, c.column_name AS column
FROM information_schema.columns c
WHERE c.table_schema NOT IN ('pg_catalog','information_schema')
  AND c.column_name ~ '_id$'
  AND NOT EXISTS (
    SELECT 1 FROM information_schema.key_column_usage k
    JOIN information_schema.table_constraints tc
      ON tc.constraint_name = k.constraint_name AND tc.table_schema = k.table_schema
    WHERE k.table_schema = c.table_schema AND k.table_name = c.table_name AND k.column_name = c.column_name
      AND tc.constraint_type IN ('FOREIGN KEY','PRIMARY KEY'))
ORDER BY 1, 2, 3;

\echo '== F7. Duplicate indexes (same table, same columns, same predicate)'
SELECT n.nspname AS schema, c.relname AS table,
       array_agg(ic.relname ORDER BY ic.relname) AS duplicate_indexes,
       pg_size_pretty(sum(pg_relation_size(i.indexrelid))) AS total_size
FROM pg_index i
JOIN pg_class c  ON c.oid = i.indrelid
JOIN pg_class ic ON ic.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog','information_schema')
GROUP BY n.nspname, c.relname, i.indkey::text, COALESCE(pg_get_expr(i.indexprs, i.indrelid), ''), COALESCE(pg_get_expr(i.indpred, i.indrelid), ''), i.indclass::text
HAVING count(*) > 1;

\echo '== F8. Invalid indexes (failed CONCURRENTLY builds)'
SELECT n.nspname AS schema, c.relname AS index
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid;

\echo '== F9. Constraints added NOT VALID and never validated'
SELECT conrelid::regclass AS table, conname AS constraint, pg_get_constraintdef(oid) AS definition
FROM pg_constraint WHERE NOT convalidated;

\echo '== F10. Nullable columns that are never null (candidates for NOT NULL; statistics-based)'
SELECT s.schemaname AS schema, s.tablename AS table, s.attname AS column
FROM pg_stats s
JOIN information_schema.columns c
  ON c.table_schema = s.schemaname AND c.table_name = s.tablename AND c.column_name = s.attname
WHERE s.schemaname NOT IN ('pg_catalog','information_schema')
  AND s.null_frac = 0 AND c.is_nullable = 'YES'
ORDER BY 1, 2, 3
LIMIT 200;

\echo '== F11. Sequences close to exhaustion (int/serial overflow risk)'
SELECT schemaname AS schema, sequencename AS sequence, data_type, last_value, max_value,
       round(100.0 * last_value / max_value, 2) AS pct_used
FROM pg_sequences
WHERE last_value IS NOT NULL AND last_value::numeric / max_value > 0.5
ORDER BY pct_used DESC;
SELECT c.table_schema, c.table_name, c.column_name, c.data_type
FROM information_schema.columns c
WHERE c.table_schema NOT IN ('pg_catalog','information_schema')
  AND c.data_type = 'integer' AND (c.column_default LIKE 'nextval%' OR c.is_identity = 'YES');

\echo '== F12. Tables with RLS disabled in schemas exposed to an API (Supabase/PostgREST: public)'
SELECT n.nspname AS schema, c.relname AS table
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r','p') AND n.nspname = 'public' AND NOT c.relrowsecurity
  AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('anon','authenticated'));

\echo '== F13. Roles with dangerous attributes'
SELECT rolname, rolsuper AS superuser, rolcreaterole AS createrole, rolcreatedb AS createdb, rolbypassrls AS bypass_rls, rolcanlogin AS can_login
FROM pg_roles
WHERE rolname !~ '^pg_' AND (rolsuper OR rolbypassrls OR rolcreaterole)
ORDER BY 1;

ROLLBACK;
