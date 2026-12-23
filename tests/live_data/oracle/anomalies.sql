-- Source-side anomalies. Run after load_all.sql and after a clean baseline compare.
--   sqlplus fdv_test/<password>@//<host>:1521/FREEPDB1 @anomalies.sql
-- Rows deleted here still exist in PostgreSQL, so they show up as EXTRA_IN_TARGET.
SET ECHO OFF FEEDBACK ON VERIFY OFF SERVEROUTPUT ON
WHENEVER SQLERROR EXIT SQL.SQLCODE

DECLARE
  PROCEDURE run(p_table VARCHAR2, p_sql VARCHAR2) IS
    l_found NUMBER;
  BEGIN
    SELECT COUNT(*) INTO l_found FROM user_tables WHERE table_name = p_table;
    IF l_found = 0 THEN
      DBMS_OUTPUT.PUT_LINE(p_table || ': not loaded, skipped');
      RETURN;
    END IF;
    EXECUTE IMMEDIATE REPLACE(p_sql, '#T', p_table);
    DBMS_OUTPUT.PUT_LINE(p_table || ': ' || SQL%ROWCOUNT || ' row(s): ' || p_sql);
  END;
BEGIN
  run('FDV_ORDERS_1M', 'DELETE FROM #T WHERE MOD(order_id, 100000) = 21');
  run('FDV_ORDERS_10M', 'DELETE FROM #T WHERE MOD(order_id, 100000) = 21');
  COMMIT;
END;
/

BEGIN
  FOR t IN (SELECT table_name FROM user_tables
             WHERE table_name IN ('FDV_ORDERS_1M', 'FDV_ORDERS_10M')) LOOP
    DBMS_STATS.GATHER_TABLE_STATS(USER, t.table_name);
  END LOOP;
END;
/
EXIT
