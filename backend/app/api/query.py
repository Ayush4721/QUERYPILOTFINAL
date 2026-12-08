import logging
import re
import time
from collections import defaultdict
from typing import Annotated, Any
from uuid import UUID, uuid4

import duckdb
from fastapi import APIRouter, Depends, Header, HTTPException

from app.core.config import get_settings
from app.models.schemas import (
    DatasetMaterializationPreview,
    DatasetModel,
    FuzzyMatchConfirmationRequest,
    FuzzyMatchSuggestion,
    MutationConfirmationRequest,
    QueryMaterializationRequest,
    QueryRequest,
    QueryResponse,
)
from app.services.dataset_manager import (
    DatasetManager,
    MutationConfirmationError,
    MutationPreviewTooLarge,
    QueryTimeoutError,
    get_dataset_manager,
)
from app.services.gemini_service import (
    GeminiConfigurationError,
    GeminiService,
    GeminiServiceError,
    get_gemini_service,
)
from app.services.fuzzy_matcher import (
    TextFilterTarget,
    find_text_filter_targets,
    replace_text_filter_value,
    suggest_similar_values,
)
from app.services.schema_inspector import SchemaInspector
from app.services.sql_validator import (
    JoinAmbiguityError,
    SQLValidationError,
    validate_declared_relationships,
    validate_query_sql, 
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["query"])
MAX_FUZZY_SUGGESTIONS = 5


def _explicit_dataset_targets(
    question: str, schemas: list[dict[str, object]]
) -> list[dict[str, object]]:
    matches: list[dict[str, object]] = []
    for schema in schemas:
        table_name = str(schema["table_name"])
        source_name = str(schema.get("source_name", ""))
        names = {table_name, source_name}
        source_stem = source_name.rsplit(".", 1)[0]
        if source_stem:
            names.add(source_stem)
        if any(
            re.search(
                rf"(?<![\w]){re.escape(name)}(?![\w])",
                question,
                flags=re.IGNORECASE,
            )
            for name in names
            if name
        ):
            matches.append(schema)
    return matches


def _explicit_delete_all_request(question: str) -> bool:
    return re.search(
        r"\b(?:delete|remove)\s+(?:all|every)(?:\s+of\s+the)?\s+"
        r"(?:the\s+)?(?:rows?|records?)\b",
        question,
        flags=re.IGNORECASE,
    ) is not None


def _dataset_labels(schemas: list[dict[str, object]]) -> str:
    labels = [
        f"{schema.get('source_name', schema['table_name'])} "
        f"(table {schema['table_name']})"
        for schema in schemas
    ]
    return ", ".join(labels)


def _ambiguous_column_datasets(
    message: str, schemas: list[dict[str, object]]
) -> tuple[str, list[dict[str, object]]]:
    match = re.search(r"Column '([^']+)' is ambiguous", message)
    if match is None:
        return "", []
    column_name = match.group(1).casefold()
    candidates = []
    for schema in schemas:
        columns = schema.get("columns")
        if isinstance(columns, list) and any(
            isinstance(column, dict)
            and str(column.get("name", "")).casefold() == column_name
            for column in columns
        ):
            candidates.append(schema)
    return match.group(1), candidates


def _fuzzy_suggestions_for_targets(
    manager: DatasetManager,
    workspace_id: UUID,
    targets: list[TextFilterTarget],
    candidate_limit: int,
    deadline: float,
) -> list[FuzzyMatchSuggestion]:
    candidates_by_column: dict[tuple[str, str], list[str]] = {}
    suggestions: list[FuzzyMatchSuggestion] = []
    for target in targets:
        column_key = (target.table_name.casefold(), target.column_name.casefold())
        candidates = candidates_by_column.get(column_key)
        if candidates is None:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise QueryTimeoutError
            candidates = manager.distinct_text_values(
                workspace_id,
                target.table_name,
                target.column_name,
                candidate_limit,
                remaining,
            )
            candidates_by_column[column_key] = candidates
        suggestions.extend(suggest_similar_values(target, candidates))
    return sorted(
        suggestions,
        key=lambda suggestion: (
            -suggestion.similarity,
            suggestion.filter_index,
            suggestion.suggested_value.casefold(),
        ),
    )[:MAX_FUZZY_SUGGESTIONS]


