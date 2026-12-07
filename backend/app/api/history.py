from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from app.models.schemas import QueryHistoryResponse
from app.services.dataset_manager import DatasetManager, get_dataset_manager

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("", response_model=QueryHistoryResponse)
def list_query_history(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> QueryHistoryResponse:
    return QueryHistoryResponse.model_validate(
        manager.query_history(workspace_id, limit)
    )
