"""Unit tests for data_analysis_tool_functions: parsing, source listing, query tools, stats, export."""

import csv
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.database_connection import DatabaseConnectionType
from src.services.agents.tool_registrations import data_analysis_tool_functions as module
from src.services.agents.tool_registrations.data_analysis_tool_functions import (
    _parse_data_to_dataframe,
    analyze_data_statistics,
    export_data_report,
    list_data_sources,
    query_databricks,
    query_datadog_logs,
    query_datadog_metrics,
    query_docker_logs,
)

SERVICE = "src.services.data_analysis_service.DataAnalysisService"
EXPORT_SERVICE = "src.services.report_export_service.ReportExportService"
PRUNING_RESOLVER = "src.services.agents.context_relevance_pruner.resolve_typesafe_client_for_pruning"
TRIAGE = "src.services.agents.internal_tools.log_triage.triage_log_lines"

ATTACHMENT = "src.services.agents.internal_tools.database_tools.connection_attachment_error"


@pytest.fixture(autouse=True)
def _connection_attached(request):
    """These tests are about what the tools do once allowed; the attachment rule has its own test."""
    if request.cls is TestToolsOnlyUseConnectionsAttachedToTheAgent:
        yield
        return
    with patch(ATTACHMENT, return_value=None):
        yield


def _ctx(**overrides):
    values = {"db_session": MagicMock(), "tenant_id": uuid.uuid4()}
    values.update(overrides)
    return SimpleNamespace(**values)


def _session_returning(connections):
    result = MagicMock()
    result.scalars.return_value.all.return_value = connections
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    return session


def _connection(db_type, name="conn"):
    return SimpleNamespace(id=uuid.uuid4(), name=name, database_type=db_type, status="active")


