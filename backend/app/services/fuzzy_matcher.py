import re
from dataclasses import dataclass

from sqlglot import exp, parse_one

from app.models.schemas import FuzzyMatchSuggestion
from app.services.sql_validator import _is_text_type

MAX_FUZZY_SUGGESTIONS = 5
MAX_FUZZY_VALUE_LENGTH = 64
_FUZZY_COMPARISONS = (exp.EQ, exp.Like, exp.ILike)


@dataclass(frozen=True)
class TextFilterTarget:
    index: int
    table_name: str
    column_name: str
    search_value: str
    operator: str = "EQ"
    wildcard_prefix: str = ""
    wildcard_suffix: str = ""
    pattern_template: str | None = None


def _column_reference(expression: exp.Expression) -> exp.Column | None:
    while isinstance(expression, exp.Paren):
        expression = expression.this
    if isinstance(expression, exp.Lower):
        expression = expression.this
        while isinstance(expression, exp.Paren):
            expression = expression.this
    return expression if isinstance(expression, exp.Column) else None


def _string_value(expression: exp.Expression) -> str | None:
    while isinstance(expression, exp.Paren):
        expression = expression.this
    if isinstance(expression, exp.Lower):
        expression = expression.this
        while isinstance(expression, exp.Paren):
            expression = expression.this
    if isinstance(expression, exp.Literal) and expression.is_string:
        return str(expression.this)
    return None


def _pattern_parts(
    comparison: exp.Expression, value: str
) -> tuple[str, str, str, str | None] | None:
    if isinstance(comparison, exp.EQ):
        return value, "", "", None
    if not isinstance(comparison, (exp.Like, exp.ILike)) or "\\" in value:
        return None

    search_value = "".join(character for character in value if character not in "%_")
    if not search_value:
        return None
    prefix_end = 0
    while prefix_end < len(value) and value[prefix_end] in "%_":
        prefix_end += 1
    suffix_start = len(value)
    while suffix_start > prefix_end and value[suffix_start - 1] in "%_":
        suffix_start -= 1
    return (
        search_value,
        value[:prefix_end],
        value[suffix_start:],
        value,
    )


def _text_filter_parts(
    comparison: exp.Expression,
    aliases: dict[str, str],
    schemas: dict[str, dict[str, dict[str, str]]],
) -> tuple[str, str, str, str, str, str, str, str | None] | None:
    for column_side, value_side in (
        ("this", "expression"),
        ("expression", "this"),
    ):
        column = _column_reference(comparison.args[column_side])
        value = _string_value(comparison.args[value_side])
        if column is None or value is None:
            continue
        if comparison.args.get("escape") is not None:
            continue
        pattern_parts = _pattern_parts(comparison, value)
        if pattern_parts is None:
            continue
        (
            search_value,
            wildcard_prefix,
            wildcard_suffix,
            pattern_template,
        ) = pattern_parts
        qualifier = column.table.casefold()
        if qualifier:
            table_name = aliases.get(qualifier)
        else:
            matching_tables = [
                name for name, columns in schemas.items()
                if column.name.casefold() in columns
            ]
            table_name = matching_tables[0] if len(matching_tables) == 1 else None
        if table_name is None:
            continue
        column_type = schemas[table_name].get(column.name.casefold())
        if column_type is None or not _is_text_type(column_type["type"]):
            continue
        operator = (
            "EQ"
            if isinstance(comparison, exp.EQ)
            else "ILIKE"
            if isinstance(comparison, exp.ILike)
            else "LIKE"
        )
        return (
            table_name,
            column_type["name"],
            search_value,
            value_side,
            operator,
            wildcard_prefix,
            wildcard_suffix,
            pattern_template,
        )
    return None


