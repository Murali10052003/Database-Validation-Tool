-- Same rows as oracle/order_lines.sql.
\echo Loading :tbl with :n_rows rows
DROP TABLE IF EXISTS :tbl;

CREATE TABLE :tbl (
  order_id      bigint        NOT NULL,
  line_no       smallint      NOT NULL,
  product_code  varchar(20)   NOT NULL,
  line_amount   numeric(12,2),
  shipped_ts    timestamp(6)
);

INSERT INTO :tbl
SELECT (n + 4) / 5,
       (n - 1) % 5 + 1,
       'P' || lpad(((n * 31) % 50000)::text, 6, '0'),
       ((n * 97) % 100000) / 100.0,
       timestamp '2022-06-01' + (n * 3) * interval '1 second'
FROM generate_series(1::bigint, :n_rows::bigint) AS g(n);

ALTER TABLE :tbl ADD PRIMARY KEY (order_id, line_no);
ANALYZE :tbl;
