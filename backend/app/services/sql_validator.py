import json
import re
from dataclasses import dataclass
from typing import Any, Iterator

import duckdb
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from app.core.config import get_settings

BLOCKED_FUNCTIONS = {
    "current_setting",
    "csv_scan",
    "duckdb_secret",
    "getenv",
    "glob",
    "httpfs",
    "http_get",
    "http_post",
    "mysql_scan",
    "parquet_metadata",
    "parquet_schema",
    "postgres_scan",
    "query",
    "query_table",
    "read_blob",
    "read_csv",
    "read_csv_auto",
    "read_file",
    "read_json",
    "read_json_auto",
    "read_ndjson",
    "read_ndjson_auto",
    "read_parquet",
    "read_text",
    "read_xlsx",
    "sqlite_scan",
    "parquet_scan",
    "pragma_database_list",
    "sqlite_master",
    "write_csv",
}

SAFE_CREATE_TYPES = {
    "BOOLEAN",
    "BLOB",
    "DATE",
    "DOUBLE",
    "FLOAT",
    "INT",
    "INTEGER",
    "BIGINT",
    "SMALLINT",
    "TINYINT",
    "UBIGINT",
    "UINTEGER",
    "USMALLINT",
    "UTINYINT",
    "UUID",
    "JSON",
    "REAL",
    "TEXT",
    "TIME",
    "TIMESTAMP",
    "TIMESTAMPTZ",
    "VARCHAR",
}
RESERVED_TABLE_PREFIXES = (
    "_querypilot_",
    "duckdb_",
    "sqlite_",
)


class SQLValidationError(ValueError):
    """Raised when SQL falls outside the supported workspace policy."""


class SqlParseError(SQLValidationError):
    """Raised when SQL is invalid or contains more than one statement."""


class UnauthorizedAccessError(SQLValidationError):
    """Raised when SQL touches data or capabilities outside workspace policy."""


class UnsupportedFeatureError(SQLValidationError):
    """Raised when valid DuckDB SQL cannot be safely analyzed."""


class JoinAmbiguityError(SQLValidationError):
    """Raised when a join key cannot be safely established from the data."""


@dataclass(frozen=True)
class JoinReference:
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    join_type: str
    join_index: int


@dataclass(frozen=True)
class ValidatedSQL:
    sql: str
    operation_type: str
    target_table: str
    relationships: list[JoinReference]
    preview_sql: str = ""
    materialization_sql: str = ""


def _column_type_family(data_type: str) -> str:
    value = data_type.upper()
    if value.startswith(
        (
            "TINYINT",
            "SMALLINT",
            "INTEGER",
            "BIGINT",
            "HUGEINT",
            "UTINYINT",
            "USMALLINT",
            "UINTEGER",
            "UBIGINT",
            "INT",
            "DECIMAL",
            "NUMERIC",
            "FLOAT",
            "DOUBLE",
            "REAL",
        )
    ):
        return "numeric"
    if any(token in value for token in ("CHAR", "TEXT", "STRING", "UUID")):
        return "string"
    if "TIMESTAMP" in value or value == "DATE" or value.startswith("TIME"):
        return "datetime"
    if "BOOL" in value:
        return "boolean"
    return value


def _schema_lookup(
    schemas: dict[str, list[dict[str, str]]],
) -> dict[str, dict[str, str]]:
    return {
        table_name.casefold(): {
            column["name"].casefold(): column["type"]
            for column in columns
        }
        for table_name, columns in schemas.items()
    }


def _is_text_type(data_type: str) -> bool:
    value = data_type.upper().strip()
    return (
        value in {"TEXT", "STRING", "CHARACTER VARYING"}
        or re.match(r"^(?:CHAR|CHARACTER|VARCHAR|ENUM)(?:\s*\(|$)", value)
        is not None
    )


def _text_column(
    expression: exp.Expression,
    aliases: dict[str, str],
    schema_lookup: dict[str, dict[str, str]],
) -> bool:
    expression = _strip_parentheses(expression)
    if not isinstance(expression, exp.Column):
        return False
    name = expression.name.casefold()
    qualifier = expression.table.casefold()
    if qualifier:
        table_name = aliases.get(qualifier)
        return (
            table_name is not None
            and _is_text_type(schema_lookup[table_name][name])
        )
    matching_types = [
        columns[name]
        for table_name in aliases.values()
        if name in (columns := schema_lookup[table_name])
    ]
    return len(matching_types) == 1 and _is_text_type(matching_types[0])


