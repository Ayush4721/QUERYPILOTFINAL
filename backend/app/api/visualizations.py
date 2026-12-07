from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException

from app.models.schemas import (
    SavedVisualization,
    SavedVisualizationRequest,
)
from app.services.dataset_manager import (
    DatasetManager,
    VisualizationValidationError,
    get_dataset_manager,
)

router = APIRouter(prefix="/api/visualizations", tags=["visualizations"])


@router.get("", response_model=list[SavedVisualization])
def list_visualizations(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> list[SavedVisualization]:
    return [
        SavedVisualization.model_validate(item)
        for item in manager.saved_visualizations(workspace_id)
    ]


@router.post("", response_model=SavedVisualization, status_code=201)
def create_visualization(
    request: SavedVisualizationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> SavedVisualization:
    try:
        visualization = manager.save_visualization(
            workspace_id,
            request.name,
            request.query_id,
            request.chart_type,
            request.x_axis,
            request.y_axis,
        )
    except VisualizationValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if visualization is None:
        raise HTTPException(status_code=404, detail="Query result not found.")
    return SavedVisualization.model_validate(visualization)


@router.delete("/{visualization_id}", status_code=204)
def remove_visualization(
    visualization_id: str,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> None:
    if not manager.delete_saved_visualization(workspace_id, visualization_id):
        raise HTTPException(status_code=404, detail="Visualization not found.")
