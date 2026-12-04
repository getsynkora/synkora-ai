"""Read-only SQL guard: dialect-aware tokenizer. Every known bypass is refused; ordinary reads still run."""

import pytest

from src.services.agents.internal_tools.database_tools import _read_only_sql_error, _write_guard_error
from src.services.database.sql_guard import dialect_for, normalise_db_type

pytestmark = pytest.mark.unit

REFUSED = [
    # 1. "#" line comments (MySQL / MariaDB / BigQuery / ClickHouse)
    ("MYSQL", "SELECT 1 #'\n; COMMIT; DROP TABLE x #'"),
    ("MYSQL", "SELECT a FROM t #'\nINTO OUTFILE \"/tmp/x\" #'"),
    ("MARIADB", "SELECT 1 #'\n; COMMIT; DROP TABLE x #'"),
    ("BIGQUERY", "SELECT 1 #'\n; DROP TABLE d.x #'"),
    ("CLICKHOUSE", "SELECT 1 #'\n; DROP TABLE x #'"),
    ("CLICKHOUSE", "SELECT 1 # '\n; DROP TABLE x # '"),
    ("MYSQL", "SELECT 1 -- '\n; DROP TABLE x -- '"),
    ("SNOWFLAKE", "SELECT 1 //'\n; DROP TABLE x //'"),
    ("POSTGRESQL", "SELECT 1 --'\r; DROP TABLE x --'"),
    # 2. executable comments
    ("MYSQL", "SELECT 1 /*! ; COMMIT; DROP TABLE x */"),
    ("MYSQL", "SELECT 1 /*M! ; COMMIT; DROP TABLE x */"),
    ("MARIADB", "SELECT 1 /*M!100100 ; DROP TABLE x */"),
    ("MYSQL", "SELECT /*+ SET_VAR(sql_mode='') */ 1"),
    ("MYSQL", "SELECT 1 /* a /* b */ ; DROP TABLE x -- */"),
    ("POSTGRESQL", "SELECT 1 /* a /* b */ ' */ ; DROP TABLE x --'"),
    # 3. SQL Server bracket identifiers / batches without ';'
    ("SQLSERVER", "SELECT 1 AS [a'] ; DROP TABLE x --']"),
    ("SQLSERVER", "SELECT 1 AS [a'] EXEC xp_cmdshell 'whoami' --']"),
    ("SQLSERVER", "SELECT 1 AS [a]]'] ; DROP TABLE x --']"),
    ("SQLSERVER", "SELECT 1 DROP TABLE x"),
    ("SQLSERVER", "SELECT 1 EXEC('DROP TABLE x')"),
    ("SQLSERVER", "SELECT 1 WAITFOR DELAY '0:0:30'"),
    ("SQLSERVER", "SELECT * INTO #t FROM users"),
    ("SQLSERVER", "SELECT * FROM OPENROWSET('SQLNCLI', 'server=x', 'select 1')"),
    ("MSSQL", "SELECT 1 AS [a'] ; DROP TABLE x --']"),
    # 4. quoted function names
    ("POSTGRESQL", "SELECT \"pg_read_file\"('/etc/passwd')"),
    ("POSTGRESQL", "SELECT \"lo_import\"('/etc/passwd')"),
    ("POSTGRESQL", 'SELECT "pg_sleep"(100)'),
    ("POSTGRESQL", "SELECT * FROM \"dblink_exec\"('host=x', 'drop table t')"),
    ("POSTGRESQL", 'SELECT pg_catalog . "PG_SLEEP" /* c */ (100)'),
    ("POSTGRESQL", 'SELECT U&"pg\\005Fsleep"(100)'),
    ("POSTGRESQL", "SELECT nextval('s'), setval('s', 1), database_to_xml(true, true, '')"),
    ("POSTGRESQL", "SELECT pg_advisory_xact_lock(1)"),
    ("MYSQL", "SELECT `load_file`('/etc/passwd')"),
    ("MYSQL", "SELECT `SLEEP`(100)"),
    ("MYSQL", 'SELECT "sleep"(100)'),
    ("MYSQL", "SELECT BENCHMARK(100000000, MD5('x')), GET_LOCK('a', 100)"),
    ("CLICKHOUSE", "SELECT `sleep\\x45achRow`(3)"),
    # 5. mixed quoting
    ("POSTGRESQL", "WITH a AS (SELECT E'\\'', 'a\\'), d AS (DELETE FROM t RETURNING 1) SELECT 1 --'"),
    ("POSTGRESQL", "SELECT 'a\\'; DELETE FROM t; --'"),
    ("POSTGRESQL", "WITH a AS (SELECT 1e'\\'' , 'x\\'), d AS (DELETE FROM t RETURNING 1) SELECT 1 --'"),
    ("ORACLE", "SELECT q'[a'b]' FROM dual WHERE 1 = 1 OR 'x' = '; DROP TABLE t --'"),
    ("MYSQL", "SELECT 'a\\\\\\'; DROP TABLE x; -- '"),
    ("MYSQL", 'SELECT "a\\"; DROP TABLE x; -- "'),
    ("POSTGRESQL", "SELECT $$x$$; DELETE FROM t"),
    ("POSTGRESQL", "SELECT $q$ ' $q$; DELETE FROM t --'"),
    ("BIGQUERY", "SELECT '''a'''; DROP TABLE d.t -- '''"),
    ("SQLITE", "SELECT [a'] ; DELETE FROM t --']"),
    # 6. unknown / aliased / enum-repr types use the strict path
    ("MARIADB", "/**/DELETE FROM t"),
    ("MSSQL", "/**/DELETE FROM t"),
    ("REDSHIFT", "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d"),
    ("DatabaseType.POSTGRESQL", "SELECT 1; DROP TABLE t"),
    ("DatabaseConnectionType.MYSQL", "SELECT 1 #'\n; DROP TABLE x #'"),
    ("ORACLE", "SELECT 1 FROM dual; DROP TABLE t"),
    ("SOMETHING_NEW", "/* x */ DELETE FROM t"),
    ("SOMETHING_NEW", "SELECT 1 DROP TABLE x"),
    ("", "/**/DROP TABLE t"),
    # 7. ClickHouse table functions
    ("CLICKHOUSE", "SELECT * FROM url('http://169.254.169.254/latest/meta-data/', 'CSV', 'a String')"),
    ("CLICKHOUSE", "SELECT * FROM file('/etc/passwd', 'LineAsString')"),
    ("CLICKHOUSE", "SELECT * FROM remote('10.0.0.1', 'system', 'one')"),
    ("CLICKHOUSE", "SELECT * FROM remoteSecure('10.0.0.1', system.one)"),
    ("CLICKHOUSE", "SELECT * FROM s3('http://10.0.0.1/b/k', 'CSV')"),
    ("CLICKHOUSE", "SELECT * FROM mysql('10.0.0.1:3306', 'd', 't', 'u', 'p')"),
    ("CLICKHOUSE", "SELECT * FROM postgresql('10.0.0.1:5432', 'd', 't', 'u', 'p')"),
    ("CLICKHOUSE", "SELECT * FROM executable('x.sh', 'TSV', 'a String')"),
    ("CLICKHOUSE", "SELECT * FROM hdfs('hdfs://h:9000/f', 'TSV', 'a String')"),
    ("CLICKHOUSE", "SELECT * FROM jdbc('jdbc:mysql://h', 'd', 't')"),
    ("CLICKHOUSE", "SELECT * FROM odbc('DSN=x', 'd', 't')"),
    ("CLICKHOUSE", "SELECT * FROM `url`('http://10.0.0.1/', 'CSV')"),
    ("CLICKHOUSE", "DESCRIBE TABLE url('http://10.0.0.1/', 'CSV')"),
    # DuckDB / SQLite file access
    ("DUCKDB", "SELECT * FROM read_csv_auto('/etc/passwd')"),
    ("DUCKDB", "SELECT * FROM read_parquet('s3://b/k'), read_json('x'), read_text('x'), read_blob('x')"),
    ("DUCKDB", "SELECT * FROM glob('/etc/*')"),
    ("DUCKDB", "SELECT * FROM '/etc/passwd'"),
    ("DUCKDB", "ATTACH '/tmp/x.db' AS x"),
    ("DUCKDB", "INSTALL httpfs"),
    ("SQLITE", "PRAGMA writable_schema = 1"),
    ("SQLITE", "SELECT load_extension('/tmp/x.so')"),
    ("SQLITE", "ATTACH DATABASE '/tmp/x.db' AS x"),
    # statements, CTEs, EXPLAIN, locking
    ("POSTGRESQL", "/**/DELETE FROM users"),
    ("POSTGRESQL", "-- c\nDROP TABLE users"),
    ("POSTGRESQL", "WITH d AS (DELETE FROM users RETURNING *) SELECT * FROM d"),
    ("POSTGRESQL", 'WITH d AS (UPDATE "users" SET a = 1 RETURNING *) SELECT * FROM d'),
    ("POSTGRESQL", "WITH d AS MATERIALIZED (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM d"),
    ("POSTGRESQL", "WITH x AS (SELECT 1) DELETE FROM users"),
    ("MYSQL", "WITH x AS (SELECT 1) UPDATE t SET a = 1"),
    ("SQLITE", "WITH x AS (SELECT 1) DELETE FROM t"),
    ("POSTGRESQL", "COPY users TO '/tmp/x'"),
    ("POSTGRESQL", "COPY (SELECT 1) TO PROGRAM 'id'"),
    ("POSTGRESQL", "SELECT 1; DELETE FROM users"),
    ("POSTGRESQL", "SELECT 1;DROP TABLE t;"),
    ("POSTGRESQL", "SELECT * INTO new_t FROM users"),
    ("POSTGRESQL", "EXPLAIN ANALYZE SELECT 1"),
    ("POSTGRESQL", "EXPLAIN (ANALYZE, BUFFERS) DELETE FROM t"),
    ("POSTGRESQL", "EXPLAIN DELETE FROM t"),
    ("MYSQL", "DESC ANALYZE SELECT 1"),
    ("MYSQL", "EXPLAIN UPDATE t SET a = 1"),
    ("POSTGRESQL", "SELECT 1 FOR UPDATE"),
    ("POSTGRESQL", "SELECT 1 FROM t FOR NO KEY UPDATE"),
    ("MYSQL", "SELECT 1 FROM t LOCK IN SHARE MODE"),
    ("POSTGRESQL", "UPDATE users SET a=1"),
    ("POSTGRESQL", "CALL proc()"),
    ("POSTGRESQL", "SET search_path = x"),
    ("POSTGRESQL", "SELECT set_config('x','y',false)"),
    ("POSTGRESQL", "SELECT 'unterminated"),
    ("POSTGRESQL", "SELECT 1 /* unterminated"),
    ("POSTGRESQL", "SELECT 1\x00; DROP TABLE t"),
    ("SQLSERVER", "SELECT 1\u00a0DROP TABLE t"),
    ("SNOWFLAKE", "SELECT SYSTEM$CANCEL_ALL_QUERIES(1)"),
    ("BIGQUERY", "SELECT * FROM EXTERNAL_QUERY('conn', 'DROP TABLE t')"),
    ("BIGQUERY", "DECLARE x INT64; SELECT 1"),
    ("DATABRICKS", "WITH x AS (SELECT 1) INSERT OVERWRITE t SELECT * FROM x"),
]

