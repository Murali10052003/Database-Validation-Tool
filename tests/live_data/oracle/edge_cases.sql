-- Small tables for type and key edge cases.
PROMPT Loading edge-case tables
BEGIN
  FOR t IN (SELECT table_name FROM user_tables
             WHERE table_name IN ('FDV_EDGE_CASES', 'FDV_UNIQUE_KEY', 'FDV_NO_KEY',
                                  'FDV_DUP_KEYS')) LOOP
    EXECUTE IMMEDIATE 'DROP TABLE ' || t.table_name || ' PURGE';
  END LOOP;
END;
/

-- CHAR(10) key (target is varchar), TIMESTAMP(9) (target timestamp(6)), a time zone column
-- (compared as a UTC instant) and a CLOB (omitted from the comparison), RAW(16) against uuid.
CREATE TABLE fdv_edge_cases (
  code   CHAR(10)  NOT NULL,
  ts9    TIMESTAMP(9),
  tstz   TIMESTAMP(6) WITH TIME ZONE,
  doc    CLOB,
  guid   RAW(16),
  label  VARCHAR2(50),
  CONSTRAINT fdv_edge_cases_pk PRIMARY KEY (code)
);
-- Even rows have 7 fractional digits (.1234567): compared after rounding to microseconds.
INSERT INTO fdv_edge_cases
SELECT 'K' || LPAD(TO_CHAR(LEVEL), 5, '0'),
       TIMESTAMP '2022-01-01 00:00:00' + NUMTODSINTERVAL(LEVEL, 'SECOND')
         + NUMTODSINTERVAL(CASE WHEN MOD(LEVEL, 2) = 0 THEN 0.1234567 ELSE 0.123456 END,
                           'SECOND'),
       FROM_TZ(TIMESTAMP '2022-01-01 00:00:00' + NUMTODSINTERVAL(LEVEL, 'SECOND'), '+05:30'),
       TO_CLOB('document ' || TO_CHAR(LEVEL)),
       HEXTORAW(LPAD(TO_CHAR(LEVEL, 'FMXXXXXXXX'), 32, '0')),
       'label ' || TO_CHAR(LEVEL) || '  '
FROM dual CONNECT BY LEVEL <= 1000;

-- No primary key: the unique constraint on a NOT NULL column becomes the comparison key.
CREATE TABLE fdv_unique_key (
  email      VARCHAR2(100) NOT NULL,
  seq_no     NUMBER(9),
  full_name  VARCHAR2(100),
  score      NUMBER(5),
  CONSTRAINT fdv_unique_key_uq UNIQUE (email)
);
INSERT INTO fdv_unique_key
SELECT 'user' || LPAD(TO_CHAR(LEVEL), 5, '0') || '@example.com', LEVEL,
       'User ' || TO_CHAR(LEVEL), MOD(LEVEL * 17, 1000)
FROM dual CONNECT BY LEVEL <= 10000;

-- No primary key and no unique constraint: expected NOT_SUPPORTED.
CREATE TABLE fdv_no_key (
  id   NUMBER(9),
  val  VARCHAR2(40)
);
INSERT INTO fdv_no_key
SELECT LEVEL, 'value ' || TO_CHAR(LEVEL) FROM dual CONNECT BY LEVEL <= 1000;

-- Primary key here, none on the target, which gets duplicate keys.
CREATE TABLE fdv_dup_keys (
  id   NUMBER(9)    NOT NULL,
  val  VARCHAR2(40),
  CONSTRAINT fdv_dup_keys_pk PRIMARY KEY (id)
);
INSERT INTO fdv_dup_keys
SELECT LEVEL, 'value ' || TO_CHAR(LEVEL) FROM dual CONNECT BY LEVEL <= 1000;
COMMIT;

BEGIN
  FOR t IN (SELECT table_name FROM user_tables
             WHERE table_name IN ('FDV_EDGE_CASES', 'FDV_UNIQUE_KEY', 'FDV_NO_KEY',
                                  'FDV_DUP_KEYS')) LOOP
    DBMS_STATS.GATHER_TABLE_STATS(USER, t.table_name);
  END LOOP;
END;
/
