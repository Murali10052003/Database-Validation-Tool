-- Multi-database demo (target side): two PostgreSQL databases with the same data as
-- oracle/multi_db.sql. Run while connected to any database the login can open (for example
-- postgres); the script creates mdb_finance and mdb_hr and switches between them with \c.
--   psql "host=<server> dbname=postgres user=<user> sslmode=require" -f multi_db.sql
--
-- Differences from Oracle that are inherent to PostgreSQL, not migration errors:
-- * mdb_finance.invoice.approver_id has NO foreign key: its parent (mdb_hr.employee) lives in
--   another database, and PostgreSQL cannot reference across databases.
-- * Both databases have public.audit_log / public.audit_detail with the same constraint name
--   audit_detail_fk.
\set ON_ERROR_STOP on

DROP DATABASE IF EXISTS mdb_finance WITH (FORCE);
DROP DATABASE IF EXISTS mdb_hr WITH (FORCE);
CREATE DATABASE mdb_finance;
CREATE DATABASE mdb_hr;

-- mdb_hr ---------------------------------------------------------------------------------------
\c mdb_hr
CREATE SCHEMA mdb_hr;

CREATE TABLE mdb_hr.department (
  dept_id    integer      NOT NULL,
  dept_name  varchar(60)  NOT NULL,
  location   varchar(60),
  CONSTRAINT department_pk PRIMARY KEY (dept_id)
);
INSERT INTO mdb_hr.department
SELECT n, 'Dept ' || n,
       CASE n % 4 WHEN 0 THEN 'Tokyo' WHEN 1 THEN 'Osaka' WHEN 2 THEN 'Seattle' ELSE 'London' END
FROM generate_series(1, 20) AS g(n);

CREATE TABLE mdb_hr.employee (
  emp_id     integer        NOT NULL,
  dept_id    integer        NOT NULL,
  full_name  varchar(100)   NOT NULL,
  email      varchar(120)   NOT NULL,
  hired_on   timestamp(0),
  salary     numeric(10,2),
  CONSTRAINT employee_pk PRIMARY KEY (emp_id),
  CONSTRAINT employee_email_uq UNIQUE (email),
  CONSTRAINT employee_dept_fk FOREIGN KEY (dept_id) REFERENCES mdb_hr.department (dept_id)
);
INSERT INTO mdb_hr.employee
SELECT n, ((n - 1) % 20) + 1, 'Employee ' || n, 'emp' || n || '@example.com',
       timestamp '2015-01-01' + ((n * 37) % 3000) * interval '1 day', 30000 + (n * 131) % 90000
FROM generate_series(1, 500) AS g(n);

CREATE TABLE public.audit_log (
  log_id      bigint        NOT NULL,
  event_type  varchar(20)   NOT NULL,
  created_at  timestamp(6),
  user_name   varchar(60),
  CONSTRAINT audit_log_pk PRIMARY KEY (log_id)
);
INSERT INTO public.audit_log
SELECT n, CASE n % 3 WHEN 0 THEN 'INSERT' WHEN 1 THEN 'UPDATE' ELSE 'DELETE' END,
       timestamp '2024-01-01' + n * interval '1 minute', 'user' || (n % 25)
FROM generate_series(1, 1000) AS g(n);

CREATE TABLE public.audit_detail (
  detail_id   bigint         NOT NULL,
  log_id      bigint         NOT NULL,
  field_name  varchar(60),
  old_value   varchar(200),
  new_value   varchar(200),
  CONSTRAINT audit_detail_pk PRIMARY KEY (detail_id),
  CONSTRAINT audit_detail_fk FOREIGN KEY (log_id) REFERENCES public.audit_log (log_id)
);
INSERT INTO public.audit_detail
SELECT n, ((n - 1) % 1000) + 1, 'field_' || (n % 8), 'old ' || n, 'new ' || n
FROM generate_series(1, 2500) AS g(n);

ANALYZE;

-- mdb_finance ----------------------------------------------------------------------------------
\c mdb_finance
CREATE SCHEMA mdb_finance;

