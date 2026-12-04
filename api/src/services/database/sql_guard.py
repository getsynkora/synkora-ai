"""
Read-only SQL guard for LLM/tenant-supplied queries.

A small dialect-aware tokenizer (string literals, quoted identifiers, comments) followed by checks on
the token stream: exactly one statement, a read-only leading keyword, no write/admin keywords where a
statement can start, no SELECT ... INTO, and no functions with side effects or file/network access.
Anything the tokenizer cannot classify with certainty for the dialect is refused.

This is defence in depth. Where the engine supports it the connectors also enforce read-only access
(READ ONLY transactions, rolled-back transactions, readonly settings).
"""

import re
import unicodedata
from dataclasses import dataclass

_UNSUPPORTED = "Query uses unsupported quoting or comments. Write a plain SELECT statement."
_MULTI = "Only a single SQL statement is allowed."
_NOT_READ = "Only read-only queries (SELECT / WITH ... SELECT) are allowed."

_READ_STARTS = frozenset({"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "VALUES", "TABLE"})

# Statements that can follow WITH ... / sit inside a data-modifying CTE.
_DML = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "UPSERT"})
# Other statement verbs, refused in statement position as defence in depth.
_OTHER_VERBS = frozenset({"DROP", "ALTER", "CREATE", "TRUNCATE", "GRANT", "REVOKE", "CALL", "EXEC", "EXECUTE", "COPY"})
# A verb followed by one of these is a column reference such as "(update IS NULL)", never a statement
# (they are reserved words, so cannot be the table a statement targets).
_DML_OPERAND_FOLLOWERS = frozenset(
    {"IS", "IN", "NOT", "LIKE", "AND", "OR", "AS", "ASC", "DESC", "THEN", "ELSE", "WHEN"}
)
_OTHER_OPERAND_FOLLOWERS = _DML_OPERAND_FOLLOWERS | {"BETWEEN", "ILIKE", "REGEXP", "RLIKE", "END", "OVER", "FROM"}

# Every write/admin keyword: refused anywhere in EXPLAIN/DESCRIBE/SHOW prefixes, and anywhere at all
# for dialects where statement boundaries cannot be found lexically (generic).
_ALL_WRITE = frozenset(
    """INSERT UPDATE DELETE MERGE UPSERT DROP ALTER CREATE TRUNCATE RENAME GRANT REVOKE COPY CALL DO EXEC EXECUTE
    PREPARE DEALLOCATE VACUUM REINDEX CLUSTER SET RESET LOCK UNLOCK REFRESH ATTACH DETACH PRAGMA LOAD INSTALL
    IMPORT EXPORT HANDLER LISTEN NOTIFY DISCARD CHECKPOINT KILL SHUTDOWN OPTIMIZE OUTFILE DUMPFILE""".split()
)

# T-SQL needs no ';' between statements ("SELECT 1 DROP TABLE x" is a valid batch), so these are refused
# wherever they appear unquoted. All are T-SQL reserved words: a column with such a name must be [bracketed].
_TSQL_ANYWHERE = frozenset(
    """INSERT UPDATE DELETE MERGE DROP ALTER CREATE TRUNCATE GRANT REVOKE DENY EXEC EXECUTE SET DECLARE USE BACKUP
    RESTORE KILL SHUTDOWN DBCC RECONFIGURE BULK WAITFOR BEGIN COMMIT ROLLBACK SAVE PRINT RAISERROR IF WHILE GOTO
    RETURN REVERT CHECKPOINT UPDATETEXT WRITETEXT READTEXT OPEN CLOSE DEALLOCATE LOAD DUMP OPENROWSET
    OPENDATASOURCE OPENQUERY OPENXML""".split()
)
_GENERIC_ANYWHERE = _ALL_WRITE | (_TSQL_ANYWHERE - {"IF", "OPEN", "CLOSE", "RETURN", "PRINT", "SAVE", "USE", "DUMP"})