def _validate_join_profiles(
    manager: DatasetManager,
    workspace_id: UUID,
    relationships: list[Any],
    deadline: float,
) -> None:
    relationships_by_join = defaultdict(list)
    for relationship in relationships:
        relationships_by_join[relationship.join_index].append(relationship)

    for join_relationships in relationships_by_join.values():
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise QueryTimeoutError
        first = join_relationships[0]
        profile = manager.profile_join(
            workspace_id,
            first.left_table,
            [relationship.left_column for relationship in join_relationships],
            first.right_table,
            [relationship.right_column for relationship in join_relationships],
            remaining,
        )
        if profile["overlap_count"] == 0:
            raise JoinAmbiguityError(
                f"No values overlap between {first.left_table} and "
                f"{first.right_table} for the generated join key. "
                "Which columns define the intended relationship?"
            )
        left_has_duplicates = (
            profile["left_non_null"] > profile["left_distinct"]
        )
        right_has_duplicates = (
            profile["right_non_null"] > profile["right_distinct"]
        )
        if left_has_duplicates and right_has_duplicates:
            raise JoinAmbiguityError(
                f"Both join keys for {first.left_table} and {first.right_table} "
                "contain repeated values. This may multiply rows. Specify a "
                "bridge table or a more precise relationship."
            )


