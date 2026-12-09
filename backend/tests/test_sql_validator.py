import duckdb
import pytest
from sqlglot.errors import ParseError
from uuid import uuid4

from app.services import sql_validator
from app.core.config import Settings
from app.services import dataset_manager as dataset_manager_module
from app.services.dataset_manager import DatasetManager
from app.services.sql_validator import (
    SqlParseError,
    UnauthorizedAccessError,
    validate_select_sql,
)


SCHEMAS = {
    "sales": [
        {"name": "id", "type": "BIGINT"},
        {"name": "amount", "type": "DOUBLE"},
        {"name": "category", "type": "VARCHAR"},
        {"name": "customer_id", "type": "BIGINT"},
        {"name": "created_at", "type": "TIMESTAMP"},
    ],
    "orders": [
        {"name": "order_id", "type": "BIGINT"},
        {"name": "customer_id", "type": "BIGINT"},
        {"name": "amount", "type": "DOUBLE"},
    ],
    "customers": [
        {"name": "customer_id", "type": "BIGINT"},
        {"name": "name", "type": "VARCHAR"},
    ],
}


@pytest.fixture
def connection():
    database = duckdb.connect(":memory:")
    database.execute(
        """
        CREATE TABLE sales (
            id BIGINT,
            amount DOUBLE,
            category VARCHAR,
            customer_id BIGINT,
            created_at TIMESTAMP
        )
        """
    )
    database.execute(
        """
        INSERT INTO sales VALUES
            (1, 10, 'a', 1, '2024-01-01'),
            (2, 20, 'b', 2, '2024-01-02'),
            (3, 30, 'a', 1, '2024-01-03')
        """
    )
    database.execute(
        """
        CREATE TABLE orders (
            order_id BIGINT,
            customer_id BIGINT,
            amount DOUBLE
        )
        """
    )
    database.execute("INSERT INTO orders VALUES (1, 1, 7), (2, 2, 8)")
    database.execute(
        "CREATE TABLE customers (customer_id BIGINT, name VARCHAR)"
    )
    database.execute("INSERT INTO customers VALUES (1, 'A'), (2, 'B')")
    yield database
    database.close()


ALLOWED_QUERIES = [
    "SELECT id FROM (SELECT id FROM (SELECT id FROM (SELECT id FROM sales) a) b) c",
    "WITH a AS (SELECT id FROM sales), b AS (SELECT id FROM a) SELECT id FROM b",
    (
        "WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL "
        "SELECT x + 1 FROM seq WHERE x < 3) SELECT x FROM seq"
    ),
    (
        "SELECT c.customer_id FROM customers c WHERE EXISTS "
        "(SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id)"
    ),
    (
        "SELECT s.id FROM sales s WHERE EXISTS "
        "(SELECT 1 FROM orders s WHERE s.customer_id = s.customer_id)"
    ),
    (
        "SELECT c.customer_id, (SELECT count(*) FROM orders o "
        "WHERE o.customer_id = c.customer_id) AS order_count FROM customers c"
    ),
    "SELECT d.id FROM (SELECT id FROM sales) d",
    "SELECT a.id FROM sales a JOIN sales b ON a.id = b.id",
    (
        "SELECT s.id FROM sales s JOIN orders o ON s.customer_id = o.customer_id "
        "JOIN customers c ON c.customer_id = o.customer_id"
    ),
    "SELECT * FROM sales CROSS JOIN orders",
    "SELECT * FROM sales JOIN orders USING (customer_id)",
    (
        "SELECT id, row_number() OVER (ORDER BY id), rank() OVER (ORDER BY amount), "
        "lag(amount) OVER (ORDER BY id), sum(amount) OVER "
        "(ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) FROM sales"
    ),
    "SELECT customer_id, sum(amount) AS total FROM sales GROUP BY customer_id HAVING sum(amount) > 10",
    (
        "SELECT customer_id, sum(total) FROM "
        "(SELECT customer_id, sum(amount) AS total FROM sales GROUP BY customer_id) x "
        "GROUP BY customer_id"
    ),
    "SELECT id FROM sales UNION SELECT order_id FROM orders",
    "SELECT id FROM sales UNION ALL SELECT order_id FROM orders",
    "SELECT id FROM sales INTERSECT SELECT order_id FROM orders",
    "SELECT id FROM sales EXCEPT SELECT order_id FROM orders",
    (
        "SELECT CASE WHEN amount > 10 THEN coalesce(category, 'x') "
        "ELSE nullif(category, 'a') END FROM sales"
    ),
    "SELECT id, row_number() OVER (ORDER BY id) AS rn FROM sales QUALIFY rn = 1",
    "SELECT * EXCLUDE (created_at) FROM sales",
    "SELECT * REPLACE (amount * 2 AS amount) FROM sales",
    "SELECT customer_id, sum(amount) FROM sales GROUP BY ALL",
    "SELECT id, amount FROM sales ORDER BY ALL",
    "SELECT list_value(1, 2), struct_pack(a := 1, b := 'x')",
    "SELECT x FROM UNNEST([1, 2]) AS u(x)",
    "SELECT * FROM sales PIVOT (sum(amount) FOR category IN ('a', 'b'))",
    (
        "SELECT p.a FROM (SELECT * FROM sales PIVOT "
        "(sum(amount) FOR category IN ('a', 'b'))) p"
    ),
    (
        "SELECT * FROM (SELECT 1 AS id, 2 AS x, 3 AS y) "
        "UNPIVOT (value FOR key IN (x, y))"
    ),
    (
        "SELECT u.key, u.value FROM (SELECT * FROM (SELECT 1 AS id, 2 AS x, 3 AS y) "
        "UNPIVOT (value FOR key IN (x, y))) u"
    ),
    "SELECT id FROM sales USING SAMPLE 50 PERCENT",
    "SELECT id::VARCHAR FROM sales",
    "SELECT * FROM range(3)",
    (
        "SELECT s.id FROM sales s ASOF JOIN sales p "
        "ON s.created_at >= p.created_at"
    ),
    (
        "SELECT s.id, x.amount FROM sales s, "
        "LATERAL (SELECT s.amount AS amount) x"
    ),
    (
        "SELECT date_trunc('day', created_at), strftime(created_at, '%Y'), "
        "regexp_matches(category, 'a') FROM sales"
    ),
    "SELECT id FROM sales FETCH FIRST 2 ROWS ONLY",
    "VALUES (1, 2), (3, 4)",
]


