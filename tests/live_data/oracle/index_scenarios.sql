-- Key / index scenarios (source side). The data is identical to postgres/index_scenarios.sql;
-- only the key, its index and the statistics differ, so every allowed comparison should PASS.
--   sqlplus fdv_test/<password>@//<host>:1521/FREEPDB1 @index_scenarios.sql
--
-- Table                      Rows        Oracle key                          PostgreSQL key                   Expected (threshold 10M)
-- FDV_IDX_BIG_NOIDX          10,500,000  PK RELY DISABLE NOVALIDATE, no index no PK, no index                 BLOCKED (both sides)
-- FDV_IDX_BIG_SRC_NOIDX      10,500,000  PK DISABLE, no index                PK (indexed)                     BLOCKED (Oracle side)
-- FDV_IDX_BIG_TGT_NOIDX      10,500,000  PK (indexed)                        no PK, no index                  BLOCKED (PostgreSQL side)
-- FDV_IDX_SMALL_NOIDX         1,000,000  PK RELY DISABLE NOVALIDATE, no index no PK, no index                 WARNING (both sides)
-- FDV_IDX_UNUSABLE            1,000,000  PK, index UNUSABLE                  PK (indexed)                     WARNING (Oracle side)
-- FDV_IDX_NONUNIQUE           1,000,000  PK enforced by a NON-unique index   PK (indexed)                     no warning
-- FDV_IDX_NOSTATS             1,000,000  PK RELY DISABLE NOVALIDATE, no stats no PK, no index, no stats       BLOCKED (row count unknown)
-- FDV_IDX_COMPOSITE           1,000,000  PK (ORDER_ID, LINE_NO), indexed     unique index (line_no, order_id) WARNING (PostgreSQL: wrong column order)
-- FDV_IDX_TGT_INVALID         1,000,000  PK (indexed)                        no PK, only an INVALID index     WARNING (PostgreSQL side)
-- Indexed big table for comparison: FDV_ORDERS_10M (15M rows, PK indexed on both sides) -> no warning.
SET ECHO OFF FEEDBACK ON TIMING ON VERIFY OFF SERVEROUTPUT ON
WHENEVER SQLERROR EXIT SQL.SQLCODE

DECLARE
  PROCEDURE drop_if(p VARCHAR2) IS
  BEGIN
    EXECUTE IMMEDIATE 'DROP TABLE ' || p || ' PURGE';
  EXCEPTION WHEN OTHERS THEN
    IF SQLCODE != -942 THEN RAISE; END IF;
  END;

  PROCEDURE make(p VARCHAR2, p_rows PLS_INTEGER) IS
  BEGIN
    drop_if(p);
    EXECUTE IMMEDIATE 'CREATE TABLE ' || p || ' (id NUMBER(12) NOT NULL, code VARCHAR2(20), '
      || 'amount NUMBER(12,2), created_ts TIMESTAMP(6), note VARCHAR2(40)) NOLOGGING';
    EXECUTE IMMEDIATE 'INSERT /*+ APPEND */ INTO ' || p || q'[
      SELECT n, 'K' || TO_CHAR(MOD(n * 7, 1000003)), MOD(n * 7919, 10000000) / 100,
             TIMESTAMP '2022-01-01 00:00:00' + NUMTODSINTERVAL(n, 'SECOND'),
             CASE WHEN MOD(n, 10) = 0 THEN NULL ELSE 'row ' || TO_CHAR(n) END
      FROM (SELECT (a.r - 1) * 1000 + b.r AS n
              FROM (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= ]' || (p_rows / 1000) || q'[) a
              CROSS JOIN (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= 1000) b)]';
    COMMIT;
    EXECUTE IMMEDIATE 'ALTER TABLE ' || p || ' LOGGING';
    DBMS_OUTPUT.PUT_LINE(p || ': ' || p_rows || ' rows');
  END;

  PROCEDURE make_composite(p VARCHAR2, p_rows PLS_INTEGER) IS
  BEGIN
    drop_if(p);
    EXECUTE IMMEDIATE 'CREATE TABLE ' || p || ' (order_id NUMBER(12) NOT NULL, '
      || 'line_no NUMBER(3) NOT NULL, amount NUMBER(12,2)) NOLOGGING';
    EXECUTE IMMEDIATE 'INSERT /*+ APPEND */ INTO ' || p || q'[
      SELECT CEIL(n / 5), MOD(n - 1, 5) + 1, MOD(n * 97, 100000) / 100
      FROM (SELECT (a.r - 1) * 1000 + b.r AS n
              FROM (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= ]' || (p_rows / 1000) || q'[) a
              CROSS JOIN (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= 1000) b)]';
    COMMIT;
    EXECUTE IMMEDIATE 'ALTER TABLE ' || p || ' LOGGING';
    DBMS_OUTPUT.PUT_LINE(p || ': ' || p_rows || ' rows');
  END;

  PROCEDURE run(p_sql VARCHAR2) IS
  BEGIN
    EXECUTE IMMEDIATE p_sql;
  END;
