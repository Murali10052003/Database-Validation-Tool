-- Multi-database demo (source side): four Oracle schemas whose tables land in two PostgreSQL
-- databases. Identical data to postgres/multi_db.sql; every value is derived from the row number.
-- Run as SYSDBA in the PDB (no schema passwords: the schemas are NO AUTHENTICATION accounts):
--   docker exec -i oracle-free sqlplus -s / as sysdba < multi_db.sql
--
-- Oracle schema   -> PostgreSQL database.schema   Tables (rows)
-- MDB_FINANCE     -> mdb_finance.mdb_finance      ACCOUNT (1,000), INVOICE (5,000), PAYMENT (8,000)
-- MDB_FIN_AUDIT   -> mdb_finance.public           AUDIT_LOG (2,000), AUDIT_DETAIL (4,000)
-- MDB_HR          -> mdb_hr.mdb_hr                DEPARTMENT (20), EMPLOYEE (500)
-- MDB_HR_AUDIT    -> mdb_hr.public                AUDIT_LOG (1,000), AUDIT_DETAIL (2,500)
--
-- Scenarios for the multi-database plan:
-- * public exists in both target databases, with the same table and constraint names
--   (AUDIT_DETAIL_FK) -> check IDs must be told apart by database.
-- * MDB_FINANCE.INVOICE.APPROVER_ID references MDB_HR.EMPLOYEE: a cross-schema foreign key that
--   cannot exist in PostgreSQL once FINANCE and HR are in different databases.
-- The validator login FDV_TEST is granted SELECT on every table.
SET ECHO OFF FEEDBACK ON VERIFY OFF
WHENEVER SQLERROR EXIT SQL.SQLCODE
ALTER SESSION SET CONTAINER = FREEPDB1;

BEGIN
  FOR u IN (SELECT username FROM dba_users
             WHERE username IN ('MDB_FINANCE', 'MDB_FIN_AUDIT', 'MDB_HR', 'MDB_HR_AUDIT')) LOOP
    EXECUTE IMMEDIATE 'DROP USER ' || u.username || ' CASCADE';
  END LOOP;
END;
/
CREATE USER mdb_finance NO AUTHENTICATION DEFAULT TABLESPACE users QUOTA UNLIMITED ON users;
CREATE USER mdb_fin_audit NO AUTHENTICATION DEFAULT TABLESPACE users QUOTA UNLIMITED ON users;
CREATE USER mdb_hr NO AUTHENTICATION DEFAULT TABLESPACE users QUOTA UNLIMITED ON users;
CREATE USER mdb_hr_audit NO AUTHENTICATION DEFAULT TABLESPACE users QUOTA UNLIMITED ON users;

-- HR ------------------------------------------------------------------------------------------
CREATE TABLE mdb_hr.department (
  dept_id    NUMBER(5)     NOT NULL,
  dept_name  VARCHAR2(60)  NOT NULL,
  location   VARCHAR2(60),
  CONSTRAINT department_pk PRIMARY KEY (dept_id)
);
INSERT INTO mdb_hr.department
SELECT n, 'Dept ' || n,
       CASE MOD(n, 4) WHEN 0 THEN 'Tokyo' WHEN 1 THEN 'Osaka' WHEN 2 THEN 'Seattle' ELSE 'London' END
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 20);

CREATE TABLE mdb_hr.employee (
  emp_id     NUMBER(9)      NOT NULL,
  dept_id    NUMBER(5)      NOT NULL,
  full_name  VARCHAR2(100)  NOT NULL,
  email      VARCHAR2(120)  NOT NULL,
  hired_on   DATE,
  salary     NUMBER(10,2),
  CONSTRAINT employee_pk PRIMARY KEY (emp_id),
  CONSTRAINT employee_email_uq UNIQUE (email),
  CONSTRAINT employee_dept_fk FOREIGN KEY (dept_id) REFERENCES mdb_hr.department (dept_id)
);
INSERT INTO mdb_hr.employee
SELECT n, MOD(n - 1, 20) + 1, 'Employee ' || n, 'emp' || n || '@example.com',
       DATE '2015-01-01' + MOD(n * 37, 3000), 30000 + MOD(n * 131, 90000)
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 500);

-- FINANCE -------------------------------------------------------------------------------------
CREATE TABLE mdb_finance.account (
  account_id    NUMBER(9)      NOT NULL,
  account_code  VARCHAR2(20)   NOT NULL,
  account_name  VARCHAR2(100),
  opened_on     DATE,
  balance       NUMBER(14,2),
  is_active     NUMBER(1),
  CONSTRAINT account_pk PRIMARY KEY (account_id),
  CONSTRAINT account_code_uq UNIQUE (account_code)
);
INSERT INTO mdb_finance.account
SELECT n, 'ACC' || LPAD(TO_CHAR(n), 6, '0'), 'Account ' || n, DATE '2018-01-01' + MOD(n, 2000),
       MOD(n * 7919, 10000000) / 100, MOD(n, 2)
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 1000);

-- The cross-schema foreign key needs REFERENCES granted to the owner of INVOICE.
GRANT REFERENCES ON mdb_hr.employee TO mdb_finance;