# Functions with side effects, sleeps/locks, or server file/network access (matched case-insensitively
# against unquoted AND quoted identifiers that are followed by "(").
_COMMON_FUNCTIONS = (
    r"pg_read_\w+|pg_ls_\w+|pg_stat_file|pg_file_\w+|pg_logdir_ls|pg_terminate_backend|pg_cancel_backend"
    r"|pg_reload_conf|pg_rotate_logfile|pg_sleep\w*|pg_advisory\w*|pg_try_advisory\w*|pg_promote|pg_switch_wal"
    r"|pg_create_\w+|pg_drop_\w+|pg_replication_\w+|pg_logical_\w+|pg_import_\w+|pg_notify|pg_stat_reset\w*"
    r"|pg_backup_\w+|pg_start_backup|pg_stop_backup|pg_wal_replay_\w+|pg_execute_server_program|lo_\w+|dblink\w*"
    r"|query_to_xml\w*|cursor_to_xml\w*|database_to_xml\w*|schema_to_xml\w*|set_config|setval|nextval"
    r"|load_file|load_extension|sleep|sleepeachrow|benchmark|get_lock|release_lock|release_all_locks"
    r"|master_pos_wait|source_pos_wait|sys_exec|sys_eval|xp_\w+|sp_\w+|openrowset|opendatasource|openquery"
    r"|external_query|system\$\w+|readfile|writefile|getenv"
)
_CLICKHOUSE_FUNCTIONS = (
    r"url|urlcluster|file|filecluster|remote|remotesecure|cluster|clusterallreplicas|s3|s3cluster|s3queue|gcs"
    r"|azureblobstorage\w*|hdfs|hdfscluster|mysql|postgresql|mongodb|redis|sqlite|jdbc|odbc|executable|input"
    r"|deltalake\w*|hudi\w*|iceberg\w*|cosn|oss|ytsaurus|arrowflight|kafka|nats|rabbitmq|hive|paimon\w*"
)
_DUCKDB_FUNCTIONS = (
    r"read_\w+|\w+_scan|glob|sniff_csv|parquet_\w+|query|query_table|duckdb_secrets|which_secret"
    r"|sqlite_attach|postgres_attach|from_substrait\w*"
)
_SQLITE_FUNCTIONS = r"edit|fts3_tokenizer"


def _functions(*extra: str) -> re.Pattern[str]:
    return re.compile("|".join((_COMMON_FUNCTIONS, *extra)), re.IGNORECASE)


# Quote policies: "std" doubled-quote escaping only; "bs" backslash escapes too; "mode" depends on a
# server setting, so both readings are validated; "strict" like std but a backslash inside is refused
# (its meaning depends on server mode); None means the character is not a quote in this dialect.
@dataclass(frozen=True)
class _Dialect:
    name: str
    functions: re.Pattern[str]
    single: str = "std"
    double: str | None = "std"
    backtick: str | None = None
    # Readings of "mode" quotes to validate; the first is the engine default.
    modes: tuple[bool, ...] = (False,)
    brackets: str = "punct"  # "tsql" ([a]]b]), "sqlite" ([a]), "generic" (refuse if ambiguous), "punct"
    hash: str = "refuse"  # "comment", "clickhouse" ("# " / "#!"), "punct", "word", "refuse"
    dash: str = "always"  # "always", "space" (MySQL: comment only before whitespace), "strict"
    slash_slash: str = "punct"  # "comment" (Snowflake), "punct", "refuse"
    nested_comments: bool = False
    hints: bool = True  # /*+ ... */
    estrings: bool | None = False  # E'..' backslash strings: True, False, or None = refuse if ambiguous
    triple_quotes: bool = False
    sigils: bool = False  # @ and # are identifier characters (T-SQL)
    anywhere: frozenset[str] = frozenset()
    from_string_is_file: bool = False  # DuckDB: SELECT * FROM 'file.csv'


