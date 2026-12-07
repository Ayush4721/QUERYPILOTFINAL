from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header

from app.models.schemas import DatasetModel
from app.services.dataset_manager import DatasetManager, get_dataset_manager
from app.services.schema_inspector import SchemaInspector

router = APIRouter(tags=["schema"])


@router.get("/api/schema", response_model=list[DatasetModel])
def inspect_workspace_schema(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> list[DatasetModel]:
    tables = SchemaInspector(manager).inspect(workspace_id)
    return [DatasetModel.model_validate(table) for table in tables]
