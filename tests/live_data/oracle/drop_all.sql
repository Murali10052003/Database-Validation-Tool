-- Removes every test table.
BEGIN
  FOR t IN (SELECT table_name FROM user_tables WHERE table_name LIKE 'FDV\_%' ESCAPE '\') LOOP
    EXECUTE IMMEDIATE 'DROP TABLE ' || t.table_name || ' PURGE';
  END LOOP;
END;
/
EXIT
