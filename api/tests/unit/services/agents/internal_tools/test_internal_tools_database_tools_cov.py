"""Coverage tests for src/services/agents/internal_tools/database_tools.py."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.services.agents.internal_tools import database_tools as dt

MOD = "src.services.agents.internal_tools.database_tools"


@pytest.fixture(autouse=True)
def _clean_connector_cache():
    dt._connector_cache.clear()
    dt._connector_locks.clear()
    with patch(f"{MOD}.check_database_target", return_value=None):
        yield
    dt._connector_cache.clear()
    dt._connector_locks.clear()


def _conn(db_type="POSTGRESQL", **overrides):
    values = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "name": "Main DB",
        "database_type": db_type,
        "status": "active",
        "host": "db.example.com",
        "port": 5432,
        "database_name": "app",
        "database_path": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _session(connection):
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=connection)))
    return session


def _connector(**methods):
    connector = MagicMock()
    connector.connect = AsyncMock()
    connector.disconnect = AsyncMock()
    for name, value in methods.items():
        setattr(connector, name, value)
    return connector


def _get_connector(connector):
    return patch.object(dt, "_get_or_create_connector", AsyncMock(return_value=connector))


def _failing_get_connector():
    return patch.object(dt, "_get_or_create_connector", AsyncMock(side_effect=RuntimeError("pool gone")))


class TestPureHelpers:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("SELECT * FROM users", "users"),
            ("SELECT COALESCE(a, (b)) FROM public.orders WHERE x = 1", "public.orders"),
            ('SELECT * FROM "Quoted" q', "Quoted"),
            ("SELECT * FROM (SELECT 1) t", None),
            ("SELECT * FROM select", None),
            ("SELECT inform, x_from_y FROM t1", "t1"),
            ("SELECT 1", None),
        ],
    )
    def test_extract_from_table(self, query, expected):
        assert dt._extract_from_table(query) == expected

    def test_is_broad_select(self):
        assert dt._is_broad_select("select * from t") is True
        assert dt._is_broad_select("select * from t limit 5") is False
        assert dt._is_broad_select("select a from t group  by a") is False
        assert dt._is_broad_select("select sum (x) from t") is False
        assert dt._is_broad_select("show tables") is False

    def test_truncate_rows_empty(self):
        assert dt._truncate_rows_for_llm([], 0) == ([], None)

    def test_truncate_rows_within_limit(self):
        rows = [{"a": 1}]
        assert dt._truncate_rows_for_llm(rows, 1) == (rows, None)

    def test_truncate_rows_over_limit(self):
        rows = [{"v": "x" * 990} for _ in range(100)]  # ~1000 chars per row serialised
        kept, note = dt._truncate_rows_for_llm(rows, 100)
        assert 0 < len(kept) < 100
        assert len(str(kept)) <= dt._MAX_RESULT_CHARS + 100
        # Largest prefix that fits: one more row would exceed the limit
        import json

        assert len(json.dumps(rows[: len(kept)])) <= dt._MAX_RESULT_CHARS
        assert len(json.dumps(rows[: len(kept) + 1])) > dt._MAX_RESULT_CHARS
        assert f"returned {len(kept)} of 100 rows" in note

    @pytest.mark.parametrize(
        ("chart_type", "library"),
        [("Area", "recharts"), (" heatmap ", "plotly"), ("bar", "chartjs"), ("unknown", "chartjs")],
    )
    def test_library_for_chart_type(self, chart_type, library):
        assert dt._library_for_chart_type(chart_type) == library

    def test_write_guard_non_sql_engines(self):
        assert "Write statements" in dt._write_guard_error("MONGODB", "  delete from x")
        assert dt._write_guard_error("ELASTICSEARCH", '{"query": {}}') is None

    def test_write_guard_sql(self):
        assert dt._write_guard_error("POSTGRESQL", "SELECT 1") is None
        assert dt._write_guard_error("POSTGRESQL", "DROP TABLE users") is not None
        assert dt._read_only_sql_error("SELECT 1") is None


class TestEstimateRowCount:
    async def test_plain_table_named_key(self):
        connector = _connector(execute_query=AsyncMock(return_value={"rows": [{"_n": "42"}]}))
        assert await dt._estimate_row_count(connector, "users") == 42
        connector.execute_query.assert_awaited_once_with('SELECT COUNT(*) AS _n FROM "users"')

    async def test_schema_qualified_table_first_value_fallback(self):
        connector = _connector(execute_query=AsyncMock(return_value={"rows": [{"weird": 7}]}))
        assert await dt._estimate_row_count(connector, "public.users") == 7
        connector.execute_query.assert_awaited_once_with('SELECT COUNT(*) AS _n FROM "public"."users"')

    async def test_no_rows(self):
        connector = _connector(execute_query=AsyncMock(return_value={"rows": []}))
        assert await dt._estimate_row_count(connector, "users") is None

    async def test_null_value(self):
        connector = _connector(execute_query=AsyncMock(return_value={"rows": [{"weird": None}]}))
        assert await dt._estimate_row_count(connector, "users") is None

    async def test_failure_is_non_blocking(self):
        connector = _connector(execute_query=AsyncMock(side_effect=RuntimeError("view")))
        assert await dt._estimate_row_count(connector, "users") is None


class TestGetOrCreateConnector:
    async def test_blocked_target_evicts_cached_connector(self):
        conn = _conn()
        stale = _connector(disconnect=AsyncMock(side_effect=RuntimeError("already closed")))
        dt._connector_cache[str(conn.id)] = (stale, time.monotonic())
        with (
            patch(f"{MOD}.check_database_target", return_value="private address"),
            pytest.raises(PermissionError, match="private address"),
        ):
            await dt._get_or_create_connector(conn)
        stale.disconnect.assert_awaited_once()
        assert str(conn.id) not in dt._connector_cache

    async def test_fresh_cache_entry_is_reused(self):
        conn = _conn()
        cached = _connector()
        dt._connector_cache[str(conn.id)] = (cached, time.monotonic())
        with patch(f"{MOD}.PostgreSQLConnector") as cls:
            assert await dt._get_or_create_connector(conn) is cached
        cls.assert_not_called()

    async def test_stale_cache_entry_is_replaced(self):
        conn = _conn()
        stale = _connector(disconnect=AsyncMock(side_effect=RuntimeError("gone")))
        dt._connector_cache[str(conn.id)] = (stale, time.monotonic() - dt._CONNECTOR_TTL - 1)
        fresh = _connector()
        with patch(f"{MOD}.PostgreSQLConnector", return_value=fresh) as cls:
            assert await dt._get_or_create_connector(conn) is fresh
        stale.disconnect.assert_awaited_once()
        cls.assert_called_once_with(conn, read_only=True)
        fresh.connect.assert_awaited_once()
        assert dt._connector_cache[str(conn.id)][0] is fresh

    @pytest.mark.parametrize(
        ("db_type", "cls_name", "kwargs", "connects"),
        [
            ("ELASTICSEARCH", "ElasticsearchConnector", {}, True),
            ("MYSQL", "MySQLConnector", {"read_only": True}, True),
            ("MONGODB", "MongoDBConnector", {}, True),
            ("SUPABASE", "SupabaseConnector", {}, True),
            ("BIGQUERY", "BigQueryConnector", {}, True),
            ("SNOWFLAKE", "SnowflakeConnector", {}, True),
            ("SQLSERVER", "SQLServerConnector", {"read_only": True}, True),
            ("CLICKHOUSE", "ClickHouseConnector", {"read_only": True}, True),
            ("DUCKDB", "DuckDBConnector", {}, True),
            ("DATADOG", "DatadogConnector", {}, False),
            ("DATABRICKS", "DatabricksConnector", {}, False),
            ("DOCKER", "DockerConnector", {}, False),
        ],
    )
    async def test_creates_connector_per_type(self, db_type, cls_name, kwargs, connects):
        conn = _conn(db_type)
        instance = _connector()
        with patch(f"{MOD}.{cls_name}", return_value=instance) as cls:
            result = await dt._get_or_create_connector(conn)
        assert result is instance
        cls.assert_called_once_with(conn, **kwargs)
        assert instance.connect.await_count == (1 if connects else 0)
        assert dt._connector_cache[str(conn.id)][0] is instance

    async def test_sqlite_uses_path_and_tenant(self):
        conn = _conn("SQLITE", database_path="/data/x.db")
        instance = _connector()
        with patch(f"{MOD}.SQLiteConnector", return_value=instance) as cls:
            assert await dt._get_or_create_connector(conn) is instance
        cls.assert_called_once_with(database_path="/data/x.db", tenant_id=conn.tenant_id)

    async def test_unknown_type_returns_none(self):
        conn = _conn("ORACLE")
        assert await dt._get_or_create_connector(conn) is None
        assert str(conn.id) not in dt._connector_cache


class TestQueryDatabase:
    async def test_count_guard_blocks_large_table(self):
        conn = _conn()
        connector = _connector(execute_query=AsyncMock(return_value={"rows": [{"_n": 1_000_000}]}))
        with _get_connector(connector):
            result = await dt.internal_query_database(
                str(conn.id), "SELECT * FROM events", str(conn.tenant_id), _session(conn)
            )
        assert result["success"] is False
        assert "Table 'events' contains 1,000,000 rows" in result["error"]
        assert result["row_count_estimate"] == 1_000_000
        assert result["connection_name"] == "Main DB"
        assert result["database_type"] == "postgresql"
        # Only the COUNT(*) probe ran; the broad query itself was never executed
        connector.execute_query.assert_awaited_once_with('SELECT COUNT(*) AS _n FROM "events"')

    async def test_count_guard_allows_small_table(self):
        conn = _conn()
        connector = _connector(
            execute_query=AsyncMock(
                side_effect=[{"rows": [{"_n": 3}]}, {"rows": [{"id": 1}], "row_count": 1, "columns": ["id"]}]
            )
        )
        with _get_connector(connector):
            result = await dt.internal_query_database(
                str(conn.id), "SELECT * FROM events", str(conn.tenant_id), _session(conn)
            )
        assert result["success"] is True
        assert result["data"] == [{"id": 1}]

    async def test_count_guard_failure_is_non_blocking(self):
        conn = _conn()
        connector = _connector(execute_query=AsyncMock(return_value={"rows": [{"id": 1}], "row_count": 1}))
        get = AsyncMock(side_effect=[RuntimeError("guard failed"), connector])
        with patch.object(dt, "_get_or_create_connector", get):
            result = await dt.internal_query_database(
                str(conn.id), "SELECT * FROM events", str(conn.tenant_id), _session(conn)
            )
        assert result["success"] is True
        assert result["row_count"] == 1

    async def test_routes_sqlite(self):
        conn = _conn("SQLITE", database_path="/x.db", host=None)
        connector = _connector(
            execute_query=AsyncMock(
                return_value={"rows": [{"n": 1}], "row_count": 1, "columns": ["n"], "query": "SELECT 1 AS n"}
            )
        )
        with _get_connector(connector):
            result = await dt.internal_query_database(
                str(conn.id), "SELECT 1 AS n LIMIT 1", str(conn.tenant_id), _session(conn)
            )
        assert result == {
            "success": True,
            "data": [{"n": 1}],
            "row_count": 1,
            "columns": ["n"],
            "query_executed": "SELECT 1 AS n",
            "connection_name": "Main DB",
            "database_type": "sqlite",
        }

    async def test_routes_generic(self):
        conn = _conn("MONGODB")
        connector = _connector(
            execute_query=AsyncMock(return_value={"success": True, "rows": [{"a": 1}], "row_count": 1, "columns": []})
        )
        with _get_connector(connector):
            result = await dt.internal_query_database(
                str(conn.id), '{"find": "users"}', str(conn.tenant_id), _session(conn)
            )
        assert result["success"] is True
        assert result["data"] == [{"a": 1}]
        assert result["database_type"] == "mongodb"
        assert result["query_executed"] == '{"find": "users"}'
        assert result["error"] is None

    async def test_unsupported_type(self):
        conn = _conn("ORACLE")
        result = await dt.internal_query_database(str(conn.id), "SELECT 1", str(conn.tenant_id), _session(conn))
        assert result == {"success": False, "error": "Unsupported database type: ORACLE"}

    async def test_invalid_connection_id(self):
        result = await dt.internal_query_database("not-a-uuid", "SELECT 1", str(uuid4()), _session(None))
        assert result["success"] is False
        assert result["error"].startswith("Failed to execute query:")


class TestExecuteHelpers:
    @pytest.mark.parametrize(
        ("func", "db_type", "label"),
        [
            (dt._execute_postgresql_query, "POSTGRESQL", "PostgreSQL"),
            (dt._execute_elasticsearch_query, "ELASTICSEARCH", "Elasticsearch"),
            (dt._execute_sqlite_query, "SQLITE", "SQLite"),
            (dt._execute_generic_query, "MYSQL", "mysql"),
        ],
    )
    async def test_connector_unavailable(self, func, db_type, label):
        conn = _conn(db_type)
        with _get_connector(None):
            result = await func(conn, "SELECT 1")
        assert result == {
            "success": False,
            "error": f"Failed to create {label} connector.",
            "connection_name": "Main DB",
            "database_type": db_type.lower(),
        }

    @pytest.mark.parametrize(
        ("func", "db_type", "message"),
        [
            (dt._execute_postgresql_query, "POSTGRESQL", "PostgreSQL query failed: pool gone"),
            (dt._execute_elasticsearch_query, "ELASTICSEARCH", "Elasticsearch query failed: pool gone"),
            (dt._execute_sqlite_query, "SQLITE", "SQLite query failed: pool gone"),
            (dt._execute_generic_query, "MYSQL", "MYSQL query failed: pool gone"),
        ],
    )
    async def test_errors_evict_cached_connector(self, func, db_type, message):
        conn = _conn(db_type)
        dt._connector_cache[str(conn.id)] = (object(), time.monotonic())
        with _failing_get_connector():
            result = await func(conn, "SELECT 1")
        assert result["success"] is False
        assert result["error"] == message
        assert result["database_type"] == db_type.lower()
        assert str(conn.id) not in dt._connector_cache

    async def test_elasticsearch_requires_json_dsl(self):
        conn = _conn("ELASTICSEARCH")
        with _get_connector(_connector()):
            result = await dt._execute_elasticsearch_query(conn, "find all errors")
        assert result["success"] is False
        assert "provide DSL query as JSON" in result["error"]

    async def test_elasticsearch_success_extracts_paging(self):
        conn = _conn("ELASTICSEARCH")
        connector = _connector(
            execute_search=AsyncMock(return_value={"success": True, "results": [{"a": 1}, {"a": 2}], "total": 40})
        )
        query = '{"index": "logs", "size": 2, "from": 4, "query": {"match_all": {}}}'
        with _get_connector(connector):
            result = await dt._execute_elasticsearch_query(conn, query)
        assert result["success"] is True
        assert result["row_count"] == 2
        assert result["total_hits"] == 40
        connector.execute_search.assert_awaited_once_with(
            index="logs", query={"query": {"match_all": {}}}, size=2, from_=4
        )

    async def test_generic_query_truncates_large_results(self):
        conn = _conn("MYSQL")
        rows = [{"v": "x" * 990} for _ in range(100)]
        connector = _connector(execute_query=AsyncMock(return_value={"success": True, "rows": rows, "row_count": 100}))
        with _get_connector(connector):
            result = await dt._execute_generic_query(conn, "SELECT v FROM t LIMIT 100")
        assert result["success"] is True
        assert result["row_count"] == 100
        assert len(result["data"]) < 100
        assert "Result truncated" in result["truncation_note"]


class TestListConnections:
    async def test_error(self):
        session = MagicMock()
        session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        result = await dt.internal_list_database_connections(str(uuid4()), session)
        assert result == {"success": False, "error": "Failed to list connections: db down"}

    async def test_descriptions(self):
        conns = [
            _conn("postgresql"),
            _conn("sqlite", host=None, database_path="/data/a.db"),
            _conn("datadog", host=None, database_path=None),
        ]
        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock(scalars=lambda: MagicMock(all=lambda: conns)))
        result = await dt.internal_list_database_connections(str(uuid4()), session)
        assert result["count"] == 3
        descriptions = [c["description"] for c in result["connections"]]
        assert descriptions == [
            "POSTGRESQL database at db.example.com:5432/app",
            "SQLITE database at /data/a.db",
            "DATADOG database",
        ]


class TestGetSchema:
    async def test_connection_not_found(self):
        cid = str(uuid4())
        result = await dt.internal_get_database_schema(cid, str(uuid4()), _session(None))
        assert result == {"success": False, "error": f"Database connection not found: {cid}"}

    async def test_unsupported_type(self):
        conn = _conn("ORACLE")
        result = await dt.internal_get_database_schema(str(conn.id), str(conn.tenant_id), _session(conn))
        assert result == {"success": False, "error": "Unsupported database type: ORACLE"}

    async def test_invalid_uuid(self):
        result = await dt.internal_get_database_schema("nope", str(uuid4()), _session(None))
        assert result["success"] is False
        assert result["error"].startswith("Failed to get schema:")

    async def test_generic_schema_limits_tables(self):
        conn = _conn("MYSQL")
        tables = [{"name": f"t{i}"} for i in range(25)]
        connector = _connector(get_schema=AsyncMock(return_value={"success": True, "tables": tables}))
        with _get_connector(connector):
            result = await dt.internal_get_database_schema(str(conn.id), str(conn.tenant_id), _session(conn))
        assert result["success"] is True
        assert len(result["schema"]["tables"]) == 20
        assert result["schema"]["total_tables"] == 25
        assert result["database_type"] == "mysql"

    async def test_postgresql_schema_limits_tables(self):
        conn = _conn()
        connector = _connector(
            get_tables=AsyncMock(return_value=[f"t{i}" for i in range(22)]),
            get_table_info=AsyncMock(side_effect=lambda t: {"table": t}),
        )
        with _get_connector(connector):
            result = await dt._get_postgresql_schema(conn)
        assert result["success"] is True
        assert result["schema"]["total_tables"] == 22
        assert len(result["schema"]["tables"]) == 20
        assert result["schema"]["tables"][0] == {"table": "t0"}

    async def test_elasticsearch_schema(self):
        conn = _conn("ELASTICSEARCH")
        connector = _connector(
            get_indices=AsyncMock(return_value={"indices": [{"name": "logs"}, {"name": "users"}]}),
            get_index_mapping=AsyncMock(side_effect=lambda n: {"props": n}),
        )
        with _get_connector(connector):
            result = await dt._get_elasticsearch_schema(conn)
        assert result["schema"] == {
            "indices": [
                {"index": "logs", "mapping": {"props": "logs"}},
                {"index": "users", "mapping": {"props": "users"}},
            ],
            "total_indices": 2,
        }

    async def test_sqlite_schema_success(self):
        conn = _conn("SQLITE")
        connector = _connector(get_schema=AsyncMock(return_value={"success": True, "tables": [{"name": "t"}]}))
        with _get_connector(connector):
            result = await dt.internal_get_database_schema(str(conn.id), str(conn.tenant_id), _session(conn))
        assert result["success"] is True
        assert result["schema"] == {"tables": [{"name": "t"}], "total_tables": 1}

    async def test_sqlite_schema_failure_result(self):
        conn = _conn("SQLITE")
        connector = _connector(get_schema=AsyncMock(return_value={"success": False, "error": "locked"}))
        with _get_connector(connector):
            result = await dt._get_sqlite_schema(conn)
        assert result == {
            "success": False,
            "error": "locked",
            "connection_name": "Main DB",
            "database_type": "sqlite",
        }

    @pytest.mark.parametrize(
        ("func", "db_type", "label"),
        [
            (dt._get_postgresql_schema, "POSTGRESQL", "PostgreSQL"),
            (dt._get_elasticsearch_schema, "ELASTICSEARCH", "Elasticsearch"),
            (dt._get_sqlite_schema, "SQLITE", "SQLite"),
            (dt._get_generic_schema, "MONGODB", "mongodb"),
        ],
    )
    async def test_connector_unavailable(self, func, db_type, label):
        conn = _conn(db_type)
        with _get_connector(None):
            result = await func(conn)
        assert result["success"] is False
        assert result["error"] == f"Failed to create {label} connector."
        assert result["database_type"] == db_type.lower()

    @pytest.mark.parametrize(
        ("func", "db_type", "label"),
        [
            (dt._get_postgresql_schema, "POSTGRESQL", "PostgreSQL"),
            (dt._get_elasticsearch_schema, "ELASTICSEARCH", "Elasticsearch"),
            (dt._get_sqlite_schema, "SQLITE", "SQLite"),
            (dt._get_generic_schema, "MONGODB", "mongodb"),
        ],
    )
    async def test_errors_evict_cached_connector(self, func, db_type, label):
        conn = _conn(db_type)
        dt._connector_cache[str(conn.id)] = (object(), time.monotonic())
        with _failing_get_connector():
            result = await func(conn)
        assert result["success"] is False
        assert result["error"] == f"Failed to get {label} schema: pool gone"
        assert str(conn.id) not in dt._connector_cache


def _chart_session():
    chart_id = uuid4()
    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.add = MagicMock()
    txn = AsyncMock()
    txn.__aenter__ = AsyncMock(return_value=txn)
    txn.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=txn)

    async def _refresh(obj):
        obj.id = chart_id

    session.refresh.side_effect = _refresh
    return session, chart_id


class _FakeChart:
    def __init__(self, **kwargs):
        self.id = None
        for key, value in kwargs.items():
            setattr(self, key, value)


class TestGenerateChart:
    async def _generate(self, query_result, chart_type="bar", **kwargs):
        session, chart_id = _chart_session()
        with (
            patch(f"{MOD}.ChartService") as service_cls,
            patch(f"{MOD}.Chart", _FakeChart),
            patch(
                "src.core.database.get_async_session_factory", MagicMock(return_value=MagicMock(return_value=session))
            ),
        ):
            service = service_cls.return_value
            service.generate_chart_from_query_result.return_value = {"labels": ["a"]}
            service._generate_chart_config.return_value = {"type": "base"}
            result = await dt.internal_generate_chart(
                query_result, chart_type, "Title", str(uuid4()), str(uuid4()), MagicMock(), **kwargs
            )
        return result, service, session, chart_id

    async def test_unparseable_string(self):
        result, service, _, _ = await self._generate("not json")
        assert result["success"] is False
        assert "could not be parsed as JSON" in result["error"]
        service.generate_chart_from_query_result.assert_not_called()

    async def test_json_string_list_is_parsed(self):
        result, service, session, chart_id = await self._generate('[{"day": "mon", "count": 3}]', chart_type=None)
        assert result["success"] is True
        assert result["chart_id"] == str(chart_id)
        assert result["chart_type"] == "bar"  # default when not specified
        assert result["library"] == "chartjs"
        service.generate_chart_from_query_result.assert_called_once_with(
            query_result=[{"day": "mon", "count": 3}], chart_type="bar"
        )
        session.add.assert_called_once()

    async def test_flat_dict_becomes_label_value_rows(self):
        result, service, _, _ = await self._generate({"total": 10, "pending": 4, "note": "ignored"}, chart_type="area")
        assert result["success"] is True
        assert result["library"] == "recharts"
        service.generate_chart_from_query_result.assert_called_once_with(
            query_result=[{"label": "total", "value": 10}, {"label": "pending", "value": 4}], chart_type="area"
        )

    async def test_unwraps_paginated_results(self):
        rows = [{"d": "x", "n": 1}]
        result, service, _, _ = await self._generate({"data": {"count": 1, "results": rows}})
        assert result["success"] is True
        assert service.generate_chart_from_query_result.call_args.kwargs["query_result"] == rows

    async def test_unwraps_wrapped_data(self):
        rows = [{"d": "x", "n": "2.5"}]
        result, service, _, _ = await self._generate({"data": {"meta": {}, "data": rows}})
        assert result["success"] is True
        assert service.generate_chart_from_query_result.call_args.kwargs["query_result"] == rows

    async def test_rejects_raw_records_with_many_columns(self):
        row = {f"c{i}": i for i in range(8)}
        result, service, _, _ = await self._generate([row])
        assert result["success"] is False
        assert "contains 8 columns (c0, c1, c2, c3, c4, c5...)" in result["error"]
        service.generate_chart_from_query_result.assert_not_called()

    async def test_rejects_non_numeric_second_column(self):
        result, _, _, _ = await self._generate([{"day": "mon", "status": "open"}])
        assert result["success"] is False
        assert "Column 'status' (value 'open') is not numeric" in result["error"]

    async def test_custom_config_merged_without_private_keys(self):
        result, _, _, _ = await self._generate(
            [{"d": "x", "n": 1}],
            config={"_runtime_context": object(), "_private": 1, "legend": False},
            library="plotly",
            description="My desc",
            conversation_id=str(uuid4()),
            message_id=str(uuid4()),
        )
        assert result["success"] is True
        assert result["library"] == "plotly"
        assert result["chart_config"] == {"type": "base", "legend": False}
        assert result["message"] == "Chart 'Title' created successfully"

    async def test_only_private_config_keys_leave_config_untouched(self):
        result, _, _, _ = await self._generate([{"d": "x", "n": 1}], config={"_runtime_context": object()})
        assert result["chart_config"] == {"type": "base"}

    async def test_service_failure(self):
        with patch(f"{MOD}.ChartService") as service_cls:
            service_cls.return_value.generate_chart_from_query_result.side_effect = ValueError("bad shape")
            result = await dt.internal_generate_chart(
                [{"d": "x", "n": 1}], "bar", "T", str(uuid4()), str(uuid4()), MagicMock()
            )
        assert result == {"success": False, "error": "Failed to generate chart: bad shape"}


class TestQueryAndChart:
    async def test_query_failure_short_circuits(self):
        failed = {"success": False, "error": "syntax"}
        with (
            patch.object(dt, "internal_query_database", AsyncMock(return_value=failed)),
            patch.object(dt, "internal_generate_chart", AsyncMock()) as chart,
        ):
            result = await dt.internal_query_and_chart("c", "q", "T", "t", "a", MagicMock())
        assert result == {"success": False, "error": "Query failed: syntax", "query_result": failed}
        chart.assert_not_awaited()

    async def test_chart_failure_is_reported(self):
        query_result = {"success": True, "data": [{"a": 1}], "row_count": 1, "columns": ["a"], "connection_name": "DB"}
        with (
            patch.object(dt, "internal_query_database", AsyncMock(return_value=query_result)),
            patch.object(
                dt, "internal_generate_chart", AsyncMock(return_value={"success": False, "error": "no data"})
            ) as chart,
        ):
            result = await dt.internal_query_and_chart(
                "c", "q", "T", "t", "a", MagicMock(), chart_type="pie", chart_description="d"
            )
        assert result["success"] is False
        assert result["error"] == "no data"
        assert result["message"] is None
        assert result["query_result"] == {"row_count": 1, "columns": ["a"], "connection_name": "DB"}
        assert chart.await_args.kwargs["chart_type"] == "pie"
        assert chart.await_args.kwargs["description"] == "d"

    async def test_unexpected_error(self):
        with patch.object(dt, "internal_query_database", AsyncMock(side_effect=RuntimeError("boom"))):
            result = await dt.internal_query_and_chart("c", "q", "T", "t", "a", MagicMock())
        assert result == {"success": False, "error": "Failed to execute query and generate chart: boom"}
