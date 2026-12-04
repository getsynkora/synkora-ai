"""Extra branch coverage for the SQL / Elasticsearch query generators."""

from src.services.database.query_generator import ElasticsearchQueryBuilder, SQLQueryBuilder


class TestSQLQueryBuilderBranches:
    def test_build_select_invalid_direction_defaults_to_asc(self):
        gen = SQLQueryBuilder(max_results=50)
        query = gen.build_select("users", order_by=[("name", "sideways"), ("age", "desc")])
        assert "ORDER BY" in query
        assert "ASC" in query and "DESC" in query
        assert "SIDEWAYS" not in query.upper()
        assert query.endswith("LIMIT 50")

    def test_build_select_invalid_limit_falls_back_to_max_results(self):
        gen = SQLQueryBuilder(max_results=25)
        assert gen.build_select("users", limit=0).endswith("LIMIT 25")
        assert gen.build_select("users", limit="10").endswith("LIMIT 25")
        assert gen.build_select("users", limit=5).endswith("LIMIT 5")

    def test_build_select_offset_only_when_valid(self):
        gen = SQLQueryBuilder(max_results=25)
        assert gen.build_select("users", offset=10).endswith("OFFSET 10")
        assert "OFFSET" not in gen.build_select("users", offset=-1)
        assert "OFFSET" not in gen.build_select("users", offset="3")

    def test_build_count_null_and_in_conditions(self):
        gen = SQLQueryBuilder()
        query = gen.build_count("orders", where={"deleted_at": None, "status": ["a", "b"], "owner": 1})
        assert query.startswith("SELECT COUNT(*) as count FROM ")
        assert "IS NULL" in query
        assert "IN (%s, %s)" in query
        assert query.count(" AND ") == 2
        assert query.rstrip().endswith("= %s")

    def test_build_count_without_where(self):
        query = SQLQueryBuilder().build_count("orders")
        assert "WHERE" not in query


class TestElasticsearchRangeQuery:
    def test_build_range_query_includes_only_given_bounds(self):
        gen = ElasticsearchQueryBuilder()
        full = gen.build_range_query("price", gte=1, lte=9, gt=0, lt=10)
        assert full == {"range": {"price": {"gte": 1, "lte": 9, "gt": 0, "lt": 10}}}
        assert gen.build_range_query("price", gt=0, lt=10) == {"range": {"price": {"gt": 0, "lt": 10}}}
