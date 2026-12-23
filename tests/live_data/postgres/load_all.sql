-- Loads the clean target data (identical to the Oracle source until anomalies are applied).
--   psql "host=<server>.postgres.database.azure.com dbname=<db> user=<user> sslmode=require" -f load_all.sql
-- Creates schema fdv_test (it matches the Oracle user FDV_TEST case-insensitively).
-- Remove the 10M block for a quicker first run.
\set ON_ERROR_STOP on
\timing on
CREATE SCHEMA IF NOT EXISTS fdv_test;
SET search_path TO fdv_test;

\set tbl fdv_orders_1m
\set n_rows 1000000
\ir orders.sql

\set tbl fdv_orders_10m
\set n_rows 10000000
\ir orders.sql

\set tbl fdv_order_lines_1m
\set n_rows 1000000
\ir order_lines.sql

\set tbl fdv_sparse_1m
\set n_rows 1000000
\ir sparse.sql

\ir edge_cases.sql

-- Planner estimates (exact right after ANALYZE); the validator's ETA uses these.
SELECT c.relname AS table_name, c.reltuples::bigint AS rows
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = 'fdv_test' AND c.relkind = 'r' ORDER BY c.relname;
