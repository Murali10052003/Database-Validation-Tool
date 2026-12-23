# Capabilities and Support


Implemented capabilities are not the same as live-certified datatype support.
Oracle and PostgreSQL datatype certification targets, fixtures, unsupported cases
and execution instructions are documented in [Datatype coverage](../documentation/datatype-coverage.md).
The initial test matrix targets Oracle 19c/21c and PostgreSQL 16/17; live
certification is **pending**, not implied by passing unit tests.

| Engine | Adapter identifier | Scope |
| --- | --- | --- |
| Oracle | `oracle` | Implemented adapter; Oracle-to-PostgreSQL datatype test path |
| PostgreSQL, local or managed | `azure_postgresql` | Shared PostgreSQL adapter; usable on either side through config/API |
| MySQL | `mysql` | Implemented adapter; outside the current datatype certification matrix |
| SQL Server | `sqlserver` | Implemented adapter; outside the current datatype certification matrix |
| Azure SQL | `azure_sql` | Implemented adapter; outside the current datatype certification matrix |
| Azure Database for MySQL | `azure_mysql` | MySQL adapter on Azure (TLS always on, password or Entra ID); source or target; outside the current datatype certification matrix |

The PostgreSQL adapter identifier is historical: use `azure_postgresql` with
`platform: self_managed` for a non-Azure PostgreSQL database. UI engine choices may
be narrower than the config/API adapter registry. Use the supplied YAML examples
for PostgreSQL-to-PostgreSQL datatype tests. In the UI, **MySQL** and **Azure MySQL**
are available as sources, and only **Azure MySQL** as a target (MySQL → Azure MySQL and
Azure MySQL → Azure MySQL); see `config/examples/mysql-to-azure-mysql.yaml`. "Azure SQL"
is Azure SQL Database (the SQL Server engine on Azure).

Live connections require the matching driver extra (`oracle`, `postgresql`, `mysql`,
`sqlserver`); the SQL Server / Azure SQL adapters use the Microsoft ODBC Driver 18 via
`pyodbc`.

## Oracle to PostgreSQL type compatibility

For an Oracle source and a PostgreSQL target, the **Schema** check judges each column's type
by direction instead of by equality. The rules are one table in
[app/rules/type_rules.py](../app/rules/type_rules.py); the native-type names behind them are
mapped in [config/type_mappings](../config/type_mappings). Every other engine pair still
compares type, length, precision and scale exactly.

| Result | Meaning | Oracle → PostgreSQL |
| --- | --- | --- |
| PASS | Same type, or the target holds every source value | `NUMBER(p,s)` → `numeric(p2,s2)` when `p2-s2 >= p-s` and `s2 >= s`; any `NUMBER` → unconstrained `numeric`; `NUMBER(*,0)` → `numeric(38,0)`; `NUMBER(p,0)` → `smallint`/`integer`/`bigint` when `p` ≤ 4/9/18; `VARCHAR2`/`NVARCHAR2` → `varchar(n2 >= n)` or `text`; `CHAR(n)` → `char(n2 >= n)`; `RAW`/`LONG RAW`/`BLOB` → `bytea`; `BINARY_FLOAT` → `real`/`double precision`; `BINARY_DOUBLE` → `double precision`; `TIMESTAMP`, `TIMESTAMP WITH [LOCAL] TIME ZONE` and `INTERVAL` → the same type with at least the source's fractional digits; `DATE` → `timestamp(p >= 0)`; `ROWID`/`UROWID` → `varchar(>= 18)` or `text`; `BOOLEAN` (23ai) → `boolean` |
| WARNING | A common mapping that needs a data check; the finding says which and gives the query | plain `NUMBER` → `numeric(p,s)` (rounding, overflow); `NUMBER(*,0)` or `NUMBER(>18,0)` → `bigint` (values above 9.2e18); `FLOAT` → `real`/`double precision` (Oracle `FLOAT` is decimal); `NUMBER(1)` → `boolean` (only 0/1); `CHAR(n)` → `varchar` or `text` (trailing-space comparison differs); `RAW(16)` → `uuid`; `TIMESTAMP(7-9)` or `INTERVAL DAY TO SECOND(7-9)` → precision 6 (PostgreSQL rounds to microseconds) |
| FAIL | Lossy: the target is shorter, has lower precision or scale, or is a different type | `varchar(10)` for `VARCHAR2(20)`; `numeric(9,2)` for `NUMBER(10,2)`; `NUMBER(p,0)` above the integer type's digits; `DATE` → `date`; `timestamp(3)` for `TIMESTAMP(6)`; `real` for `BINARY_DOUBLE`; any pair not listed (for example `BLOB` → `json`) |

A WARNING is reported as "Matches, with notes". It never hides a failing finding: a column with a
warning and a nullable, default or identity difference is still a FAIL, and lists both. A
missing PostgreSQL scale is "unconstrained", never a mismatch with 0.

`BFILE` is deliberately not mapped (`UNKNOWN`): the column is reported as not validated, with the
reason "external file, content not stored in the database". Types the table covers are never
reported as "incomplete datatype coverage".
