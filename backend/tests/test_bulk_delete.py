from uuid import UUID

from app.main import app
from app.models.schemas import QueryResponse
from app.services.dataset_manager import get_dataset_manager

WORKSPACE_A = "d08b53a7-3185-4434-aa67-e8265c536817"
WORKSPACE_B = "ad90857e-b87d-45a6-a2b9-23f3ad7cc2e8"


def workspace_headers(workspace_id: str = WORKSPACE_A) -> dict[str, str]:
    return {"X-Workspace-ID": workspace_id}


def test_delete_all_queries_also_removes_saved_visualizations_but_keeps_datasets(
    client,
):
    uploaded = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[("files", ("sales.csv", b"category,amount\nA,2\n", "text/csv"))],
    )
    assert uploaded.status_code == 201

    manager = app.dependency_overrides[get_dataset_manager]()
    query = QueryResponse(
        query_id="query-1",
        question="Show sales",
        operation_type="select",
        status="executed",
        sql="SELECT category, amount FROM sales",
        explanation="Sales by category.",
        columns=["category", "amount"],
        rows=[{"category": "A", "amount": 2}],
        row_count=1,
    )
    manager.record_query_history(UUID(WORKSPACE_A), query)
    manager.save_visualization(
        UUID(WORKSPACE_A),
        "Sales chart",
        "query-1",
        "bar",
        "category",
        "amount",
    )

    response = client.delete("/api/history", headers=workspace_headers())

    assert response.status_code == 200
    assert response.json() == {
        "deleted_queries": 1,
        "deleted_visualizations": 1,
    }
    assert client.get("/api/history", headers=workspace_headers()).json() == {
        "items": [],
        "total": 0,
    }
    assert client.get("/api/visualizations", headers=workspace_headers()).json() == []
    assert [item["table_name"] for item in client.get(
        "/api/datasets", headers=workspace_headers()
    ).json()] == ["sales"]


def test_delete_all_datasets_is_workspace_scoped_and_keeps_query_history(client):
    first_upload = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("sales.csv", b"id,amount\n1,10\n", "text/csv")),
            ("files", ("costs.csv", b"id,amount\n1,5\n", "text/csv")),
        ],
    )
    other_upload = client.post(
        "/api/upload",
        headers=workspace_headers(WORKSPACE_B),
        files=[("files", ("sales.csv", b"id,amount\n2,20\n", "text/csv"))],
    )
    assert first_upload.status_code == 201
    assert other_upload.status_code == 201

    manager = app.dependency_overrides[get_dataset_manager]()
    manager.record_query_history(
        UUID(WORKSPACE_A),
        QueryResponse(
            query_id="query-2",
            question="Show sales",
            operation_type="select",
            status="executed",
            explanation="Sales rows.",
        ),
    )

    response = client.delete("/api/datasets", headers=workspace_headers())

    assert response.status_code == 200
    assert response.json() == {"deleted_count": 2}
    assert client.get("/api/datasets", headers=workspace_headers()).json() == []
    assert client.get(
        "/api/datasets", headers=workspace_headers(WORKSPACE_B)
    ).json()[0]["table_name"] == "sales"
    assert client.get("/api/history", headers=workspace_headers()).json()["total"] == 1
    assert "sales" not in manager.physical_table_names(UUID(WORKSPACE_A))
    assert "_querypilot_datasets" in manager.physical_table_names(UUID(WORKSPACE_A))
