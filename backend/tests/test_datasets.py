from io import BytesIO
from uuid import UUID

import duckdb
import pandas as pd
from openpyxl import load_workbook

from app.api import upload as upload_api
from app.core.config import Settings
from app.main import app
from app.services.dataset_manager import DatasetManager, get_dataset_manager

WORKSPACE_A = "d08b53a7-3185-4434-aa67-e8265c536817"
WORKSPACE_B = "ad90857e-b87d-45a6-a2b9-23f3ad7cc2e8"


def workspace_headers(workspace_id: str = WORKSPACE_A) -> dict[str, str]:
    return {"X-Workspace-ID": workspace_id}


def test_multiple_csv_uploads_create_distinct_tables(client):
    files = [
        ("files", ("sales.csv", b"id,amount\n1,12.5\n2,20\n", "text/csv")),
        ("files", ("sales.csv", b"id,region\n1,west\n", "text/csv")),
    ]

    response = client.post(
        "/api/upload", headers=workspace_headers(), files=files
    )

    assert response.status_code == 201
    payload = response.json()
    assert [dataset["table_name"] for dataset in payload["datasets"]] == [
        "sales",
        "sales_2",
    ]
    assert [dataset["row_count"] for dataset in payload["datasets"]] == [2, 1]
    assert payload["errors"] == []


def test_legacy_catalog_migrates_dataset_source_metadata(client):
    manager = app.dependency_overrides[get_dataset_manager]()
    workspace_id = UUID(WORKSPACE_A)
    workspace_dir = manager.database_root / workspace_id.hex
    workspace_dir.mkdir(parents=True)
    database_path = workspace_dir / "workspace.duckdb"
    with duckdb.connect(str(database_path)) as connection:
        connection.execute(
            """
            CREATE TABLE "_querypilot_datasets" (
                table_name VARCHAR PRIMARY KEY,
                source_name VARCHAR NOT NULL,
                file_format VARCHAR NOT NULL,
                row_count BIGINT NOT NULL,
                column_count INTEGER NOT NULL,
                columns_json VARCHAR NOT NULL,
                uploaded_at TIMESTAMP NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO "_querypilot_datasets"
            VALUES ('sales', 'sales.csv', 'CSV', 0, 1, ?, current_timestamp)
            """,
            ['[{"name":"id","type":"BIGINT"}]'],
        )

    response = client.get("/api/datasets", headers=workspace_headers())

    assert response.status_code == 200
    assert response.json()[0]["source_tables"] == ["sales"]
    with manager._connection(UUID(WORKSPACE_A), read_only=True) as connection:
        cache_revision = connection.execute(
            'SELECT text_cache_revision FROM "_querypilot_datasets" '
            "WHERE table_name = 'sales'"
        ).fetchone()[0]
    assert cache_revision == ""


def test_supported_spreadsheet_and_parquet_uploads(client):
    spreadsheet = BytesIO()
    pd.DataFrame({"name": ["Ada"], "age": [36]}).to_excel(
        spreadsheet, index=False
    )
    parquet = BytesIO()
    pd.DataFrame({"product": ["book"], "price": [8.5]}).to_parquet(
        parquet, index=False
    )

    response = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            (
                "files",
                ("people.xlsx", spreadsheet.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ),
            ("files", ("products.parquet", parquet.getvalue(), "application/octet-stream")),
        ],
    )

    assert response.status_code == 201
    assert {dataset["file_format"] for dataset in response.json()["datasets"]} == {
        "XLSX",
        "PARQUET",
    }


def test_xlsx_download_keeps_untrusted_formula_like_text_as_text(client):
    uploaded = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            (
                "files",
                ("expressions.csv", b"value\n=1+1\n", "text/csv"),
            )
        ],
    )
    assert uploaded.status_code == 201

    response = client.get(
        "/api/datasets/expressions/download?format=xlsx",
        headers=workspace_headers(),
    )

    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content), read_only=False)
    worksheet = workbook.active
    assert worksheet["A2"].value == "=1+1"
    assert worksheet["A2"].data_type == "s"
    workbook.close()