_DIALECTS: dict[str, _Dialect] = {
    d.name: d
    for d in (
        _Dialect(
            "postgres", _functions(), single="mode", modes=(False, True), hash="punct", nested_comments=True,
            estrings=True,
        ),
        _Dialect(
            "mysql", _functions(), single="mode", double="strict", backtick="std", modes=(True, False),
            hash="comment", dash="space", hints=False,
        ),
        _Dialect(
            "sqlserver", _functions(), brackets="tsql", hash="word", nested_comments=True, sigils=True,
            anywhere=_TSQL_ANYWHERE,
        ),
        _Dialect(
            "clickhouse", _functions(_CLICKHOUSE_FUNCTIONS), single="bs", double="bs", backtick="bs",
            modes=(True,), hash="clickhouse",
        ),
        _Dialect("sqlite", _functions(_SQLITE_FUNCTIONS), backtick="std", brackets="sqlite"),
        _Dialect("duckdb", _functions(_DUCKDB_FUNCTIONS), hash="punct", estrings=True, from_string_is_file=True),
        _Dialect(
            "bigquery", _functions(), single="bs", double="bs", backtick="bs", modes=(True,), hash="comment",
            triple_quotes=True,
        ),
        _Dialect("snowflake", _functions(), single="bs", modes=(True,), slash_slash="comment"),
        _Dialect("databricks", _functions(), single="mode", double="mode", backtick="std", modes=(True, False)),
        _Dialect(
            "generic", _functions(_CLICKHOUSE_FUNCTIONS, _DUCKDB_FUNCTIONS, _SQLITE_FUNCTIONS), single="mode",
            double="strict", backtick="strict", modes=(False, True), brackets="generic", dash="strict",
            slash_slash="refuse", hints=False, estrings=None, anywhere=_GENERIC_ANYWHERE,
        ),
    )
}  # fmt: skip

# Connection types whose queries are JSON/DSL, not SQL (they keep a leading-keyword check).
NON_SQL_DB_TYPES = frozenset({"MONGODB", "ELASTICSEARCH", "SUPABASE", "DATADOG", "DOCKER"})

_TYPE_ALIASES = {
    "POSTGRES": "POSTGRESQL", "PG": "POSTGRESQL", "PGSQL": "POSTGRESQL", "REDSHIFT": "POSTGRESQL",
    "COCKROACHDB": "POSTGRESQL", "TIMESCALEDB": "POSTGRESQL", "ALLOYDB": "POSTGRESQL",
    "MARIADB": "MYSQL", "TIDB": "MYSQL", "AURORAMYSQL": "MYSQL",
    "MSSQL": "SQLSERVER", "AZURESQL": "SQLSERVER", "TSQL": "SQLSERVER", "SYNAPSE": "SQLSERVER",
    "SQLITE3": "SQLITE", "SPARK": "DATABRICKS", "SPARKSQL": "DATABRICKS",
    "MONGO": "MONGODB", "OPENSEARCH": "ELASTICSEARCH",
}  # fmt: skip

_DIALECT_BY_TYPE = {
    "POSTGRESQL": "postgres", "MYSQL": "mysql", "SQLSERVER": "sqlserver", "CLICKHOUSE": "clickhouse",
    "SQLITE": "sqlite", "DUCKDB": "duckdb", "BIGQUERY": "bigquery", "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
}  # fmt: skip


def normalise_db_type(db_type: object) -> str:
    """Canonical upper-case type name for a stored value, enum member, enum repr or common alias."""
    value = getattr(db_type, "value", db_type)
    name = re.sub(r"[^A-Z0-9]", "", str(value).strip().rsplit(".", 1)[-1].upper())
    return _TYPE_ALIASES.get(name, name)


def dialect_for(db_type: object) -> str:
    """Tokenizer dialect for a connection type; unknown types get the strictest ("generic") rules."""
    return _DIALECT_BY_TYPE.get(normalise_db_type(db_type), "generic")


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