ALLOWED = [
    # 8. previous false positives
    ("MYSQL", "SHOW CREATE TABLE t"),
    ("CLICKHOUSE", "SHOW CREATE TABLE db.t"),
    ("MYSQL", "SELECT CAST(x AS CHAR CHARACTER SET utf8) FROM t"),
    ("POSTGRESQL", "SELECT set FROM t"),
    ("POSTGRESQL", "SELECT call, set, cluster, security, copy FROM t"),
    ("MYSQL", "SELECT `call`, cluster, security, copy, comment FROM t WHERE (call IS NOT NULL) AND MAX(copy) > 1"),
    ("POSTGRESQL", "SELECT COUNT(call), COALESCE(set, 0) FROM t WHERE cluster IN (copy, security)"),
    ("SQLSERVER", "SELECT [insert], [delete], [set] FROM [dbo].[update] WHERE [exec] = 1"),
    ("SQLITE", "SELECT [insert] FROM t"),
    ("POSTGRESQL", "SELECT * FROM t WHERE path LIKE 'C:\\'"),
    ("SQLSERVER", "SELECT * FROM t WHERE path LIKE 'C:\\' AND x = 1"),
    ("SQLITE", "SELECT * FROM t WHERE path LIKE 'C:\\'"),
    ("POSTGRESQL", "SELECT * FROM t WHERE name ~ '^\\d+\\' OR name ~ 'x'"),
    ("MYSQL", "SELECT * FROM t WHERE path LIKE 'C:\\\\'"),
    ("MYSQL", "SELECT 'it\\'s' AS a, 'it''s' AS b FROM t"),
    # ordinary analytics per dialect
    ("POSTGRESQL", "SELECT * FROM users"),
    ("POSTGRESQL", "select id, name from users where note = 'please delete me; drop table'"),
    ("POSTGRESQL", 'SELECT "update", "comment", "Order Total" FROM "My Table"'),
    ("POSTGRESQL", "WITH x AS (SELECT 1 AS a), y AS (SELECT a FROM x) SELECT a FROM y;"),
    ("POSTGRESQL", "-- top 10\nSELECT REPLACE(name, 'a', 'b') FROM users ORDER BY id DESC LIMIT 10"),
    ("POSTGRESQL", "(SELECT 1) UNION ALL (SELECT 2)"),
    ("POSTGRESQL", "SELECT status, COUNT(*) FROM orders /* by status; DROP */ GROUP BY status"),
    ("POSTGRESQL", "SELECT 1 /* outer /* nested */ still comment */ + 1"),
    ("POSTGRESQL", "SELECT pg_size_pretty(pg_total_relation_size('t'))"),
    ("POSTGRESQL", "SELECT 'it''s', E'tab\\there', E'quote\\'s' FROM t"),
    (
        "POSTGRESQL",
        "SELECT u.id, SUM(o.total) OVER (PARTITION BY u.id ORDER BY o.created_at ROWS BETWEEN UNBOUNDED PRECEDING "
        "AND CURRENT ROW) AS running, data->>'k' AS k, tags[1], created_at::date FROM users u "
        "LEFT JOIN orders o ON o.user_id = u.id WHERE o.status = ANY($1) AND u.email ILIKE '%@x.com'",
    ),
    ("POSTGRESQL", "SELECT date_trunc('month', created_at) AS m, COUNT(*) FILTER (WHERE paid) FROM o GROUP BY 1"),
    ("POSTGRESQL", "SELECT comment, set, call FROM audit WHERE comment LIKE '%insert into%' ORDER BY call"),
    ("POSTGRESQL", "EXPLAIN (FORMAT JSON) SELECT set FROM t"),
    ("POSTGRESQL", "EXPLAIN SELECT * FROM t WHERE id = 1"),
    ("POSTGRESQL", "SHOW search_path"),
    ("POSTGRESQL", "TABLE users"),
    ("POSTGRESQL", "SELECT 1e10, 0x1F, 1.5e-3, x'ff', B'101', N'abc' FROM t"),
    ("POSTGRESQL", "VALUES (1, 'a'), (2, 'b')"),
    ("POSTGRESQL", "SELECT a #> '{b}' FROM t WHERE x # 1 > 0"),
    ("POSTGRESQL", "SELECT EXTRACT(YEAR FROM d), SUBSTRING(name FROM 1 FOR 3) FROM t"),
    ("MYSQL", "SELECT * FROM `orders` o JOIN `order items` i ON i.order_id = o.id WHERE o.note = 'a; b' # trailing"),
    ("MYSQL", "SELECT INSERT(name, 1, 2, 'x'), REPLACE(name, 'a', 'b'), IF(a > 1, 'y', 'n') FROM t -- c"),
    ("MYSQL", "SELECT 1--1, 5 - -3"),
    ("MYSQL", "SELECT \"double quoted string\", 'x' FROM t"),
    ("MYSQL", "SHOW TABLES"),
    ("MYSQL", "SHOW COLUMNS FROM orders"),
    ("MYSQL", "DESCRIBE orders"),
    ("MYSQL", "EXPLAIN FORMAT=JSON SELECT * FROM t"),
    ("MYSQL", "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 5) SELECT * FROM n"),
    ("MYSQL", "SELECT DATE_FORMAT(created_at, '%Y-%m') m, SUM(total) FROM orders GROUP BY m WITH ROLLUP"),
    ("MARIADB", "SELECT comment, `set` FROM t WHERE comment <> ''"),
    (
        "SQLSERVER",
        "SELECT TOP 10 [o].[Order ID], c.name, ROW_NUMBER() OVER (PARTITION BY c.id ORDER BY o.total DESC) AS rn "
        "FROM dbo.orders o WITH (NOLOCK) JOIN dbo.customers c ON c.id = o.customer_id "
        "WHERE o.note = N'it''s; drop' AND o.created_at > @since ORDER BY o.total DESC "
        "OFFSET 0 ROWS FETCH NEXT 10 ROWS ONLY -- done",
    ),
    ("SQLSERVER", "WITH x AS (SELECT 1 AS a) SELECT a, IIF(a > 0, 'y', 'n') FROM x FOR JSON PATH"),
    ("SQLSERVER", 'SELECT "comment", [call] FROM #tmp'),
    (
        "CLICKHOUSE",
        "SELECT toStartOfDay(ts) AS d, uniq(user_id), count() FROM events WHERE ts > now() - 86400 GROUP BY d",
    ),
    ("CLICKHOUSE", "SELECT `comment`, \"set\", arr[1], [1, 2, 3] FROM t WHERE s = 'a\\'b; c' -- c"),
    ("CLICKHOUSE", "SELECT URLDomain(url), cluster, file FROM logs LIMIT 10 # note"),
    ("CLICKHOUSE", "DESCRIBE TABLE events"),
    ("SQLITE", "SELECT \"comment\", `set`, [call] FROM t WHERE name GLOB 'a*' AND glob('a*', name)"),
    ("SQLITE", "WITH x AS (SELECT 1) SELECT * FROM x"),
    ("DUCKDB", "SELECT #1, list[1], E'a\\'b', comment FROM t WHERE s = 'x;y' QUALIFY ROW_NUMBER() OVER () = 1"),
    ("DUCKDB", "SELECT a // 2 AS half FROM t"),
    ("BIGQUERY", "SELECT '''a ' b''', \"x;y\", r'\\d+' FROM `proj.ds.orders` AS o # c\nWHERE o.set = @p"),
    ("BIGQUERY", "SELECT call, ARRAY_AGG(x ORDER BY y)[OFFSET(0)] FROM `p.d.t` GROUP BY call"),
    ("SNOWFLAKE", "SELECT \"comment\", v:a.b::string, 'it\\'s' FROM t // trailing\nWHERE x = 1"),
    ("SNOWFLAKE", "SHOW TABLES IN SCHEMA public"),
    ("SNOWFLAKE", "SELECT * FROM t PIVOT (SUM(amount) FOR month IN ('JAN', 'FEB')) AS p"),
    ("DATABRICKS", 'SELECT /*+ BROADCAST(d) */ `comment`, "str" FROM f JOIN d ON f.k = d.k'),
    ("SOMETHING_NEW", "SELECT id, name FROM users WHERE note = 'drop; delete' ORDER BY id DESC LIMIT 10"),
    ("SOMETHING_NEW", "WITH x AS (SELECT 1 AS a) SELECT REPLACE(a, 'x', 'y') FROM x -- done"),
    ("SOMETHING_NEW", 'SELECT "update", "comment" FROM t'),
]


