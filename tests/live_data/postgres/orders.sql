-- Same rows as oracle/orders.sql (every value is derived from the row number n).
-- Usage (from load_all.sql):  \set tbl fdv_orders_1m  \set n_rows 1000000  \ir orders.sql
\echo Loading :tbl with :n_rows rows
DROP TABLE IF EXISTS :tbl;

CREATE TABLE :tbl (
  order_id       bigint         NOT NULL,
  customer_code  varchar(20)    NOT NULL,
  customer_name  varchar(100),
  status         varchar(12)    NOT NULL,
  amount         numeric(14,2),
  big_amount     numeric(38,10),
  qty            integer,
  rate           double precision,
  is_active      boolean,
  flag           varchar(3),
  created_date   timestamp(0),
  updated_ts     timestamp(6),
  note           varchar(200)
);

INSERT INTO :tbl
SELECT n,
       'C' || lpad(((n * 7) % 1000003)::text, 8, '0'),
       U&'\30C6\30B9\30C8\30AC-' || n,
       CASE n % 4 WHEN 0 THEN 'OPEN' WHEN 1 THEN 'SHIPPED' WHEN 2 THEN 'CLOSED'
                  ELSE 'RETURNED' END,
       ((n * 7919) % 10000000) / 100.0,
       1234567890123456789012345678::numeric + n + (n % 9999)::numeric / 10000000000,
       n % 1000,
       n::double precision / 7,
       n % 2 = 1,
       CASE n % 3 WHEN 0 THEN 'Y' WHEN 1 THEN 'N' ELSE 'NA' END,
       timestamp '2020-01-01' + (n % 1500) * interval '1 day' + (n % 86400) * interval '1 second',
       timestamp '2021-01-01' + n * interval '1 second'
         + ((n * 13) % 1000000) * interval '1 microsecond',
       CASE WHEN n % 10 = 0 THEN NULL ELSE 'note ' || n END
FROM generate_series(1::bigint, :n_rows::bigint) AS g(n);

ALTER TABLE :tbl ADD PRIMARY KEY (order_id);
ANALYZE :tbl;