_WS = " \t\n\r\f\v"
_DOLLAR_QUOTE = re.compile(r"\$\w*\$")
# Characters some engines treat as a line break inside a "--" comment and others do not.
_AMBIGUOUS_LINE_BREAK = re.compile("\r(?!\n)|[\x0b\x0c\x85  ]")
_GENERIC_BRACKET_AMBIGUOUS = re.compile(r"['\"`;\[#]|--|/\*")

Token = tuple[str, str | None]  # kind: W word (upper), Q quoted identifier (lower / None), S string, N number, P punct


class _Refuse(Exception):
    pass


def _read_quoted(query: str, i: int, quote: str, escapes: bool) -> tuple[int, bool]:
    """Return (index of the closing quote or -1, whether the body contains a backslash)."""
    j, n, has_backslash = i + 1, len(query), False
    while j < n:
        c = query[j]
        if c == "\\":
            has_backslash = True
            if escapes:
                j += 2
                continue
        elif c == quote:
            if query[j + 1 : j + 2] == quote:
                j += 2
                continue
            return j, has_backslash
        j += 1
    return -1, has_backslash


def _line_comment_end(query: str, i: int) -> int:
    end = query.find("\n", i)
    end = len(query) if end == -1 else end
    if _AMBIGUOUS_LINE_BREAK.search(query, i, min(end + 1, len(query))):
        raise _Refuse
    return end


def _block_comment_end(query: str, i: int, d: _Dialect) -> int:
    if query.startswith(("/*!", "/*M!", "/*m!"), i) or (not d.hints and query.startswith("/*+", i)):
        raise _Refuse  # executable comments / optimizer hints
    if not d.nested_comments:
        end = query.find("*/", i + 2)
        if end == -1 or "/*" in query[i + 2 : end]:
            raise _Refuse
        return end + 2
    depth, j = 1, i + 2
    while depth:
        open_at, close_at = query.find("/*", j), query.find("*/", j)
        if close_at == -1:
            raise _Refuse
        if open_at != -1 and open_at < close_at:
            depth, j = depth + 1, open_at + 2
        else:
            depth, j = depth - 1, close_at + 2
    return j


