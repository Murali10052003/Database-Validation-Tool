-- Same rows as oracle/edge_cases.sql, with the usual migrated types.
\echo Loading edge-case tables
DROP TABLE IF EXISTS fdv_edge_cases, fdv_unique_key, fdv_no_key, fdv_dup_keys;

CREATE TABLE fdv_edge_cases (
  code   varchar(10)  PRIMARY KEY,   -- Oracle CHAR(10): stored without the padding
  ts9    timestamp(6),               -- Oracle TIMESTAMP(9)
  tstz   timestamptz,
  doc    text,                       -- Oracle CLOB
  guid   uuid,                       -- Oracle RAW(16)
  label  varchar(50)
);
-- Oracle's .1234567 rounds to .123457 at microsecond precision.
INSERT INTO fdv_edge_cases
SELECT 'K' || lpad(n::text, 5, '0'),
       timestamp '2022-01-01' + n * interval '1 second'
         + CASE WHEN n % 2 = 0 THEN interval '0.123457 second' ELSE interval '0.123456 second' END,
       timestamptz '2022-01-01 00:00:00+05:30' + n * interval '1 second',
       'document ' || n,
       lpad(to_hex(n), 32, '0')::uuid,
       'label ' || n || '  '
FROM generate_series(1, 1000) AS g(n);

CREATE TABLE fdv_unique_key (
  email      varchar(100) NOT NULL UNIQUE,
  seq_no     integer,
  full_name  varchar(100),
  score      integer
);
INSERT INTO fdv_unique_key
SELECT 'user' || lpad(n::text, 5, '0') || '@example.com', n, 'User ' || n, (n * 17) % 1000
FROM generate_series(1, 10000) AS g(n);

CREATE TABLE fdv_no_key (
  id   integer,
  val  varchar(40)
);
INSERT INTO fdv_no_key SELECT n, 'value ' || n FROM generate_series(1, 1000) AS g(n);

-- No primary key on the target, so anomalies.sql can insert duplicate keys.
CREATE TABLE fdv_dup_keys (
  id   integer NOT NULL,
  val  varchar(40)
);
INSERT INTO fdv_dup_keys SELECT n, 'value ' || n FROM generate_series(1, 1000) AS g(n);

ANALYZE fdv_edge_cases, fdv_unique_key, fdv_no_key, fdv_dup_keys;
