import base64
import csv
import hashlib
import json
import logging
import math
import re
import secrets
import threading
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from threading import Event, Timer
from time import monotonic
from typing import Any, Iterator
from uuid import UUID, uuid4

import duckdb
import pandas as pd
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from app.core.config import get_settings
from app.models.schemas import QueryResponse

logger = logging.getLogger(__name__)
CATALOG_TABLE = "_querypilot_datasets"
SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".parquet"}
MAX_TEXT_VALUE_CACHE_ENTRIES = 128


class DatasetImportError(ValueError):
    """Raised when an uploaded file cannot be imported as a dataset."""


class DatasetExportLimitError(ValueError):
    """Raised when a dataset cannot fit in a supported export format."""


class DatasetRowInsertError(ValueError):
    """Raised when a row does not match the dataset schema or data types."""


class DatasetRowMutationError(ValueError):
    """Raised when a row-level update or deletion cannot be performed."""


class QueryTimeoutError(TimeoutError):
    """Raised when a read query exceeds its configured time limit."""


class MutationConfirmationError(ValueError):
    """Raised when a mutation confirmation is invalid, expired, or stale."""


class MutationPreviewTooLarge(ValueError):
    """Raised when a mutation affects more rows than can be safely previewed."""


class VisualizationValidationError(ValueError):
    """Raised when a saved visualization does not match a query result."""