def _is_string_literal(expression: exp.Expression) -> bool:
    expression = _strip_parentheses(expression)
    return isinstance(expression, exp.Literal) and expression.is_string


def _lower_text_operand(expression: exp.Expression) -> exp.Lower:
    return exp.Lower(this=_strip_parentheses(expression).copy())


def _apply_case_insensitive_text_filters(
    where: exp.Expression | None,
    aliases: dict[str, str],
    schema_lookup: dict[str, dict[str, str]],
) -> bool:
    if where is None:
        return False

    changed = False
    comparison_types = (
        exp.EQ,
        exp.NEQ,
        exp.LT,
        exp.LTE,
        exp.GT,
        exp.GTE,
        exp.Like,
        exp.ILike,
    )
    for comparison in list(where.walk()):
        if isinstance(comparison, comparison_types):
            left = comparison.this
            right = comparison.expression
            left_is_text = _text_column(left, aliases, schema_lookup)
            right_is_text = _text_column(right, aliases, schema_lookup)
            if (
                left_is_text
                and (right_is_text or _is_string_literal(right))
            ) or (
                right_is_text
                and _is_string_literal(left)
            ):
                comparison.set("this", _lower_text_operand(left))
                comparison.set("expression", _lower_text_operand(right))
                changed = True
        elif isinstance(comparison, exp.In) and _text_column(
            comparison.this, aliases, schema_lookup
        ):
            if all(
                isinstance(_strip_parentheses(value), exp.Null)
                or _is_string_literal(value)
                for value in comparison.expressions
            ):
                comparison.set("this", _lower_text_operand(comparison.this))
                comparison.set(
                    "expressions",
                    [
                        _lower_text_operand(value)
                        if _is_string_literal(value)
                        else value
                        for value in comparison.expressions
                    ],
                )
                changed = True
    return changed


