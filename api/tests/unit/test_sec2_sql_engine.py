"""Engine-level read-only enforcement, ODBC string hardening and connect-time SSRF checks for DB connectors."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.config.settings import settings
from src.services.security import url_validator

pytestmark = pytest.mark.unit


def _conn(**kw):
    base = {
        "id": "c1",
        "host": "db.example.com",
        "port": 1433,
        "database_name": "sales",
        "username": "reader",
        "password_encrypted": "x",
        "connection_params": {},
        "tenant_id": "t1",
        "database_path": None,
    }
    return SimpleNamespace(**{**base, **kw})


# --- SQL Server ------------------------------------------------------------------------------


def test_sqlserver_dsn_quotes_values_and_coerces_flags():
    from src.services.database.sqlserver_connector import SQLServerConnector

    dsn = SQLServerConnector(_conn(connection_params={"trust_server_certificate": "no;Server=evil"}))._build_dsn(
        "p;w}d"
    )
    assert dsn == (
        "DRIVER={ODBC Driver 18 for SQL Server};SERVER=db.example.com,1433;DATABASE={sales};UID={reader};"
        "PWD={p;w}}d};TrustServerCertificate=no;"
    )
    assert "TrustServerCertificate=yes;" in SQLServerConnector(_conn())._build_dsn("p")


@pytest.mark.parametrize(
    "override",
    [
        {"connection_params": {"driver": "x};Server=evil;{"}},
        {"connection_params": {"driver": "/tmp/evil.so"}},
        {"host": "db.example.com;Trusted_Connection=yes"},
        {"host": "a b"},
        {"host": "db}"},
        {"database_name": "sales;Server=evil"},
        {"database_name": "sa{les"},
        {"username": "reader=1"},
        {"username": "re\nader"},
    ],
)
def test_sqlserver_dsn_rejects_injection(override):
    from src.services.database.sqlserver_connector import SQLServerConnector

    with pytest.raises(ValueError):
        SQLServerConnector(_conn(**override))._build_dsn("pw")


def _odbc_pool(cursor, conn):
    cm = MagicMock(__aenter__=AsyncMock(return_value=cursor), __aexit__=AsyncMock(return_value=False))
    conn.cursor = MagicMock(return_value=cm)
    pool = MagicMock()
    pool.acquire.return_value = MagicMock(
        __aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False)
    )
    return pool


@pytest.mark.asyncio
@pytest.mark.parametrize("more_results", [False, True])
async def test_sqlserver_read_only_always_rolls_back_and_refuses_extra_result_sets(more_results):
    from src.services.database.sqlserver_connector import SQLServerConnector

    cursor = MagicMock(description=[("a",)])
    cursor.execute = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=[(1,)])
    cursor.nextset = AsyncMock(return_value=more_results)
    conn = MagicMock(rollback=AsyncMock())
    connector = SQLServerConnector(_conn(), read_only=True)
    connector._pool = _odbc_pool(cursor, conn)

    result = await connector.execute_query("SELECT 1 AS a")
    conn.rollback.assert_awaited_once()
    assert result["success"] is (not more_results)
    if not more_results:
        assert result["rows"] == [{"a": 1}]


@pytest.mark.asyncio
async def test_sqlserver_read_only_pool_is_not_autocommit():
    import sys

    from src.services.database.sqlserver_connector import SQLServerConnector

    fake = MagicMock(create_pool=AsyncMock())
    with (
        patch.dict(sys.modules, {"aioodbc": fake}),
        patch("src.services.database.sqlserver_connector.decrypt_value", return_value="pw"),
    ):
        assert await SQLServerConnector(_conn(), read_only=True).connect()
        assert fake.create_pool.call_args.kwargs["autocommit"] is False
        assert await SQLServerConnector(_conn()).connect()
        assert fake.create_pool.call_args.kwargs["autocommit"] is True


# --- MySQL / ClickHouse / Snowflake / BigQuery / PostgreSQL -----------------------------------------


@pytest.mark.asyncio
async def test_mysql_read_only_fails_closed_when_multi_statements_cannot_be_disabled():
    from src.services.database.mysql_connector import MySQLConnector

    cur = MagicMock(execute=AsyncMock(), fetchall=AsyncMock(return_value=[]), description=None)
    conn = MagicMock(rollback=AsyncMock())
    conn._execute_command = AsyncMock(side_effect=RuntimeError("unsupported"))
    connector = MySQLConnector(_conn(), read_only=True)
    connector._pool = _odbc_pool(cur, conn)

    result = await connector.execute_query("SELECT 1")
    assert result["success"] is False
    cur.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_clickhouse_read_only_sends_readonly_setting():
    from src.services.database.clickhouse_connector import ClickHouseConnector

    def client(readonly_value):
        c = MagicMock()
        c.query = AsyncMock(return_value=MagicMock(column_names=["a"], result_rows=[(1,)], row_count=1))
        c.client.server_settings = {"readonly": SimpleNamespace(value=readonly_value)}
        return c

    connector = ClickHouseConnector(_conn(), read_only=True)
    connector._client = client("0")
    assert (await connector.execute_query("SELECT 1"))["success"] is True
    assert connector._client.query.call_args.kwargs["settings"] == {"readonly": 2}

    connector._client = client("1")  # user profile already read-only: nothing to (or allowed to) change
    await connector.execute_query("SELECT 1")
    assert connector._client.query.call_args.kwargs["settings"] is None

    plain = ClickHouseConnector(_conn())
    plain._client = client("0")
    await plain.execute_query("SELECT 1")
    assert plain._client.query.call_args.kwargs["settings"] is None


@pytest.mark.asyncio
async def test_snowflake_rejects_account_that_is_not_a_plain_label_and_pins_single_statement():
    import sys

    from src.services.database.snowflake_connector import SnowflakeConnector

    fake = MagicMock()
    with (
        patch.dict(sys.modules, {"snowflake": fake, "snowflake.connector": fake.connector}),
        patch("src.services.database.snowflake_connector.decrypt_value", return_value="pw"),
    ):
        assert not await SnowflakeConnector(_conn(host="evil.example/x?")).connect()
        assert not await SnowflakeConnector(_conn(host="a@10.0.0.1")).connect()
        fake.connector.connect.assert_not_called()
        assert await SnowflakeConnector(_conn(host="xy12345.eu-west-1")).connect()
        assert fake.connector.connect.call_args.kwargs["session_parameters"] == {"MULTI_STATEMENT_COUNT": 1}


def test_bigquery_service_account_token_uri_is_pinned():
    from src.services.database.bigquery_connector import _safe_service_account

    key = {
        "type": "service_account",
        "project_id": "p",
        "private_key": "k",
        "client_email": "a@p.iam.gserviceaccount.com",
        "token_uri": "http://169.254.169.254/latest/meta-data/",
        "auth_uri": "http://10.0.0.1/",
        "service_account_impersonation_url": "http://10.0.0.1/",
    }
    safe = _safe_service_account(key)
    assert safe["token_uri"] == "https://oauth2.googleapis.com/token"
    assert "auth_uri" not in safe and "service_account_impersonation_url" not in safe
    assert safe["client_email"] == key["client_email"]
    for bad in ({**key, "type": "external_account"}, {**key, "type": "impersonated_service_account"}, "[]", None):
        with pytest.raises(ValueError):
            _safe_service_account(bad)


@pytest.mark.asyncio
async def test_bigquery_connect_refuses_non_service_account_credentials():
    from src.services.database.bigquery_connector import BigQueryConnector

    params = {"project_id": "p", "service_account_json": {"type": "external_account", "token_url": "http://10.0.0.1/"}}
    assert not await BigQueryConnector(_conn(connection_params=params)).connect()


@pytest.mark.asyncio
async def test_postgres_connection_params_cannot_redirect_the_connection():
    from src.services.database import postgresql_connector as pg

    params = {"ssl": "require", "dsn": "postgresql://10.0.0.1/x", "passfile": "/etc/passwd", "host": "10.0.0.1"}
    with (
        patch.object(pg.asyncpg, "create_pool", AsyncMock()) as create_pool,
        patch.object(pg, "decrypt_value", return_value="pw"),
    ):
        assert await pg.PostgreSQLConnector(_conn(port=5432, connection_params=params), read_only=True).connect()
    kwargs = create_pool.call_args.kwargs
    assert kwargs["host"] == "db.example.com" and kwargs["ssl"] == "require"
    assert "dsn" not in kwargs and "passfile" not in kwargs


# --- SSRF ------------------------------------------------------------------------------------


@pytest.mark.parametrize("ip", ["168.63.129.16", "169.254.169.254", "fd00:ec2::254", "100.100.100.200"])
def test_metadata_addresses_blocked_even_when_private_targets_allowed(monkeypatch, ip):
    monkeypatch.setattr(settings, "allow_private_network_targets", True)
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: [ip])
    assert url_validator.is_private_ip(ip)
    assert url_validator.check_network_target(ip, 80) is not None
    assert url_validator.check_network_target("rebind.example.com", 80) is not None
    assert url_validator.validate_url(f"http://{'[' + ip + ']' if ':' in ip else ip}/")[0] is False


def test_private_targets_fail_safe_when_app_env_is_unset(monkeypatch):
    monkeypatch.setattr(settings, "allow_private_network_targets", None)
    monkeypatch.setattr(settings, "app_debug", False)
    monkeypatch.setattr(settings, "app_env", "development")  # explicit
    assert url_validator.private_network_targets_allowed()
    monkeypatch.setattr(settings, "app_env", "production")
    assert not url_validator.private_network_targets_allowed()

    # APP_ENV not configured: app_env silently defaults to "development" — must NOT allow private targets.
    monkeypatch.setattr(settings, "app_env", "development")
    monkeypatch.setattr(settings, "__pydantic_fields_set__", settings.model_fields_set - {"app_env"})
    assert not url_validator.private_network_targets_allowed()
    monkeypatch.setattr(settings, "app_debug", True)
    assert url_validator.private_network_targets_allowed()


@pytest.mark.parametrize(
    ("db_type", "host"),
    [
        ("POSTGRESQL", "db.example.com/x"),
        ("POSTGRESQL", "db.example.com;Trusted_Connection=yes"),
        ("MYSQL", "db example.com"),
        ("SQLSERVER", "db.example.com,1433;Encrypt=no"),
        ("CLICKHOUSE", "user@db.example.com"),
        ("ELASTICSEARCH", "http://es.example.com:9200"),
        ("MONGODB", "db.example.com:27017,10.0.0.1"),
        ("POSTGRESQL", "db.example.com:5432"),
        ("POSTGRESQL", ""),
        ("SUPABASE", "https://exa mple.supabase.co"),
    ],
)
def test_database_target_host_must_be_a_bare_hostname(monkeypatch, db_type, host):
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: ["93.184.216.34"])
    assert url_validator.check_database_target(db_type, host, 5432) is not None


def test_database_target_accepts_valid_hosts(monkeypatch):
    from src.models.database_connection import DatabaseConnectionType

    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: ["93.184.216.34"])
    monkeypatch.setattr(url_validator, "_platform_service_endpoints", lambda: [])
    ok = url_validator.check_database_target
    assert ok(DatabaseConnectionType.POSTGRESQL, "db-1.internal_zone.example.com", 5432) is None
    assert ok("MYSQL", "93.184.216.34", 3306) is None
    assert ok("CLICKHOUSE", "[2606:2800:220:1:248:1893:25c8:1946]", 8443) is None
    assert ok("SUPABASE", "https://abc.supabase.co", None) is None
    assert ok("SUPABASE", "abc.supabase.co", None) is None
    assert ok("DATADOG", "datadoghq.eu", None) is None
    assert ok("BIGQUERY", None, None) is None
    assert ok("SQLITE", "", None) is None


@pytest.mark.asyncio
async def test_connector_target_is_rechecked_at_connect_time(monkeypatch):
    from src.services.agents.internal_tools import database_tools

    connection = _conn(database_type="POSTGRESQL", port=5432, status="active", name="db")
    cached = MagicMock(disconnect=AsyncMock())
    monkeypatch.setitem(database_tools._connector_cache, "c1", (cached, 0.0))
    # Saved as a public host, now resolves to an internal address (DNS rebinding / pre-validation row).
    monkeypatch.setattr(settings, "allow_private_network_targets", False)
    monkeypatch.setattr(url_validator, "resolve_hostname", lambda h: ["10.0.0.5"])
    with patch.object(database_tools, "PostgreSQLConnector") as cls:
        with pytest.raises(PermissionError):
            await database_tools._get_or_create_connector(connection)
        cls.assert_not_called()
    cached.disconnect.assert_awaited_once()
    assert "c1" not in database_tools._connector_cache

    result = await database_tools._execute_postgresql_query(connection, "SELECT 1")
    assert result["success"] is False and "not allowed" in result["error"]


@pytest.mark.asyncio
async def test_agent_connectors_are_created_read_only(monkeypatch):
    from src.services.agents.internal_tools import database_tools

    monkeypatch.setattr(database_tools, "check_database_target", lambda *a: None)
    for db_type, name in (
        ("POSTGRESQL", "PostgreSQLConnector"),
        ("MYSQL", "MySQLConnector"),
        ("SQLSERVER", "SQLServerConnector"),
        ("CLICKHOUSE", "ClickHouseConnector"),
    ):
        monkeypatch.setattr(database_tools, "_connector_cache", {})
        with patch.object(database_tools, name) as cls:
            cls.return_value.connect = AsyncMock(return_value=True)
            await database_tools._get_or_create_connector(_conn(database_type=db_type))
            assert cls.call_args.kwargs["read_only"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("db_type", "name"),
    [
        ("POSTGRESQL", "PostgreSQLConnector"),
        ("MYSQL", "MySQLConnector"),
        ("SQLSERVER", "SQLServerConnector"),
        ("CLICKHOUSE", "ClickHouseConnector"),
    ],
)
async def test_data_analysis_connectors_are_read_only_and_target_checked(db_type, name):
    import uuid

    from src.services.data_analysis_service import DataAnalysisService

    connection = _conn(database_type=db_type)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=connection)))
    svc = DataAnalysisService(db, uuid.uuid4())
    connector = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), execute_query=AsyncMock(return_value={}))

    with (
        patch(f"src.services.data_analysis_service.{name}", return_value=connector) as cls,
        patch("src.services.security.url_validator.check_database_target", return_value=None),
    ):
        assert (await svc.query_database_connection(uuid.uuid4(), "SELECT 1"))["success"] is True
        assert cls.call_args.kwargs["read_only"] is True

    with (
        patch(f"src.services.data_analysis_service.{name}", return_value=connector) as cls,
        patch("src.services.security.url_validator.check_database_target", return_value="private address"),
    ):
        result = await svc.query_database_connection(uuid.uuid4(), "SELECT 1")
        assert result["success"] is False and "not allowed" in result["message"]
        cls.assert_not_called()
