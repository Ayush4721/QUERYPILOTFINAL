from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.api.dashboard import router as dashboard_router
from app.api.datasets import router as datasets_router
from app.api.health import router as health_router
from app.api.history import router as history_router
from app.api.query import router as query_router
from app.api.schema import router as schema_router
from app.api.upload import router as upload_router
from app.api.visualizations import router as visualizations_router
from app.core.config import get_settings


@asynccontextmanager
async def lifespan(application: FastAPI):
    settings = get_settings()
    application.state.settings = settings
    yield


settings = get_settings()
is_production = settings.app_env == "production"
app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="AI-powered database analytics for uploaded datasets.",
    docs_url=None if is_production else "/docs",
    redoc_url=None if is_production else "/redoc",
    openapi_url=None if is_production else "/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-Workspace-ID"],
)


@app.middleware("http")
async def add_security_headers(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


app.include_router(health_router)
app.include_router(dashboard_router)
app.include_router(history_router)
app.include_router(datasets_router)
app.include_router(upload_router)
app.include_router(schema_router)
app.include_router(query_router)
app.include_router(visualizations_router)