class TestParseDataToDataframe:
    def test_json_array_becomes_rows(self):
        df = _parse_data_to_dataframe(json.dumps([{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]))
        assert list(df.columns) == ["a", "b"]
        assert df["a"].tolist() == [1, 2]

    def test_single_json_object_is_wrapped_in_one_row(self):
        df = _parse_data_to_dataframe('{"a": 1}')
        assert len(df) == 1
        assert df.iloc[0]["a"] == 1

    def test_semicolon_csv_is_sniffed_and_numeric_columns_converted(self):
        df = _parse_data_to_dataframe("a;b\n1;x\n2;y")
        assert df["a"].tolist() == [1, 2]
        assert str(df["a"].dtype) == "int64"
        assert df["b"].tolist() == ["x", "y"]

    def test_single_column_csv_falls_back_to_comma_delimiter(self):
        df = _parse_data_to_dataframe("abc\n1\n2")
        assert list(df.columns) == ["abc"]
        assert df["abc"].tolist() == [1, 2]

    @pytest.mark.parametrize("raw", ["[]", "42", "just one line"])
    def test_unparseable_or_empty_input_returns_none(self, raw):
        assert _parse_data_to_dataframe(raw) is None

    def test_csv_reader_failure_returns_none(self, monkeypatch):
        def boom(*_args, **_kwargs):
            raise RuntimeError("reader broke")

        monkeypatch.setattr(csv, "DictReader", boom)
        assert _parse_data_to_dataframe("a,b\n1,2") is None


class TestListDataSources:
    async def test_requires_runtime_context(self):
        assert await list_data_sources() == {"success": False, "error": "Runtime context not available"}

    async def test_incomplete_context_is_rejected(self):
        result = await list_data_sources({"_runtime_context": _ctx(db_session=None)})
        assert result == {"success": False, "error": "Runtime context incomplete"}

    async def test_lists_connections_with_their_query_tools(self):
        datadog = _connection(DatabaseConnectionType.DATADOG, "dd")
        databricks = _connection(DatabaseConnectionType.DATABRICKS, "bricks")
        docker = _connection(DatabaseConnectionType.DOCKER, "dock")
        session = _session_returning([datadog, databricks, docker])
        allowed = [uuid.uuid4()]
        ctx = _ctx(db_session=session, allowed_database_connections=allowed)

        result = await list_data_sources({"_runtime_context": ctx})

        assert result["success"] is True
        assert result["count"] == 3
        by_name = {s["name"]: s for s in result["data_sources"]}
        assert by_name["dd"]["query_tool"] == "query_datadog_metrics"
        assert by_name["dd"]["logs_tool"] == "query_datadog_logs"
        assert by_name["dd"]["connection_id"] == str(datadog.id)
        assert by_name["bricks"]["query_tool"] == "query_databricks"
        assert "logs_tool" not in by_name["bricks"]
        assert by_name["dock"]["query_tool"] == "query_docker_logs"
        assert by_name["dock"]["id_param"] == "connection_id"
        # The per-agent allow-list is applied as an extra id filter
        stmt = session.execute.await_args.args[0]
        assert any(isinstance(value, list) and allowed[0] in value for value in stmt.compile().params.values())

    async def test_malformed_allowed_ids_skip_the_id_filter(self):
        session = _session_returning([_connection(DatabaseConnectionType.DOCKER)])
        ctx = _ctx(db_session=session, allowed_database_connections=["not-a-uuid"])

        result = await list_data_sources({"_runtime_context": ctx})

        assert result["success"] is True
        assert result["count"] == 1
        stmt = session.execute.await_args.args[0]
        assert not any("not-a-uuid" in str(value) for value in stmt.compile().params.values())

    async def test_dict_runtime_context_is_supported(self):
        session = _session_returning([])
        result = await list_data_sources({"_runtime_context": {"db_session": session, "tenant_id": uuid.uuid4()}})
        assert result["success"] is True
        assert result["data_sources"] == []
        assert result["count"] == 0

    async def test_query_failure_yields_empty_source_list(self):
        session = MagicMock()
        session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        result = await list_data_sources({"_runtime_context": _ctx(db_session=session)})
        assert result["success"] is True
        assert result["data_sources"] == []

    async def test_unexpected_error_is_reported(self):
        class Broken:
            @property
            def db_session(self):
                raise RuntimeError("context exploded")

        result = await list_data_sources({"_runtime_context": Broken()})
        assert result == {"success": False, "error": "context exploded"}


class TestQueryDatadogMetrics:
    async def test_requires_runtime_context(self):
        result = await query_datadog_metrics(str(uuid.uuid4()), "q", "a", "b")
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_requires_db_session(self):
        result = await query_datadog_metrics(
            str(uuid.uuid4()), "q", "a", "b", config={"_runtime_context": _ctx(db_session=None)}
        )
        assert result == {"success": False, "error": "Database session not available"}

    async def test_delegates_to_service_with_parsed_uuid(self):
        ctx = _ctx()
        connection_id = uuid.uuid4()
        service = MagicMock()
        service.query_datadog_connection = AsyncMock(return_value={"success": True, "rows": [1]})
        with patch(SERVICE, return_value=service) as service_cls:
            result = await query_datadog_metrics(
                str(connection_id), "avg:cpu{*}", "t0", "t1", config={"_runtime_context": ctx}
            )
        assert result == {"success": True, "rows": [1]}
        service_cls.assert_called_once_with(ctx.db_session, ctx.tenant_id)
        service.query_datadog_connection.assert_awaited_once_with(
            connection_id=connection_id, query="avg:cpu{*}", from_time="t0", to_time="t1"
        )

    async def test_invalid_connection_id_is_reported_as_error(self):
        with patch(SERVICE, return_value=MagicMock()):
            result = await query_datadog_metrics("nope", "q", "a", "b", config={"_runtime_context": _ctx()})
        assert result["success"] is False
        assert "badly formed" in result["error"]


class TestQueryDatadogLogs:
    async def test_requires_runtime_context(self):
        result = await query_datadog_logs(str(uuid.uuid4()), "q", "a", "b")
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_requires_db_session(self):
        result = await query_datadog_logs(
            str(uuid.uuid4()), "q", "a", "b", config={"_runtime_context": {"tenant_id": uuid.uuid4()}}
        )
        assert result == {"success": False, "error": "Database session not available"}

    async def test_service_failure_is_reported(self):
        service = MagicMock()
        service.query_datadog_connection = AsyncMock(side_effect=RuntimeError("datadog down"))
        with patch(SERVICE, return_value=service):
            result = await query_datadog_logs(str(uuid.uuid4()), "q", "a", "b", config={"_runtime_context": _ctx()})
        assert result == {"success": False, "error": "datadog down"}

    async def test_existing_logs_prefix_is_not_duplicated(self):
        service = MagicMock()
        service.query_datadog_connection = AsyncMock(return_value={"success": False, "error": "x"})
        with patch(SERVICE, return_value=service):
            result = await query_datadog_logs(
                str(uuid.uuid4()), "Logs: status:error", "a", "b", config={"_runtime_context": _ctx()}
            )
        assert result == {"success": False, "error": "x"}
        assert service.query_datadog_connection.await_args.kwargs["query"] == "Logs: status:error"


class TestQueryDatabricks:
    async def test_requires_runtime_context(self):
        result = await query_databricks(str(uuid.uuid4()), "select 1")
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_requires_db_session(self):
        result = await query_databricks(
            str(uuid.uuid4()), "select 1", config={"_runtime_context": _ctx(db_session=None)}
        )
        assert result == {"success": False, "error": "Database session not available"}

    async def test_delegates_to_service(self):
        ctx = _ctx()
        connection_id = uuid.uuid4()
        service = MagicMock()
        service.query_databricks_connection = AsyncMock(return_value={"success": True, "rows": []})
        with patch(SERVICE, return_value=service) as service_cls:
            result = await query_databricks(str(connection_id), "select 1", limit=5, config={"_runtime_context": ctx})
        assert result == {"success": True, "rows": []}
        service_cls.assert_called_once_with(ctx.db_session, ctx.tenant_id)
        service.query_databricks_connection.assert_awaited_once_with(
            connection_id=connection_id, query="select 1", limit=5
        )

    async def test_service_failure_is_reported(self):
        service = MagicMock()
        service.query_databricks_connection = AsyncMock(side_effect=RuntimeError("warehouse stopped"))
        with patch(SERVICE, return_value=service):
            result = await query_databricks(str(uuid.uuid4()), "select 1", config={"_runtime_context": _ctx()})
        assert result == {"success": False, "error": "warehouse stopped"}


class TestQueryDockerLogs:
    async def test_requires_runtime_context(self):
        result = await query_docker_logs(str(uuid.uuid4()))
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_requires_db_session(self):
        result = await query_docker_logs(str(uuid.uuid4()), config={"_runtime_context": _ctx(db_session=None)})
        assert result == {"success": False, "error": "Database session not available"}

    async def test_without_target_lists_containers(self):
        service = MagicMock()
        service.query_docker_connection = AsyncMock(return_value={"success": True, "data": {"containers": []}})
        connection_id = uuid.uuid4()
        with patch(SERVICE, return_value=service):
            result = await query_docker_logs(str(connection_id), config={"_runtime_context": _ctx()})
        assert result == {"success": True, "data": {"containers": []}}
        service.query_docker_connection.assert_awaited_once_with(connection_id=connection_id, query="containers")

    async def test_triage_replaces_logs_when_applied(self):
        service = MagicMock()
        service.query_docker_connection = AsyncMock(
            return_value={"success": True, "data": {"logs": "keep me\n\n  \ndrop me\n"}}
        )
        note = MagicMock(applied=True)
        note.to_dict.return_value = {"kept": 1}
        triage = AsyncMock(return_value=(["keep me"], note))
        with (
            patch(SERVICE, return_value=service),
            patch(PRUNING_RESOLVER, AsyncMock(return_value="client")),
            patch(TRIAGE, triage),
        ):
            result = await query_docker_logs(
                str(uuid.uuid4()), container_name="web", config={"_runtime_context": _ctx()}
            )
        assert result["data"] == {"logs": "keep me", "triage": {"kept": 1}}
        assert service.query_docker_connection.await_args.kwargs["query"] == "logs web"
        triage.assert_awaited_once_with("client", ["keep me", "drop me"], source="docker_logs", query_context="web")

    async def test_service_failure_is_reported(self):
        service = MagicMock()
        service.query_docker_connection = AsyncMock(side_effect=RuntimeError("daemon unreachable"))
        with patch(SERVICE, return_value=service):
            result = await query_docker_logs(str(uuid.uuid4()), config={"_runtime_context": _ctx()})
        assert result == {"success": False, "error": "daemon unreachable"}


class TestAnalyzeDataStatistics:
    @pytest.mark.parametrize("data", ["", None, ["not", "a", "string"]])
    async def test_rejects_non_string_or_empty_data(self, data):
        result = await analyze_data_statistics(data)
        assert result == {"success": False, "error": "Data must be provided as a string"}

    async def test_unparseable_data_is_rejected(self):
        result = await analyze_data_statistics("just one line")
        assert result == {"success": False, "error": "Could not parse data or data is empty"}

    async def test_unknown_columns_are_reported(self):
        result = await analyze_data_statistics("a,b\n1,2\n3,4", columns=["a", "zzz", "yyy"])
        assert result == {"success": False, "error": "Columns not found in data: zzz, yyy"}

    async def test_numeric_and_categorical_statistics(self):
        result = await analyze_data_statistics("name,score,city\na,1,x\nb,2,x\nc,3,y\n")

        assert result["success"] is True
        assert (result["row_count"], result["column_count"]) == (3, 3)
        assert result["columns"] == ["name", "score", "city"]
        assert result["numeric_stats"]["score"] == {
            "count": 3,
            "mean": 2.0,
            "median": 2.0,
            "std": 1.0,
            "min": 1.0,
            "max": 3.0,
            "quartiles": {"q25": 1.5, "q50": 2.0, "q75": 2.5},
        }
        assert result["categorical_stats"]["city"] == {
            "unique_count": 2,
            "top_values": {"x": 2, "y": 1},
            "most_common": "x",
        }
        charts = result["charts"]
        assert [c["chart_type"] for c in charts] == ["box", "bar"]
        assert charts[0]["data"]["data"] == [{"type": "box", "y": [1, 2, 3], "name": "score"}]
        assert len(charts[0]["table_data"]) == 3
        assert charts[1]["title"] == "Top Values: name"
        assert charts[1]["data"]["labels"] == ["a", "b", "c"]

    async def test_column_filter_limits_the_analysis(self):
        result = await analyze_data_statistics("name,score\na,5\n", columns=["score"])
        assert result["columns"] == ["score"]
        assert result["categorical_stats"] == {}
        # A single value has no spread
        assert result["numeric_stats"]["score"]["std"] == 0.0
        assert [c["chart_type"] for c in result["charts"]] == ["box"]

    async def test_missing_values_get_their_own_chart(self):
        data = json.dumps([{"n": "a", "v": 1.0}, {"n": "b", "v": None}, {"n": None, "v": 3}])
        result = await analyze_data_statistics(data)

        assert result["missing_values"] == {"n": 1, "v": 1}
        assert result["numeric_stats"]["v"]["count"] == 2
        missing_chart = result["charts"][-1]
        assert missing_chart["title"] == "Missing Values by Column"
        assert missing_chart["data"]["labels"] == ["n", "v"]
        assert missing_chart["data"]["datasets"][0]["data"] == [1, 1]

    async def test_parser_failure_is_reported(self, monkeypatch):
        def boom(_data):
            raise RuntimeError("parser exploded")

        monkeypatch.setattr(module, "_parse_data_to_dataframe", boom)
        result = await analyze_data_statistics("a,b\n1,2")
        assert result == {"success": False, "error": "parser exploded"}


class TestExportDataReport:
    async def test_requires_runtime_context(self):
        result = await export_data_report([{"a": 1}], "csv")
        assert result == {"success": False, "error": "Runtime context not available"}

    async def test_requires_db_session(self):
        result = await export_data_report([], "csv", config={"_runtime_context": _ctx(db_session=None)})
        assert result == {"success": False, "error": "Database session not available"}

    async def test_requires_tenant_id(self):
        result = await export_data_report([], "csv", config={"_runtime_context": {"db_session": MagicMock()}})
        assert result == {"success": False, "error": "Tenant ID not available"}

    async def test_exports_with_generated_filename(self):
        ctx = _ctx()
        service = MagicMock()
        service.export_report = AsyncMock(return_value={"success": True, "url": "https://files/r.csv"})
        with patch(EXPORT_SERVICE, return_value=service) as service_cls, patch("time.time", return_value=1700000000.9):
            result = await export_data_report([{"a": 1}], "csv", title="Report", config={"_runtime_context": ctx})
        assert result == {"success": True, "url": "https://files/r.csv"}
        service_cls.assert_called_once_with(ctx.db_session, ctx.tenant_id)
        service.export_report.assert_awaited_once_with(
            data=[{"a": 1}], format="csv", filename="report_1700000000", title="Report"
        )

    async def test_explicit_filename_is_kept(self):
        service = MagicMock()
        service.export_report = AsyncMock(return_value={"success": True})
        with patch(EXPORT_SERVICE, return_value=service):
            await export_data_report([], "json", filename="mine", config={"_runtime_context": _ctx()})
        assert service.export_report.await_args.kwargs["filename"] == "mine"

    async def test_export_failure_is_reported(self):
        service = MagicMock()
        service.export_report = AsyncMock(side_effect=RuntimeError("storage full"))
        with patch(EXPORT_SERVICE, return_value=service):
            result = await export_data_report([], "csv", config={"_runtime_context": _ctx()})
        assert result == {"success": False, "error": "storage full"}


class TestToolsOnlyUseConnectionsAttachedToTheAgent:
    """SECURITY: someone talking to one agent cannot reach a connection attached only to another agent."""

    @pytest.mark.parametrize(
        "call",
        [
            lambda cid, cfg: query_datadog_metrics(cid, "q", "a", "b", config=cfg),
            lambda cid, cfg: query_datadog_logs(cid, "q", "a", "b", config=cfg),
            lambda cid, cfg: query_databricks(cid, "select 1", config=cfg),
            lambda cid, cfg: query_docker_logs(cid, config=cfg),
        ],
    )
    @pytest.mark.parametrize("attached", [None, [], [str(uuid.uuid4())]])
    async def test_a_connection_not_attached_to_the_agent_is_refused(self, call, attached):
        ctx = _ctx(allowed_database_connections=attached)
        with patch(SERVICE) as service_cls:
            result = await call(str(uuid.uuid4()), {"_runtime_context": ctx})
        assert result["success"] is False and "attached" in result["error"]
        service_cls.assert_not_called()

    async def test_an_attached_connection_reaches_the_service(self):
        connection_id = str(uuid.uuid4())
        ctx = _ctx(allowed_database_connections=[connection_id])
        with patch(SERVICE) as service_cls:
            service_cls.return_value.query_databricks_connection = AsyncMock(return_value={"success": True})
            result = await query_databricks(connection_id, "select 1", config={"_runtime_context": ctx})
        assert result == {"success": True}
