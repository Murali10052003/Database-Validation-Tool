-- Target-side anomalies. Run after load_all.sql and after a clean baseline compare.
--   psql "<connection>" -f anomalies.sql
-- The expected results are in ../README.md. Tables that were not loaded are skipped.
\set ON_ERROR_STOP on
SET search_path TO fdv_test;

CREATE OR REPLACE PROCEDURE pg_temp.fdv_apply(p_table text, p_sql text)
LANGUAGE plpgsql AS $$
DECLARE
  affected bigint;
BEGIN
  IF to_regclass(p_table) IS NULL THEN
    RAISE NOTICE '%: not loaded, skipped', p_table;
    RETURN;
  END IF;
  EXECUTE replace(p_sql, '#T', quote_ident(p_table));
  GET DIAGNOSTICS affected = ROW_COUNT;
  RAISE NOTICE '%: % row(s): %', p_table, affected, p_sql;
END $$;

-- Orders: r = order_id % 100000 picks N/100000 rows per anomaly (10 for 1M, 100 for 10M).
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['fdv_orders_1m', 'fdv_orders_10m'] LOOP
    -- MISSING_IN_TARGET
    CALL pg_temp.fdv_apply(t, 'DELETE FROM #T WHERE order_id % 100000 = 11');
    CALL pg_temp.fdv_apply(t, 'DELETE FROM #T WHERE order_id = 1');
    -- CHANGED, one differing column each
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET rate = rate + 0.001 WHERE order_id % 100000 = 12');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET is_active = NOT is_active WHERE order_id % 100000 = 13');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET created_date = created_date + interval ''1 second'' WHERE order_id % 100000 = 14');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET amount = amount + 0.01 WHERE order_id % 100000 = 22');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET customer_code = customer_code || '' '' WHERE order_id % 100000 = 55');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET updated_ts = updated_ts + interval ''1 microsecond'' WHERE order_id % 100000 = 66');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET big_amount = big_amount + 0.0000000001 WHERE order_id % 100000 = 77');
    -- Same text in Unicode NFD (decomposed); with the default unicode_nfc=false it is CHANGED
    -- in CUSTOMER_NAME (with unicode_nfc=true it would match)
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET customer_name = replace(customer_name, U&''\30AC'', U&''\30AB\3099'') WHERE order_id % 100000 = 88');
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET status = lower(status) WHERE order_id % 100000 = 99');
    -- CHANGED, two differing columns
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET status = ''CANCELLED'', note = ''edited'' WHERE order_id % 100000 = 33');
    -- CHANGED, the last key of the table
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET amount = amount + 100 WHERE order_id = (SELECT max(order_id) FROM #T)');
    -- NOT a mismatch: '' here, NULL in Oracle (empty_string_is_null)
    CALL pg_temp.fdv_apply(t, 'UPDATE #T SET note = '''' WHERE order_id % 100000 = 40');
    -- EXTRA_IN_TARGET after the last source key (N/100000 rows)
    CALL pg_temp.fdv_apply(t, 'INSERT INTO #T (order_id, customer_code, status) '
      'SELECT n, ''EXTRA'', ''OPEN'' FROM (SELECT max(order_id) AS m FROM #T) s, '
      'generate_series(s.m + 1, s.m + s.m / 100000) AS g(n)');
  END LOOP;
END $$;

-- Order lines (composite key): k = N/100000 orders per anomaly.
CALL pg_temp.fdv_apply('fdv_order_lines_1m',
  'DELETE FROM #T WHERE order_id % 20000 = 7 AND line_no = 3');
CALL pg_temp.fdv_apply('fdv_order_lines_1m',
  'UPDATE #T SET line_amount = line_amount + 1 WHERE order_id % 20000 = 8');
CALL pg_temp.fdv_apply('fdv_order_lines_1m',
  'INSERT INTO #T SELECT order_id, 6, product_code, line_amount, shipped_ts FROM #T '
  'WHERE order_id % 20000 = 9 AND line_no = 1');

-- Sparse keys (assumes the 1M load, so dense keys stay below 1,000,000): a missing dense key,
-- an extra key in a gap of the sparse tail, an extra key after the last one, and changes in
-- the sparse tail (N/100000 rows).
CALL pg_temp.fdv_apply('fdv_sparse_1m',
  'UPDATE #T SET amount = amount + 1 WHERE id > 1000000 AND (id / 1000000) % 10000 = 0');
CALL pg_temp.fdv_apply('fdv_sparse_1m',
  'DELETE FROM #T WHERE id = (SELECT max(id) FROM #T WHERE id < 1000000) / 2');
CALL pg_temp.fdv_apply('fdv_sparse_1m',
  'INSERT INTO #T SELECT max(id) - 500000, ''gap row'', 1 FROM #T');
CALL pg_temp.fdv_apply('fdv_sparse_1m',
  'INSERT INTO #T SELECT max(id) + 1000000, ''tail row'', 1 FROM #T');

-- Edge cases
CALL pg_temp.fdv_apply('fdv_edge_cases',
  'UPDATE #T SET ts9 = ts9 + interval ''1 microsecond'' WHERE code = ''K00005''');
CALL pg_temp.fdv_apply('fdv_edge_cases',
  'UPDATE #T SET label = ''label 9 edited'' WHERE code = ''K00009''');
CALL pg_temp.fdv_apply('fdv_edge_cases', 'DELETE FROM #T WHERE code = ''K00008''');
-- Not detectable: the CLOB column is omitted from the comparison
CALL pg_temp.fdv_apply('fdv_edge_cases',
  'UPDATE #T SET doc = ''changed document'' WHERE code = ''K00006''');
-- Detected: time zone columns are compared as UTC instants, so +1 hour shows as a difference
-- in TSTZ (changed_columns = ["TSTZ"]).
CALL pg_temp.fdv_apply('fdv_edge_cases',
  'UPDATE #T SET tstz = tstz + interval ''1 hour'' WHERE code = ''K00007''');

CALL pg_temp.fdv_apply('fdv_unique_key',
  'UPDATE #T SET score = score + 1 WHERE seq_no % 2000 = 0');

CALL pg_temp.fdv_apply('fdv_dup_keys',
  'INSERT INTO #T SELECT id, val FROM #T WHERE id IN (10, 20, 30)');

ANALYZE;
