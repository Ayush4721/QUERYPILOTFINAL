import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import duckdb
from sqlglot import exp, parse
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.optimizer.scope import Scope, ScopeType, traverse_scope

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


class ColumnResolutionError(SQLValidationError):
    """Raised when a column reference cannot be resolved in its query scope."""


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
    execution_sql: str = ""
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
) -> None:
    if where is None:
        return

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


def _is_path_or_system_table(table: exp.Table) -> bool:
    name = table.name.casefold()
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


def _source_alias_columns(expression: exp.Expression) -> list[str]:
    alias = expression.args.get("alias")
    if isinstance(alias, exp.TableAlias):
        names = [column.name.casefold() for column in alias.args.get("columns") or []]
        if names:
            return names
    if isinstance(expression, exp.Values):
        first_row = next(iter(expression.expressions), None)
        if isinstance(first_row, exp.Tuple):
            return [f"column{index}" for index in range(len(first_row.expressions))]
    if isinstance(expression, exp.Unnest):
        return ["unnest"]
    return []


def _pivoted_columns(
    source_columns: list[str], node: exp.Expression
) -> list[str]:
    result = list(source_columns)
    for pivot in node.args.get("pivots") or []:
        if not isinstance(pivot, exp.Pivot):
            return ["*"]
        if pivot.args.get("unpivot"):
            field = next(iter(pivot.args.get("fields") or []), None)
            if not isinstance(field, exp.In):
                return ["*"]
            unpivoted = {
                expression.name.casefold()
                for expression in field.expressions
                if isinstance(expression, (exp.Column, exp.Identifier))
            }
            key_name = field.this.name.casefold()
            value_names = [
                expression.alias_or_name.casefold()
                for expression in pivot.args.get("expressions") or []
                if expression.alias_or_name
            ]
            result = [name for name in result if name not in unpivoted]
            result.extend([key_name, *value_names])
            continue

        consumed = {
            field.this.name.casefold()
            for field in pivot.args.get("fields") or []
            if isinstance(field, exp.In) and isinstance(field.this, exp.Column)
        }
        consumed.update(
            column.name.casefold()
            for expression in pivot.args.get("expressions") or []
            for column in expression.find_all(exp.Column)
        )
        generated = [
            column.name.casefold()
            for column in pivot.args.get("columns") or []
            if isinstance(column, exp.Identifier)
        ]
        if not generated:
            return ["*"]
        result = [name for name in result if name not in consumed]
        result.extend(generated)
    return result


def _scope_output_columns(
    scope: Scope,
    source_columns: dict[str, list[str]],
    star_columns: dict[str, list[str]],
) -> list[str]:
    query = scope.expression
    if isinstance(query, exp.Values):
        return _source_alias_columns(query)

    projections = getattr(query, "expressions", [])
    output: list[str] = []
    for projection in projections:
        if isinstance(projection, exp.Star) or (
            isinstance(projection, exp.Column) and projection.is_star
        ):
            qualifier = (
                projection.table.casefold()
                if isinstance(projection, exp.Column)
                else ""
            )
            star = projection.this if isinstance(projection, exp.Column) else projection
            excluded = {
                column.name.casefold()
                for column in star.args.get("except_") or []
                if isinstance(column, exp.Column)
            }
            aliases = (
                [qualifier]
                if qualifier
                else list(source_columns)
            )
            for alias in aliases:
                output.extend(
                    name
                    for name in star_columns.get(
                        alias, source_columns.get(alias, [])
                    )
                    if name not in excluded
                )
            continue
        name = projection.alias_or_name.casefold()
        if name:
            output.append(name)

    if output:
        return output
    return [
        name.casefold()
        for name in getattr(query, "named_selects", [])
        if name and name != "*"
    ]


def _columns_in_scope(scope: Scope) -> list[exp.Column]:
    query_types = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Values)
    columns = []
    for column in scope.expression.find_all(exp.Column):
        parent = column.parent
        while parent is not None and not isinstance(parent, query_types):
            parent = parent.parent
        if parent is scope.expression:
            columns.append(column)
    return columns


