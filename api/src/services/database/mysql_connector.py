"""MySQL database connector using aiomysql."""

import logging
import struct
from typing import Any

from src.models.database_connection import DatabaseConnection
from src.services.agents.security import decrypt_value

logger = logging.getLogger(__name__)

_COM_SET_OPTION = 0x1B
_MYSQL_OPTION_MULTI_STATEMENTS_OFF = 1


async def _disable_multi_statements(conn: Any) -> None:
    """Turn off multi-statement execution for this session (COM_SET_OPTION).

    aiomysql always sets CLIENT.MULTI_STATEMENTS at connect time, which would let "SELECT 1; COMMIT; DROP ..."
    leave the READ ONLY transaction. Raises if the server refuses, so the caller fails closed.
    """
    await conn._execute_command(_COM_SET_OPTION, struct.pack("<H", _MYSQL_OPTION_MULTI_STATEMENTS_OFF))
    packet = await conn._read_packet()  # raises on an ERR packet
    if not (packet.is_eof_packet() or packet.is_ok_packet()):
        raise RuntimeError("Unexpected reply to COM_SET_OPTION")


class MySQLConnector:
    """
    Async MySQL connector backed by aiomysql connection pool.

    Mirrors the interface of PostgreSQLConnector so existing callers
    can treat it interchangeably.
    """

    def __init__(
        self,
        database_connection: DatabaseConnection,
        pool_size: int = 10,
        timeout: float = 30.0,
        read_only: bool = False,
    ):
        self.database_connection = database_connection
        self.read_only = read_only
        self.pool_size = pool_size
        self.timeout = timeout
        self._pool = None

    async def connect(self) -> bool:
        try:
            import aiomysql  # noqa: PLC0415  (deferred import — optional dep)

            password = decrypt_value(self.database_connection.password_encrypted)

            self._pool = await aiomysql.create_pool(
                host=self.database_connection.host,
                port=int(self.database_connection.port or 3306),
                db=self.database_connection.database_name,
                user=self.database_connection.username,
                password=password,
                maxsize=self.pool_size,
                connect_timeout=self.timeout,
                autocommit=True,
            )
            logger.info(
                f"Connected to MySQL: {self.database_connection.host}:{self.database_connection.port}"
                f"/{self.database_connection.database_name}"
            )
            return True

        except ImportError:
            logger.error("aiomysql is not installed. Add 'aiomysql' to dependencies.")
            return False
        except Exception as e:
            logger.error(f"Failed to connect to MySQL: {e}")
            return False

    async def disconnect(self) -> None:
        if self._pool:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    async def execute_query(self, query: str, params: list[Any] | None = None) -> dict[str, Any]:
        if not self._pool:
            return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": "Not connected"}

        try:
            import aiomysql  # noqa: PLC0415  (deferred import — optional dep; was previously undefined here)

            async with self._pool.acquire() as conn:
                async with conn.cursor(aiomysql.DictCursor) as cur:
                    if self.read_only:
                        # One statement per call, inside a READ ONLY transaction that is always rolled back.
                        await _disable_multi_statements(conn)
                        await cur.execute("START TRANSACTION READ ONLY")
                        try:
                            await cur.execute(query, params or ())
                            rows = await cur.fetchall()
                        finally:
                            await conn.rollback()
                    else:
                        await cur.execute(query, params or ())
                        rows = await cur.fetchall()
                    columns = [d[0] for d in cur.description] if cur.description else []
                    return {
                        "success": True,
                        "rows": [dict(r) for r in rows],
                        "row_count": len(rows),
                        "columns": columns,
                    }
        except Exception as e:
            logger.error(f"MySQL query failed: {e}")
            return {"success": False, "rows": [], "row_count": 0, "columns": [], "error": str(e)}

    async def test_connection(self) -> dict[str, Any]:
        connected = await self.connect()
        if not connected:
            return {"success": False, "message": "Failed to connect", "details": {}}

        result = await self.execute_query("SELECT VERSION() AS version")
        await self.disconnect()

        if result.get("success") and result["rows"]:
            return {
                "success": True,
                "message": "Connection successful",
                "details": {
                    "version": result["rows"][0].get("version", "unknown"),
                    "database": self.database_connection.database_name,
                    "host": self.database_connection.host,
                    "port": self.database_connection.port,
                },
            }
        return {"success": False, "message": "Connection test failed", "details": {}}

    async def get_tables(self) -> list[str]:
        result = await self.execute_query("SHOW TABLES")
        if not result.get("success"):
            return []
        return [list(row.values())[0] for row in result.get("rows", []) if row]

    async def get_schema(self) -> dict[str, Any]:
        tables = await self.get_tables()
        table_info = []
        for table in tables[:20]:
            cols_result = await self.execute_query(
                "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                "ORDER BY ORDINAL_POSITION",
                [table],
            )
            columns = cols_result.get("rows", []) if cols_result.get("success") else []
            table_info.append({"name": table, "columns": columns})
        return {"success": True, "tables": table_info}

    async def get_table_info(self, table_name: str) -> dict[str, Any]:
        cols_result = await self.execute_query(
            "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
            "ORDER BY ORDINAL_POSITION",
            [table_name],
        )
        return {
            "success": cols_result.get("success", False),
            "table_name": table_name,
            "columns": cols_result.get("rows", []),
        }
