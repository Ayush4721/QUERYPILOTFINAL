import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_default_gemini_model_is_supported_model() -> None:
    assert Settings(_env_file=None).gemini_model == "gemini-3.5-flash-lite"
    assert Settings(_env_file=None).large_mutation_confirmation_threshold == 1000
    assert Settings(_env_file=None).fuzzy_candidate_limit == 2000
    assert Settings(_env_file=None).query_memory_limit_mb == 1024
    assert Settings(_env_file=None).query_threads == 2


@pytest.mark.parametrize(
    "setting",
    [
        {"allowed_origins": "*"},
        {"allowed_origins": "https://example.com/path"},
        {"app_env": "production-ish"},
        {"max_upload_mb": 0},
        {"max_upload_count": 0},
        {"max_total_upload_mb": 0},
        {"query_timeout_seconds": 301},
        {"query_result_limit": 0},
        {"query_memory_limit_mb": 0},
        {"query_threads": 0},
        {"query_threads": 65},
        {"fuzzy_candidate_limit": 0},
        {"fuzzy_candidate_limit": 5001},
        {"large_mutation_confirmation_threshold": 0},
    ],
)
def test_invalid_runtime_settings_are_rejected(setting: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(**setting)