def test_preview_pagination_and_delete(client):
    upload = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("events.csv", b"id,label\n1,first\n2,second\n3,third\n", "text/csv"))
        ],
    )
    assert upload.status_code == 201

    preview = client.get(
        "/api/datasets/events/preview?limit=1&offset=1",
        headers=workspace_headers(),
    )
    assert preview.status_code == 200
    assert preview.json()["rows"] == [{"id": 2, "label": "second"}]
    assert preview.json()["row_count"] == 3

    deletion_preview = client.post(
        "/api/datasets/events/delete-preview", headers=workspace_headers()
    )
    assert deletion_preview.status_code == 200
    assert deletion_preview.json()["dataset"]["row_count"] == 3
    assert deletion_preview.json()["rows"][0] == {"id": 1, "label": "first"}

    deleted = client.request(
        "DELETE",
        "/api/datasets/events",
        headers=workspace_headers(),
        json={
            "confirmation_token": deletion_preview.json()["confirmation_token"]
        },
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(
        "/api/datasets/events", headers=workspace_headers()
    ).status_code == 404


def test_add_row_uses_dataset_columns_and_updates_preview(client):
    uploaded = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("events.csv", b"id,label\n1,first\n", "text/csv"))
        ],
    )
    assert uploaded.status_code == 201

    inserted = client.post(
        "/api/datasets/events/rows",
        headers=workspace_headers(),
        json={"values": {"id": 2, "label": "second"}},
    )

    assert inserted.status_code == 201
    assert inserted.json()["row_count"] == 2
    preview = client.get(
        "/api/datasets/events/preview?limit=10",
        headers=workspace_headers(),
    )
    assert preview.status_code == 200
    assert preview.json()["rows"] == [
        {"id": 1, "label": "first"},
        {"id": 2, "label": "second"},
    ]

    missing_column = client.post(
        "/api/datasets/events/rows",
        headers=workspace_headers(),
        json={"values": {"id": 3}},
    )
    assert missing_column.status_code == 422
    assert client.get(
        "/api/datasets/events/preview?limit=10",
        headers=workspace_headers(),
    ).json()["row_count"] == 2

    invalid_type = client.post(
        "/api/datasets/events/rows",
        headers=workspace_headers(),
        json={"values": {"id": "not-an-integer", "label": "invalid"}},
    )
    assert invalid_type.status_code == 422
    assert client.get(
        "/api/datasets/events/preview?limit=10",
        headers=workspace_headers(),
    ).json()["row_count"] == 2


def test_update_and_delete_target_one_duplicate_row(client):
    uploaded = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            (
                "files",
                ("events.csv", b"id,label\n1,same\n1,same\n", "text/csv"),
            )
        ],
    )
    assert uploaded.status_code == 201

    preview = client.get(
        "/api/datasets/events/preview?limit=10",
        headers=workspace_headers(),
    )
    row_ids = preview.json()["row_ids"]
    assert len(row_ids) == 2
    assert len(set(row_ids)) == 2

    updated = client.patch(
        f"/api/datasets/events/rows/{row_ids[0]}",
        headers=workspace_headers(),
        json={"values": {"id": 1, "label": "changed"}},
    )
    assert updated.status_code == 200
    assert updated.json()["row_count"] == 2

    invalid_update = client.patch(
        f"/api/datasets/events/rows/{row_ids[0]}",
        headers=workspace_headers(),
        json={"values": {"id": "not-an-integer", "label": "invalid"}},
    )
    assert invalid_update.status_code == 422

    deleted = client.delete(
        f"/api/datasets/events/rows/{row_ids[1]}",
        headers=workspace_headers(),
    )
    assert deleted.status_code == 200
    assert deleted.json()["row_count"] == 1

    final_preview = client.get(
        "/api/datasets/events/preview?limit=10",
        headers=workspace_headers(),
    )
    assert final_preview.json()["rows"] == [{"id": 1, "label": "changed"}]