def _filter_targets(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
) -> tuple[
    exp.Expression,
    list[tuple[TextFilterTarget, str, exp.Expression]],
]:
    expression = parse_one(sql, read="duckdb")
    if not isinstance(expression, exp.Select):
        return expression, []
    where = expression.args.get("where")
    if where is None:
        return expression, []

    canonical_tables = {name.casefold(): name for name in schemas}
    schema_columns = {
        table.casefold(): {
            column["name"].casefold(): column for column in columns
        }
        for table, columns in schemas.items()
    }
    aliases: dict[str, str] = {}
    for table in expression.find_all(exp.Table):
        canonical_table = canonical_tables.get(table.name.casefold())
        if canonical_table is not None:
            aliases[table.alias_or_name.casefold()] = canonical_table.casefold()

    filters: list[tuple[TextFilterTarget, str, exp.Expression]] = []
    for comparison in where.walk():
        if not isinstance(comparison, _FUZZY_COMPARISONS):
            continue
        parts = _text_filter_parts(comparison, aliases, schema_columns)
        if parts is None:
            continue
        (
            table_name,
            column_name,
            value,
            value_side,
            operator,
            wildcard_prefix,
            wildcard_suffix,
            pattern_template,
        ) = parts
        if not value.strip() or len(value) > MAX_FUZZY_VALUE_LENGTH:
            continue
        filters.append(
            (
                TextFilterTarget(
                    index=len(filters),
                    table_name=table_name,
                    column_name=column_name,
                    search_value=value,
                    operator=operator,
                    wildcard_prefix=wildcard_prefix,
                    wildcard_suffix=wildcard_suffix,
                    pattern_template=pattern_template,
                ),
                value_side,
                comparison,
            )
        )
    return expression, filters


def find_text_filter_targets(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
) -> list[TextFilterTarget]:
    _, filters = _filter_targets(sql, schemas)
    return [target for target, _, _ in filters]


def _distance_limit(length: int) -> int:
    if length <= 4:
        return 1
    if length <= 8:
        return 2
    return min(3, max(2, length // 5))


def _levenshtein_distance(first: str, second: str, limit: int) -> int | None:
    if abs(len(first) - len(second)) > limit:
        return None
    previous = list(range(len(second) + 1))
    for row_index, first_char in enumerate(first, start=1):
        current = [row_index]
        for column_index, second_char in enumerate(second, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column_index] + 1,
                    previous[column_index - 1]
                    + (first_char != second_char),
                )
            )
        if min(current) > limit:
            return None
        previous = current
    return previous[-1] if previous[-1] <= limit else None


def _like_pattern_matches(pattern: str, candidate: str) -> bool:
    pattern = pattern.casefold()
    regex = "".join(
        ".*" if character == "%" else "." if character == "_" else re.escape(character)
        for character in pattern
    )
    return re.fullmatch(regex, candidate.casefold(), flags=re.DOTALL) is not None


def _pattern_matches(target: TextFilterTarget, candidate: str) -> bool:
    pattern = (
        target.pattern_template
        if target.pattern_template is not None
        else target.search_value
    )
    return _like_pattern_matches(pattern, candidate)


def _align_boundary_pattern(
    target: TextFilterTarget,
    candidate: str,
    distance_limit: int,
) -> tuple[int, str] | None:
    prefix = target.wildcard_prefix
    suffix = target.wildcard_suffix
    prefix_open = "%" in prefix
    suffix_open = "%" in suffix
    minimum_prefix = prefix.count("_")
    minimum_suffix = suffix.count("_")
    if len(candidate) < minimum_prefix + minimum_suffix:
        return None

    normalized_search = target.search_value.casefold().strip()
    minimum_length = max(1, len(normalized_search) - distance_limit)
    maximum_length = len(normalized_search) + distance_limit
    last_end = len(candidate) - minimum_suffix
    starts = (
        range(minimum_prefix, last_end + 1)
        if prefix_open
        else (len(prefix),)
    )
    best: tuple[int, float, str] | None = None
    for start in starts:
        if suffix_open:
            ends = range(
                start + minimum_length,
                min(len(candidate) - minimum_suffix, start + maximum_length) + 1,
            )
        else:
            end = last_end
            ends = (end,) if minimum_length <= end - start <= maximum_length else ()
        for end in ends:
            segment = candidate[start:end]
            distance = _levenshtein_distance(
                normalized_search, segment.casefold(), distance_limit
            )
            if distance is None:
                continue
            similarity = 1 - distance / max(
                len(normalized_search), len(segment.casefold())
            )
            option = (distance, -similarity, segment)
            if best is None or option < best:
                best = option
    if best is None:
        return None
    return best[0], prefix + best[2] + suffix


