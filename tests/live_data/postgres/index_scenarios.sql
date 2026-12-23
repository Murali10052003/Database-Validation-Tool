-- Key / index scenarios (target side). Same rows as oracle/index_scenarios.sql; the expected
-- results are listed there. PostgreSQL cannot have a primary key without an index, so "no index"
-- here means no primary key and no index at all.
--   psql "<connection>" -f index_scenarios.sql
\set ON_ERROR_STOP on
\timing on
SET search_path TO fdv_test;

CREATE OR REPLACE PROCEDURE pg_temp.fdv_make(t text, n_rows bigint, no_stats boolean DEFAULT false)
LANGUAGE plpgsql AS $$
BEGIN
  EXECUTE format('DROP TABLE IF EXISTS %I', t);
  EXECUTE format('CREATE TABLE %I (id bigint NOT NULL, code varchar(20), amount numeric(12,2), '
                 'created_ts timestamp(6), note varchar(40))%s',
                 t, CASE WHEN no_stats THEN ' WITH (autovacuum_enabled = false)' ELSE '' END);
  EXECUTE format($q$INSERT INTO %I
    SELECT n, 'K' || ((n * 7) %% 1000003), ((n * 7919) %% 10000000) / 100.0,
           timestamp '2022-01-01' + n * interval '1 second',
           CASE WHEN n %% 10 = 0 THEN NULL ELSE 'row ' || n END
    FROM generate_series(1::bigint, %s) AS g(n)$q$, t, n_rows);
  RAISE NOTICE '%: % rows', t, n_rows;
END $$;

-- No primary key, no index.
CALL pg_temp.fdv_make('fdv_idx_big_noidx', 10500000);

-- Indexed here; only Oracle has no index.
CALL pg_temp.fdv_make('fdv_idx_big_src_noidx', 10500000);
ALTER TABLE fdv_idx_big_src_noidx ADD PRIMARY KEY (id);

-- No primary key, no index; Oracle is indexed.
CALL pg_temp.fdv_make('fdv_idx_big_tgt_noidx', 10500000);

CALL pg_temp.fdv_make('fdv_idx_small_noidx', 1000000);

CALL pg_temp.fdv_make('fdv_idx_unusable', 1000000);
ALTER TABLE fdv_idx_unusable ADD PRIMARY KEY (id);

CALL pg_temp.fdv_make('fdv_idx_nonunique', 1000000);
ALTER TABLE fdv_idx_nonunique ADD PRIMARY KEY (id);

-- No primary key, no index, autovacuum off and never analysed: no row-count statistics.
CALL pg_temp.fdv_make('fdv_idx_nostats', 1000000, true);

-- Composite key: only a unique index with the columns in the WRONG order (line_no, order_id),
-- which cannot serve ORDER BY order_id, line_no.
DROP TABLE IF EXISTS fdv_idx_composite;
CREATE TABLE fdv_idx_composite (order_id bigint NOT NULL, line_no integer NOT NULL,
                                amount numeric(12,2));
INSERT INTO fdv_idx_composite
SELECT (n + 4) / 5, ((n - 1) % 5) + 1, ((n * 97) % 100000) / 100.0
FROM generate_series(1::bigint, 1000000) AS g(n);
CREATE UNIQUE INDEX fdv_idx_composite_rev ON fdv_idx_composite (line_no, order_id);

-- Only an INVALID unique index: CREATE INDEX CONCURRENTLY fails on a duplicate and leaves the
-- index behind marked invalid; the duplicate is then removed so the data matches Oracle again.
CALL pg_temp.fdv_make('fdv_idx_tgt_invalid', 1000000);
INSERT INTO fdv_idx_tgt_invalid SELECT * FROM fdv_idx_tgt_invalid WHERE id = 1;
\set ON_ERROR_STOP off
CREATE UNIQUE INDEX CONCURRENTLY fdv_idx_tgt_invalid_uq ON fdv_idx_tgt_invalid (id);
\set ON_ERROR_STOP on
DELETE FROM fdv_idx_tgt_invalid
 WHERE ctid = (SELECT ctid FROM fdv_idx_tgt_invalid WHERE id = 1 LIMIT 1);

ANALYZE fdv_idx_big_noidx, fdv_idx_big_src_noidx, fdv_idx_big_tgt_noidx, fdv_idx_small_noidx,
        fdv_idx_unusable, fdv_idx_nonunique, fdv_idx_composite, fdv_idx_tgt_invalid;

SELECT c.relname AS table_name, c.reltuples::bigint AS stats_rows,
       (SELECT conname FROM pg_constraint WHERE conrelid = c.oid AND contype = 'p') AS primary_key,
       (SELECT string_agg(i.indexrelid::regclass::text || ' valid=' || i.indisvalid
                          || ' unique=' || i.indisunique, '; ')
          FROM pg_index i WHERE i.indrelid = c.oid) AS indexes
  FROM pg_class c JOIN pg_namespace s ON s.oid = c.relnamespace
 WHERE s.nspname = 'fdv_test' AND c.relname LIKE 'fdv\_idx\_%' AND c.relkind = 'r'
 ORDER BY c.relname;
