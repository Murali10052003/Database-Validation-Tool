-- Composite key (ORDER_ID, LINE_NO): five lines per order. Composite-key tables are compared
-- by a single worker (no key-range split).
-- Usage:  @@order_lines.sql <TABLE_NAME> <ROW_COUNT>   (ROW_COUNT a multiple of 1000)
DEFINE tbl = &1
DEFINE n_rows = &2

PROMPT Loading &tbl with &n_rows rows
BEGIN
  EXECUTE IMMEDIATE 'DROP TABLE &tbl PURGE';
EXCEPTION WHEN OTHERS THEN
  IF SQLCODE != -942 THEN RAISE; END IF;
END;
/

CREATE TABLE &tbl (
  order_id      NUMBER(12)    NOT NULL,
  line_no       NUMBER(3)     NOT NULL,
  product_code  VARCHAR2(20)  NOT NULL,
  line_amount   NUMBER(12,2),
  shipped_ts    TIMESTAMP(6)
) NOLOGGING;

INSERT /*+ APPEND */ INTO &tbl
SELECT CEIL(n / 5),
       MOD(n - 1, 5) + 1,
       'P' || LPAD(TO_CHAR(MOD(n * 31, 50000)), 6, '0'),
       MOD(n * 97, 100000) / 100,
       TIMESTAMP '2022-06-01 00:00:00' + NUMTODSINTERVAL(n * 3, 'SECOND')
FROM (SELECT (a.r - 1) * 1000 + b.r AS n
        FROM (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= &n_rows / 1000) a
        CROSS JOIN (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= 1000) b);
COMMIT;

ALTER TABLE &tbl ADD CONSTRAINT &tbl._PK PRIMARY KEY (order_id, line_no);
ALTER TABLE &tbl LOGGING;
EXEC DBMS_STATS.GATHER_TABLE_STATS(USER, '&tbl')