def _validate_scope_columns(
    scope: Scope,
    scope_sources: dict[int, dict[str, list[str]]],
) -> None:
    projection_aliases = {
        projection.alias.casefold()
        for projection in getattr(scope.expression, "expressions", [])
        if projection.alias
    }
    projection_aliases.update(
        name.casefold()
        for name in getattr(scope.expression, "named_selects", [])
        if name and name != "*"
    )

    def matching_sources(name: str, current: Scope) -> list[str]:
        current_sources = scope_sources.get(id(current), {})
        return [
            alias
            for alias, columns in current_sources.items()
            if name in columns
        ]

    def resolve(column: exp.Column) -> None:
        if column.is_star:
            return
        name = column.name.casefold()
        qualifier = column.table.casefold()
        current: Scope | None = scope
        if qualifier:
            while current is not None:
                current_sources = scope_sources.get(id(current), {})
                if qualifier in current_sources:
                    if name not in current_sources[qualifier]:
                        raise ColumnResolutionError(
                            f"Column '{column.name}' was not found in "
                            f"'{column.table}'."
                        )
                    return
                current = current.parent
            raise ColumnResolutionError(
                f"Column qualifier '{column.table}' was not found."
            )

        while current is not None:
            matches = matching_sources(name, current)
            if len(matches) == 1:
                return
            if len(matches) > 1:
                raise ColumnResolutionError(
                    f"Column '{column.name}' is ambiguous; qualify it with an alias."
                )
            if current is scope and (
                name in projection_aliases and _is_group_or_order_reference(column)
            ):
                return
            current = current.parent
        raise ColumnResolutionError(f"Column '{column.name}' was not found.")

    for column in _columns_in_scope(scope):
        resolve(column)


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