CREATE TABLE mdb_finance.invoice (
  invoice_id    NUMBER(12)     NOT NULL,
  account_id    NUMBER(9)      NOT NULL,
  approver_id   NUMBER(9),
  invoice_date  DATE,
  amount        NUMBER(14,2),
  status        VARCHAR2(12),
  note          VARCHAR2(200),
  CONSTRAINT invoice_pk PRIMARY KEY (invoice_id),
  CONSTRAINT invoice_account_fk FOREIGN KEY (account_id) REFERENCES mdb_finance.account (account_id),
  CONSTRAINT invoice_approver_fk FOREIGN KEY (approver_id) REFERENCES mdb_hr.employee (emp_id)
);
INSERT INTO mdb_finance.invoice
SELECT n, MOD(n - 1, 1000) + 1,
       CASE WHEN MOD(n, 10) = 0 THEN NULL ELSE MOD(n - 1, 500) + 1 END,
       DATE '2023-01-01' + MOD(n, 700), MOD(n * 104729, 1000000) / 100,
       CASE MOD(n, 3) WHEN 0 THEN 'OPEN' WHEN 1 THEN 'PAID' ELSE 'VOID' END,
       CASE WHEN MOD(n, 5) = 0 THEN NULL ELSE 'Invoice ' || n END
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 5000);

CREATE TABLE mdb_finance.payment (
  payment_id  NUMBER(12)    NOT NULL,
  invoice_id  NUMBER(12)    NOT NULL,
  paid_at     TIMESTAMP(6),
  amount      NUMBER(14,2),
  method      VARCHAR2(10),
  CONSTRAINT payment_pk PRIMARY KEY (payment_id),
  CONSTRAINT payment_invoice_fk FOREIGN KEY (invoice_id) REFERENCES mdb_finance.invoice (invoice_id)
);
INSERT INTO mdb_finance.payment
SELECT n, MOD(n - 1, 5000) + 1,
       TIMESTAMP '2023-02-01 00:00:00' + NUMTODSINTERVAL(n * 3600, 'SECOND')
         + NUMTODSINTERVAL(MOD(n * 17, 1000000) / 1000000, 'SECOND'),
       MOD(n * 7907, 500000) / 100,
       CASE MOD(n, 3) WHEN 0 THEN 'CARD' WHEN 1 THEN 'BANK' ELSE 'CASH' END
FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 8000);

-- AUDIT (same table and constraint names in both audit schemas) ------------------------------
DECLARE
  PROCEDURE make_audit(p_owner VARCHAR2, p_logs PLS_INTEGER, p_details PLS_INTEGER) IS
  BEGIN
    EXECUTE IMMEDIATE 'CREATE TABLE ' || p_owner || '.audit_log (
        log_id      NUMBER(12)    NOT NULL,
        event_type  VARCHAR2(20)  NOT NULL,
        created_at  TIMESTAMP(6),
        user_name   VARCHAR2(60),
        CONSTRAINT audit_log_pk PRIMARY KEY (log_id))';
    EXECUTE IMMEDIATE 'INSERT INTO ' || p_owner || q'[.audit_log
        SELECT n, CASE MOD(n, 3) WHEN 0 THEN 'INSERT' WHEN 1 THEN 'UPDATE' ELSE 'DELETE' END,
               TIMESTAMP '2024-01-01 00:00:00' + NUMTODSINTERVAL(n * 60, 'SECOND'),
               'user' || MOD(n, 25)
        FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= ]' || p_logs || ')';
    EXECUTE IMMEDIATE 'CREATE TABLE ' || p_owner || '.audit_detail (
        detail_id   NUMBER(12)     NOT NULL,
        log_id      NUMBER(12)     NOT NULL,
        field_name  VARCHAR2(60),
        old_value   VARCHAR2(200),
        new_value   VARCHAR2(200),
        CONSTRAINT audit_detail_pk PRIMARY KEY (detail_id),
        CONSTRAINT audit_detail_fk FOREIGN KEY (log_id) REFERENCES '
        || p_owner || '.audit_log (log_id))';
    EXECUTE IMMEDIATE 'INSERT INTO ' || p_owner || q'[.audit_detail
        SELECT n, MOD(n - 1, ]' || p_logs || q'[) + 1, 'field_' || MOD(n, 8), 'old ' || n, 'new ' || n
        FROM (SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= ]' || p_details || ')';
  END;
BEGIN
  make_audit('MDB_FIN_AUDIT', 2000, 4000);
  make_audit('MDB_HR_AUDIT', 1000, 2500);
END;
/
COMMIT;

-- Validator access and statistics -------------------------------------------------------------
BEGIN
  FOR t IN (SELECT owner, table_name FROM dba_tables
             WHERE owner IN ('MDB_FINANCE', 'MDB_FIN_AUDIT', 'MDB_HR', 'MDB_HR_AUDIT')) LOOP
    EXECUTE IMMEDIATE 'GRANT SELECT ON ' || t.owner || '.' || t.table_name || ' TO fdv_test';
    DBMS_STATS.GATHER_TABLE_STATS(t.owner, t.table_name);
  END LOOP;
END;
/

COLUMN owner FORMAT A14
COLUMN table_name FORMAT A14
SELECT owner, table_name, num_rows FROM dba_tables
 WHERE owner IN ('MDB_FINANCE', 'MDB_FIN_AUDIT', 'MDB_HR', 'MDB_HR_AUDIT')
 ORDER BY owner, table_name;
EXIT
