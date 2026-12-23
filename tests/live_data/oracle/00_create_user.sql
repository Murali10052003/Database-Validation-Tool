-- Run once as a DBA (SYSTEM or ADMIN) in the pluggable database, e.g. FREEPDB1:
--   sqlplus system/<password>@//<host>:1521/FREEPDB1 @00_create_user.sql
-- Change the password before running.
CREATE USER fdv_test IDENTIFIED BY "Migration123"
  DEFAULT TABLESPACE users
  QUOTA UNLIMITED ON users;
GRANT CREATE SESSION, CREATE TABLE TO fdv_test;
EXIT
