from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "QueryPilot AI"
    app_env: str = "development"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    database_root: str = "./storage/workspaces"
    allowed_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    max_upload_mb: int = Field(default=100, gt=0, le=1024)
    max_upload_count: int = Field(default=10, gt=0, le=50)
    max_total_upload_mb: int = Field(default=100, gt=0, le=1024)
    query_timeout_seconds: int = Field(default=30, gt=0, le=300)
    query_result_limit: int = Field(default=500, gt=0, le=10000)
    query_memory_limit_mb: int = Field(default=1024, gt=0, le=1048576)
    query_threads: int = Field(default=2, gt=0, le=64)
    fuzzy_candidate_limit: int = Field(default=2000, gt=0, le=5000)
    large_mutation_confirmation_threshold: int = Field(default=1000, gt=0)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("app_env")
    @classmethod
    def validate_app_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"development", "test", "production"}:
            raise ValueError("APP_ENV must be development, test, or production.")
        return normalized

    @field_validator("allowed_origins")
    @classmethod
    def validate_allowed_origins(cls, value: str) -> str:
        origins = [origin.strip().rstrip("/") for origin in value.split(",") if origin.strip()]
        for origin in origins:
            parsed = urlsplit(origin)
            if (
                origin == "*"
                or parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username
                or parsed.password
            ):
                raise ValueError(
                    "ALLOWED_ORIGINS must contain explicit HTTP(S) origins without paths or credentials."
                )
            try:
                parsed.port
            except ValueError as exc:
                raise ValueError("ALLOWED_ORIGINS contains an invalid port.") from exc
        return ",".join(origins)

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]


    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        extra="ignore"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()