@pytest.mark.parametrize("sql", ALLOWED_QUERIES)
def test_supported_select_queries_validate_and_execute(connection, sql):
    validated = validate_select_sql(sql, SCHEMAS)

    assert connection.execute(validated.sql).fetchall() is not None


def test_nested_and_recursive_queries_return_expected_rows(connection):
    nested = validate_select_sql(
        "SELECT id FROM (SELECT id FROM (SELECT id FROM sales) x) y ORDER BY id",
        SCHEMAS,
    )
    recursive = validate_select_sql(
        "WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL "
        "SELECT x + 1 FROM seq WHERE x < 3) SELECT x FROM seq ORDER BY x",
        SCHEMAS,
    )

    assert connection.execute(nested.sql).fetchall() == [(1,), (2,), (3,)]
    assert connection.execute(recursive.sql).fetchall() == [(1,), (2,), (3,)]


@pytest.mark.parametrize(
    "sql",
    [
        (
            "WITH ranked AS (SELECT id, row_number() OVER (ORDER BY amount DESC) "
            "AS position FROM sales) SELECT id FROM ranked WHERE position = 1"
        ),
        (
            "SELECT id, row_number() OVER (ORDER BY amount DESC) AS position "
            "FROM sales QUALIFY position = 1"
        ),
        "SELECT * FROM sales PIVOT (sum(amount) FOR category IN ('a', 'b'))",
        "SELECT x FROM UNNEST([1, 2]) AS u(x)",
        (
            "SELECT coalesce(nullif(lower(category), 'z'), 'empty') AS value "
            "FROM sales"
        ),
    ],
)
def test_native_select_queries_execute_in_workspace(tmp_path, sql):
    manager = DatasetManager(tmp_path)
    workspace_id = uuid4()
    with manager._connection(workspace_id) as database:
        database.execute(
            "CREATE TABLE sales (id BIGINT, amount DOUBLE, category VARCHAR, "
            "customer_id BIGINT, created_at TIMESTAMP)"
        )
        database.execute(
            """
            INSERT INTO sales VALUES
                (1, 10, 'a', 1, '2024-01-01'),
                (2, 20, 'b', 2, '2024-01-02'),
                (3, 30, 'a', 1, '2024-01-03')
            """
        )

    validated = validate_select_sql(sql, SCHEMAS)
    result = manager.execute_select(
        workspace_id, validated.sql, result_limit=100, timeout_seconds=5
    )

    assert result["row_count"] > 0


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM secret_table",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM sqlite_master",
        "SELECT * FROM read_csv('secret.csv')",
        "SELECT * FROM read_parquet('secret.parquet')",
        "SELECT * FROM READ_CSV('secret.csv') -- case and comment bypass",
        "SELECT * FROM 'C:\\private\\secret.csv'",
        "WITH x AS (SELECT * FROM secret_table) SELECT * FROM x",
        "SELECT * FROM (SELECT * FROM secret_table) nested",
        "SELECT id FROM sales UNION SELECT id FROM secret_table",
        "SELECT (SELECT id FROM secret_table) FROM sales",
        "WITH duckdb_tables AS (SELECT 1 AS id) SELECT id FROM duckdb_tables",
    ],
)
def test_unauthorized_sources_are_rejected_anywhere_in_the_query(sql):
    with pytest.raises(UnauthorizedAccessError):
        validate_select_sql(sql, SCHEMAS)