def test_row_actions_are_unavailable_when_dataset_has_a_rowid_column(client):
    uploaded = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("events.csv", b"rowid,label\n9,first\n", "text/csv"))
        ],
    )
    assert uploaded.status_code == 201

    preview = client.get(
        "/api/datasets/events/preview",
        headers=workspace_headers(),
    )
    assert preview.status_code == 200
    assert preview.json()["row_ids"] is None

    update = client.patch(
        "/api/datasets/events/rows/0",
        headers=workspace_headers(),
        json={"values": {"rowid": 9, "label": "updated"}},
    )
    assert update.status_code == 422


def test_dataset_removal_rejects_changed_preview(client):
    upload = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("events.csv", b"id,label\n1,first\n2,second\n", "text/csv"))
        ],
    )
    assert upload.status_code == 201
    preview = client.post(
        "/api/datasets/events/delete-preview", headers=workspace_headers()
    ).json()
    manager = app.dependency_overrides[get_dataset_manager]()
    with manager._connection(UUID(WORKSPACE_A)) as connection:
        connection.execute("UPDATE events SET label = 'changed' WHERE id = 1")

    deleted = client.request(
        "DELETE",
        "/api/datasets/events",
        headers=workspace_headers(),
        json={"confirmation_token": preview["confirmation_token"]},
    )

    assert deleted.status_code == 409
    assert "changed after preview" in deleted.json()["detail"]
    assert client.get(
        "/api/datasets/events", headers=workspace_headers()
    ).status_code == 200


def test_workspace_isolation_and_persistence(client, tmp_path):
    response = client.post(
        "/api/upload",
        headers=workspace_headers(WORKSPACE_A),
        files=[
            ("files", ("customers.csv", b"id,name\n1,Ada\n", "text/csv"))
        ],
    )
    assert response.status_code == 201

    other_workspace = client.get(
        "/api/datasets", headers=workspace_headers(WORKSPACE_B)
    )
    assert other_workspace.status_code == 200
    assert other_workspace.json() == []

    reopened_manager = DatasetManager(tmp_path)
    persisted = reopened_manager.list_datasets(UUID(WORKSPACE_A))
    assert [dataset["table_name"] for dataset in persisted] == ["customers"]


def test_upload_reports_unsupported_file(client):
    response = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[("files", ("notes.txt", b"not a dataset", "text/plain"))],
    )

    assert response.status_code == 400
    assert "Unsupported file type" in response.json()["detail"]["errors"][0]["message"]


def test_upload_rejects_too_many_files(client, monkeypatch):
    settings = Settings(max_upload_count=1)
    monkeypatch.setattr(upload_api, "get_settings", lambda: settings)
    response = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("first.csv", b"id\n1\n", "text/csv")),
            ("files", ("second.csv", b"id\n2\n", "text/csv")),
        ],
    )

    assert response.status_code == 413
    assert "no more than 1 file at a time" in response.json()["detail"]


def test_upload_rejects_total_request_size(client, monkeypatch):
    settings = Settings(max_upload_mb=2, max_total_upload_mb=1)
    monkeypatch.setattr(upload_api, "get_settings", lambda: settings)
    response = client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("large.csv", b"id\n" + b"1" * (1024 * 1024), "text/csv")),
        ],
    )

    assert response.status_code == 413
    assert "Combined uploads exceed the 1 MB request limit" in response.json()["detail"]


def test_dashboard_reflects_workspace_dataset_totals(client):
    client.post(
        "/api/upload",
        headers=workspace_headers(),
        files=[
            ("files", ("orders.csv", b"id,total\n1,10\n2,20\n", "text/csv"))
        ],
    )

    response = client.get("/api/dashboard", headers=workspace_headers())
    assert response.status_code == 200
    assert response.json()["total_datasets"] == 1
    assert response.json()["available_tables"] == 1
    assert response.json()["total_rows"] == 2
