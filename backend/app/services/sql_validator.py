import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from sqlglot import exp, parse
from sqlglot.errors import ParseError

BLOCKED_FUNCTIONS = {
    "current_setting",
    "getenv",
    "glob",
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


def _is_group_or_order_reference(column: exp.Column) -> bool:
    parent = column.parent
    while parent is not None and not isinstance(parent, exp.Select):
        if isinstance(parent, (exp.Group, exp.Order)):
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
    expression: exp.Select,
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
    max_select_limit: int | None,
) -> ValidatedSQL:
    if expression.args.get("into"):
        raise SQLValidationError("SELECT INTO is not allowed.")
    if len(list(expression.find_all(exp.Select))) != 1 or expression.find(exp.CTE):
        raise SQLValidationError("Nested queries and CTEs are not supported.")

    schema_lookup = _schema_lookup(schemas)
    table_nodes = list(expression.find_all(exp.Table))
    if not table_nodes:
        raise SQLValidationError("The query must read an uploaded dataset table.")
    if len(table_nodes) > 8:
        raise SQLValidationError("A query may reference at most eight table instances.")

    if expression.args.get("fetch"):
        raise SQLValidationError("Use an integer LIMIT instead of FETCH.")

    aliases: dict[str, str] = {}
    for table in table_nodes:
        if table.db or table.catalog:
            raise SQLValidationError(
                "Qualified tables and external database references are not allowed."
            )
        if not isinstance(table.this, exp.Identifier):
            raise SQLValidationError("Table functions are not allowed.")
        name = table.name.casefold()
        if name not in schema_lookup:
            raise SQLValidationError(
                f"Table '{table.name}' is not available in this workspace."
            )
        alias = table.alias_or_name.casefold()
        if alias in aliases:
            raise SQLValidationError(f"Table alias '{alias}' is used more than once.")
        aliases[alias] = name

    select_aliases = {
        projection.alias.casefold()
        for projection in expression.expressions
        if projection.alias
    }
    from_clause = expression.args.get("from_")
    if from_clause is None or not isinstance(from_clause.this, exp.Table):
        raise SQLValidationError("Queries must start from an uploaded dataset table.")
    if from_clause.expressions:
        raise SQLValidationError("Comma-separated table references are not allowed.")
    base_alias = from_clause.this.alias_or_name.casefold()
    joined_aliases = {base_alias}

    for column in expression.find_all(exp.Column):
        if column.is_star:
            continue
        name = column.name.casefold()
        qualifier = column.table.casefold()
        if (
            not qualifier
            and name in select_aliases
            and _is_group_or_order_reference(column)
        ):
            continue
        if qualifier:
            table_name = aliases.get(qualifier)
            if table_name is None:
                raise SQLValidationError(
                    f"Column qualifier '{column.table}' is not an available table alias."
                )
            if name not in schema_lookup[table_name]:
                raise SQLValidationError(
                    f"Column '{column.name}' does not exist in table '{table_name}'."
                )
        else:
            matching_aliases = [
                alias
                for alias, table_name in aliases.items()
                if name in schema_lookup[table_name]
            ]
            if not matching_aliases:
                raise SQLValidationError(f"Column '{column.name}' is not available.")
            if len(matching_aliases) > 1:
                raise SQLValidationError(
                    f"Column '{column.name}' is ambiguous; qualify it with a table alias."
                )

    joins = list(expression.args.get("joins") or [])
    relationships: list[JoinReference] = []
    for join_index, join in enumerate(joins):
        if join.args.get("using") or join.args.get("pivots"):
            raise SQLValidationError("Use an explicit ON condition for each join.")
        join_alias = join.this.alias_or_name.casefold()
        if join_alias not in aliases or join_alias in joined_aliases:
            raise SQLValidationError("Join table aliases must be unique and authorized.")
        condition = join.args.get("on")
        if condition is None:
            raise SQLValidationError("Cross joins are not allowed.")

        equalities = _flatten_join_equalities(condition)
        pair_aliases: set[str] = set()
        alias_orientations: set[tuple[str, str]] = set()
        join_references: list[JoinReference] = []
        for equality in equalities:
            left = _strip_parentheses(equality.this)
            right = _strip_parentheses(equality.expression)
            if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                raise SQLValidationError(
                    "Join conditions must compare qualified dataset columns."
                )
            left_alias = left.table.casefold()
            right_alias = right.table.casefold()
            if not left_alias or not right_alias or left_alias == right_alias:
                raise SQLValidationError(
                    "Join conditions must connect two different table aliases."
                )
            if join_alias not in {left_alias, right_alias}:
                raise SQLValidationError(
                    "Each join condition must connect the newly joined table."
                )
            if left_alias == join_alias:
                left_alias, right_alias = right_alias, left_alias
                left, right = right, left
            other_alias = left_alias
            if other_alias not in joined_aliases:
                raise SQLValidationError(
                    "Each join must connect to a table already in the query."
                )
            pair_aliases.add(other_alias)
            alias_orientations.add((left_alias, right_alias))

            left_table = aliases[left_alias]
            right_table = aliases[right_alias]
            left_column = left.name
            right_column = right.name
            left_type = schema_lookup[left_table][left_column.casefold()]
            right_type = schema_lookup[right_table][right_column.casefold()]
            if _column_type_family(left_type) != _column_type_family(right_type):
                raise JoinAmbiguityError(
                    f"Join key types differ for {left_table}.{left_column} and "
                    f"{right_table}.{right_column}; confirm the intended key or "
                    "normalize the column types first."
                )
            join_references.append(
                JoinReference(
                    left_table=left_table,
                    left_column=left_column,
                    right_table=right_table,
                    right_column=right_column,
                    join_type=_join_type(join),
                    join_index=join_index,
                )
            )
        if len(pair_aliases) != 1 or len(alias_orientations) != 1:
            raise SQLValidationError(
                "Each join must use one table relationship at a time."
            )
        relationships.extend(join_references)
        joined_aliases.add(join_alias)

    if len(table_nodes) > 1 and not joins:
        raise SQLValidationError("Multiple tables must be connected by explicit joins.")

    if joins:
        projection_names = [
            projection.alias_or_name.casefold()
            for projection in expression.expressions
            if not (
                isinstance(projection, exp.Star)
                or isinstance(projection, exp.Column) and projection.is_star
            )
        ]
        if len(projection_names) != len(expression.expressions):
            raise SQLValidationError(
                "When joining tables, select explicit columns instead of '*'."
            )
        if len(projection_names) != len(set(projection_names)):
            raise SQLValidationError(
                "Give duplicate output columns unique aliases in the SELECT list."
            )

    where = expression.args.get("where")
    _apply_case_insensitive_text_filters(
        where.this if where is not None else None,
        aliases,
        schema_lookup,
    )

    materialization_sql = ""
    if relationships:
        materialization_expression = expression.copy()
        materialization_expression.set("limit", None)
        materialization_sql = materialization_expression.sql(dialect="duckdb")

    execution_sql = ""
    limit_clause = expression.args.get("limit")
    if limit_clause is None:
        has_aggregate = any(
            isinstance(function, exp.AggFunc)
            for projection in expression.expressions
            for function in projection.find_all(exp.AggFunc)
        )
        if not has_aggregate:
            expression.set(
                "limit", exp.Limit(expression=exp.Literal.number(1000))
            )
    else:
        limit_value = limit_clause.expression
        if (
            not isinstance(limit_value, exp.Literal)
            or limit_value.is_string
            or not limit_value.this.isdigit()
        ):
            raise SQLValidationError("LIMIT must be a non-negative integer literal.")
        requested_limit = int(limit_value.this)
        if max_select_limit is not None and requested_limit > max_select_limit:
            expression.set(
                "limit",
                exp.Limit(
                    expression=exp.Literal.number(max_select_limit + 1)
                ),
            )
            execution_sql = expression.sql(dialect="duckdb")
            expression.set(
                "limit",
                exp.Limit(expression=exp.Literal.number(max_select_limit)),
            )

    return ValidatedSQL(
        sql=expression.sql(dialect="duckdb"),
        operation_type="select",
        target_table="",
        relationships=relationships,
        execution_sql=execution_sql,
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
) -> ValidatedSQL:
    try:
        expressions = parse(sql, read="duckdb")
    except ParseError as error:
        raise SQLValidationError("Generated SQL could not be parsed.") from error

    if len(expressions) != 1 or expressions[0] is None:
        raise SQLValidationError("Only one SQL statement is allowed.")
    expression = expressions[0]
    if any(
        function.name.casefold() in BLOCKED_FUNCTIONS
        for function in expression.find_all(exp.Func)
    ):
        raise SQLValidationError(
            "File, network, and system-access functions are not allowed."
        )
    if isinstance(expression, exp.Select):
        return _validated_select(
            expression, sql, schemas, max_select_limit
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
) -> ValidatedSQL:
    validated = validate_query_sql(sql, schemas, max_select_limit)
    if validated.operation_type != "select":
        raise SQLValidationError("Only read-only SELECT queries are allowed.")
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