def test_cte_cannot_shadow_an_unuploaded_physical_table(tmp_path):
    manager = DatasetManager(tmp_path)
    workspace_id = uuid4()
    with manager._connection(workspace_id) as database:
        database.execute("CREATE TABLE private_data (id INTEGER)")

    physical_table_names = manager.physical_table_names(workspace_id)
    query = (
        "WITH private_data AS (SELECT id FROM sales) "
        "SELECT id FROM private_data"
    )

    with pytest.raises(UnauthorizedAccessError, match="private_data"):
        validate_select_sql(
            query,
            SCHEMAS,
            physical_table_names=physical_table_names,
        )


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH 'secret.db' AS secret",
        "COPY sales TO 'out.csv'",
        "PRAGMA version",
        "INSTALL httpfs",
        "LOAD httpfs",
        "sEt threads = 2 -- case and comment bypass",
        "SELECT * FROM sales; DROP TABLE sales",
        "INSERT INTO sales (id) VALUES (9)",
    ],
)
def test_non_read_statements_and_multiple_statements_are_rejected(sql):
    error_type = SqlParseError if ";" in sql else UnauthorizedAccessError
    with pytest.raises(error_type):
        validate_select_sql(sql, SCHEMAS)


def test_duckdb_binder_resolves_missing_columns(connection):
    validated = validate_select_sql("SELECT missing_column FROM sales", SCHEMAS)

    with pytest.raises(duckdb.Error, match="missing_column"):
        connection.execute(validated.sql)


def test_invalid_sql_has_a_parse_error():
    with pytest.raises(SqlParseError, match="DuckDB could not parse SQL"):
        validate_select_sql("SELECT FROM", SCHEMAS)


def test_duckdb_parser_fallback_accepts_native_syntax(connection, monkeypatch):
    def unsupported_parse(*args, **kwargs):
        raise ParseError("not recognized by sqlglot")

    monkeypatch.setattr(sql_validator, "parse", unsupported_parse)

    validated = validate_select_sql("SELECT * FROM range(3)", SCHEMAS)

    assert connection.execute(validated.sql).fetchall() == [(0,), (1,), (2,)]


def test_duckdb_parser_fallback_still_blocks_external_functions(monkeypatch):
    def unsupported_parse(*args, **kwargs):
        raise ParseError("not recognized by sqlglot")

    monkeypatch.setattr(sql_validator, "parse", unsupported_parse)

    with pytest.raises(UnauthorizedAccessError, match="read_csv"):
        validate_select_sql(
            "SELECT * FROM read_csv('secret.csv')",
            SCHEMAS,
        )


def test_execution_cap_is_applied_when_fetching_without_rewriting_query(tmp_path):
    manager = DatasetManager(tmp_path)
    workspace_id = uuid4()
    with manager._connection(workspace_id) as database:
        database.execute("CREATE TABLE sales (id INTEGER)")
        database.execute("INSERT INTO sales VALUES (1), (2), (3)")

    validated = validate_select_sql("SELECT id FROM sales", SCHEMAS)
    result = manager.execute_select(
        workspace_id,
        validated.sql,
        result_limit=2,
        timeout_seconds=5,
    )

    assert validated.sql == "SELECT id FROM sales"
    assert result["rows"] == [{"id": 1}, {"id": 2}]
    assert result["has_more"] is True


def test_user_query_connection_disables_external_access_and_locks_configuration(
    tmp_path, monkeypatch,
):
    settings = Settings(query_memory_limit_mb=128, query_threads=3)
    monkeypatch.setattr(
        dataset_manager_module, "get_settings", lambda: settings
    )
    manager = DatasetManager(tmp_path)
    workspace_id = uuid4()
    with manager._connection(workspace_id) as database:
        database.execute("CREATE TABLE sales (id INTEGER)")

    with manager._connection(workspace_id, read_only=True) as database:
        assert database.execute(
            "SELECT current_setting('enable_external_access')"
        ).fetchone()[0] is False
        assert database.execute(
            "SELECT current_setting('threads')"
        ).fetchone()[0] == 3
        assert "MiB" in database.execute(
            "SELECT current_setting('memory_limit')"
        ).fetchone()[0]
        with pytest.raises(duckdb.Error):
            database.execute("SET enable_external_access = true")