@router.post("/api/query", response_model=QueryResponse)
async def generate_and_run_query(
    request: QueryRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
    gemini: Annotated[GeminiService, Depends(get_gemini_service)],
) -> QueryResponse:
    schemas = SchemaInspector(manager).inspect(workspace_id)
    if not schemas:
        raise HTTPException(
            status_code=409,
            detail="Upload a dataset before asking a question.",
        )

    schema_by_table = {
        str(schema["table_name"]).casefold(): schema for schema in schemas
    }
    active_table: str | None = None
    if request.active_table is not None:
        active_schema = schema_by_table.get(request.active_table.casefold())
        if active_schema is None:
            raise HTTPException(
                status_code=409,
                detail="The selected dataset is no longer available. Select a current dataset.",
            )
        active_table = str(active_schema["table_name"])

    try:
        generated = await gemini.generate_query(
            request.question, schemas, active_table
        )
    except GeminiConfigurationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except GeminiServiceError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error

    query_id = str(uuid4())

    def history_response(**fields: Any) -> QueryResponse:
        response = QueryResponse(
            query_id=query_id, question=request.question, **fields
        )
        manager.record_query_history(workspace_id, response)
        return response

    if generated.operation_type == "clarification":
        return history_response(
            operation_type="clarification",
            status="needs_clarification",
            explanation=generated.explanation,
            clarification_question=generated.clarification_question,
        )

    schema_map = {
        str(schema["table_name"]): schema["columns"] for schema in schemas
    }
    settings = get_settings()
    validation_started_at = time.perf_counter()
    query_deadline = time.monotonic() + settings.query_timeout_seconds
    try:
        physical_table_names = manager.physical_table_names(workspace_id)
        validated = validate_query_sql(
            generated.sql,
            schema_map,
            max_select_limit=settings.query_result_limit,
            allow_unconditional_delete=_explicit_delete_all_request(
                request.question
            ),
            physical_table_names=physical_table_names,
        )
        if validated.operation_type != generated.operation_type:
            raise SQLValidationError(
                "The declared operation type does not match the generated SQL."
            )
        if validated.operation_type == "select":
            validate_declared_relationships(
                validated.relationships, generated.relationships
            )
        _validate_join_profiles(
            manager, workspace_id, validated.relationships, query_deadline
        )
    except JoinAmbiguityError as error:
        return history_response(
            operation_type="clarification",
            status="needs_clarification",
            sql=generated.sql,
            explanation=generated.explanation,
            clarification_question=str(error),
            relationships=generated.relationships,
        )
    except SQLValidationError as error:
        if generated.operation_type == "select":
            column_name, candidates = _ambiguous_column_datasets(
                str(error), schemas
            )
            if len(candidates) > 1:
                return history_response(
                    operation_type="clarification",
                    status="needs_clarification",
                    sql=generated.sql,
                    explanation=generated.explanation,
                    clarification_question=(
                        f"Column '{column_name}' appears in multiple datasets: "
                        f"{_dataset_labels(candidates)}. Which dataset should I use?"
                    ),
                    relationships=generated.relationships,
                )
        return history_response(
            operation_type=generated.operation_type,
            status="rejected",
            sql=generated.sql,
            explanation=generated.explanation,
            error=f"Generated SQL was rejected: {error}",
            relationships=generated.relationships,
        )
    except QueryTimeoutError:
        return history_response(
            operation_type=generated.operation_type,
            status="error",
            sql=generated.sql,
            explanation=generated.explanation,
            error="Checking join relationships exceeded the query time limit.",
            execution_time_ms=round(
                (time.perf_counter() - validation_started_at) * 1000, 2
            ),
        )
    except (duckdb.Error, FileNotFoundError):
        logger.warning("Join relationship validation failed", exc_info=True)
        return history_response(
            operation_type=generated.operation_type,
            status="error",
            sql=generated.sql,
            explanation=generated.explanation,
            error="Could not safely validate the proposed join relationships.",
            execution_time_ms=round(
                (time.perf_counter() - validation_started_at) * 1000, 2
            ),
        )

    if validated.operation_type != "select":
        if validated.operation_type in {
            "insert",
            "update",
            "delete",
            "drop_table",
        }:
            if validated.operation_type == "drop_table" and (
                re.search(r"\b(drop|delete|remove)\b", request.question, re.IGNORECASE)
                is None
                or re.search(r"\b(table|dataset)\b", request.question, re.IGNORECASE)
                is None
            ):
                return history_response(
                    operation_type="drop_table",
                    status="rejected",
                    sql=validated.sql,
                    explanation=generated.explanation,
                    error=(
                        "DROP TABLE requires an explicit request to delete or remove "
                        "a table or dataset."
                    ),
                    relationships=generated.relationships,
                )
            explicit_targets = _explicit_dataset_targets(
                request.question, schemas
            )
            if len(explicit_targets) > 1:
                return history_response(
                    operation_type="clarification",
                    status="needs_clarification",
                    explanation="The write request mentions more than one dataset.",
                    clarification_question=(
                        "Which dataset should I modify? "
                        f"Please choose one: {_dataset_labels(explicit_targets)}."
                    ),
                )

            expected_table = (
                str(explicit_targets[0]["table_name"])
                if explicit_targets
                else active_table
            )
            if expected_table is None and len(schemas) == 1:
                expected_table = str(schemas[0]["table_name"])
            if expected_table is None:
                return history_response(
                    operation_type="clarification",
                    status="needs_clarification",
                    explanation="A write operation requires one source dataset.",
                    clarification_question=(
                        "Which dataset should I modify? "
                        f"Please choose one: {_dataset_labels(schemas)}."
                    ),
                )
            if validated.target_table.casefold() != expected_table.casefold():
                expected_schema = schema_by_table[expected_table.casefold()]
                return history_response(
                    operation_type=generated.operation_type,
                    status="rejected",
                    sql=validated.sql,
                    explanation=generated.explanation,
                    error=(
                        f"The generated write targets {validated.target_table}, but "
                        f"the request context selects "
                        f"{expected_schema.get('source_name', expected_table)}. "
                        "No changes were made."
                    ),
                    relationships=generated.relationships,
                )
            target_schema = schema_by_table[validated.target_table.casefold()]
            if validated.operation_type == "drop_table" and str(
                target_schema.get("file_format", "")
            ).upper() not in {"CSV", "XLSX", "XLS", "PARQUET"}:
                return history_response(
                    operation_type="drop_table",
                    status="rejected",
                    sql=validated.sql,
                    explanation=generated.explanation,
                    error="Only uploaded source datasets can be dropped.",
                    relationships=generated.relationships,
                )
        remaining = int(query_deadline - time.monotonic())
        if remaining <= 0:
            return history_response(
                operation_type=generated.operation_type,
                status="error",
                sql=validated.sql,
                explanation=generated.explanation,
                error="Query exceeded the configured time limit.",
                execution_time_ms=round(
                    (time.perf_counter() - validation_started_at) * 1000, 2
                ),
            )
        started_at = time.perf_counter()
        try:
            preview = manager.preview_mutation(
                workspace_id,
                query_id,
                validated.sql,
                validated.operation_type,
                validated.target_table,
                validated.preview_sql,
                settings.query_result_limit,
                remaining,
            )
        except MutationPreviewTooLarge as error:
            return history_response(
                operation_type=generated.operation_type,
                status="rejected",
                sql=validated.sql,
                explanation=generated.explanation,
                error=str(error),
                execution_time_ms=round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
            )
        except QueryTimeoutError:
            return history_response(
                operation_type=generated.operation_type,
                status="error",
                sql=validated.sql,
                explanation=generated.explanation,
                error=(
                    f"Preview exceeded the {settings.query_timeout_seconds}-second "
                    "time limit."
                ),
                execution_time_ms=round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
            )
        except (duckdb.Error, FileNotFoundError):
            logger.warning(
                "Mutation preview failed against the workspace database",
                exc_info=True,
            )
            return history_response(
                operation_type=generated.operation_type,
                status="error",
                sql=validated.sql,
                explanation=generated.explanation,
                error=(
                    "The generated operation could not be previewed against this "
                    "workspace's datasets."
                ),
                execution_time_ms=round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
            )
        return history_response(
            operation_type=generated.operation_type,
            status="preview_required",
            sql=validated.sql,
            explanation=generated.explanation,
            requires_confirmation=True,
            large_mutation=(
                validated.operation_type in {"update", "delete"}
                and preview["row_count"]
                >= settings.large_mutation_confirmation_threshold
            ),
            affected_table=validated.target_table,
            **preview,
            execution_time_ms=round(
                (time.perf_counter() - started_at) * 1000, 2
            ),
        )

    remaining = int(query_deadline - time.monotonic())
    if remaining <= 0:
        return history_response(
            operation_type="select",
            status="error",
            sql=validated.sql,
            explanation=generated.explanation,
            error="Query exceeded the configured time limit.",
            execution_time_ms=round(
                (time.perf_counter() - validation_started_at) * 1000, 2
            ),
        )

    started_at = time.perf_counter()
    try:
        results = manager.execute_select(
            workspace_id,
            validated.execution_sql or validated.sql,
            settings.query_result_limit,
            remaining,
        )
    except QueryTimeoutError:
        return history_response(
            operation_type="select",
            status="error",
            sql=validated.sql,
            explanation=generated.explanation,
            error=f"Query exceeded the {settings.query_timeout_seconds}-second time limit.",
            execution_time_ms=round((time.perf_counter() - started_at) * 1000, 2),
        )
    except (duckdb.Error, FileNotFoundError):
        logger.warning("Read query failed against the workspace database", exc_info=True)
        return history_response(
            operation_type="select",
            status="error",
            sql=validated.sql,
            explanation=generated.explanation,
            error="The generated query could not run against this workspace's datasets.",
            execution_time_ms=round((time.perf_counter() - started_at) * 1000, 2),
        )

    suggestions: list[FuzzyMatchSuggestion] = []
    if results["row_count"] == 0:
        try:
            targets = find_text_filter_targets(validated.sql, schema_map)
            if targets:
                suggestions = _fuzzy_suggestions_for_targets(
                    manager,
                    workspace_id,
                    targets,
                    settings.fuzzy_candidate_limit,
                    query_deadline,
                )
        except QueryTimeoutError:
            return history_response(
                operation_type="select",
                status="error",
                sql=validated.sql,
                explanation=generated.explanation,
                error="The query returned no rows, but fuzzy suggestions exceeded the query time limit.",
                **results,
                execution_time_ms=round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
            )
        except (duckdb.Error, FileNotFoundError):
            logger.warning(
                "Fuzzy suggestion lookup failed against the workspace database",
                exc_info=True,
            )
            return history_response(
                operation_type="select",
                status="error",
                sql=validated.sql,
                explanation=generated.explanation,
                error="The query returned no rows, but similar-value suggestions could not be calculated.",
                **results,
                execution_time_ms=round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
            )

    return history_response(
        operation_type="select",
        status="suggestions_required" if suggestions else "executed",
        sql=validated.sql,
        explanation=generated.explanation,
        relationships=generated.relationships,
        suggestions=suggestions,
        **results,
        execution_time_ms=round((time.perf_counter() - started_at) * 1000, 2),
    )