def _align_pattern(
    target: TextFilterTarget,
    candidate: str,
    distance_limit: int,
) -> tuple[int, str] | None:
    pattern = (
        target.pattern_template
        if target.pattern_template is not None
        else target.search_value
    )
    if len(candidate) > MAX_FUZZY_VALUE_LENGTH:
        return None

    prefix_end = 0
    while prefix_end < len(pattern) and pattern[prefix_end] in "%_":
        prefix_end += 1
    suffix_start = len(pattern)
    while suffix_start > prefix_end and pattern[suffix_start - 1] in "%_":
        suffix_start -= 1
    has_internal_wildcards = any(
        character in "%_" for character in pattern[prefix_end:suffix_start]
    )
    if not has_internal_wildcards:
        return _align_boundary_pattern(target, candidate, distance_limit)

    row_count = len(pattern) + 1
    column_count = len(candidate) + 1
    distances = [
        [float("inf")] * column_count for _ in range(row_count)
    ]
    previous: list[list[tuple[int, int, str] | None]] = [
        [None] * column_count for _ in range(row_count)
    ]
    distances[0][0] = 0

    def update(
        next_i: int,
        next_j: int,
        distance: int,
        current_i: int,
        current_j: int,
        action: str,
    ) -> None:
        if distance < distances[next_i][next_j]:
            distances[next_i][next_j] = distance
            previous[next_i][next_j] = (current_i, current_j, action)

    for pattern_index, pattern_character in enumerate(pattern):
        for candidate_index in range(column_count):
            current_distance = distances[pattern_index][candidate_index]
            if current_distance > distance_limit:
                continue
            if pattern_character == "%":
                update(
                    pattern_index + 1,
                    candidate_index,
                    int(current_distance),
                    pattern_index,
                    candidate_index,
                    "wildcard",
                )
                if candidate_index < len(candidate):
                    update(
                        pattern_index,
                        candidate_index + 1,
                        int(current_distance),
                        pattern_index,
                        candidate_index,
                        "wildcard_consume",
                    )
            elif pattern_character == "_":
                if candidate_index < len(candidate):
                    update(
                        pattern_index + 1,
                        candidate_index + 1,
                        int(current_distance),
                        pattern_index,
                        candidate_index,
                        "wildcard",
                    )
            else:
                update(
                    pattern_index + 1,
                    candidate_index,
                    int(current_distance) + 1,
                    pattern_index,
                    candidate_index,
                    "delete",
                )
                if candidate_index < len(candidate):
                    update(
                        pattern_index,
                        candidate_index + 1,
                        int(current_distance) + 1,
                        pattern_index,
                        candidate_index,
                        "insert",
                    )
                    update(
                        pattern_index + 1,
                        candidate_index + 1,
                        int(current_distance)
                        + (
                            pattern_character.casefold()
                            != candidate[candidate_index].casefold()
                        ),
                        pattern_index,
                        candidate_index,
                        "literal",
                    )

    distance = distances[-1][-1]
    if distance > distance_limit:
        return None

    actions: list[tuple[str, str]] = []
    current_i = len(pattern)
    current_j = len(candidate)
    while current_i or current_j:
        step = previous[current_i][current_j]
        if step is None:
            return None
        prior_i, prior_j, action = step
        if action in {"literal", "insert"}:
            actions.append((action, candidate[current_j - 1]))
        elif action == "wildcard":
            actions.append((action, pattern[current_i - 1]))
        current_i, current_j = prior_i, prior_j

    corrected_pattern = "".join(
        character for _, character in reversed(actions)
    )
    if target.pattern_template is not None and not _like_pattern_matches(
        corrected_pattern, candidate
    ):
        return None
    return int(distance), corrected_pattern


