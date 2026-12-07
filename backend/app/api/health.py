from pathlib import Path
from tempfile import TemporaryFile

from fastapi import APIRouter, HTTPException

from app.core.config import get_settings
from app.models.schemas import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    settings = get_settings()
    return HealthResponse(
        status="ok",
        app=settings.app_name,
        environment=settings.app_env,
    )


@router.get("/ready")
def readiness() -> dict[str, str]:
    settings = get_settings()
    try:
        storage_root = Path(settings.database_root).resolve()
        storage_root.mkdir(parents=True, exist_ok=True)
        with TemporaryFile(dir=storage_root):
            pass
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Workspace storage is unavailable.") from exc
    return {"status": "ready"}