@pytest.mark.parametrize(("db_type", "query"), REFUSED)
def test_refuses_write_or_dangerous_sql(db_type, query):
    assert _write_guard_error(db_type, query) is not None


@pytest.mark.parametrize(("db_type", "query"), ALLOWED)
def test_allows_read_queries(db_type, query):
    assert _write_guard_error(db_type, query) is None


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlserver", "clickhouse", "sqlite", "duckdb", "bigquery"])
def test_every_dialect_allows_plain_reads_and_refuses_plain_writes(dialect):
    assert _read_only_sql_error("SELECT a, COUNT(*) FROM t WHERE b = 'x;y' GROUP BY a", dialect) is None
    assert _read_only_sql_error("WITH c AS (SELECT 1 AS a) SELECT a FROM c", dialect) is None
    for bad in ("DELETE FROM t", "SELECT 1; DROP TABLE t", "SELECT * INTO x FROM t", "SELECT sp_who()"):
        assert _read_only_sql_error(bad, dialect) is not None


def test_type_normalisation():
    from src.models.database_connection import DatabaseConnectionType

    assert normalise_db_type(DatabaseConnectionType.POSTGRESQL) == "POSTGRESQL"
    assert normalise_db_type("DatabaseType.POSTGRESQL") == "POSTGRESQL"
    assert normalise_db_type(" mariadb ") == "MYSQL"
    assert normalise_db_type("sql_server") == "SQLSERVER"
    assert dialect_for("MSSQL") == "sqlserver"
    assert dialect_for("REDSHIFT") == "postgres"
    assert dialect_for("ORACLE") == "generic"


def test_non_sql_engines_keep_leading_keyword_check():
    assert _write_guard_error("MONGODB", '{"collection": "c", "filter": {"$set": 1}}') is None
    assert _write_guard_error("SUPABASE", '{"table": "t", "select": "id"}') is None
    assert _write_guard_error("ELASTICSEARCH", "DELETE /index") is not None