def _scan(query: str, d: _Dialect, backslash: bool) -> tuple[list[Token], bool]:
    """Tokenize *query*. Returns (tokens, unterminated_literal). Raises _Refuse on ambiguous input."""
    tokens: list[Token] = []
    i, n = 0, len(query)

    def literal(start: int, quote: str, policy: str | None) -> int | None:
        """Consume the literal at *start*; return the index after it, or None if it never ends."""
        if policy is None:
            raise _Refuse
        if d.triple_quotes and quote != "`" and query.startswith(quote * 3, start):
            j = start + 3
            while j < n and not query.startswith(quote * 3, j):
                j += 2 if query[j] == "\\" else 1
            if j >= n:
                return None
            tokens.append(("S", None))
            return j + 3
        end, has_backslash = _read_quoted(query, start, quote, policy == "bs" or (policy == "mode" and backslash))
        if end == -1:
            return None
        if policy == "strict" and has_backslash:
            raise _Refuse
        if quote == "'":
            tokens.append(("S", None))
        else:
            # Double-quoted text is an identifier or a string depending on dialect/mode: treat it as a
            # possible function name either way. A backslash makes the real name uncertain (None).
            name = None if has_backslash else query[start + 1 : end].replace(quote * 2, quote).lower()
            tokens.append(("Q", name))
        return end + 1

    while i < n:
        ch = query[i]
        if ch in _WS:
            i += 1
            continue
        two = query[i : i + 2]
        if two == "--":
            after = query[i + 2 : i + 3]
            bare = bool(after) and not (after.isspace() or ord(after) < 32)
            if bare and d.dash == "strict":
                raise _Refuse
            if not (bare and d.dash == "space"):
                i = _line_comment_end(query, i)
                continue
        elif ch == "#" and d.hash != "word":
            if d.hash == "punct":
                tokens.append(("P", ch))
                i += 1
                continue
            if d.hash == "refuse" or (d.hash == "clickhouse" and query[i + 1 : i + 2] not in (" ", "!")):
                raise _Refuse
            i = _line_comment_end(query, i)
            continue
        elif two == "//" and d.slash_slash != "punct":
            if d.slash_slash == "refuse":
                raise _Refuse
            i = _line_comment_end(query, i)
            continue
        elif two == "/*":
            i = _block_comment_end(query, i, d)
            continue

        if ch == "'" or ch == '"' or ch == "`":
            policy = {"'": d.single, '"': d.double, "`": d.backtick}[ch]
            nxt = literal(i, ch, policy)
            if nxt is None:
                return tokens, True
            i = nxt
        elif ch == "[" and d.brackets != "punct":
            if d.brackets == "generic":
                end = query.find("]", i)
                if end == -1 or _GENERIC_BRACKET_AMBIGUOUS.search(query, i + 1, end):
                    raise _Refuse
                tokens.append(("P", ch))
                i += 1
                continue
            j = i + 1
            while True:
                j = query.find("]", j)
                if j == -1:
                    raise _Refuse
                if d.brackets == "tsql" and query[j + 1 : j + 2] == "]":
                    j += 2
                    continue
                break
            tokens.append(("Q", query[i + 1 : j].replace("]]", "]").lower()))
            i = j + 1
        elif ch == "$" and _DOLLAR_QUOTE.match(query, i):
            raise _Refuse  # dollar-quoted strings / heredocs
        elif ch.isdigit() and ch.isascii():
            # Digits only: "1e'..'" must still be seen as a number followed by an E'..' string.
            j = i + 1
            while j < n and query[j].isascii() and query[j].isdigit():
                j += 1
            tokens.append(("N", None))
            i = j
        elif _is_word_char(ch, d, start=True):
            j = i + 1
            while j < n and _is_word_char(query[j], d, start=False):
                j += 1
            word = query[i:j].upper()
            if word == "U" and query[j : j + 2] in ("&'", '&"'):
                raise _Refuse  # U&'..' / U&"..." unicode escapes can spell any name
            if word == "E" and query[j : j + 1] == "'" and d.estrings is not False:
                end, has_backslash = _read_quoted(query, j, "'", d.estrings is True or backslash)
                if d.estrings is None and has_backslash:
                    raise _Refuse
                if end == -1:
                    return tokens, True
                tokens.append(("S", None))
                i = end + 1
                continue
            if d.name == "generic" and query[j : j + 1] == "'" and word not in ("N", "B", "X"):
                raise _Refuse  # vendor string prefixes (q'[..]', r'..', _charset'..') lex differently
            tokens.append(("W", word))
            i = j
        else:
            if ord(ch) < 32 or ord(ch) == 127 or not ch.isascii():
                raise _Refuse  # control characters / non-ASCII whitespace outside literals
            tokens.append(("P", ch))
            i += 1
    return tokens, False


def _is_word_char(ch: str, d: _Dialect, *, start: bool) -> bool:
    if ch.isascii():
        if ch.isalpha() or ch == "_" or (d.sigils and ch in "@#"):
            return True
        return not start and (ch.isdigit() or ch == "$")
    # Non-ASCII letters are identifier characters; separators/format/control characters are refused by
    # the caller because engines disagree on whether they are whitespace.
    return unicodedata.category(ch)[0] not in "ZC"


# ---------------------------------------------------------------------------
# Token checks
# ---------------------------------------------------------------------------


def _write_error(keyword: str | None) -> str:
    return f"Write or administrative SQL is not permitted ('{keyword}')."


