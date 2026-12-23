-- Same rows as oracle/sparse.sql.
\echo Loading :tbl with :n_rows rows
DROP TABLE IF EXISTS :tbl;

CREATE TABLE :tbl (
  id       bigint        NOT NULL,
  payload  varchar(40),
  amount   numeric(12,2)
);

INSERT INTO :tbl
SELECT CASE WHEN n <= :n_rows::bigint * 9 / 10 THEN n ELSE n * 1000000 END,
       'payload ' || n,
       ((n * 53) % 1000000) / 100.0
FROM generate_series(1::bigint, :n_rows::bigint) AS g(n);

ALTER TABLE :tbl ADD PRIMARY KEY (id);
ANALYZE :tbl;