@router.post("/api/query/fuzzy-confirm", response_model=QueryResponse)
def confirm_fuzzy_match(
    request: FuzzyMatchConfirmationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> QueryResponse:
    history = manager.query_for_materialization(workspace_id, str(request.query_id))
    if history is None:
        raise HTTPException(status_code=404, detail="The query was not found.")
    if (
        history["operation_type"] != "select"
        or history["status"] != "suggestions_required"
    ):
        raise HTTPException(
            status_code=409,
            detail="This query is no longer awaiting a fuzzy-match selection.",
        )

    schemas = SchemaInspector(manager).inspect(workspace_id)
    schema_map = {
        str(schema["table_name"]): schema["columns"] for schema in schemas
    }
    settings = get_settings()
    deadline = time.monotonic() + settings.query_timeout_seconds
    try:
        physical_table_names = manager.physical_table_names(workspace_id)
        original = validate_query_sql(
            history["sql"],
            schema_map,
            max_select_limit=settings.query_result_limit,
            physical_table_names=physical_table_names,
        )
        if original.operation_type != "select":
            raise SQLValidationError("Only SELECT queries can use fuzzy matching.")
        targets = find_text_filter_targets(original.sql, schema_map)
        if request.filter_index >= len(targets):
            raise ValueError("The selected text filter is no longer available.")
        target = targets[request.filter_index]
        suggestions = _fuzzy_suggestions_for_targets(
            manager,
            workspace_id,
            [target],
            settings.fuzzy_candidate_limit,
            deadline,
        )
        if not any(
            suggestion.suggested_value == request.selected_value
            for suggestion in suggestions
        ):
            raise ValueError("Select one of the currently suggested values.")
        corrected_sql = replace_text_filter_value(
            original.sql,
            schema_map,
            request.filter_index,
            request.selected_value,
        )
        corrected = validate_query_sql(
            corrected_sql,
            schema_map,
            max_select_limit=settings.query_result_limit,
            physical_table_names=physical_table_names,
        )
        if corrected.operation_type != "select":
            raise SQLValidationError("Only SELECT queries can use fuzzy matching.")
        _validate_join_profiles(
            manager, workspace_id, corrected.relationships, deadline
        )
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise QueryTimeoutError
        results = manager.execute_select(
            workspace_id,
            corrected.execution_sql or corrected.sql,
            settings.query_result_limit,
            remaining,
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except QueryTimeoutError as error:
        raise HTTPException(
            status_code=504,
            detail="The corrected query exceeded the configured time limit.",
        ) from error
    except (duckdb.Error, FileNotFoundError) as error:
        logger.warning(
            "Confirmed fuzzy query failed against the workspace database",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="The confirmed corrected query could not run.",
        ) from error

    response = QueryResponse(
        query_id=str(uuid4()),
        question=history["question"],
        operation_type="select",
        status="executed",
        sql=corrected.sql,
        explanation="Executed the query with the selected exact text value.",
        relationships=[
            {
                "left_table": relationship.left_table,
                "left_column": relationship.left_column,
                "right_table": relationship.right_table,
                "right_column": relationship.right_column,
                "join_type": relationship.join_type,
                "explanation": "Validated relationship from the original query.",
            }
            for relationship in corrected.relationships
        ],
        **results,
    )
    manager.record_query_history(workspace_id, response)
    return response


@router.post("/api/query/confirm", response_model=QueryResponse)
def confirm_query_mutation(
    request: MutationConfirmationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> QueryResponse:
    settings = get_settings()
    try:
        result = manager.execute_confirmed_mutation(
            workspace_id,
            request.confirmation_token,
            settings.query_result_limit,
            settings.query_timeout_seconds,
        )
    except MutationConfirmationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except MutationPreviewTooLarge as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except QueryTimeoutError as error:
        raise HTTPException(
            status_code=504,
            detail="Confirmed operation exceeded the configured time limit.",
        ) from error
    except (duckdb.Error, FileNotFoundError) as error:
        logger.warning(
            "Confirmed mutation failed against the workspace database",
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="The confirmed operation could not be completed.",
        ) from error
    return QueryResponse(
        query_id=result["query_id"],
        question=result["question"],
        operation_type=result["operation_type"],
        status="executed",
        sql=result["sql"],
        explanation="The confirmed operation was applied.",
        affected_table=result["table_name"],
        columns=result["columns"],
        rows=result["rows"],
        row_count=result["row_count"],
        has_more=result["has_more"],
    )


@router.post(
    "/api/query/materialize-preview",
    response_model=DatasetMaterializationPreview,
)
def preview_query_materialization(
    request: QueryMaterializationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetMaterializationPreview:
    query_id = str(request.query_id)
    history = manager.query_for_materialization(workspace_id, query_id)
    if history is None:
        raise HTTPException(
            status_code=404, detail="The query was not found in this workspace."
        )
    if history["operation_type"] != "select" or history["status"] != "executed":
        raise HTTPException(
            status_code=409,
            detail="Only a successful SELECT result can be materialized.",
        )

    schemas = SchemaInspector(manager).inspect(workspace_id)
    settings = get_settings()
    schema_map = {
        str(schema["table_name"]): schema["columns"] for schema in schemas
    }
    try:
        physical_table_names = manager.physical_table_names(workspace_id)
        validated = validate_query_sql(
            history["sql"],
            schema_map,
            physical_table_names=physical_table_names,
        )
    except SQLValidationError as error:
        raise HTTPException(
            status_code=409,
            detail=f"The saved query is no longer valid: {error}",
        ) from error
    if validated.operation_type != "select" or not validated.relationships:
        raise HTTPException(
            status_code=409,
            detail="Only SELECT results that join datasets can be materialized.",
        )
    schema_by_table = {
        str(schema["table_name"]).casefold(): schema for schema in schemas
    }
    joined_table_names = dict.fromkeys(
        table_name
        for relationship in validated.relationships
        for table_name in (relationship.left_table, relationship.right_table)
    )
    source_tables: list[str] = []
    for table_name in joined_table_names:
        schema = schema_by_table.get(table_name.casefold())
        if schema is None:
            continue
        table_sources = schema.get("source_tables")
        if not isinstance(table_sources, list) or not table_sources:
            table_sources = [table_name]
        for source_table in table_sources:
            source_table_name = str(source_table)
            if source_table_name not in source_tables:
                source_tables.append(source_table_name)
    deadline = time.monotonic() + settings.query_timeout_seconds
    try:
        _validate_join_profiles(
            manager, workspace_id, validated.relationships, deadline
        )
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            raise QueryTimeoutError
        result = manager.preview_query_materialization(
            workspace_id,
            query_id,
            history["sql"],
            validated.materialization_sql,
            source_tables,
            request.name,
            min(settings.query_result_limit, 20),
            remaining,
        )
    except JoinAmbiguityError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except QueryTimeoutError as error:
        raise HTTPException(
            status_code=504,
            detail="Joined-result preview exceeded the configured time limit.",
        ) from error
    except MutationConfirmationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (duckdb.Error, FileNotFoundError) as error:
        logger.warning("Joined-result preview failed", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="The joined result could not be previewed for materialization.",
        ) from error
    return DatasetMaterializationPreview(**result)


@router.post("/api/query/materialize-confirm", response_model=DatasetModel)
def confirm_query_materialization(
    request: MutationConfirmationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetModel:
    settings = get_settings()
    try:
        return manager.execute_confirmed_materialization(
            workspace_id,
            request.confirmation_token,
            settings.query_timeout_seconds,
        )
    except MutationConfirmationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except QueryTimeoutError as error:
        raise HTTPException(
            status_code=504,
            detail="Materializing the joined result exceeded the configured time limit.",
        ) from error
    except (duckdb.Error, FileNotFoundError) as error:
        logger.warning("Joined-result materialization failed", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="The joined result could not be materialized.",
        ) from error