def _is_group_or_order_reference(column: exp.Column) -> bool:
    parent = column.parent
    query_types = (exp.Select, exp.Union, exp.Intersect, exp.Except)
    while parent is not None and not isinstance(parent, query_types):
        if isinstance(parent, (exp.Group, exp.Order, exp.Qualify)):
            return True
        parent = parent.parent
    return False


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
    max_select_limit: int | None,
    physical_table_names: set[str] | None,
) -> ValidatedSQL:
    schema_lookup = _schema_lookup(schemas)
    try:
        scopes = list(traverse_scope(expression))
    except SqlglotError as error:
        raise UnsupportedFeatureError(
            "This DuckDB query could not be analyzed safely."
        ) from error
    if not scopes and not isinstance(expression, exp.Values):
        raise UnsupportedFeatureError(
            "This DuckDB query could not be analyzed safely."
        )

    scope_sources: dict[int, dict[str, list[str]]] = {}
    scope_outputs: dict[int, list[str]] = {}
    source_tables: dict[int, dict[str, str]] = {}
    cte_names = {
        cte.alias_or_name.casefold() for cte in expression.find_all(exp.CTE)
    }
    allowed_table_names = set(schema_lookup)
    if physical_table_names is not None:
        shadowed_tables = cte_names.intersection(
            physical_table_names - allowed_table_names
        )
        if shadowed_tables:
            table_name = sorted(shadowed_tables)[0]
            raise UnauthorizedAccessError(
                f"CTE name '{table_name}' conflicts with an unauthorized physical table."
            )
    reserved_names = {
        "information_schema",
        "pg_catalog",
        "sqlite_master",
        "sqlite_schema",
        "main",
        "temp",
    }
    for cte_name in cte_names:
        if (
            cte_name in reserved_names
            or cte_name.startswith(RESERVED_TABLE_PREFIXES)
        ):
            raise UnauthorizedAccessError(
                f"CTE name '{cte_name}' conflicts with a reserved system table."
            )

    for scope in scopes:
        columns_by_alias: dict[str, list[str]] = {}
        star_columns_by_alias: dict[str, list[str]] = {}
        tables_by_alias: dict[str, str] = {}
        try:
            selected_sources = list(scope.selected_sources.items())
        except SqlglotError as error:
            raise UnsupportedFeatureError(
                "This DuckDB query source could not be analyzed safely."
            ) from error
        for alias, (node, source) in selected_sources:
            alias_key = alias.casefold()
            if isinstance(source, Scope):
                if source.scope_type == ScopeType.UDTF:
                    if not isinstance(source.expression, exp.Unnest):
                        raise UnauthorizedAccessError(
                            "Table functions are not allowed as query sources."
                        )
                    source_columns = _source_alias_columns(source.expression)
                    star_columns = source_columns
                else:
                    source_columns = scope_outputs.get(id(source), [])
                    star_columns = _pivoted_columns(source_columns, node)
                    if node.args.get("pivots"):
                        source_columns = list(
                            dict.fromkeys(source_columns + star_columns)
                        )
            elif isinstance(source, exp.Table):
                table = source
                if (
                    table.db
                    or table.catalog
                    or not isinstance(table.this, exp.Identifier)
                    or _is_path_or_system_table(table)
                ):
                    raise UnauthorizedAccessError(
                        f"Table source '{table.sql(dialect='duckdb')}' is not allowed."
                    )
                table_name = table.name.casefold()
                if table_name not in schema_lookup:
                    raise UnauthorizedAccessError(
                        f"Table '{table.name}' is not available in this workspace."
                    )
                tables_by_alias[alias_key] = table_name
                source_columns = list(schema_lookup[table_name])
                star_columns = _pivoted_columns(source_columns, node)
                if node.args.get("pivots"):
                    source_columns = list(
                        dict.fromkeys(source_columns + star_columns)
                    )
            else:
                raise UnsupportedFeatureError(
                    "This DuckDB query source could not be analyzed safely."
                )
            columns_by_alias[alias_key] = source_columns
            star_columns_by_alias[alias_key] = star_columns

        scope_sources[id(scope)] = columns_by_alias
        source_tables[id(scope)] = tables_by_alias
        scope_outputs[id(scope)] = _scope_output_columns(
            scope, columns_by_alias, star_columns_by_alias
        )
        if scope.scope_type == ScopeType.CTE:
            cte = scope.expression.parent
            if isinstance(cte, exp.CTE):
                cte_columns = _source_alias_columns(cte)
                if cte_columns:
                    scope_outputs[id(scope)] = cte_columns

    for scope in scopes:
        _validate_scope_columns(scope, scope_sources)

    relationships = _extract_simple_join_references(
        scopes, source_tables, schema_lookup
    )
    if isinstance(expression, exp.Select):
        root_scope = next(
            (scope for scope in scopes if scope.expression is expression), None
        )
        aliases = source_tables.get(id(root_scope), {}) if root_scope else {}
        where = expression.args.get("where")
        if aliases:
            _apply_case_insensitive_text_filters(
                where.this if where is not None else None, aliases, schema_lookup
            )

    materialization_sql = ""
    if relationships and isinstance(expression, exp.Select):
        materialization_expression = expression.copy()
        materialization_expression.set("limit", None)
        materialization_sql = materialization_expression.sql(dialect="duckdb")

    return ValidatedSQL(
        sql=expression.sql(dialect="duckdb"),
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
    max_select_limit: int | None = None,
    allow_unconditional_delete: bool = False,
    physical_table_names: set[str] | None = None,
) -> ValidatedSQL:
    try:
        expressions = parse(sql, read="duckdb")
    except ParseError as error:
        try:
            with duckdb.connect(":memory:") as connection:
                connection.execute("SET enable_external_access = false")
                connection.execute("SET lock_configuration = true")
                parser_result = connection.execute(
                    "SELECT json_serialize_sql(?)", [sql]
                ).fetchone()
            payload = json.loads(parser_result[0]) if parser_result else {}
            if payload.get("error"):
                raise SqlParseError(
                    "SQL is invalid or could not be parsed."
                ) from error
        except SqlParseError:
            raise
        except (duckdb.Error, TypeError, ValueError, json.JSONDecodeError) as parser_error:
            raise UnsupportedFeatureError(
                "DuckDB's parser could not verify this SQL for safe analysis."
            ) from parser_error
        raise UnsupportedFeatureError(
            "DuckDB accepts this SQL, but QueryPilot cannot safely analyze it yet."
        ) from error

    if len(expressions) != 1 or expressions[0] is None:
        raise SqlParseError("Only one SQL statement is allowed.")
    expression = expressions[0]
    for function in expression.find_all(exp.Func):
        function_name = function.name.casefold()
        if (
            function_name in BLOCKED_FUNCTIONS
            or function_name.startswith(
                ("duckdb_", "pragma_", "read_", "write_", "http_")
            )
        ):
            raise UnauthorizedAccessError(
                f"Function '{function_name}' is not allowed."
            )
    if isinstance(expression, exp.Select) and expression.args.get("into"):
        raise UnauthorizedAccessError("SELECT INTO is not allowed.")

    read_query_types = (
        exp.Select,
        exp.Union,
        exp.Intersect,
        exp.Except,
        exp.Values,
    )
    if isinstance(expression, read_query_types):
        return _validated_select(
            expression, sql, schemas, max_select_limit, physical_table_names
        )
    if type(expression).__name__.casefold() in {
        "attach",
        "detach",
        "copy",
        "export",
        "import",
        "install",
        "load",
        "pragma",
        "set",
        "call",
        "alter",
        "command",
    }:
        raise UnauthorizedAccessError(
            f"{type(expression).__name__.upper()} statements are not allowed."
        )
    if not isinstance(
        expression,
        (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop),
    ):
        try:
            with duckdb.connect(":memory:") as connection:
                connection.execute("SET enable_external_access = false")
                connection.execute("SET lock_configuration = true")
                parser_result = connection.execute(
                    "SELECT json_serialize_sql(?)", [sql]
                ).fetchone()
            payload = json.loads(parser_result[0]) if parser_result else {}
        except (duckdb.Error, TypeError, ValueError, json.JSONDecodeError) as error:
            raise UnsupportedFeatureError(
                "DuckDB's parser could not verify this SQL for safe analysis."
            ) from error
        if payload.get("error"):
            raise SqlParseError("SQL is invalid or could not be parsed.")
        raise UnsupportedFeatureError(
            "DuckDB accepts this statement, but QueryPilot cannot safely analyze it."
        )
    return _validated_mutation(
        expression,
        schemas,
        allow_unconditional_delete=allow_unconditional_delete,
    )


