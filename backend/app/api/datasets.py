import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query
from starlette.background import BackgroundTask
from starlette.responses import FileResponse

from app.models.schemas import (
    DatasetDeletionPreview,
    DeleteAllDatasetsResponse,
    DatasetModel,
    DatasetPreviewResponse,
    DatasetRowRequest,
    DatasetRowUpdateRequest,
    DeleteDatasetResponse,
    MutationConfirmationRequest,
)
from app.services.dataset_manager import (
    DatasetManager,
    DatasetExportLimitError,
    DatasetRowInsertError,
    DatasetRowMutationError,
    MutationConfirmationError,
    get_dataset_manager,
)

router = APIRouter(prefix="/api/datasets", tags=["datasets"])


@router.delete("", response_model=DeleteAllDatasetsResponse)
def delete_all_datasets(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DeleteAllDatasetsResponse:
    return DeleteAllDatasetsResponse(
        deleted_count=manager.delete_all_datasets(workspace_id)
    )


@router.get("", response_model=list[DatasetModel])
def list_datasets(
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> list[DatasetModel]:
    return [
        DatasetModel.model_validate(dataset)
        for dataset in manager.list_datasets(workspace_id)
    ]


@router.get("/{table_name}/preview", response_model=DatasetPreviewResponse)
def preview_dataset(
    table_name: str,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetPreviewResponse:
    preview = manager.preview(workspace_id, table_name, limit, offset)
    if preview is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return DatasetPreviewResponse.model_validate(preview)


@router.post("/{table_name}/rows", response_model=DatasetModel, status_code=201)
def insert_dataset_row(
    table_name: str,
    request: DatasetRowRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetModel:
    try:
        dataset = manager.insert_row(workspace_id, table_name, request.values)
    except DatasetRowInsertError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return DatasetModel.model_validate(dataset)


@router.patch(
    "/{table_name}/rows/{row_id}", response_model=DatasetModel
)
def update_dataset_row(
    table_name: str,
    row_id: Annotated[int, Path(ge=0)],
    request: DatasetRowUpdateRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetModel:
    try:
        dataset = manager.update_row(
            workspace_id, table_name, row_id, request.values
        )
    except DatasetRowMutationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset or row not found.")
    return DatasetModel.model_validate(dataset)


@router.delete(
    "/{table_name}/rows/{row_id}", response_model=DatasetModel
)
def delete_dataset_row(
    table_name: str,
    row_id: Annotated[int, Path(ge=0)],
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetModel:
    try:
        dataset = manager.delete_row(workspace_id, table_name, row_id)
    except DatasetRowMutationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset or row not found.")
    return DatasetModel.model_validate(dataset)


@router.get("/{table_name}/download")
def download_dataset(
    table_name: str,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
    export_format: Annotated[str, Query(alias="format", pattern="^(csv|xlsx)$")],
):
    dataset = manager.get_dataset(workspace_id, table_name)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")

    extension = "xlsx" if export_format == "xlsx" else "csv"
    safe_name = re.sub(
        r"[^A-Za-z0-9._-]+", "_", table_name
    ).strip("._-")
    filename = f"{safe_name or 'dataset'}-updated.{extension}"
    if export_format == "csv":
        media_type = "text/csv; charset=utf-8"
        export = manager.export_dataset_csv
    else:
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        export = manager.export_dataset_xlsx
    try:
        temporary_path = export(workspace_id, table_name)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Dataset not found.") from error
    except DatasetExportLimitError as error:
        raise HTTPException(status_code=413, detail=str(error)) from error

    return FileResponse(
        temporary_path,
        media_type=media_type,
        filename=filename,
        background=BackgroundTask(temporary_path.unlink, missing_ok=True),
    )


@router.get("/{table_name}", response_model=DatasetModel)
def get_dataset(
    table_name: str,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetModel:
    dataset = manager.get_dataset(workspace_id, table_name)
    if dataset is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return DatasetModel.model_validate(dataset)


@router.delete("/{table_name}", response_model=DeleteDatasetResponse)
def delete_dataset(
    table_name: str,
    request: MutationConfirmationRequest,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DeleteDatasetResponse:
    try:
        deleted = manager.execute_confirmed_dataset_deletion(
            workspace_id, table_name, request.confirmation_token
        )
    except MutationConfirmationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if not deleted:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return DeleteDatasetResponse(table_name=table_name, deleted=True)


@router.post(
    "/{table_name}/delete-preview", response_model=DatasetDeletionPreview
)
def preview_dataset_deletion(
    table_name: str,
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> DatasetDeletionPreview:
    preview = manager.preview_dataset_deletion(workspace_id, table_name)
    if preview is None:
        raise HTTPException(status_code=404, detail="Dataset not found.")
    return DatasetDeletionPreview.model_validate(preview)
