import logging
import tempfile
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, HTTPException, UploadFile

from app.core.config import get_settings
from app.models.schemas import DatasetModel, UploadError, UploadResponse
from app.services.dataset_manager import (
    SUPPORTED_EXTENSIONS,
    DatasetImportError,
    DatasetManager,
    get_dataset_manager,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["datasets"])
CHUNK_SIZE = 64 * 1024


async def _save_upload(upload: UploadFile, max_bytes: int) -> Path:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise DatasetImportError(
            "Unsupported file type. Upload CSV, XLSX, XLS, or Parquet."
        )

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=suffix, delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            total_bytes = 0
            while chunk := await upload.read(CHUNK_SIZE):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise DatasetImportError(
                        f"File exceeds the {max_bytes // (1024 * 1024)} MB upload limit."
                    )
                temporary_file.write(chunk)
        if total_bytes == 0:
            raise DatasetImportError("The uploaded file is empty.")
        return temporary_path
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


@router.post("/api/upload", response_model=UploadResponse, status_code=201)
async def upload_datasets(
    files: Annotated[list[UploadFile], File()],
    workspace_id: Annotated[UUID, Header(alias="X-Workspace-ID")],
    manager: Annotated[DatasetManager, Depends(get_dataset_manager)],
) -> UploadResponse:
    if not files:
        raise HTTPException(status_code=400, detail="Choose at least one file.")

    settings = get_settings()
    if len(files) > settings.max_upload_count:
        for upload in files:
            await upload.close()
        file_label = "file" if settings.max_upload_count == 1 else "files"
        raise HTTPException(
            status_code=413,
            detail=f"Upload no more than {settings.max_upload_count} {file_label} at a time.",
        )

    total_bytes = sum(upload.size or 0 for upload in files)
    max_total_bytes = settings.max_total_upload_mb * 1024 * 1024
    if total_bytes > max_total_bytes:
        for upload in files:
            await upload.close()
        raise HTTPException(
            status_code=413,
            detail=f"Combined uploads exceed the {settings.max_total_upload_mb} MB request limit.",
        )

    max_bytes = settings.max_upload_mb * 1024 * 1024
    datasets: list[DatasetModel] = []
    errors: list[UploadError] = []
    for upload in files:
        temporary_path: Path | None = None
        filename = Path(upload.filename or "upload").name
        try:
            temporary_path = await _save_upload(upload, max_bytes)
            dataset = manager.import_file(
                workspace_id, filename, temporary_path
            )
            datasets.append(DatasetModel.model_validate(dataset))
        except DatasetImportError as error:
            errors.append(UploadError(filename=filename, message=str(error)))
        except Exception as error:
            logger.exception("Unexpected dataset upload failure")
            errors.append(
                UploadError(
                    filename=filename,
                    message="The dataset could not be imported due to a server error.",
                )
            )
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            await upload.close()

    if not datasets:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "No files were imported.",
                "errors": [error.model_dump() for error in errors],
            },
        )
    return UploadResponse(datasets=datasets, errors=errors)
