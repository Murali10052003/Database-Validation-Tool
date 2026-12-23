-- Loads the clean source data (identical to the PostgreSQL target until anomalies are applied).
--   sqlplus fdv_test/<password>@//<host>:1521/FREEPDB1 @load_all.sql
-- Oracle Database Free is limited to 12 GB of user data; these tables need roughly 3 GB.
-- Remove the 10M line for a quicker first run.
SET ECHO OFF FEEDBACK ON TIMING ON VERIFY OFF
WHENEVER SQLERROR EXIT SQL.SQLCODE

@@orders.sql FDV_ORDERS_1M 1000000
@@orders.sql FDV_ORDERS_10M 10000000
@@order_lines.sql FDV_ORDER_LINES_1M 1000000
@@sparse.sql FDV_SPARSE_1M 1000000
@@edge_cases.sql

SELECT table_name, num_rows FROM user_tables WHERE table_name LIKE 'FDV\_%' ESCAPE '\'
 ORDER BY table_name;
EXIT