CREATE TABLE mdb_finance.account (
  account_id    integer        NOT NULL,
  account_code  varchar(20)    NOT NULL,
  account_name  varchar(100),
  opened_on     timestamp(0),
  balance       numeric(14,2),
  is_active     smallint,
  CONSTRAINT account_pk PRIMARY KEY (account_id),
  CONSTRAINT account_code_uq UNIQUE (account_code)
);
INSERT INTO mdb_finance.account
SELECT n, 'ACC' || lpad(n::text, 6, '0'), 'Account ' || n,
       timestamp '2018-01-01' + (n % 2000) * interval '1 day', ((n * 7919) % 10000000) / 100.0, n % 2
FROM generate_series(1, 1000) AS g(n);

CREATE TABLE mdb_finance.invoice (
  invoice_id    bigint         NOT NULL,
  account_id    integer        NOT NULL,
  approver_id   integer,       -- no FK: mdb_hr.employee is in another database
  invoice_date  timestamp(0),
  amount        numeric(14,2),
  status        varchar(12),
  note          varchar(200),
  CONSTRAINT invoice_pk PRIMARY KEY (invoice_id),
  CONSTRAINT invoice_account_fk FOREIGN KEY (account_id) REFERENCES mdb_finance.account (account_id)
);
INSERT INTO mdb_finance.invoice
SELECT n, ((n - 1) % 1000) + 1,
       CASE WHEN n % 10 = 0 THEN NULL ELSE ((n - 1) % 500) + 1 END,
       timestamp '2023-01-01' + (n % 700) * interval '1 day', ((n * 104729) % 1000000) / 100.0,
       CASE n % 3 WHEN 0 THEN 'OPEN' WHEN 1 THEN 'PAID' ELSE 'VOID' END,
       CASE WHEN n % 5 = 0 THEN NULL ELSE 'Invoice ' || n END
FROM generate_series(1, 5000) AS g(n);

CREATE TABLE mdb_finance.payment (
  payment_id  bigint         NOT NULL,
  invoice_id  bigint         NOT NULL,
  paid_at     timestamp(6),
  amount      numeric(14,2),
  method      varchar(10),
  CONSTRAINT payment_pk PRIMARY KEY (payment_id),
  CONSTRAINT payment_invoice_fk FOREIGN KEY (invoice_id) REFERENCES mdb_finance.invoice (invoice_id)
);
INSERT INTO mdb_finance.payment
SELECT n, ((n - 1) % 5000) + 1,
       timestamp '2023-02-01' + n * interval '1 hour' + ((n * 17) % 1000000) * interval '1 microsecond',
       ((n * 7907) % 500000) / 100.0,
       CASE n % 3 WHEN 0 THEN 'CARD' WHEN 1 THEN 'BANK' ELSE 'CASH' END
FROM generate_series(1, 8000) AS g(n);

CREATE TABLE public.audit_log (
  log_id      bigint        NOT NULL,
  event_type  varchar(20)   NOT NULL,
  created_at  timestamp(6),
  user_name   varchar(60),
  CONSTRAINT audit_log_pk PRIMARY KEY (log_id)
);
INSERT INTO public.audit_log
SELECT n, CASE n % 3 WHEN 0 THEN 'INSERT' WHEN 1 THEN 'UPDATE' ELSE 'DELETE' END,
       timestamp '2024-01-01' + n * interval '1 minute', 'user' || (n % 25)
FROM generate_series(1, 2000) AS g(n);

CREATE TABLE public.audit_detail (
  detail_id   bigint         NOT NULL,
  log_id      bigint         NOT NULL,
  field_name  varchar(60),
  old_value   varchar(200),
  new_value   varchar(200),
  CONSTRAINT audit_detail_pk PRIMARY KEY (detail_id),
  CONSTRAINT audit_detail_fk FOREIGN KEY (log_id) REFERENCES public.audit_log (log_id)
);
INSERT INTO public.audit_detail
SELECT n, ((n - 1) % 2000) + 1, 'field_' || (n % 8), 'old ' || n, 'new ' || n
FROM generate_series(1, 4000) AS g(n);

ANALYZE;

SELECT current_database() AS db, schemaname, relname, n_live_tup
  FROM pg_stat_user_tables ORDER BY schemaname, relname;
\c mdb_hr
SELECT current_database() AS db, schemaname, relname, n_live_tup
  FROM pg_stat_user_tables ORDER BY schemaname, relname;