class DatasetManager:
    def __init__(self, database_root: str | Path):
        self.database_root = Path(database_root).resolve()
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._text_value_cache: OrderedDict[
            tuple[str, str, str, int], tuple[str, tuple[str, ...]]
        ] = OrderedDict()
        self._text_value_cache_guard = threading.Lock()

    def _workspace_lock(self, workspace_id: UUID) -> threading.RLock:
        key = workspace_id.hex
        with self._locks_guard:
            if key not in self._locks:
                self._locks[key] = threading.RLock()
            return self._locks[key]

    @contextmanager
    def _connection(
        self,
        workspace_id: UUID,
        read_only: bool = False,
        lock_external_access: bool = False,
    ) -> Iterator[duckdb.DuckDBPyConnection]:
        workspace_dir = self.database_root / workspace_id.hex
        workspace_dir.mkdir(parents=True, exist_ok=True)
        database_path = workspace_dir / "workspace.duckdb"
        with self._workspace_lock(workspace_id):
            if read_only and not database_path.exists():
                raise FileNotFoundError("Workspace database does not exist.")
            connection = duckdb.connect(str(database_path), read_only=read_only)
            try:
                if not read_only:
                    self._ensure_catalog(connection)
                if read_only or lock_external_access:
                    settings = get_settings()
                    connection.execute(
                        "SET memory_limit = ?",
                        [f"{settings.query_memory_limit_mb}MB"],
                    )
                    connection.execute(
                        "SET threads = ?", [settings.query_threads]
                    )
                    connection.execute("SET enable_external_access = false")
                    connection.execute("SET lock_configuration = true")
                yield connection
            finally:
                connection.close()

    @staticmethod
    def _ensure_catalog(connection: duckdb.DuckDBPyConnection) -> None:
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS "{CATALOG_TABLE}" (
                table_name VARCHAR PRIMARY KEY,
                source_name VARCHAR NOT NULL,
                file_format VARCHAR NOT NULL,
                row_count BIGINT NOT NULL,
                column_count INTEGER NOT NULL,
                columns_json VARCHAR NOT NULL,
                uploaded_at TIMESTAMP NOT NULL,
                source_tables_json VARCHAR NOT NULL DEFAULT '[]',
                text_cache_revision VARCHAR NOT NULL DEFAULT ''
            )
            """
        )
        catalog_columns = {
            row[1]
            for row in connection.execute(
                f"PRAGMA table_info('{CATALOG_TABLE}')"
            ).fetchall()
        }
        if "source_tables_json" not in catalog_columns:
            connection.execute(
                f'ALTER TABLE "{CATALOG_TABLE}" '
                "ADD COLUMN source_tables_json VARCHAR"
            )
            connection.execute(
                f"""
                UPDATE "{CATALOG_TABLE}"
                SET source_tables_json = '[]'
                WHERE source_tables_json IS NULL
                """
            )
        if "text_cache_revision" not in catalog_columns:
            connection.execute(
                f'ALTER TABLE "{CATALOG_TABLE}" '
                "ADD COLUMN text_cache_revision VARCHAR DEFAULT ''"
            )
            connection.execute(
                f"""
                UPDATE "{CATALOG_TABLE}"
                SET text_cache_revision = ''
                WHERE text_cache_revision IS NULL
                """
            )
        connection.execute(
            f"""
            UPDATE "{CATALOG_TABLE}"
            SET file_format = 'JOINED'
            WHERE file_format = 'GENERATED'
              AND lower(source_name) LIKE 'joined result %'
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS "_querypilot_pending_confirmations" (
                token_hash VARCHAR PRIMARY KEY,
                action VARCHAR NOT NULL,
                operation_type VARCHAR NOT NULL,
                table_name VARCHAR NOT NULL,
                sql VARCHAR NOT NULL,
                expected_result VARCHAR NOT NULL,
                expires_at TIMESTAMP NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS "_querypilot_query_history" (
                query_id VARCHAR PRIMARY KEY,
                question VARCHAR NOT NULL,
                operation_type VARCHAR NOT NULL,
                status VARCHAR NOT NULL,
                sql VARCHAR NOT NULL,
                explanation VARCHAR NOT NULL,
                error VARCHAR NOT NULL,
                columns_json VARCHAR NOT NULL,
                rows_json VARCHAR NOT NULL,
                row_count BIGINT NOT NULL,
                has_more BOOLEAN NOT NULL,
                execution_time_ms DOUBLE NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS "_querypilot_saved_visualizations" (
                visualization_id VARCHAR PRIMARY KEY,
                name VARCHAR NOT NULL,
                query_id VARCHAR NOT NULL,
                chart_type VARCHAR NOT NULL,
                x_axis VARCHAR NOT NULL,
                y_axis VARCHAR NOT NULL,
                created_at TIMESTAMP NOT NULL
            )
            """
        )

    @staticmethod
    def _quote_identifier(identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    @staticmethod
    def _table_base_name(source_name: str) -> str:
        stem = Path(source_name).stem
        table_name = re.sub(r"[^a-zA-Z0-9]+", "_", stem).strip("_").lower()
        if not table_name:
            table_name = "dataset"
        if table_name[0].isdigit() or table_name.startswith("_querypilot_"):
            table_name = f"dataset_{table_name}"
        return table_name

    def _next_table_name(
        self, connection: duckdb.DuckDBPyConnection, source_name: str
    ) -> str:
        existing = {
            row[0].lower()
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main'"
            ).fetchall()
        }
        base_name = self._table_base_name(source_name)
        candidate = base_name
        suffix = 2
        while candidate.lower() in existing:
            candidate = f"{base_name}_{suffix}"
            suffix += 1
        return candidate

    @staticmethod
    def _serialize_value(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, bytes):
            return base64.b64encode(value).decode("ascii")
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def _record_from_row(self, row: tuple[Any, ...]) -> dict[str, Any]:
        uploaded_at = row[6]
        source_tables = json.loads(row[7]) if len(row) > 7 else []
        if not source_tables and row[2] != "JOINED":
            source_tables = [row[0]]
        return {
            "table_name": row[0],
            "source_name": row[1],
            "file_format": row[2],
            "row_count": row[3],
            "column_count": row[4],
            "columns": json.loads(row[5]),
            "uploaded_at": uploaded_at.isoformat(),
            "source_tables": source_tables,
        }

    def record_query_history(
        self, workspace_id: UUID, response: QueryResponse
    ) -> None:
        if not response.query_id:
            raise ValueError("Query history entries require a query ID.")
        with self._connection(workspace_id) as connection:
            connection.execute(
                """
                INSERT INTO "_querypilot_query_history"
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, current_timestamp AT TIME ZONE 'UTC')
                """,
                [
                    response.query_id,
                    response.question,
                    response.operation_type,
                    response.status,
                    response.sql,
                    response.explanation,
                    response.error,
                    json.dumps(response.columns),
                    json.dumps(response.rows),
                    response.row_count,
                    response.has_more,
                    response.execution_time_ms,
                ],
            )

    def query_history(
        self, workspace_id: UUID, limit: int = 50
    ) -> dict[str, Any]:
        with self._connection(workspace_id) as connection:
            total = connection.execute(
                'SELECT COUNT(*) FROM "_querypilot_query_history"'
            ).fetchone()[0]
            rows = connection.execute(
                """
                SELECT query_id, question, operation_type, status, sql,
                       explanation, error, columns_json, rows_json, row_count,
                       has_more, execution_time_ms, created_at
                FROM "_querypilot_query_history"
                ORDER BY created_at DESC, query_id DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return {
            "items": [
                {
                    "query_id": row[0],
                    "question": row[1],
                    "operation_type": row[2],
                    "status": row[3],
                    "sql": row[4],
                    "explanation": row[5],
                    "error": row[6],
                    "columns": json.loads(row[7]),
                    "rows": json.loads(row[8]),
                    "row_count": row[9],
                    "has_more": row[10],
                    "execution_time_ms": row[11],
                    "created_at": row[12].isoformat(),
                }
                for row in rows
            ],
            "total": total,
        }

    def delete_all_query_history(self, workspace_id: UUID) -> dict[str, int]:
        with self._connection(workspace_id) as connection:
            deleted_queries = connection.execute(
                'SELECT COUNT(*) FROM "_querypilot_query_history"'
            ).fetchone()[0]
            deleted_visualizations = connection.execute(
                'SELECT COUNT(*) FROM "_querypilot_saved_visualizations"'
            ).fetchone()[0]
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute('DELETE FROM "_querypilot_saved_visualizations"')
                connection.execute('DELETE FROM "_querypilot_query_history"')
                connection.execute(
                    """
                    DELETE FROM "_querypilot_pending_confirmations"
                    WHERE action IN ('query', 'materialize')
                    """
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {
            "deleted_queries": deleted_queries,
            "deleted_visualizations": deleted_visualizations,
        }

    def query_for_materialization(
        self, workspace_id: UUID, query_id: str
    ) -> dict[str, str] | None:
        with self._connection(workspace_id) as connection:
            row = connection.execute(
                """
                SELECT operation_type, status, sql, question
                FROM "_querypilot_query_history"
                WHERE query_id = ?
                """,
                [query_id],
            ).fetchone()
        if row is None:
            return None
        return {
            "operation_type": row[0],
            "status": row[1],
            "sql": row[2],
            "question": row[3],
        }

    def recent_query_summaries(
        self, workspace_id: UUID, limit: int = 10
    ) -> list[dict[str, Any]]:
        with self._connection(workspace_id) as connection:
            rows = connection.execute(
                """
                SELECT query_id, question, operation_type, status, created_at
                FROM "_querypilot_query_history"
                ORDER BY created_at DESC, query_id DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [
            {
                "query_id": row[0],
                "question": row[1],
                "operation_type": row[2],
                "status": row[3],
                "created_at": row[4].isoformat(),
            }
            for row in rows
        ]

    def query_stats(self, workspace_id: UUID) -> dict[str, int]:
        with self._connection(workspace_id) as connection:
            result = connection.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'executed'),
                    COUNT(*) FILTER (WHERE status IN ('rejected', 'error'))
                FROM "_querypilot_query_history"
                """
            ).fetchone()
        return {"successful": result[0], "failed": result[1]}

    def saved_visualizations(self, workspace_id: UUID) -> list[dict[str, Any]]:
        with self._connection(workspace_id) as connection:
            rows = connection.execute(
                """
                SELECT visualization.visualization_id, visualization.name,
                       visualization.query_id, visualization.chart_type,
                       visualization.x_axis, visualization.y_axis,
                       history.question, history.sql, history.columns_json,
                       history.rows_json, visualization.created_at
                FROM "_querypilot_saved_visualizations" AS visualization
                JOIN "_querypilot_query_history" AS history
                  ON history.query_id = visualization.query_id
                ORDER BY visualization.created_at DESC
                """
            ).fetchall()
        return [self._visualization_from_row(row) for row in rows]

    def save_visualization(
        self,
        workspace_id: UUID,
        name: str,
        query_id: str,
        chart_type: str,
        x_axis: str,
        y_axis: str,
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            history = connection.execute(
                """
                SELECT question, operation_type, status, sql, columns_json,
                       rows_json, has_more
                FROM "_querypilot_query_history" WHERE query_id = ?
                """,
                [query_id],
            ).fetchone()
            if history is None:
                return None
            if history[1] != "select" or history[2] != "executed":
                raise VisualizationValidationError(
                    "Only successful SELECT results can be saved as visualizations."
                )
            if history[6]:
                raise VisualizationValidationError(
                    "The query result was truncated. Narrow it before saving a visualization."
                )
            columns = json.loads(history[4])
            rows = json.loads(history[5])
            if x_axis not in columns or y_axis not in columns or x_axis == y_axis:
                raise VisualizationValidationError(
                    "Choose two different columns from the query result."
                )
            values = [row.get(y_axis) for row in rows if row.get(y_axis) is not None]
            if not values or any(
                isinstance(value, bool) or not isinstance(value, (int, float))
                for value in values
            ):
                raise VisualizationValidationError(
                    "The chart measure must be a numeric query-result column."
                )
            if chart_type == "pie" and any(value < 0 for value in values):
                raise VisualizationValidationError(
                    "Pie charts require non-negative values."
                )

            visualization_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO "_querypilot_saved_visualizations"
                VALUES (?, ?, ?, ?, ?, ?, current_timestamp AT TIME ZONE 'UTC')
                """,
                [
                    visualization_id,
                    name,
                    query_id,
                    chart_type,
                    x_axis,
                    y_axis,
                ],
            )
            created_at = connection.execute(
                """
                SELECT created_at FROM "_querypilot_saved_visualizations"
                WHERE visualization_id = ?
                """,
                [visualization_id],
            ).fetchone()[0]
        return {
            "visualization_id": visualization_id,
            "name": name,
            "query_id": query_id,
            "chart_type": chart_type,
            "x_axis": x_axis,
            "y_axis": y_axis,
            "question": history[0],
            "sql": history[3],
            "columns": columns,
            "rows": rows,
            "created_at": created_at.isoformat(),
        }

    def delete_saved_visualization(
        self, workspace_id: UUID, visualization_id: str
    ) -> bool:
        with self._connection(workspace_id) as connection:
            exists = connection.execute(
                """
                SELECT 1 FROM "_querypilot_saved_visualizations"
                WHERE visualization_id = ?
                """,
                [visualization_id],
            ).fetchone()
            if exists is None:
                return False
            connection.execute(
                """
                DELETE FROM "_querypilot_saved_visualizations"
                WHERE visualization_id = ?
                """,
                [visualization_id],
            )
        return True

    @staticmethod
    def _visualization_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "visualization_id": row[0],
            "name": row[1],
            "query_id": row[2],
            "chart_type": row[3],
            "x_axis": row[4],
            "y_axis": row[5],
            "question": row[6],
            "sql": row[7],
            "columns": json.loads(row[8]),
            "rows": json.loads(row[9]),
            "created_at": row[10].isoformat(),
        }

    def list_datasets(self, workspace_id: UUID) -> list[dict[str, Any]]:
        with self._connection(workspace_id) as connection:
            rows = connection.execute(
                f"""
                SELECT table_name, source_name, file_format, row_count,
                       column_count, columns_json, uploaded_at, source_tables_json
                FROM "{CATALOG_TABLE}"
                ORDER BY uploaded_at DESC, table_name
                """
            ).fetchall()
        return [self._record_from_row(row) for row in rows]

    def delete_all_datasets(self, workspace_id: UUID) -> int:
        with self._connection(workspace_id) as connection:
            table_names = [
                row[0]
                for row in connection.execute(
                    f'SELECT table_name FROM "{CATALOG_TABLE}"'
                ).fetchall()
            ]
            connection.execute("BEGIN TRANSACTION")
            try:
                for table_name in table_names:
                    connection.execute(
                        f"DROP TABLE IF EXISTS {self._quote_identifier(table_name)}"
                    )
                connection.execute(f'DELETE FROM "{CATALOG_TABLE}"')
                connection.execute('DELETE FROM "_querypilot_pending_confirmations"')
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        self.invalidate_text_value_cache(workspace_id)
        return len(table_names)

    def physical_table_names(self, workspace_id: UUID) -> set[str]:
        with self._connection(workspace_id, read_only=True) as connection:
            rows = connection.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'main'
                """
            ).fetchall()
        return {str(row[0]).casefold() for row in rows}

    def get_dataset(
        self, workspace_id: UUID, table_name: str
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            row = connection.execute(
                f"""
                SELECT table_name, source_name, file_format, row_count,
                       column_count, columns_json, uploaded_at, source_tables_json
                FROM "{CATALOG_TABLE}"
                WHERE table_name = ?
                """,
                [table_name],
            ).fetchone()
        return self._record_from_row(row) if row else None

    def import_file(
        self, workspace_id: UUID, source_name: str, file_path: str | Path
    ) -> dict[str, Any]:
        extension = Path(source_name).suffix.lower()
        if extension not in SUPPORTED_EXTENSIONS:
            raise DatasetImportError(
                "Unsupported file type. Upload CSV, XLSX, XLS, or Parquet."
            )

        with self._connection(workspace_id) as connection:
            table_name = self._next_table_name(connection, source_name)
            quoted_table = self._quote_identifier(table_name)
            dataframe_name = "__querypilot_upload_dataframe"
            connection.execute("BEGIN TRANSACTION")
            try:
                if extension == ".csv":
                    connection.execute(
                        f"CREATE TABLE {quoted_table} AS "
                        "SELECT * FROM read_csv_auto(?, header = true)",
                        [str(file_path)],
                    )
                elif extension == ".parquet":
                    connection.execute(
                        f"CREATE TABLE {quoted_table} AS "
                        "SELECT * FROM read_parquet(?)",
                        [str(file_path)],
                    )
                else:
                    dataframe = pd.read_excel(file_path, sheet_name=0)
                    if len(dataframe.columns) == 0:
                        raise DatasetImportError(
                            "The spreadsheet does not contain any columns."
                        )
                    connection.register(dataframe_name, dataframe)
                    try:
                        connection.execute(
                            f"CREATE TABLE {quoted_table} AS "
                            f"SELECT * FROM {self._quote_identifier(dataframe_name)}"
                        )
                    finally:
                        connection.unregister(dataframe_name)

                description = connection.execute(
                    f"DESCRIBE {quoted_table}"
                ).fetchall()
                if not description:
                    raise DatasetImportError(
                        "The uploaded file does not contain any columns."
                    )
                columns = [
                    {"name": column[0], "type": column[1]}
                    for column in description
                ]
                row_count = connection.execute(
                    f"SELECT COUNT(*) FROM {quoted_table}"
                ).fetchone()[0]
                file_format = extension[1:].upper()
                connection.execute(
                    f"""
                    INSERT INTO "{CATALOG_TABLE}" (
                        table_name, source_name, file_format, row_count,
                        column_count, columns_json, uploaded_at, source_tables_json,
                        text_cache_revision
                    )
                    VALUES (?, ?, ?, ?, ?, ?, current_timestamp AT TIME ZONE 'UTC', ?, ?)
                    """,
                    [
                        table_name,
                        Path(source_name).name,
                        file_format,
                        row_count,
                        len(columns),
                        json.dumps(columns),
                        json.dumps([table_name]),
                        uuid4().hex,
                    ],
                )
                connection.execute("COMMIT")
            except Exception as error:
                connection.execute("ROLLBACK")
                if isinstance(error, DatasetImportError):
                    raise
                logger.warning(
                    "Dataset import failed for format %s",
                    extension,
                    exc_info=True,
                )
                raise DatasetImportError(
                    "Could not read this file. Check that it is a valid, "
                    "non-empty dataset in the selected format."
                ) from error

        self.invalidate_text_value_cache(workspace_id, table_name)
        dataset = self.get_dataset(workspace_id, table_name)
        if dataset is None:
            raise RuntimeError("Imported dataset metadata was not persisted.")
        return dataset

    def preview(
        self, workspace_id: UUID, table_name: str, limit: int, offset: int
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            metadata = connection.execute(
                f"""
                SELECT table_name, source_name, file_format, row_count,
                       column_count, columns_json, uploaded_at, source_tables_json
                FROM "{CATALOG_TABLE}"
                WHERE table_name = ?
                """,
                [table_name],
            ).fetchone()
            if metadata is None:
                return None

            quoted_table = self._quote_identifier(metadata[0])
            table_columns = json.loads(metadata[5])
            row_ids: list[int] | None
            if any(
                column["name"].casefold() == "rowid"
                for column in table_columns
            ):
                row_ids = None
                result = connection.execute(
                    f"SELECT * FROM {quoted_table} LIMIT ? OFFSET ?",
                    [limit, offset],
                )
                names = [column[0] for column in result.description]
                rows = [
                    {
                        name: self._serialize_value(value)
                        for name, value in zip(names, values)
                    }
                    for values in result.fetchall()
                ]
            else:
                result = connection.execute(
                    f"""
                    SELECT rowid AS "__querypilot_row_id", *
                    FROM {quoted_table}
                    LIMIT ? OFFSET ?
                    """,
                    [limit, offset],
                )
                fetched_rows = result.fetchall()
                row_ids = [int(values[0]) for values in fetched_rows]
                names = [column[0] for column in result.description[1:]]
                rows = [
                    {
                        name: self._serialize_value(value)
                        for name, value in zip(names, values[1:])
                    }
                    for values in fetched_rows
                ]
        return {
            **self._record_from_row(metadata),
            "columns": table_columns,
            "rows": rows,
            "row_ids": row_ids,
            "limit": limit,
            "offset": offset,
        }

    def insert_row(
        self, workspace_id: UUID, table_name: str, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            metadata = connection.execute(
                f'SELECT table_name FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                [table_name],
            ).fetchone()
            if metadata is None:
                return None

            actual_table_name = str(metadata[0])
            quoted_table = self._quote_identifier(actual_table_name)
            columns = [
                str(column[0])
                for column in connection.execute(
                    f"DESCRIBE {quoted_table}"
                ).fetchall()
            ]
            if set(values) != set(columns):
                raise DatasetRowInsertError(
                    "Provide a value for every dataset column."
                )

            quoted_columns = ", ".join(
                self._quote_identifier(column) for column in columns
            )
            placeholders = ", ".join("?" for _ in columns)
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    f"INSERT INTO {quoted_table} ({quoted_columns}) "
                    f"VALUES ({placeholders})",
                    [values[column] for column in columns],
                )
                connection.execute(
                    f"""
                    UPDATE "{CATALOG_TABLE}"
                    SET row_count = row_count + 1, text_cache_revision = ?
                    WHERE table_name = ?
                    """,
                    [uuid4().hex, actual_table_name],
                )
                connection.execute("COMMIT")
            except duckdb.Error as error:
                connection.execute("ROLLBACK")
                raise DatasetRowInsertError(
                    "Could not add the row. Check that each value matches its column type."
                ) from error

        self.invalidate_text_value_cache(workspace_id, actual_table_name)
        dataset = self.get_dataset(workspace_id, actual_table_name)
        if dataset is None:
            raise RuntimeError("Updated dataset metadata could not be loaded.")
        return dataset

    def update_row(
        self,
        workspace_id: UUID,
        table_name: str,
        row_id: int,
        values: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            metadata = connection.execute(
                f'SELECT table_name FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                [table_name],
            ).fetchone()
            if metadata is None:
                return None

            actual_table_name = str(metadata[0])
            quoted_table = self._quote_identifier(actual_table_name)
            columns = [
                str(column[0])
                for column in connection.execute(
                    f"DESCRIBE {quoted_table}"
                ).fetchall()
            ]
            if any(column.casefold() == "rowid" for column in columns):
                raise DatasetRowMutationError(
                    "Row-level actions are unavailable for tables with a 'rowid' column."
                )
            if set(values) != set(columns):
                raise DatasetRowMutationError(
                    "Provide a value for every dataset column."
                )

            assignments = ", ".join(
                f"{self._quote_identifier(column)} = ?" for column in columns
            )
            connection.execute("BEGIN TRANSACTION")
            try:
                exists = connection.execute(
                    f"SELECT 1 FROM {quoted_table} WHERE rowid = ?",
                    [row_id],
                ).fetchone()
                if exists is None:
                    connection.execute("ROLLBACK")
                    return None
                connection.execute(
                    f"UPDATE {quoted_table} SET {assignments} WHERE rowid = ?",
                    [*[values[column] for column in columns], row_id],
                )
                connection.execute(
                    f"""
                    UPDATE "{CATALOG_TABLE}"
                    SET text_cache_revision = ?
                    WHERE table_name = ?
                    """,
                    [uuid4().hex, actual_table_name],
                )
                connection.execute("COMMIT")
            except duckdb.Error as error:
                connection.execute("ROLLBACK")
                raise DatasetRowMutationError(
                    "Could not update the row. Check that each value matches its column type."
                ) from error

        self.invalidate_text_value_cache(workspace_id, actual_table_name)
        dataset = self.get_dataset(workspace_id, actual_table_name)
        if dataset is None:
            raise RuntimeError("Updated dataset metadata could not be loaded.")
        return dataset

    def delete_row(
        self, workspace_id: UUID, table_name: str, row_id: int
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            metadata = connection.execute(
                f'SELECT table_name FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                [table_name],
            ).fetchone()
            if metadata is None:
                return None

            actual_table_name = str(metadata[0])
            quoted_table = self._quote_identifier(actual_table_name)
            columns = [
                str(column[0])
                for column in connection.execute(
                    f"DESCRIBE {quoted_table}"
                ).fetchall()
            ]
            if any(column.casefold() == "rowid" for column in columns):
                raise DatasetRowMutationError(
                    "Row-level actions are unavailable for tables with a 'rowid' column."
                )

            connection.execute("BEGIN TRANSACTION")
            try:
                exists = connection.execute(
                    f"SELECT 1 FROM {quoted_table} WHERE rowid = ?",
                    [row_id],
                ).fetchone()
                if exists is None:
                    connection.execute("ROLLBACK")
                    return None
                connection.execute(
                    f"DELETE FROM {quoted_table} WHERE rowid = ?",
                    [row_id],
                )
                connection.execute(
                    f"""
                    UPDATE "{CATALOG_TABLE}"
                    SET row_count = CASE
                        WHEN row_count > 0 THEN row_count - 1
                        ELSE 0
                    END,
                    text_cache_revision = ?
                    WHERE table_name = ?
                    """,
                    [uuid4().hex, actual_table_name],
                )
                connection.execute("COMMIT")
            except duckdb.Error as error:
                connection.execute("ROLLBACK")
                raise DatasetRowMutationError(
                    "Could not delete the row."
                ) from error

        self.invalidate_text_value_cache(workspace_id, actual_table_name)
        dataset = self.get_dataset(workspace_id, actual_table_name)
        if dataset is None:
            raise RuntimeError("Updated dataset metadata could not be loaded.")
        return dataset

    @staticmethod
    def _export_value(value: Any, *, excel: bool) -> Any:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return float(value) if excel else str(value)
        if isinstance(value, bytes):
            return base64.b64encode(value).decode("ascii")
        if isinstance(value, (datetime, date, time)):
            if excel and isinstance(value, datetime) and value.tzinfo is not None:
                return value.replace(tzinfo=None)
            return value if excel else value.isoformat()
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, default=DatasetManager._serialize_value)
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def export_dataset_csv(self, workspace_id: UUID, table_name: str) -> Path:
        temporary_file = tempfile.NamedTemporaryFile(
            suffix=".csv", delete=False
        )
        temporary_path = Path(temporary_file.name)
        temporary_file.close()
        try:
            with self._connection(workspace_id, read_only=True) as connection:
                exists = connection.execute(
                    f'SELECT 1 FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                    [table_name],
                ).fetchone()
                if exists is None:
                    raise KeyError("Dataset not found.")

                cursor = connection.execute(
                    f"SELECT * FROM {self._quote_identifier(table_name)}"
                )
                with temporary_path.open(
                    "w", encoding="utf-8", newline=""
                ) as output:
                    writer = csv.writer(output)
                    writer.writerow([column[0] for column in cursor.description])
                    while rows := cursor.fetchmany(1000):
                        writer.writerows(
                            [
                                [
                                    self._export_value(value, excel=False)
                                    for value in row
                                ]
                                for row in rows
                            ]
                        )
            return temporary_path
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise

    def export_dataset_xlsx(
        self, workspace_id: UUID, table_name: str
    ) -> Path:
        temporary_file = tempfile.NamedTemporaryFile(
            suffix=".xlsx", delete=False
        )
        temporary_path = Path(temporary_file.name)
        temporary_file.close()
        try:
            with self._connection(workspace_id, read_only=True) as connection:
                metadata = connection.execute(
                    f'SELECT 1 FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                    [table_name],
                ).fetchone()
                if metadata is None:
                    raise KeyError("Dataset not found.")
                quoted_table = self._quote_identifier(table_name)
                row_count = connection.execute(
                    f"SELECT COUNT(*) FROM {quoted_table}"
                ).fetchone()[0]
                if row_count > 1_048_575:
                    raise DatasetExportLimitError(
                        "Excel worksheets support up to 1,048,575 dataset rows."
                    )

                cursor = connection.execute(f"SELECT * FROM {quoted_table}")
                if len(cursor.description) > 16_384:
                    raise DatasetExportLimitError(
                        "Excel worksheets support up to 16,384 dataset columns."
                    )
                workbook = Workbook(write_only=True)
                worksheet = workbook.create_sheet("Dataset")

                def excel_cells(values: list[Any]) -> list[Any]:
                    cells = []
                    for value in values:
                        exported = self._export_value(value, excel=True)
                        if isinstance(exported, str):
                            cell = WriteOnlyCell(worksheet, value=exported)
                            cell.data_type = "s"
                            cells.append(cell)
                        else:
                            cells.append(exported)
                    return cells

                worksheet.append(
                    excel_cells([column[0] for column in cursor.description])
                )
                while rows := cursor.fetchmany(1000):
                    for row in rows:
                        worksheet.append(excel_cells(list(row)))
                workbook.save(temporary_path)
            return temporary_path
        except Exception:
            temporary_path.unlink(missing_ok=True)
            raise

    def execute_select(
        self,
        workspace_id: UUID,
        sql: str,
        result_limit: int,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        with self._connection(workspace_id, read_only=True) as connection:
            result = self._execute_with_timeout(
                connection, sql, timeout_seconds
            )
            column_names = [column[0] for column in result.description]
            result_rows = result.fetchmany(result_limit + 1)

        has_more = len(result_rows) > result_limit
        rows = [
            {
                name: self._serialize_value(value)
                for name, value in zip(column_names, values)
            }
            for values in result_rows[:result_limit]
        ]
        return {
            "columns": column_names,
            "rows": rows,
            "row_count": len(rows),
            "has_more": has_more,
        }

    def distinct_text_values(
        self,
        workspace_id: UUID,
        table_name: str,
        column_name: str,
        limit: int,
        timeout_seconds: int,
    ) -> list[str]:
        if not 1 <= limit <= 5000:
            raise ValueError("Distinct-value limit must be between 1 and 5000.")
        if timeout_seconds <= 0:
            raise QueryTimeoutError
        table_sql = self._quote_identifier(table_name)
        column_sql = self._quote_identifier(column_name)
        cache_key = (
            workspace_id.hex,
            table_name.casefold(),
            column_name.casefold(),
            limit,
        )
        with self._connection(workspace_id, read_only=True) as connection:
            revision_row = connection.execute(
                f"""
                SELECT text_cache_revision FROM "{CATALOG_TABLE}"
                WHERE lower(table_name) = lower(?)
                """,
                [table_name],
            ).fetchone()
            if revision_row is None:
                raise FileNotFoundError(
                    f"Dataset table {table_name!r} is no longer available."
                )
            revision = str(revision_row[0] or "")
            with self._text_value_cache_guard:
                cached = self._text_value_cache.get(cache_key)
                if cached is not None and cached[0] == revision:
                    self._text_value_cache.move_to_end(cache_key)
                    return list(cached[1])
                if cached is not None:
                    self._text_value_cache.pop(cache_key, None)

            sql = (
                f"SELECT DISTINCT {column_sql} FROM {table_sql} "
                f"WHERE {column_sql} IS NOT NULL AND {column_sql} <> '' "
                f"ORDER BY {column_sql} LIMIT ?"
            )
            cursor = self._execute_with_timeout(
                connection, sql, timeout_seconds, [limit]
            )
            values = cursor.fetchall()
        distinct_values = sorted(
            {str(row[0]) for row in values if row[0] is not None},
            key=lambda value: (value.casefold(), value),
        )
        with self._text_value_cache_guard:
            self._text_value_cache[cache_key] = (
                revision,
                tuple(distinct_values),
            )
            self._text_value_cache.move_to_end(cache_key)
            while len(self._text_value_cache) > MAX_TEXT_VALUE_CACHE_ENTRIES:
                self._text_value_cache.popitem(last=False)
        return distinct_values

    def invalidate_text_value_cache(
        self, workspace_id: UUID, table_name: str | None = None
    ) -> None:
        workspace_key = workspace_id.hex
        normalized_table = table_name.casefold() if table_name else None
        with self._text_value_cache_guard:
            for key in list(self._text_value_cache):
                if key[0] != workspace_key:
                    continue
                if normalized_table is not None and key[1] != normalized_table:
                    continue
                self._text_value_cache.pop(key, None)

    def profile_join(
        self,
        workspace_id: UUID,
        left_table: str,
        left_columns: list[str],
        right_table: str,
        right_columns: list[str],
        timeout_seconds: int,
    ) -> dict[str, int]:
        if not left_columns or len(left_columns) != len(right_columns):
            raise ValueError("Join key columns must be paired.")

        left_table_sql = self._quote_identifier(left_table)
        right_table_sql = self._quote_identifier(right_table)

        def distinct_query(table: str, columns: list[str], alias: str) -> str:
            selections = ", ".join(
                f"{alias}.{self._quote_identifier(column)} AS "
                f"{self._quote_identifier(f'key_{index}')}"
                for index, column in enumerate(columns)
            )
            conditions = " AND ".join(
                f"{alias}.{self._quote_identifier(column)} IS NOT NULL"
                for column in columns
            )
            return (
                f"SELECT DISTINCT {selections} FROM {table} AS {alias} "
                f"WHERE {conditions}"
            )

        left_distinct = distinct_query(left_table_sql, left_columns, "src")
        right_distinct = distinct_query(right_table_sql, right_columns, "src")
        left_non_null = " AND ".join(
            f"src.{self._quote_identifier(column)} IS NOT NULL"
            for column in left_columns
        )
        right_non_null = " AND ".join(
            f"src.{self._quote_identifier(column)} IS NOT NULL"
            for column in right_columns
        )
        join_predicates = " AND ".join(
            f"l.{self._quote_identifier(f'key_{index}')} = "
            f"r.{self._quote_identifier(f'key_{index}')}"
            for index in range(len(left_columns))
        )
        sql = f"""
            SELECT
                (SELECT COUNT(*) FROM {left_table_sql} AS src
                 WHERE {left_non_null}) AS left_non_null,
                (SELECT COUNT(*) FROM ({left_distinct}) AS keys)
                    AS left_distinct,
                (SELECT COUNT(*) FROM {right_table_sql} AS src
                 WHERE {right_non_null}) AS right_non_null,
                (SELECT COUNT(*) FROM ({right_distinct}) AS keys)
                    AS right_distinct,
                (SELECT COUNT(*) FROM (
                    SELECT 1 FROM ({left_distinct}) AS l
                    INNER JOIN ({right_distinct}) AS r ON {join_predicates}
                ) AS matching_rows) AS overlap_count
        """
        with self._connection(workspace_id, read_only=True) as connection:
            result = self._execute_with_timeout(
                connection, sql, timeout_seconds
            ).fetchone()
        return {
            "left_non_null": result[0],
            "left_distinct": result[1],
            "right_non_null": result[2],
            "right_distinct": result[3],
            "overlap_count": result[4],
        }

    def _collect_mutation_snapshot(
        self,
        connection: duckdb.DuckDBPyConnection,
        cursor: duckdb.DuckDBPyConnection,
        sample_limit: int,
        timeout_seconds: int,
    ) -> tuple[list[str], list[dict[str, Any]], int, str]:
        if cursor.description is None:
            return [], [], 0, ""

        columns = [column[0] for column in cursor.description]
        sample: list[dict[str, Any]] = []
        row_count = 0
        hash_sum = 0
        squared_hash_sum = 0
        hash_xor = 0
        modulus = 1 << 256
        timed_out = Event()

        def interrupt_query() -> None:
            timed_out.set()
            connection.interrupt()

        timer = Timer(timeout_seconds, interrupt_query)
        timer.daemon = True
        timer.start()
        try:
            while rows := cursor.fetchmany(1000):
                if timed_out.is_set():
                    raise QueryTimeoutError
                for values in rows:
                    serialized = [
                        self._serialize_value(value) for value in values
                    ]
                    if len(sample) < sample_limit:
                        sample.append(dict(zip(columns, serialized)))
                    row_hash = int.from_bytes(
                        hashlib.sha256(
                            json.dumps(
                                serialized,
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        ).digest(),
                        "big",
                    )
                    hash_sum = (hash_sum + row_hash) % modulus
                    squared_hash_sum = (
                        squared_hash_sum + row_hash * row_hash
                    ) % modulus
                    hash_xor ^= row_hash
                    row_count += 1
            if timed_out.is_set():
                raise QueryTimeoutError
        except duckdb.Error as error:
            if timed_out.is_set():
                raise QueryTimeoutError from error
            raise
        finally:
            timer.cancel()
            timer.join()

        fingerprint = (
            f"{hash_sum:064x}:{squared_hash_sum:064x}:{hash_xor:064x}"
        )
        return columns, sample, row_count, fingerprint

    def preview_mutation(
        self,
        workspace_id: UUID,
        query_id: str,
        sql: str,
        operation_type: str,
        table_name: str,
        preview_sql: str,
        result_limit: int,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        deadline = monotonic() + timeout_seconds
        with self._connection(
            workspace_id, lock_external_access=True
        ) as connection:
            def execute(sql: str) -> duckdb.DuckDBPyConnection:
                remaining = int(deadline - monotonic())
                if remaining <= 0:
                    raise QueryTimeoutError
                return self._execute_with_timeout(connection, sql, remaining)

            connection.execute("BEGIN TRANSACTION")
            try:
                preview_columns: list[str] = []
                preview_rows: list[dict[str, Any]] = []
                affected_row_count = 0
                fingerprint = ""
                dataset_snapshot: dict[str, Any] | None = None
                if preview_sql:
                    preview_cursor = execute(preview_sql)
                    remaining = int(deadline - monotonic())
                    if remaining <= 0:
                        raise QueryTimeoutError
                    (
                        preview_columns,
                        preview_rows,
                        affected_row_count,
                        fingerprint,
                    ) = self._collect_mutation_snapshot(
                        connection,
                        preview_cursor,
                        min(result_limit, 20),
                        remaining,
                    )
                if operation_type == "drop_table":
                    dataset_row = connection.execute(
                        f"""
                        SELECT table_name, source_name, file_format, row_count,
                               column_count, columns_json, uploaded_at,
                               source_tables_json
                        FROM "{CATALOG_TABLE}"
                        WHERE table_name = ?
                        """,
                        [table_name],
                    ).fetchone()
                    if (
                        dataset_row is None
                        or dataset_row[2].upper()
                        not in {"CSV", "XLSX", "XLS", "PARQUET"}
                    ):
                        raise MutationConfirmationError(
                            "Only an existing uploaded source dataset can be dropped."
                        )
                    dataset_snapshot = self._record_from_row(dataset_row)
                cursor = execute(sql)
                if operation_type in {"update", "delete"}:
                    remaining = int(deadline - monotonic())
                    if remaining <= 0:
                        raise QueryTimeoutError
                    result_columns, result_rows, executed_count, _ = (
                        self._collect_mutation_snapshot(
                            connection,
                            cursor,
                            min(result_limit, 20),
                            remaining,
                        )
                    )
                    if executed_count != affected_row_count:
                        raise MutationConfirmationError(
                            "The mutation result did not match its preview."
                        )
                    affected_row_count = executed_count
                else:
                    result_columns, result_rows = self._collect_rows(
                        cursor, result_limit
                    )
                    affected_row_count = len(result_rows)
            except Exception:
                connection.execute("ROLLBACK")
                raise
            connection.execute("ROLLBACK")

            columns = preview_columns if preview_sql else result_columns
            rows = preview_rows if preview_sql else result_rows
            confirmation_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(
                confirmation_token.encode("utf-8")
            ).hexdigest()
            expected_result = json.dumps(
                {
                    "query_id": query_id,
                    "preview_sql": preview_sql,
                    "columns": columns,
                    "rows": self._canonical_rows(rows),
                    "affected_row_count": affected_row_count,
                    "fingerprint": fingerprint,
                    "dataset": dataset_snapshot,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            connection.execute(
                """
                DELETE FROM "_querypilot_pending_confirmations"
                WHERE expires_at <= ?
                """,
                [now],
            )
            connection.execute(
                """
                INSERT INTO "_querypilot_pending_confirmations"
                VALUES (?, 'query', ?, ?, ?, ?, ?)
                """,
                [
                    token_hash,
                    operation_type,
                    table_name,
                    sql,
                    expected_result,
                    now + timedelta(minutes=5),
                ],
            )
        return {
            "confirmation_token": confirmation_token,
            "columns": columns,
            "rows": rows,
            "row_count": affected_row_count,
            "has_more": affected_row_count > len(rows),
        }

    def execute_confirmed_mutation(
        self,
        workspace_id: UUID,
        confirmation_token: str,
        result_limit: int,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        token_hash = hashlib.sha256(
            confirmation_token.encode("utf-8")
        ).hexdigest()
        started_at = monotonic()
        deadline = monotonic() + timeout_seconds
        with self._connection(
            workspace_id, lock_external_access=True
        ) as connection:
            pending = connection.execute(
                """
                SELECT operation_type, table_name, sql, expected_result, expires_at
                FROM "_querypilot_pending_confirmations"
                WHERE token_hash = ? AND action = 'query'
                """,
                [token_hash],
            ).fetchone()
            if pending is None:
                raise MutationConfirmationError(
                    "Confirmation token is invalid, expired, or already used."
                )
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if pending[4] <= now:
                expired = json.loads(pending[3])
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                connection.execute(
                    """
                    UPDATE "_querypilot_query_history"
                    SET status = 'error', error = 'Confirmation expired.'
                    WHERE query_id = ?
                    """,
                    [expired["query_id"]],
                )
                raise MutationConfirmationError(
                    "Confirmation expired. Preview the operation again."
                )

            operation_type, table_name, sql, expected_result, _ = pending
            expected = json.loads(expected_result)
            history = connection.execute(
                'SELECT question FROM "_querypilot_query_history" WHERE query_id = ?',
                [expected["query_id"]],
            ).fetchone()
            if history is None:
                raise MutationConfirmationError(
                    "The query history entry is unavailable. Preview the operation again."
                )
            expected_snapshot = {
                key: value
                for key, value in expected.items()
                if key != "query_id"
            }
            connection.execute("BEGIN TRANSACTION")

            def execute(sql: str) -> duckdb.DuckDBPyConnection:
                remaining = int(deadline - monotonic())
                if remaining <= 0:
                    raise QueryTimeoutError
                return self._execute_with_timeout(connection, sql, remaining)

            try:
                dataset_snapshot: dict[str, Any] | None = None
                if operation_type == "drop_table":
                    dataset_row = connection.execute(
                        f"""
                        SELECT table_name, source_name, file_format, row_count,
                               column_count, columns_json, uploaded_at,
                               source_tables_json
                        FROM "{CATALOG_TABLE}"
                        WHERE table_name = ?
                        """,
                        [table_name],
                    ).fetchone()
                    dataset_snapshot = (
                        self._record_from_row(dataset_row)
                        if dataset_row is not None
                        else None
                    )
                    if (
                        dataset_snapshot != expected["dataset"]
                        or dataset_snapshot is None
                        or dataset_snapshot["file_format"].upper()
                        not in {"CSV", "XLSX", "XLS", "PARQUET"}
                    ):
                        raise MutationConfirmationError(
                            "Dataset metadata changed after preview. Preview the drop again."
                        )

                if expected["preview_sql"]:
                    preview_cursor = execute(expected["preview_sql"])
                    remaining = int(deadline - monotonic())
                    if remaining <= 0:
                        raise QueryTimeoutError
                    (
                        preview_columns,
                        preview_rows,
                        preview_row_count,
                        preview_fingerprint,
                    ) = self._collect_mutation_snapshot(
                        connection,
                        preview_cursor,
                        min(result_limit, 20),
                        remaining,
                    )
                    actual_preview = {
                        "preview_sql": expected["preview_sql"],
                        "columns": preview_columns,
                        "rows": self._canonical_rows(preview_rows),
                        "affected_row_count": preview_row_count,
                        "fingerprint": preview_fingerprint,
                        "dataset": None,
                    }
                    if actual_preview != expected_snapshot:
                        connection.execute("ROLLBACK")
                        connection.execute(
                            'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                            [token_hash],
                        )
                        connection.execute(
                            """
                            UPDATE "_querypilot_query_history"
                            SET status = 'rejected',
                                error = 'Workspace data changed after preview.'
                            WHERE query_id = ?
                            """,
                            [expected["query_id"]],
                        )
                        raise MutationConfirmationError(
                            "Workspace data changed after preview. Generate a new preview."
                        )
                cursor = execute(sql)
                affected_row_count = 0
                has_more = False
                if operation_type in {"update", "delete"}:
                    remaining = int(deadline - monotonic())
                    if remaining <= 0:
                        raise QueryTimeoutError
                    (
                        columns,
                        rows,
                        affected_row_count,
                        _,
                    ) = self._collect_mutation_snapshot(
                        connection,
                        cursor,
                        min(result_limit, 20),
                        remaining,
                    )
                    has_more = affected_row_count > len(rows)
                    if affected_row_count != expected["affected_row_count"]:
                        raise MutationConfirmationError(
                            "The mutation result did not match its preview."
                        )
                else:
                    columns, rows = self._collect_rows(cursor, result_limit)
                    affected_row_count = len(rows)
                actual_result = {
                    "preview_sql": "",
                    "columns": columns,
                    "rows": self._canonical_rows(rows),
                    "affected_row_count": affected_row_count,
                    "fingerprint": "",
                    "dataset": dataset_snapshot,
                }
                if (
                    not expected["preview_sql"]
                    and actual_result != expected_snapshot
                ):
                    connection.execute("ROLLBACK")
                    connection.execute(
                        'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                        [token_hash],
                    )
                    connection.execute(
                        """
                        UPDATE "_querypilot_query_history"
                        SET status = 'rejected',
                            error = 'Workspace data changed after preview.'
                        WHERE query_id = ?
                        """,
                        [expected["query_id"]],
                    )
                    raise MutationConfirmationError(
                        "Workspace data changed after preview. Generate a new preview."
                    )

                if operation_type == "create_table":
                    self._register_created_table(connection, table_name)
                elif operation_type == "drop_table":
                    connection.execute(
                        f'DELETE FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                        [table_name],
                    )
                else:
                    quoted_table = self._quote_identifier(table_name)
                    connection.execute(
                        f"""
                        UPDATE "{CATALOG_TABLE}"
                        SET row_count = (SELECT COUNT(*) FROM {quoted_table}),
                            text_cache_revision = ?
                        WHERE table_name = ?
                        """,
                        [uuid4().hex, table_name],
                    )
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                connection.execute(
                    """
                    UPDATE "_querypilot_query_history"
                    SET status = 'executed', error = '', columns_json = ?,
                        rows_json = ?, row_count = ?, has_more = ?,
                        execution_time_ms = ?
                    WHERE query_id = ?
                    """,
                    [
                        json.dumps(columns),
                        json.dumps(rows),
                        affected_row_count,
                        has_more,
                        round((monotonic() - started_at) * 1000, 2),
                        expected["query_id"],
                    ],
                )
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except duckdb.Error:
                    pass
                raise

        self.invalidate_text_value_cache(workspace_id, table_name)
        return {
            "operation_type": operation_type,
            "query_id": expected["query_id"],
            "question": history[0],
            "table_name": table_name,
            "sql": sql,
            "columns": columns,
            "rows": rows,
            "row_count": affected_row_count,
            "has_more": has_more,
        }

    def _register_created_table(
        self,
        connection: duckdb.DuckDBPyConnection,
        table_name: str,
        source_name: str | None = None,
        file_format: str = "GENERATED",
        source_tables: list[str] | None = None,
    ) -> None:
        quoted_table = self._quote_identifier(table_name)
        description = connection.execute(f"DESCRIBE {quoted_table}").fetchall()
        columns = [{"name": row[0], "type": row[1]} for row in description]
        row_count = connection.execute(
            f"SELECT COUNT(*) FROM {quoted_table}"
        ).fetchone()[0]
        connection.execute(
            f"""
            INSERT INTO "{CATALOG_TABLE}" (
                table_name, source_name, file_format, row_count,
                column_count, columns_json, uploaded_at, source_tables_json,
                text_cache_revision
            )
            VALUES (?, ?, ?, ?, ?, ?, current_timestamp AT TIME ZONE 'UTC', ?, ?)
            """,
            [
                table_name,
                source_name or table_name,
                file_format,
                row_count,
                len(columns),
                json.dumps(columns),
                json.dumps(source_tables or [table_name]),
                uuid4().hex,
            ],
        )

    def _materialization_snapshot(
        self,
        connection: duckdb.DuckDBPyConnection,
        table_name: str,
        preview_limit: int,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        timed_out = Event()

        def interrupt_query() -> None:
            timed_out.set()
            connection.interrupt()

        timer = Timer(timeout_seconds, interrupt_query)
        timer.daemon = True
        timer.start()
        try:
            quoted_table = self._quote_identifier(table_name)
            description = connection.execute(
                f"DESCRIBE {quoted_table}"
            ).fetchall()
            columns = [{"name": row[0], "type": row[1]} for row in description]
            result = connection.execute(f"SELECT * FROM {quoted_table}")
            column_names = [column[0] for column in result.description]
            sample: list[dict[str, Any]] = []
            row_count = 0
            sum_hashes = 0
            sum_squared_hashes = 0
            modulus = 1 << 256
            while rows := result.fetchmany(1000):
                if timed_out.is_set():
                    raise QueryTimeoutError
                for values in rows:
                    serialized = [
                        self._serialize_value(value) for value in values
                    ]
                    if len(sample) < preview_limit:
                        sample.append(dict(zip(column_names, serialized)))
                    row_hash = int.from_bytes(
                        hashlib.sha256(
                            json.dumps(
                                serialized,
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        ).digest(),
                        "big",
                    )
                    sum_hashes = (sum_hashes + row_hash) % modulus
                    sum_squared_hashes = (
                        sum_squared_hashes + row_hash * row_hash
                    ) % modulus
                    row_count += 1
            if timed_out.is_set():
                raise QueryTimeoutError
            return {
                "columns": columns,
                "rows": sample,
                "row_count": row_count,
                "fingerprint": (
                    f"{sum_hashes:064x}:{sum_squared_hashes:064x}"
                ),
            }
        except duckdb.Error as error:
            if timed_out.is_set():
                raise QueryTimeoutError from error
            raise
        finally:
            timer.cancel()
            timer.join()

    def preview_query_materialization(
        self,
        workspace_id: UUID,
        query_id: str,
        history_sql: str,
        materialization_sql: str,
        source_tables: list[str],
        dataset_name: str,
        result_limit: int,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        deadline = monotonic() + timeout_seconds
        with self._connection(
            workspace_id, lock_external_access=True
        ) as connection:
            history = connection.execute(
                """
                SELECT operation_type, status, sql
                FROM "_querypilot_query_history"
                WHERE query_id = ?
                """,
                [query_id],
            ).fetchone()
            if (
                history is None
                or history[0] != "select"
                or history[1] != "executed"
                or history[2] != history_sql
            ):
                raise MutationConfirmationError(
                    "Only a current successful SELECT result can be materialized."
                )

            table_name_hint = re.sub(
                r"[^a-zA-Z0-9]+", "_", dataset_name
            ).strip("_").lower() or "dataset"
            table_name = self._next_table_name(connection, table_name_hint)
            source_name = dataset_name
            quoted_table = self._quote_identifier(table_name)
            connection.execute("BEGIN TRANSACTION")
            try:
                remaining = int(deadline - monotonic())
                if remaining <= 0:
                    raise QueryTimeoutError
                self._execute_with_timeout(
                    connection,
                    f"CREATE TABLE {quoted_table} AS {materialization_sql}",
                    remaining,
                )
                remaining = int(deadline - monotonic())
                if remaining <= 0:
                    raise QueryTimeoutError
                snapshot = self._materialization_snapshot(
                    connection, table_name, result_limit, remaining
                )
            except Exception:
                connection.execute("ROLLBACK")
                raise
            connection.execute("ROLLBACK")

            confirmation_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(
                confirmation_token.encode("utf-8")
            ).hexdigest()
            expected_result = json.dumps(
                {
                    "query_id": query_id,
                    "history_sql": history_sql,
                    "source_name": source_name,
                    "source_tables": source_tables,
                    "snapshot": {
                        "columns": snapshot["columns"],
                        "row_count": snapshot["row_count"],
                        "fingerprint": snapshot["fingerprint"],
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            connection.execute(
                """
                DELETE FROM "_querypilot_pending_confirmations"
                WHERE expires_at <= ?
                """,
                [now],
            )
            connection.execute(
                """
                INSERT INTO "_querypilot_pending_confirmations"
                VALUES (?, 'materialize', 'materialize', ?, ?, ?, ?)
                """,
                [
                    token_hash,
                    table_name,
                    materialization_sql,
                    expected_result,
                    now + timedelta(minutes=5),
                ],
            )

        dataset = {
            "table_name": table_name,
            "source_name": source_name,
            "file_format": "JOINED",
            "row_count": snapshot["row_count"],
            "column_count": len(snapshot["columns"]),
            "columns": snapshot["columns"],
            "uploaded_at": now.isoformat(),
            "source_tables": source_tables,
        }
        return {
            "confirmation_token": confirmation_token,
            "dataset": dataset,
            "rows": snapshot["rows"],
        }

    def execute_confirmed_materialization(
        self,
        workspace_id: UUID,
        confirmation_token: str,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        token_hash = hashlib.sha256(
            confirmation_token.encode("utf-8")
        ).hexdigest()
        deadline = monotonic() + timeout_seconds
        with self._connection(
            workspace_id, lock_external_access=True
        ) as connection:
            pending = connection.execute(
                """
                SELECT table_name, sql, expected_result, expires_at
                FROM "_querypilot_pending_confirmations"
                WHERE token_hash = ? AND action = 'materialize'
                """,
                [token_hash],
            ).fetchone()
            if pending is None:
                raise MutationConfirmationError(
                    "Confirmation token is invalid, expired, or already used."
                )

            table_name, sql, expected_result, expires_at = pending
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if expires_at <= now:
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                raise MutationConfirmationError(
                    "Confirmation expired. Preview the joined result again."
                )

            expected = json.loads(expected_result)
            history = connection.execute(
                """
                SELECT operation_type, status, sql
                FROM "_querypilot_query_history"
                WHERE query_id = ?
                """,
                [expected["query_id"]],
            ).fetchone()
            if (
                history is None
                or history[0] != "select"
                or history[1] != "executed"
                or history[2] != expected["history_sql"]
            ):
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                raise MutationConfirmationError(
                    "The source query is no longer available. Run it again."
                )

            quoted_table = self._quote_identifier(table_name)
            connection.execute("BEGIN TRANSACTION")
            try:
                remaining = int(deadline - monotonic())
                if remaining <= 0:
                    raise QueryTimeoutError
                self._execute_with_timeout(
                    connection,
                    f"CREATE TABLE {quoted_table} AS {sql}",
                    remaining,
                )
                actual = self._materialization_snapshot(
                    connection,
                    table_name,
                    0,
                    max(1, int(deadline - monotonic())),
                )
                if (
                    actual["row_count"] != expected["snapshot"]["row_count"]
                    or actual["columns"] != expected["snapshot"]["columns"]
                    or actual["fingerprint"]
                    != expected["snapshot"]["fingerprint"]
                ):
                    connection.execute("ROLLBACK")
                    connection.execute(
                        'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                        [token_hash],
                    )
                    raise MutationConfirmationError(
                        "Source data changed after the joined-result preview. "
                        "Preview it again before materializing."
                    )

                self._register_created_table(
                    connection,
                    table_name,
                    expected["source_name"],
                    file_format="JOINED",
                    source_tables=expected["source_tables"],
                )
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except duckdb.Error:
                    pass
                raise

        self.invalidate_text_value_cache(workspace_id, table_name)
        dataset = self.get_dataset(workspace_id, table_name)
        if dataset is None:
            raise RuntimeError("Materialized dataset metadata was not persisted.")
        return dataset

    def preview_dataset_deletion(
        self, workspace_id: UUID, table_name: str, preview_limit: int = 20
    ) -> dict[str, Any] | None:
        with self._connection(workspace_id) as connection:
            row = connection.execute(
                f"""
                SELECT table_name, source_name, file_format, row_count,
                       column_count, columns_json, uploaded_at, source_tables_json
                FROM "{CATALOG_TABLE}" WHERE table_name = ?
                """,
                [table_name],
            ).fetchone()
            if row is None:
                return None
            dataset = self._record_from_row(row)
            cursor = connection.execute(
                f"SELECT * FROM {self._quote_identifier(table_name)} "
                f"LIMIT {preview_limit}"
            )
            preview_columns = [column[0] for column in cursor.description]
            preview_rows = [
                {
                    name: self._serialize_value(value)
                    for name, value in zip(preview_columns, values)
                }
                for values in cursor.fetchall()
            ]
            expected_result = json.dumps(
                {
                    "dataset": dataset,
                    "columns": preview_columns,
                    "rows": self._canonical_rows(preview_rows),
                    "preview_limit": preview_limit,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            confirmation_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(
                confirmation_token.encode("utf-8")
            ).hexdigest()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            connection.execute(
                'DELETE FROM "_querypilot_pending_confirmations" WHERE expires_at <= ?',
                [now],
            )
            connection.execute(
                """
                INSERT INTO "_querypilot_pending_confirmations"
                VALUES (?, 'dataset_delete', 'delete_dataset', ?, '', ?, ?)
                """,
                [
                    token_hash,
                    table_name,
                    expected_result,
                    now + timedelta(minutes=5),
                ],
            )
        return {
            "confirmation_token": confirmation_token,
            "dataset": dataset,
            "rows": preview_rows,
        }

    def execute_confirmed_dataset_deletion(
        self, workspace_id: UUID, table_name: str, confirmation_token: str
    ) -> bool:
        token_hash = hashlib.sha256(
            confirmation_token.encode("utf-8")
        ).hexdigest()
        with self._connection(workspace_id) as connection:
            pending = connection.execute(
                """
                SELECT table_name, expected_result, expires_at
                FROM "_querypilot_pending_confirmations"
                WHERE token_hash = ? AND action = 'dataset_delete'
                """,
                [token_hash],
            ).fetchone()
            if pending is None or pending[0] != table_name:
                raise MutationConfirmationError(
                    "Confirmation token is invalid, expired, or for another dataset."
                )
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if pending[2] <= now:
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                raise MutationConfirmationError(
                    "Confirmation expired. Preview dataset removal again."
                )
            current_row = connection.execute(
                f"""
                SELECT table_name, source_name, file_format, row_count,
                       column_count, columns_json, uploaded_at, source_tables_json
                FROM "{CATALOG_TABLE}" WHERE table_name = ?
                """,
                [table_name],
            ).fetchone()
            expected = json.loads(pending[1])
            if current_row is None:
                current = None
                columns: list[str] = []
                rows: list[dict[str, Any]] = []
            else:
                current = self._record_from_row(current_row)
                cursor = connection.execute(
                    f"SELECT * FROM {self._quote_identifier(table_name)} "
                    f"LIMIT {expected['preview_limit']}"
                )
                columns = [column[0] for column in cursor.description]
                result_rows = cursor.fetchall()
                rows = [
                    {
                        name: self._serialize_value(value)
                        for name, value in zip(columns, values)
                    }
                    for values in result_rows
                ]
            actual_snapshot = {
                "dataset": current,
                "columns": columns,
                "rows": self._canonical_rows(rows),
                "preview_limit": expected["preview_limit"],
            }
            if actual_snapshot != expected:
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                raise MutationConfirmationError(
                    "Dataset metadata changed after preview. Preview removal again."
                )

            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    f"DROP TABLE {self._quote_identifier(table_name)}"
                )
                connection.execute(
                    f'DELETE FROM "{CATALOG_TABLE}" WHERE table_name = ?',
                    [table_name],
                )
                connection.execute(
                    'DELETE FROM "_querypilot_pending_confirmations" WHERE token_hash = ?',
                    [token_hash],
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        self.invalidate_text_value_cache(workspace_id, table_name)
        return True

    def _collect_rows(
        self, cursor: duckdb.DuckDBPyConnection, result_limit: int
    ) -> tuple[list[str], list[dict[str, Any]]]:
        if cursor.description is None:
            return [], []
        columns = [column[0] for column in cursor.description]
        result_rows = cursor.fetchmany(result_limit + 1)
        if len(result_rows) > result_limit:
            raise MutationPreviewTooLarge(
                f"Operation affects more than {result_limit} rows. "
                "Narrow the WHERE condition before previewing it."
            )
        rows = [
            {
                name: self._serialize_value(value)
                for name, value in zip(columns, values)
            }
            for values in result_rows
        ]
        return columns, rows

    @staticmethod
    def _canonical_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            rows,
            key=lambda row: json.dumps(
                row, sort_keys=True, separators=(",", ":")
            ),
        )

    @staticmethod
    def _execute_with_timeout(
        connection: duckdb.DuckDBPyConnection,
        sql: str,
        timeout_seconds: int,
        parameters: list[Any] | None = None,
    ) -> duckdb.DuckDBPyConnection:
        timed_out = Event()

        def interrupt_query() -> None:
            timed_out.set()
            connection.interrupt()

        timer = Timer(timeout_seconds, interrupt_query)
        timer.daemon = True
        timer.start()
        try:
            if parameters is not None:
                return connection.execute(sql, parameters)
            return connection.execute(sql)
        except duckdb.Error as error:
            if timed_out.is_set():
                raise QueryTimeoutError from error
            raise
        finally:
            timer.cancel()
            timer.join()


@lru_cache
def get_dataset_manager() -> DatasetManager:
    settings = get_settings()
    return DatasetManager(settings.database_root)