def _check(tokens: list[Token], d: _Dialect, unterminated: bool) -> str | None:
    if not unterminated:
        while tokens and tokens[-1] == ("P", ";"):
            tokens = tokens[:-1]
    if ("P", ";") in tokens:
        return _MULTI

    first = next((idx for idx, tok in enumerate(tokens) if tok != ("P", "(")), None)
    if first is None or tokens[first][0] != "W" or tokens[first][1] not in _READ_STARTS:
        return _NOT_READ
    lead = tokens[first][1]

    anywhere = d.anywhere
    body_start = first
    if lead in ("EXPLAIN", "DESCRIBE", "DESC", "SHOW"):
        # Options and the explained statement's verb sit between the lead keyword and the query proper.
        strict = _ALL_WRITE - {"CREATE"} if lead == "SHOW" else _ALL_WRITE | {"ANALYZE", "ANALYSE"}
        body_start = len(tokens)
        if lead != "SHOW":
            if any(tok[0] == "W" and tok[1] in ("ANALYZE", "ANALYSE") for tok in tokens):
                return "EXPLAIN ANALYZE executes the statement and is not permitted."
            body_start = next(
                (
                    idx
                    for idx in range(first + 1, len(tokens))
                    if tokens[idx][0] == "W" and tokens[idx][1] in ("SELECT", "WITH", "VALUES", "TABLE")
                ),
                len(tokens),
            )
        for kind, text in tokens[first + 1 : body_start]:
            if kind == "W" and text in strict:
                return _write_error(text)
        if lead == "SHOW":
            anywhere = anywhere - {"CREATE"}

    last = len(tokens) - 1
    for idx, (kind, text) in enumerate(tokens):
        nxt = tokens[idx + 1] if idx < last else None
        prev = tokens[idx - 1] if idx else None
        if kind in ("W", "Q") and nxt == ("P", "("):
            if text is None or d.functions.fullmatch(text):
                return f"Function '{(text or 'quoted name').lower()}' is not permitted in agent queries."
        if kind == "S" and d.from_string_is_file and prev in (("W", "FROM"), ("W", "JOIN")):
            return "Reading files is not permitted in agent queries."
        if kind != "W":
            continue
        if text == "INTO" or text in anywhere:
            return _write_error(text)
        nxt_word = nxt[1] if nxt and nxt[0] == "W" else None
        if text == "FOR":
            after = tokens[idx + 2] if idx + 1 < last else None
            if (nxt_word in ("UPDATE", "SHARE") and after != ("W", "IN")) or (
                nxt_word in ("NO", "KEY") and after and after[1] in ("KEY", "SHARE", "UPDATE")
            ):
                return _write_error("FOR UPDATE")
        if text == "LOCK" and nxt_word == "IN":
            return _write_error("LOCK")
        # A verb where a statement can start: the first token, or right after "(" / ")" (CTE bodies and
        # the statement following a WITH list).
        if idx != body_start and (idx < body_start or prev not in (("P", "("), ("P", ")"))):
            continue
        if text in _DML:
            followers, call_ok = _DML_OPERAND_FOLLOWERS, text == "INSERT"  # INSERT() is a MySQL string function
        elif text in _OTHER_VERBS:
            followers, call_ok = _OTHER_OPERAND_FOLLOWERS, False
        else:
            continue
        if nxt is None:
            continue
        if (nxt[0] == "W" and nxt[1] not in followers) or nxt[0] in ("Q", "S") or (nxt == ("P", "(") and not call_ok):
            return _write_error(text)
    return None


def read_only_sql_error(query: str, dialect: str = "generic") -> str | None:
    """Return why *query* is not a single read-only statement in *dialect*, or None if it is acceptable."""
    d = _DIALECTS.get(dialect, _DIALECTS["generic"])
    if not isinstance(query, str) or "\x00" in query:
        return _UNSUPPORTED
    for attempt, backslash in enumerate(d.modes):
        try:
            tokens, unterminated = _scan(query, d, backslash)
        except _Refuse:
            return _UNSUPPORTED
        # Under the engine's default reading an unterminated literal is refused. Under the alternative
        # reading (non-default server mode) the server itself rejects it as a syntax error, so only the
        # tokens before it need to be safe.
        if unterminated and attempt == 0:
            return _UNSUPPORTED
        if error := _check(tokens, d, unterminated):
            return error
    return None
