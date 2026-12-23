-- Skewed key distribution: the first 90% of keys are dense (1..0.9N), the last 10% are spread
-- out (n * 1,000,000). Checks that the planner's key ranges still cover the sparse tail.
-- Usage:  @@sparse.sql <TABLE_NAME> <ROW_COUNT>   (ROW_COUNT a multiple of 1000)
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
  id       NUMBER(15)    NOT NULL,
  payload  VARCHAR2(40),
  amount   NUMBER(12,2)
) NOLOGGING;

INSERT /*+ APPEND */ INTO &tbl
SELECT CASE WHEN n <= &n_rows * 9 / 10 THEN n ELSE n * 1000000 END,
       'payload ' || TO_CHAR(n),
       MOD(n * 53, 1000000) / 100
FROM (SELECT (a.r - 1) * 1000 + b.r AS n
        FROM (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= &n_rows / 1000) a
        CROSS JOIN (SELECT LEVEL AS r FROM dual CONNECT BY LEVEL <= 1000) b);
COMMIT;

ALTER TABLE &tbl ADD CONSTRAINT &tbl._PK PRIMARY KEY (id);
ALTER TABLE &tbl LOGGING;
EXEC DBMS_STATS.GATHER_TABLE_STATS(USER, '&tbl')