BEGIN
  make('FDV_IDX_BIG_NOIDX', 10500000);
  run('ALTER TABLE FDV_IDX_BIG_NOIDX ADD CONSTRAINT FDV_IDX_BIG_NOIDX_PK '
      || 'PRIMARY KEY (id) RELY DISABLE NOVALIDATE');

  make('FDV_IDX_BIG_SRC_NOIDX', 10500000);
  run('ALTER TABLE FDV_IDX_BIG_SRC_NOIDX ADD CONSTRAINT FDV_IDX_BIG_SRC_NOIDX_PK '
      || 'PRIMARY KEY (id) DISABLE');

  make('FDV_IDX_BIG_TGT_NOIDX', 10500000);
  run('ALTER TABLE FDV_IDX_BIG_TGT_NOIDX ADD CONSTRAINT FDV_IDX_BIG_TGT_NOIDX_PK PRIMARY KEY (id)');

  make('FDV_IDX_SMALL_NOIDX', 1000000);
  run('ALTER TABLE FDV_IDX_SMALL_NOIDX ADD CONSTRAINT FDV_IDX_SMALL_NOIDX_PK '
      || 'PRIMARY KEY (id) RELY DISABLE NOVALIDATE');

  make('FDV_IDX_UNUSABLE', 1000000);
  run('ALTER TABLE FDV_IDX_UNUSABLE ADD CONSTRAINT FDV_IDX_UNUSABLE_PK PRIMARY KEY (id)');

  make('FDV_IDX_NONUNIQUE', 1000000);
  run('CREATE INDEX FDV_IDX_NONUNIQUE_IX ON FDV_IDX_NONUNIQUE (id)');
  run('ALTER TABLE FDV_IDX_NONUNIQUE ADD CONSTRAINT FDV_IDX_NONUNIQUE_PK '
      || 'PRIMARY KEY (id) USING INDEX FDV_IDX_NONUNIQUE_IX');

  make('FDV_IDX_NOSTATS', 1000000);
  run('ALTER TABLE FDV_IDX_NOSTATS ADD CONSTRAINT FDV_IDX_NOSTATS_PK '
      || 'PRIMARY KEY (id) RELY DISABLE NOVALIDATE');

  make_composite('FDV_IDX_COMPOSITE', 1000000);
  run('ALTER TABLE FDV_IDX_COMPOSITE ADD CONSTRAINT FDV_IDX_COMPOSITE_PK '
      || 'PRIMARY KEY (order_id, line_no)');

  make('FDV_IDX_TGT_INVALID', 1000000);
  run('ALTER TABLE FDV_IDX_TGT_INVALID ADD CONSTRAINT FDV_IDX_TGT_INVALID_PK PRIMARY KEY (id)');
END;
/

-- Statistics: gathered for every table except FDV_IDX_NOSTATS, whose statistics are removed and
-- locked (the automatic job must not gather them back).
BEGIN
  FOR t IN (SELECT table_name FROM user_tables
             WHERE table_name LIKE 'FDV\_IDX\_%' ESCAPE '\' AND table_name != 'FDV_IDX_NOSTATS') LOOP
    DBMS_STATS.GATHER_TABLE_STATS(USER, t.table_name);
  END LOOP;
  DBMS_STATS.UNLOCK_TABLE_STATS(USER, 'FDV_IDX_NOSTATS');
  DBMS_STATS.DELETE_TABLE_STATS(USER, 'FDV_IDX_NOSTATS');
  DBMS_STATS.LOCK_TABLE_STATS(USER, 'FDV_IDX_NOSTATS');
END;
/

-- Made unusable after the statistics, so gathering them does not touch it.
ALTER INDEX FDV_IDX_UNUSABLE_PK UNUSABLE;

COLUMN table_name FORMAT A24
COLUMN constraint_name FORMAT A26
COLUMN index_name FORMAT A24
SELECT t.table_name, t.num_rows, c.constraint_name, c.status, c.validated, c.rely,
       c.index_name, i.uniqueness, i.status AS index_status
  FROM user_tables t
  LEFT JOIN user_constraints c ON c.table_name = t.table_name AND c.constraint_type = 'P'
  LEFT JOIN user_indexes i ON i.index_name = c.index_name
 WHERE t.table_name LIKE 'FDV\_IDX\_%' ESCAPE '\'
 ORDER BY t.table_name;
EXIT
