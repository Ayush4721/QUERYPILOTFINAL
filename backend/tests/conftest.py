import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.dataset_manager import DatasetManager, get_dataset_manager


@pytest.fixture
def client(tmp_path):
    manager = DatasetManager(tmp_path)
    app.dependency_overrides[get_dataset_manager] = lambda: manager
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
