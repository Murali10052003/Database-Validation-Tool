-- Single-column numeric key, dense: the main table for parallel key-range compares.
-- Usage (from load_all.sql):  @@orders.sql <TABLE_NAME> <ROW_COUNT>
-- ROW_COUNT must be a multiple of 1000. Every value is derived from the row number n, so
-- postgres/orders.sql produces identical data without copying anything between databases.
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
  order_id       NUMBER(12)     NOT NULL,
  customer_code  VARCHAR2(20)   NOT NULL,
  customer_name  VARCHAR2(100),
  status         VARCHAR2(12)   NOT NULL,
  amount         NUMBER(14,2),
  big_amount     NUMBER(38,10),
  qty            NUMBER(9),
  rate           BINARY_DOUBLE,
  is_active      NUMBER(1),
  flag           CHAR(3),
  created_date   DATE,
  updated_ts     TIMESTAMP(6),
  note           VARCHAR2(200)
) NOLOGGING;

INSERT /*+ APPEND */ INTO &tbl
SELECT n,
       'C' || LPAD(TO_CHAR(MOD(n * 7, 1000003)), 8, '0'),
       UNISTR('\30C6\30B9\30C8\30AC-') || TO_CHAR(n),
       CASE MOD(n, 4) WHEN 0 THEN 'OPEN' WHEN 1 THEN 'SHIPPED' WHEN 2 THEN 'CLOSED'
                      ELSE 'RETURNED' END,
       MOD(n * 7919, 10000000) / 100,
       1234567890123456789012345678 + n + MOD(n, 9999) / 10000000000,
       MOD(n, 1000),
       TO_BINARY_DOUBLE(n) / 7,
       MOD(n, 2),
       CASE MOD(n, 3) WHEN 0 THEN 'Y' WHEN 1 THEN 'N' ELSE 'NA' END,
       DATE '2020-01-01' + MOD(n, 1500) + NUMTODSINTERVAL(MOD(n, 86400), 'SECOND'),
       TIMESTAMP '2021-01-01 00:00:00' + NUMTODSINTERVAL(n, 'SECOND')
         + NUMTODSINTERVAL(MOD(n * 13, 1000000) / 1000000, 'SECOND'),
       CASE WHEN MOD(n, 10) = 0 THEN NULL ELSE 'note ' || TO_CHAR(n) END
FROM (SELECT (a.r - 1) * 1000 + b.r AS n
        FROM (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= &n_rows / 1000) a
        CROSS JOIN (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= 1000) b);
COMMIT;

ALTER TABLE &tbl ADD CONSTRAINT &tbl._PK PRIMARY KEY (order_id);
ALTER TABLE &tbl LOGGING;
EXEC DBMS_STATS.GATHER_TABLE_STATS(USER, '&tbl')
