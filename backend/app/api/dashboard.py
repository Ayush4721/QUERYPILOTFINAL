from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header

from app.models.schemas import DashboardResponse
from app.services.dataset_manager import DatasetManager, get_dataset_manager

router = APIRouter(tags=["dashboard"])


@router.get("/api/dashboard", response_model=DashboardResponse)
def get_dashboard(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DashboardResponse:
    datasets = manager.list_datasets(workspace_id)
    return DashboardResponse(
        total_datasets=len(datasets),
        total_rows=sum(dataset["row_count"] for dataset in datasets),
        available_tables=len(datasets),
        recent_queries=manager.recent_query_summaries(workspace_id),
        query_stats=manager.query_stats(workspace_id),
    )