def replace_text_filter_value(
    sql: str,
    schemas: dict[str, list[dict[str, str]]],
    filter_index: int,
    value: str,
) -> str:
    expression, filters = _filter_targets(sql, schemas)
    if filter_index < 0 or filter_index >= len(filters):
        raise ValueError("The selected text filter is no longer available.")
    if not isinstance(expression, exp.Select):
        raise ValueError("Only SELECT filters can be corrected.")

    target, value_side, comparison = filters[filter_index]
    match = _align_pattern(
        target, value, _distance_limit(len(target.search_value))
    )
    if match is None:
        raise ValueError("The selected value no longer matches this text filter.")

    original_value_expression = comparison.args[value_side]
    while isinstance(original_value_expression, exp.Paren):
        original_value_expression = original_value_expression.this
    new_value: exp.Expression = exp.Literal.string(match[1])
    if isinstance(original_value_expression, exp.Lower):
        new_value = exp.Lower(this=new_value)
    comparison.set(value_side, new_value)
    return expression.sql(dialect="duckdb")


def suggest_similar_values(
    target: TextFilterTarget,
    candidates: list[str],
) -> list[FuzzyMatchSuggestion]:
    normalized_search = target.search_value.casefold().strip()
    if len(normalized_search) < 3 or len(normalized_search) > MAX_FUZZY_VALUE_LENGTH:
        return []

    distance_limit = _distance_limit(len(normalized_search))
    ranked: dict[str, FuzzyMatchSuggestion] = {}
    for candidate in candidates:
        if (
            not candidate.strip()
            or len(candidate) > MAX_FUZZY_VALUE_LENGTH
            or (
                target.operator in {"LIKE", "ILIKE"}
                and ("%" in candidate or "_" in candidate)
            )
            or _pattern_matches(target, candidate)
        ):
            continue
        match = _align_pattern(target, candidate, distance_limit)
        if match is None:
            continue
        distance, corrected_pattern = match
        normalized_segment = "".join(
            character
            for character in corrected_pattern
            if character not in "%_"
        ).casefold()
        pattern = target.pattern_template or target.search_value
        prefix_end = 0
        while prefix_end < len(pattern) and pattern[prefix_end] in "%_":
            prefix_end += 1
        suffix_start = len(pattern)
        while suffix_start > prefix_end and pattern[suffix_start - 1] in "%_":
            suffix_start -= 1
        internal_wildcards = pattern[prefix_end:suffix_start]
        similarity_length = len(normalized_segment) + internal_wildcards.count("_")
        similarity = round(
            100
            * (
                1
                - distance
                / max(len(normalized_search), similarity_length)
            )
        )
        if similarity < 75:
            continue
        suggestion = FuzzyMatchSuggestion(
            filter_index=target.index,
            column_name=target.column_name,
            original_value=target.search_value,
            suggested_value=candidate,
            similarity=similarity,
        )
        normalized_candidate = candidate.casefold()
        previous = ranked.get(normalized_candidate)
        if previous is None or (
            suggestion.similarity,
            suggestion.suggested_value,
        ) > (
            previous.similarity,
            previous.suggested_value,
        ):
            ranked[normalized_candidate] = suggestion

    return sorted(
        ranked.values(),
        key=lambda suggestion: (
            -suggestion.similarity,
            suggestion.suggested_value.casefold(),
            suggestion.suggested_value,
        ),
    )[:MAX_FUZZY_SUGGESTIONS]