def validate_select_sql(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
    max_select_limit: int | None = None,
    physical_table_names: set[str] | None = None,
) -> ValidatedSQL:
    try:
        expressions = parse(sql, read="duckdb")
    except ParseError:
        return validate_query_sql(
            sql,
            schemas,
            max_select_limit,
            physical_table_names=physical_table_names,
        )
    if len(expressions) != 1:
        return validate_query_sql(
            sql,
            schemas,
            max_select_limit,
            physical_table_names=physical_table_names,
        )
    if not isinstance(
        expressions[0],
        (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Values),
    ):
        raise UnauthorizedAccessError(
            "Only read-only SELECT-family queries are allowed."
        )
    validated = validate_query_sql(
        sql,
        schemas,
        max_select_limit,
        physical_table_names=physical_table_names,
    )
    return validated


def validate_declared_relationships(
    references: list[JoinReference], declared: list[Any]
) -> None:
    def key(
        left_table: str,
        left_column: str,
        right_table: str,
        right_column: str,
        join_type: str,
    ) -> tuple[Any, ...]:
        endpoints = sorted(
            (
                (left_table.casefold(), left_column.casefold()),
                (right_table.casefold(), right_column.casefold()),
            )
        )
        return endpoints[0], endpoints[1], join_type.casefold()

    actual = Counter(
        key(
            reference.left_table,
            reference.left_column,
            reference.right_table,
            reference.right_column,
            reference.join_type,
        )
        for reference in references
    )
    supplied = Counter(
        key(
            relationship.left_table,
            relationship.left_column,
            relationship.right_table,
            relationship.right_column,
            relationship.join_type,
        )
        for relationship in declared
    )
    if actual != supplied:
        raise SQLValidationError(
            "The structured join explanation does not match the SQL join conditions."
        )
