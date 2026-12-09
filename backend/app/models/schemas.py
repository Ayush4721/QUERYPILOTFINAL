from typing import Any, Literal
from uuid import UUID
from pydantic import BaseModel, Field, field_validator


class DatasetColumn(BaseModel):
    name: str
    type: str


class DatasetModel(BaseModel):
    table_name: str
    source_name: str
    file_format: str
    row_count: int
    column_count: int
    columns: list[DatasetColumn]
    uploaded_at: str
    source_tables: list[str] = Field(default_factory=list)


class UploadError(BaseModel):
    filename: str
    message: str


class UploadResponse(BaseModel):
    datasets: list[DatasetModel]
    errors: list[UploadError] = Field(default_factory=list)


class DatasetPreviewResponse(DatasetModel):
    rows: list[dict[str, Any]]
    row_ids: list[int] | None = None
    limit: int
    offset: int


class DatasetRowRequest(BaseModel):
    values: dict[str, Any]


class DatasetRowUpdateRequest(BaseModel):
    values: dict[str, Any]


class DeleteDatasetResponse(BaseModel):
    table_name: str
    deleted: bool


class DeleteAllDatasetsResponse(BaseModel):
    deleted_count: int


class ClearQueryHistoryResponse(BaseModel):
    deleted_queries: int
    deleted_visualizations: int


class DatasetDeletionPreview(BaseModel):
    confirmation_token: str
    dataset: DatasetModel
    rows: list[dict[str, Any]]


class QueryMaterializationRequest(BaseModel):
    query_id: UUID
    name: str = Field(default="joined_data", min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Dataset name must not be blank.")
        return name


class DatasetMaterializationPreview(BaseModel):
    confirmation_token: str
    dataset: DatasetModel
    rows: list[dict[str, Any]]


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    active_table: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("question")
    @classmethod
    def question_must_not_be_blank(cls, value: str) -> str:
        question = value.strip()
        if not question:
            raise ValueError("Question must not be blank.")
        return question


class JoinRelationship(BaseModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    join_type: Literal["inner", "left", "right", "full_outer"]
    explanation: str


class FuzzyMatchSuggestion(BaseModel):
    filter_index: int
    column_name: str
    original_value: str
    suggested_value: str
    similarity: int


class FuzzyMatchConfirmationRequest(BaseModel):
    query_id: UUID
    filter_index: int = Field(ge=0)
    selected_value: str = Field(min_length=1, max_length=64)


class QueryResponse(BaseModel):
    query_id: str = ""
    question: str
    operation_type: Literal[
        "select",
        "insert",
        "update",
        "delete",
        "create_table",
        "drop_table",
        "clarification",
    ]
    status: Literal[
        "executed",
        "preview_required",
        "needs_clarification",
        "suggestions_required",
        "rejected",
        "error",
    ]
    sql: str = ""
    explanation: str
    clarification_question: str = ""
    error: str = ""
    relationships: list[JoinRelationship] = Field(default_factory=list)
    suggestions: list[FuzzyMatchSuggestion] = Field(default_factory=list)
    confirmation_token: str = ""
    requires_confirmation: bool = False
    large_mutation: bool = False
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    has_more: bool = False
    execution_time_ms: float = 0
    affected_table: str = ""


class QueryHistoryEntry(BaseModel):
    query_id: str
    question: str
    operation_type: Literal[
        "select",
        "insert",
        "update",
        "delete",
        "create_table",
        "drop_table",
        "clarification",
    ]
    status: Literal[
        "executed",
        "preview_required",
        "needs_clarification",
        "suggestions_required",
        "rejected",
        "error",
    ]
    sql: str
    explanation: str
    error: str
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    has_more: bool
    execution_time_ms: float
    created_at: str


class QueryHistoryResponse(BaseModel):
    items: list[QueryHistoryEntry]
    total: int


class QueryHistorySummary(BaseModel):
    query_id: str
    question: str
    operation_type: Literal[
        "select",
        "insert",
        "update",
        "delete",
        "create_table",
        "drop_table",
        "clarification",
    ]
    status: Literal[
        "executed",
        "preview_required",
        "needs_clarification",
        "suggestions_required",
        "rejected",
        "error",
    ]
    created_at: str


class SavedVisualizationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    query_id: str = Field(min_length=36, max_length=36)
    chart_type: Literal["bar", "line", "area", "pie"]
    x_axis: str = Field(min_length=1, max_length=256)
    y_axis: str = Field(min_length=1, max_length=256)

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Visualization name must not be blank.")
        return name


class SavedVisualization(BaseModel):
    visualization_id: str
    name: str
    query_id: str
    chart_type: Literal["bar", "line", "area", "pie"]
    x_axis: str
    y_axis: str
    question: str
    sql: str
    columns: list[str]
    rows: list[dict[str, Any]]
    created_at: str


class MutationConfirmationRequest(BaseModel):
    confirmation_token: str = Field(min_length=32, max_length=128)


class HealthResponse(BaseModel):
    status: str
    app: str
    environment: str


class DashboardResponse(BaseModel):
    total_datasets: int = 0
    total_rows: int = 0
    available_tables: int = 0
    recent_queries: list[QueryHistorySummary] = Field(default_factory=list)
    query_stats: dict[str, int] = Field(default_factory=lambda: {"successful": 0, "failed": 0})