def _strip_parentheses(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _flatten_join_equalities(node: exp.Expression) -> list[exp.EQ]:
    node = _strip_parentheses(node)
    if isinstance(node, exp.And):
        return _flatten_join_equalities(node.this) + _flatten_join_equalities(
            node.expression
        )
    if isinstance(node, exp.EQ):
        return [node]
    raise SQLValidationError(
        "Join conditions must use equality between explicitly qualified columns."
    )


def _is_path_or_system_table_name(table_name: str) -> bool:
    name = table_name.casefold()
    if (
        name.startswith(RESERVED_TABLE_PREFIXES)
        or name.startswith(("http://", "https://", "s3://", "file://"))
        or "/" in name
        or "\\" in name
        or re.match(r"^[a-z]:", name)
        or re.search(r"\.(?:csv|tsv|parquet|json|jsonl|ndjson|xlsx?|db)$", name)
    ):
        return True
    return name in {
        "information_schema",
        "pg_catalog",
        "sqlite_master",
        "sqlite_schema",
        "duckdb_databases",
        "duckdb_tables",
        "duckdb_columns",
        "duckdb_views",
        "duckdb_settings",
        "system",
    }


def _is_blocked_function(name: str) -> bool:
    normalized = name.casefold()
    return normalized in BLOCKED_FUNCTIONS or normalized.startswith(
        ("duckdb_", "pragma_", "read_", "write_", "http_")
    )


def _walk_json_nodes(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json_nodes(child)


def _validate_duckdb_select_ast(
    node: dict[str, Any],
    schemas: dict[str, list[dict[str, str]]],
    physical_table_names: set[str] | None,
) -> None:
    schema_names = {name.casefold() for name in schemas}
    cte_names: set[str] = set()
    for item in _walk_json_nodes(node):
        cte_map = item.get("cte_map")
        if not isinstance(cte_map, dict):
            continue
        entries = cte_map.get("map")
        if not isinstance(entries, list):
            raise UnsupportedFeatureError(
                "DuckDB returned an unexpected CTE structure."
            )
        cte_names.update(
            entry["key"].casefold()
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("key"), str)
        )
    if physical_table_names is not None:
        shadowed = cte_names.intersection(
            {name.casefold() for name in physical_table_names} - schema_names
        )
        if shadowed:
            name = sorted(shadowed)[0]
            raise UnauthorizedAccessError(
                f"CTE name '{name}' conflicts with an unauthorized physical table."
            )

    reserved_cte_names = {
        "information_schema",
        "pg_catalog",
        "sqlite_master",
        "sqlite_schema",
        "main",
        "temp",
    }
    for name in cte_names:
        if name in reserved_cte_names or name.startswith(RESERVED_TABLE_PREFIXES):
            raise UnauthorizedAccessError(
                f"CTE name '{name}' conflicts with a reserved system table."
            )

    for item in _walk_json_nodes(node):
        function_name = item.get("function_name")
        if isinstance(function_name, str) and _is_blocked_function(function_name):
            raise UnauthorizedAccessError(
                f"Function '{function_name.casefold()}' is not allowed."
            )
        if item.get("type") == "BASE_TABLE":
            name = item.get("table_name")
            if (
                not isinstance(name, str)
                or not name
                or item.get("schema_name")
                or item.get("catalog_name")
                or _is_path_or_system_table_name(name)
            ):
                raise UnauthorizedAccessError(
                    "Qualified, system, or external table sources are not allowed."
                )
            normalized = name.casefold()
            if normalized not in cte_names and normalized not in schema_names:
                raise UnauthorizedAccessError(
                    f"Table '{name}' is not available in this workspace."
                )
        if item.get("type") == "TABLE_FUNCTION":
            function = item.get("function")
            if not isinstance(function, dict) or not isinstance(
                function.get("function_name"), str
            ):
                raise UnsupportedFeatureError(
                    "DuckDB could not safely analyze a table function."
                )
            if function.get("schema") or function.get("catalog"):
                raise UnauthorizedAccessError(
                    "Qualified table functions are not allowed."
                )
        if item.get("into"):
            raise UnauthorizedAccessError("SELECT INTO is not allowed.")


def _parse_duckdb_statement(sql: str) -> tuple[str, dict[str, Any] | None]:
    settings = get_settings()
    try:
        with duckdb.connect(":memory:") as connection:
            connection.execute(
                "SET memory_limit = ?",
                [f"{settings.query_memory_limit_mb}MB"],
            )
            connection.execute("SET threads = ?", [settings.query_threads])
            connection.execute("SET enable_external_access = false")
            connection.execute("SET lock_configuration = true")
            statements = connection.extract_statements(sql)
            if len(statements) != 1:
                raise SqlParseError("Only one SQL statement is allowed.")
            statement_type = str(statements[0].type).split(".")[-1].casefold()
            if statement_type != "select":
                return statement_type, None
            parser_result = connection.execute(
                "SELECT json_serialize_sql(?)", [sql]
            ).fetchone()
        payload = json.loads(parser_result[0]) if parser_result else {}
    except SqlParseError:
        raise
    except duckdb.Error as error:
        raise SqlParseError(f"DuckDB could not parse SQL: {error}") from error
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise UnsupportedFeatureError(
            "DuckDB could not safely analyze this SQL."
        ) from error

    if payload.get("error"):
        return statement_type, None
    statements_payload = payload.get("statements")
    if not isinstance(statements_payload, list) or len(statements_payload) != 1:
        return statement_type, None
    statement_payload = statements_payload[0]
    if not isinstance(statement_payload, dict):
        return statement_type, None
    node = statement_payload.get("node")
    return statement_type, node if isinstance(node, dict) else None


def _extract_simple_join_references(
    scopes: list[Scope],
    source_tables: dict[int, dict[str, str]],
    schema_lookup: dict[str, dict[str, str]],
) -> list[JoinReference]:
    references: list[JoinReference] = []
    join_index = 0
    for scope in scopes:
        query = scope.expression
        if not isinstance(query, exp.Select):
            continue
        aliases = source_tables.get(id(scope), {})
        for join in query.args.get("joins") or []:
            current_index = join_index
            join_index += 1
            condition = join.args.get("on")
            if condition is None:
                continue
            try:
                equalities = _flatten_join_equalities(condition)
                join_type = _join_type(join)
            except SQLValidationError:
                continue

            pending: list[JoinReference] = []
            valid = True
            joined_alias = join.this.alias_or_name.casefold()
            for equality in equalities:
                left = _strip_parentheses(equality.this)
                right = _strip_parentheses(equality.expression)
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                    valid = False
                    break
                left_alias = left.table.casefold()
                right_alias = right.table.casefold()
                if (
                    not left_alias
                    or not right_alias
                    or left_alias == right_alias
                    or left_alias not in aliases
                    or right_alias not in aliases
                    or joined_alias not in {left_alias, right_alias}
                ):
                    valid = False
                    break
                if left_alias == joined_alias:
                    left_alias, right_alias = right_alias, left_alias
                    left, right = right, left
                left_table = aliases[left_alias]
                right_table = aliases[right_alias]
                left_type = schema_lookup[left_table].get(left.name.casefold())
                right_type = schema_lookup[right_table].get(right.name.casefold())
                if left_type is None or right_type is None:
                    valid = False
                    break
                if _column_type_family(left_type) != _column_type_family(right_type):
                    raise JoinAmbiguityError(
                        f"Join key types differ for {left_table}.{left.name} and "
                        f"{right_table}.{right.name}; confirm the intended key or "
                        "normalize the column types first."
                    )
                pending.append(
                    JoinReference(
                        left_table=left_table,
                        left_column=left.name,
                        right_table=right_table,
                        right_column=right.name,
                        join_type=join_type,
                        join_index=current_index,
                    )
                )
            if valid:
                references.extend(pending)
    return references


def _join_type(join: exp.Join) -> str:
    side = (join.args.get("side") or "").upper()
    kind = (join.args.get("kind") or "").upper()
    if side == "LEFT":
        return "left"
    if side == "RIGHT":
        return "right"
    if side == "FULL":
        return "full_outer"
    if side or kind not in {"", "INNER"}:
        raise SQLValidationError("This SQL join type is not supported.")
    return "inner"


def _validated_select(
    expression: exp.Expression,
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
) -> ValidatedSQL:
    schema_lookup = _schema_lookup(schemas)
    source_tables: dict[int, dict[str, str]] = {}
    scopes: list[Scope] = []
    try:
        scopes = list(traverse_scope(expression))
        for scope in scopes:
            aliases: dict[str, str] = {}
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    table_name = source.name.casefold()
                    if table_name in schema_lookup:
                        aliases[alias.casefold()] = table_name
            source_tables[id(scope)] = aliases
    except (SqlglotError, KeyError, AttributeError):
        scopes = []
        source_tables = {}

    relationships = (
        _extract_simple_join_references(scopes, source_tables, schema_lookup)
        if scopes
        else []
    )
    text_filters_changed = False
    if scopes and isinstance(expression, exp.Select):
        root_scope = next(
            (scope for scope in scopes if scope.expression is expression), None
        )
        aliases = source_tables.get(id(root_scope), {}) if root_scope else {}
        where = expression.args.get("where")
        if aliases:
            text_filters_changed = _apply_case_insensitive_text_filters(
                where.this if where is not None else None, aliases, schema_lookup
            )

    materialization_sql = ""
    if relationships and isinstance(expression, exp.Select):
        materialization_expression = expression.copy()
        materialization_expression.set("limit", None)
        materialization_sql = materialization_expression.sql(dialect="duckdb")

    return ValidatedSQL(
        sql=(
            expression.sql(dialect="duckdb")
            if text_filters_changed
            else sql.strip()
        ),
        operation_type="select",
        target_table="",
        relationships=relationships,
        materialization_sql=materialization_sql,
    )


def _target_table(table: exp.Expression, schemas: dict[str, list[dict[str, str]]]) -> str:
    if not isinstance(table, exp.Table) or table.db or table.catalog:
        raise SQLValidationError("Only a simple workspace table name is allowed.")
    if not isinstance(table.this, exp.Identifier):
        raise SQLValidationError("Table functions are not allowed.")
    table_name = table.name.casefold()
    schema_names = {name.casefold(): name for name in schemas}
    if table_name not in schema_names:
        raise SQLValidationError(
            f"Table '{table.name}' is not available in this workspace."
        )
    return schema_names[table_name]


def _validate_mutation_columns(
    expression: exp.Expression,
    target_table: str,
    schema: dict[str, str],
) -> None:
    if expression.find(exp.Subquery) or expression.find(exp.Select):
        raise SQLValidationError("Subqueries are not allowed in write operations.")
    # sqlglot models boolean AND/OR operators as subclasses of Func.
    if any(
        isinstance(node, exp.Func) and not isinstance(node, (exp.And, exp.Or))
        for node in expression.walk()
    ):
        raise SQLValidationError(
            "Functions are not allowed in write expressions; use literal values."
        )
    for column in expression.find_all(exp.Column):
        if column.is_star:
            continue
        qualifier = column.table.casefold()
        if qualifier and qualifier != target_table.casefold():
            raise SQLValidationError("Write expressions may reference only their target table.")
        if column.name.casefold() not in schema:
            raise SQLValidationError(
                f"Column '{column.name}' does not exist in table '{target_table}'."
            )


def _is_literal_value(expression: exp.Expression) -> bool:
    expression = _strip_parentheses(expression)
    if isinstance(expression, (exp.Literal, exp.Null, exp.Boolean)):
        return True
    if isinstance(expression, exp.Neg):
        return _is_literal_value(expression.this)
    return False


def _literal_type_family(expression: exp.Expression) -> str | None:
    expression = _strip_parentheses(expression)
    if isinstance(expression, exp.Null):
        return None
    if isinstance(expression, exp.Boolean):
        return "boolean"
    if isinstance(expression, exp.Literal):
        return "string" if expression.is_string else "numeric"
    if isinstance(expression, exp.Neg):
        return _literal_type_family(expression.this)
    return "other"


def _validate_literal_type(
    expression: exp.Expression, target_type: str, column_name: str
) -> None:
    expected = _column_type_family(target_type)
    actual = _literal_type_family(expression)
    compatible = (
        actual is None
        or expected == actual
        or expected == "datetime" and actual == "string"
        or expected not in {"numeric", "string", "datetime", "boolean"}
    )
    if not compatible:
        raise SQLValidationError(
            f"Value for column '{column_name}' must match its {target_type} type."
        )


def _validated_mutation(
    expression: exp.Expression,
    schemas: dict[str, list[dict[str, str]]],
    allow_unconditional_delete: bool,
) -> ValidatedSQL:
    schema_lookup = _schema_lookup(schemas)
    preview_sql = ""
    if len(list(expression.find_all(exp.Table))) > 1:
        raise SQLValidationError(
            "CRUD on joined or derived results is not supported. "
            "Target exactly one source dataset directly."
        )

    if isinstance(expression, exp.Insert):
        target_schema = expression.this
        if not isinstance(target_schema, exp.Schema):
            raise SQLValidationError("INSERT must specify the target columns explicitly.")
        target_table_node = target_schema.this
        operation_type = "insert"
        target_table = _target_table(target_table_node, schemas)
        target_columns = target_schema.expressions
        columns = schema_lookup[target_table]
        column_names = [column.name.casefold() for column in target_columns]
        if not column_names or len(column_names) != len(set(column_names)):
            raise SQLValidationError("INSERT must use a unique, explicit column list.")
        if any(name not in columns for name in column_names):
            raise SQLValidationError("INSERT contains a column not present in the table.")
        if (
            not isinstance(expression.expression, exp.Values)
            or expression.args.get("where")
            or expression.args.get("using")
            or expression.args.get("conflict")
            or expression.args.get("returning")
            or expression.args.get("overwrite")
            or expression.args.get("ignore")
        ):
            raise SQLValidationError("Only INSERT ... VALUES statements are supported.")
        value_rows = expression.expression.expressions
        if not value_rows or any(
            not isinstance(row, exp.Tuple)
            or len(row.expressions) != len(column_names)
            or any(not _is_literal_value(value) for value in row.expressions)
            for row in value_rows
        ):
            raise SQLValidationError(
                "INSERT values must be literals matching the explicit column list."
            )
        for row in value_rows:
            for column_name, value in zip(column_names, row.expressions):
                _validate_literal_type(value, columns[column_name], column_name)
        expression.set("returning", exp.Returning(expressions=[exp.Star()]))

    elif isinstance(expression, exp.Update):
        operation_type = "update"
        target_table = _target_table(expression.this, schemas)
        columns = schema_lookup[target_table]
        if expression.args.get("where") is None:
            raise SQLValidationError("UPDATE requires a WHERE condition.")
        if not expression.expressions:
            raise SQLValidationError("UPDATE must set at least one column.")
        _validate_mutation_columns(expression, target_table, columns)
        _apply_case_insensitive_text_filters(
            expression.args["where"].this,
            {target_table.casefold(): target_table.casefold()},
            schema_lookup,
        )
        for assignment in expression.expressions:
            if (
                not isinstance(assignment, exp.EQ)
                or not isinstance(assignment.this, exp.Column)
                or assignment.this.table
                or assignment.this.name.casefold() not in columns
                or not _is_literal_value(assignment.expression)
            ):
                raise SQLValidationError(
                    "UPDATE may assign literal values to existing columns only."
                )
            _validate_literal_type(
                assignment.expression,
                columns[assignment.this.name.casefold()],
                assignment.this.name,
            )
        if expression.args.get("returning"):
            raise SQLValidationError("RETURNING is added by the server for preview.")
        preview_sql = (
            f"SELECT * FROM {exp.Table(this=exp.to_identifier(target_table)).sql(dialect='duckdb')} "
            f"WHERE {expression.args['where'].this.sql(dialect='duckdb')}"
        )
        expression.set("returning", exp.Returning(expressions=[exp.Star()]))

    elif isinstance(expression, exp.Delete):
        operation_type = "delete"
        target_table = _target_table(expression.this, schemas)
        columns = schema_lookup[target_table]
        where = expression.args.get("where")
        if where is None and not allow_unconditional_delete:
            raise SQLValidationError(
                "DELETE without WHERE requires an explicit request to delete all rows."
            )
        if (
            expression.args.get("using")
            or expression.args.get("tables")
            or expression.args.get("order")
            or expression.args.get("limit")
        ):
            raise SQLValidationError("Only a simple DELETE with WHERE is supported.")
        _validate_mutation_columns(expression, target_table, columns)
        if where is not None:
            _apply_case_insensitive_text_filters(
                where.this,
                {target_table.casefold(): target_table.casefold()},
                schema_lookup,
            )
        if expression.args.get("returning"):
            raise SQLValidationError("RETURNING is added by the server for preview.")
        preview_sql = (
            f"SELECT * FROM {exp.Table(this=exp.to_identifier(target_table)).sql(dialect='duckdb')}"
        )
        if where is not None:
            preview_sql += f" WHERE {where.this.sql(dialect='duckdb')}"
        expression.set("returning", exp.Returning(expressions=[exp.Star()]))

    elif isinstance(expression, exp.Create):
        operation_type = "create_table"
        if expression.args.get("kind") != "TABLE":
            raise SQLValidationError("Only CREATE TABLE is supported.")
        if (
            expression.args.get("replace")
            or expression.args.get("exists")
            or expression.args.get("expression")
            or expression.args.get("properties")
            or expression.args.get("indexes")
        ):
            raise SQLValidationError(
                "CREATE TABLE must define columns directly and cannot replace objects."
            )
        table_definition = expression.this
        if not isinstance(table_definition, exp.Schema):
            raise SQLValidationError(
                "CREATE TABLE must provide explicit column definitions."
            )
        table = table_definition.this
        if (
            not isinstance(table, exp.Table)
            or table.db
            or table.catalog
            or not isinstance(table.this, exp.Identifier)
        ):
            raise SQLValidationError("CREATE TABLE requires a simple table name.")
        target_table = table.name
        if target_table.casefold().startswith(RESERVED_TABLE_PREFIXES) or (
            target_table.casefold() in {"information_schema", "pg_catalog", "main"}
        ):
            raise SQLValidationError("This table name is reserved by the application.")
        if target_table.casefold() in schema_lookup:
            raise SQLValidationError(f"Table '{target_table}' already exists.")
        definitions = table_definition.expressions
        column_names: set[str] = set()
        if not definitions:
            raise SQLValidationError("CREATE TABLE requires at least one column.")
        for definition in definitions:
            if not isinstance(definition, exp.ColumnDef) or definition.args.get(
                "constraints"
            ):
                raise SQLValidationError(
                    "CREATE TABLE supports plain column definitions only."
                )
            name = definition.this.name.casefold()
            if name in column_names:
                raise SQLValidationError("CREATE TABLE column names must be unique.")
            column_names.add(name)
            data_type = definition.args.get("kind")
            type_sql = data_type.sql(dialect="duckdb").upper() if data_type else ""
            if (
                type_sql not in SAFE_CREATE_TYPES
                and not re.fullmatch(r"DECIMAL\(\d+(,\s*\d+)?\)", type_sql)
            ):
                raise SQLValidationError(
                    f"Column type '{type_sql}' is not allowed for CREATE TABLE."
                )
    elif isinstance(expression, exp.Drop):
        operation_type = "drop_table"
        drop_tables = expression.args.get("tables") or []
        if not drop_tables and isinstance(expression.this, exp.Table):
            drop_tables = [expression.this]
        if (
            expression.args.get("kind") != "TABLE"
            or any(
                expression.args.get(argument)
                for argument in (
                    "exists",
                    "temporary",
                    "materialized",
                    "cascade",
                    "restrict",
                    "purge",
                    "concurrently",
                    "force",
                    "sync",
                    "iceberg",
                    "constraints",
                    "cluster",
                    "expressions",
                )
            )
            or len(drop_tables) != 1
        ):
            raise SQLValidationError(
                "Only DROP TABLE for one existing workspace dataset is supported."
            )
        target_table = _target_table(drop_tables[0], schemas)
    else:
        raise SQLValidationError(
            "Only SELECT, INSERT, UPDATE, DELETE, CREATE TABLE, and DROP TABLE "
            "are supported."
        )

    tables = list(expression.find_all(exp.Table))
    if len(tables) != 1:
        raise SQLValidationError(
            "CRUD on joined or derived results is not supported. "
            "Target exactly one source dataset directly."
        )
    if isinstance(expression, exp.Create):
        table_names = {
            name.casefold(): name for name in schemas
        }
        if target_table.casefold() in table_names:
            raise SQLValidationError(f"Table '{target_table}' already exists.")

    return ValidatedSQL(
        sql=expression.sql(dialect="duckdb"),
        operation_type=operation_type,
        target_table=target_table,
        relationships=[],
        preview_sql=preview_sql,
    )


def validate_query_sql(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
    allow_unconditional_delete: bool = False,
    physical_table_names: set[str] | None = None,
) -> ValidatedSQL:
    statement_type, duckdb_ast = _parse_duckdb_statement(sql)
    if statement_type == "select":
        try:
            expressions = parse(sql, read="duckdb")
        except SqlglotError:
            if duckdb_ast is None:
                raise UnsupportedFeatureError(
                    "DuckDB parsed this SELECT, but its sources could not be safely analyzed."
                )
            _validate_duckdb_select_ast(
                duckdb_ast, schemas, physical_table_names
            )
            return ValidatedSQL(
                sql=sql.strip(),
                operation_type="select",
                target_table="",
                relationships=[],
            )
        if len(expressions) != 1 or expressions[0] is None:
            return ValidatedSQL(
                sql=sql.strip(),
                operation_type="select",
                target_table="",
                relationships=[],
            )
        expression = expressions[0]
        read_query_types = (
            exp.Select,
            exp.Union,
            exp.Intersect,
            exp.Except,
            exp.Values,
        )
        if not isinstance(expression, read_query_types):
            raise UnauthorizedAccessError(
                f"{type(expression).__name__.upper()} statements are not allowed."
            )
        if duckdb_ast is None:
            raise UnsupportedFeatureError(
                "DuckDB parsed this SELECT, but its sources could not be safely analyzed."
            )
        _validate_duckdb_select_ast(
            duckdb_ast, schemas, physical_table_names
        )
        if isinstance(expression, exp.Select) and expression.args.get("into"):
            raise UnauthorizedAccessError("SELECT INTO is not allowed.")
        return _validated_select(expression, sql, schemas)

    if statement_type not in {"insert", "update", "delete", "create", "drop"}:
        raise UnauthorizedAccessError(
            f"{statement_type.upper()} statements are not allowed."
        )

    try:
        expressions = parse(sql, read="duckdb")
    except SqlglotError as error:
        raise UnsupportedFeatureError(
            f"DuckDB parsed this {statement_type.upper()} statement, but it does "
            "not fit the supported mutation policy."
        ) from error

    if len(expressions) != 1 or expressions[0] is None:
        raise UnsupportedFeatureError(
            "DuckDB parsed this statement, but QueryPilot could not safely analyze it."
        )
    expression = expressions[0]
    if not isinstance(
        expression,
        (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop),
    ):
        raise UnauthorizedAccessError(
            f"{statement_type.upper()} statements are not allowed."
        )
    return _validated_mutation(
        expression,
        schemas,
        allow_unconditional_delete=allow_unconditional_delete,
    )


def validate_select_sql(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
    physical_table_names: set[str] | None = None,
) -> ValidatedSQL:
    statement_type, _ = _parse_duckdb_statement(sql)
    if statement_type != "select":
        raise UnauthorizedAccessError(
            "Only read-only SELECT-family queries are allowed."
        )
    validated = validate_query_sql(
        sql,
        schemas,
        physical_table_names=physical_table_names,
    )
    if validated.operation_type != "select":
        raise UnauthorizedAccessError(
            "Only read-only SELECT-family queries are allowed."
        )
    return validated
