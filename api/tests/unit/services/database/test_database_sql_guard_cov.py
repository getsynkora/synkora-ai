"""Extra tokenizer edge cases for the read-only SQL guard."""

import pytest

from src.services.database.sql_guard import _UNSUPPORTED, read_only_sql_error


@pytest.mark.parametrize(
    ("query", "dialect"),
    [
        ("SELECT `a` FROM t", "postgres"),  # backticks are not a Postgres quoting style
        ("SELECT '''abc", "bigquery"),  # unterminated triple-quoted string
        ("SELECT [a b", "generic"),  # unterminated bracket
        ("SELECT [a;b] FROM t", "generic"),  # ambiguous bracket contents
        ("SELECT [abc", "sqlite"),  # unterminated bracket identifier
        ("SELECT E'a\\\\b'", "generic"),  # backslash in E-string is ambiguous across engines
        ("SELECT E'abc", "generic"),  # unterminated E-string
        ("SELECT E'abc", "duckdb"),
        ("SELECT 1 // c\n", "generic"),
        ("SELECT 1 #x", "clickhouse"),  # '#' not followed by space/! is not a ClickHouse comment
        ("SELECT 1 # x", "generic"),
    ],
)
def test_ambiguous_input_is_refused(query, dialect):
    assert read_only_sql_error(query, dialect) == _UNSUPPORTED


@pytest.mark.parametrize(
    ("query", "dialect"),
    [
        ("SELECT '''abc''' AS x", "bigquery"),
        ("SELECT 1 # 2", "postgres"),  # '#' is the XOR operator in Postgres
        ("SELECT a[1] FROM t", "generic"),
        ("SELECT [abc] FROM t", "sqlite"),
        ("SELECT E'abc'", "duckdb"),
        ("SELECT 1 // c\n", "snowflake"),
        ("SELECT 1 # x", "clickhouse"),
    ],
)
def test_dialect_specific_syntax_is_accepted(query, dialect):
    assert read_only_sql_error(query, dialect) is None


@pytest.mark.parametrize(
    ("query", "dialect"),
    [
        ("SELECT 1; DROP TABLE [t]", "sqlite"),
        ("SELECT '''x'''; DELETE FROM t", "bigquery"),
        ("SELECT 1 // c\n; DELETE FROM t", "snowflake"),
        ("SELECT 1 # c\n; DELETE FROM t", "clickhouse"),
    ],
)
def test_writes_after_dialect_syntax_are_still_rejected(query, dialect):
    error = read_only_sql_error(query, dialect)
    assert error is not None
