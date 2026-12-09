import asyncio
import csv
import json
from io import BytesIO, StringIO
from uuid import UUID

import httpx
import pytest
from openpyxl import load_workbook
from sqlglot import parse_one

from app.api import query as query_api
from app.core.config import Settings
from app.main import app
from app.services.dataset_manager import DatasetManager, get_dataset_manager
from app.services.fuzzy_matcher import TextFilterTarget, suggest_similar_values
from app.services.gemini_service import (
    GeneratedQuery,
    GeminiConfigurationError,
    GeminiService,
    GeminiServiceError,
    get_gemini_service,
)
from app.services.sql_validator import (
    SQLValidationError,
    validate_query_sql,
    validate_select_sql,
)

WORKSPACE_ID = "d08b53a7-3185-4434-aa67-e8265c536817"
HEADERS = {"X-Workspace-ID": WORKSPACE_ID}


class StubGeminiService:
    def __init__(self, generated: GeneratedQuery):
        self.generated = generated
        self.schemas = None
        self.active_table = None

    async def generate_query(self, question, schemas, active_table=None):
        self.schemas = schemas
        self.active_table = active_table
        return self.generated


def join_relationship(
    left_table,
    left_column,
    right_table,
    right_column,
    join_type="inner",
    explanation="Matching key values and compatible types.",
):
    return {
        "left_table": left_table,
        "left_column": left_column,
        "right_table": right_table,
        "right_column": right_column,
        "join_type": join_type,
        "explanation": explanation,
    }


def upload_sales(client):
    return client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            ("files", ("sales.csv", b"id,amount\n1,12.5\n2,20\n", "text/csv"))
        ],
    )


def upload_customer_orders(client):
    return client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                ("customers.csv", b"customer_id,name\n1,Ada\n2,Sam\n", "text/csv"),
            ),
            (
                "files",
                (
                    "orders.csv",
                    b"order_id,customer_id,amount\n10,1,100\n11,1,50\n12,2,20\n",
                    "text/csv",
                ),
            ),
        ],
    )


def post_with_gemini(
    client, stub, question="Show sales", active_table=None
):
    app.dependency_overrides[get_gemini_service] = lambda: stub
    try:
        return client.post(
            "/api/query",
            headers=HEADERS,
            json={"question": question, "active_table": active_table},
        )
    finally:
        app.dependency_overrides.pop(get_gemini_service, None)


def test_schema_endpoint_lists_uploaded_table(client):
    assert upload_sales(client).status_code == 201

    response = client.get("/api/schema", headers=HEADERS)

    assert response.status_code == 200
    schema = response.json()[0]
    assert schema["table_name"] == "sales"
    assert [column["name"] for column in schema["columns"]] == ["id", "amount"]


def test_query_endpoint_generates_and_executes_select(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id, amount FROM sales ORDER BY id",
            explanation="Shows the uploaded sales records.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub, "Show sales")

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "executed", result.get("error") or result.get("clarification_question")
    assert result["columns"] == ["id", "amount"]
    assert result["rows"] == [{"id": 1, "amount": 12.5}, {"id": 2, "amount": 20.0}]
    assert "LIMIT" not in result["sql"].upper()
    assert result["large_mutation"] is False
    assert result["execution_time_ms"] >= 0
    assert stub.schemas[0]["table_name"] == "sales"


def test_text_filters_match_case_insensitively_without_changing_match_shape(client):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                (
                    "case_sensitive.csv",
                    b"id,label,amount,enabled\n"
                    b"1,MiXeDValue,10,true\n"
                    b"2,Prefix-middle-Suffix,20,false\n"
                    b"3,PrefixOnly,30,true\n"
                    b"4,OnlySuffix,40,false\n"
                    b"5,,50,true\n",
                    "text/csv",
                ),
            )
        ],
    )
    assert upload.status_code == 201

    predicates_and_ids = [
        ("label = 'mixedvalue'", [1]),
        ("label = 'mixed'", []),
        ("label LIKE '%MIDDLE%'", [2]),
        ("label LIKE 'prefix%'", [2, 3]),
        ("label LIKE '%SUFFIX'", [2, 4]),
        (
            "(label = 'MIXEDVALUE' AND amount > 5 AND enabled = TRUE) "
            "OR label LIKE 'PREFIX%'",
            [1, 2, 3],
        ),
        ("label = 'absent' OR label IS NULL", [5]),
    ]
    for predicate, expected_ids in predicates_and_ids:
        stub = StubGeminiService(
            GeneratedQuery(
                operation_type="select",
                sql=f"SELECT id FROM case_sensitive WHERE {predicate} ORDER BY id",
                explanation="Filters the uploaded records.",
                clarification_question="",
            )
        )

        response = post_with_gemini(client, stub, "Filter the uploaded records")

        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "executed", result.get("error")
        assert [row["id"] for row in result["rows"]] == expected_ids


def test_text_filters_resolve_columns_across_joined_uploaded_datasets(client):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                (
                    "people.csv",
                    b"person_key,display_name\n1,MiXeD Person\n2,Other Person\n",
                    "text/csv",
                ),
            ),
            (
                "files",
                (
                    "purchases.csv",
                    b"purchase_key,owner_key,category\n10,1,ReTaIl\n11,2,Services\n",
                    "text/csv",
                ),
            ),
        ],
    )
    assert upload.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT p.display_name, o.category FROM people AS p "
                "JOIN purchases AS o ON p.person_key = o.owner_key "
                "WHERE p.display_name = 'mixed person' "
                "AND o.category LIKE 'ret%' ORDER BY o.purchase_key"
            ),
            explanation="Shows matching purchases.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "people", "person_key", "purchases", "owner_key"
                )
            ],
        )
    )

    response = post_with_gemini(client, stub, "Show matching purchases")

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "executed", result.get("error")
    assert result["rows"] == [
        {"display_name": "MiXeD Person", "category": "ReTaIl"}
    ]


def upload_fuzzy_contacts(client):
    return client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                (
                    "contacts.csv",
                    b"id,name\n"
                    b"1,John\n"
                    b"2,John\n"
                    b"3,Joan\n"
                    b"4,\n"
                    b"5,\"\"\n"
                    b"6,Alice\n",
                    "text/csv",
                ),
            )
        ],
    )


def test_fuzzy_matching_skips_exact_and_case_insensitive_matches(
    client, monkeypatch
):
    assert upload_fuzzy_contacts(client).status_code == 201
    manager = app.dependency_overrides[get_dataset_manager]()

    def unexpected_candidate_lookup(*args, **kwargs):
        pytest.fail("fuzzy matching should not run when rows already match")

    monkeypatch.setattr(manager, "distinct_text_values", unexpected_candidate_lookup)
    for search_value in ("John", "jOhN"):
        stub = StubGeminiService(
            GeneratedQuery(
                operation_type="select",
                sql=(
                    "SELECT id, name FROM contacts "
                    f"WHERE name = '{search_value}' ORDER BY id"
                ),
                explanation="Finds matching contacts.",
                clarification_question="",
            )
        )

        result = post_with_gemini(client, stub).json()

        assert result["status"] == "executed"
        assert result["row_count"] == 2
        assert result["suggestions"] == []

    for predicate in ("name LIKE '%ohn%'", "name ILIKE 'joh%'"):
        stub = StubGeminiService(
            GeneratedQuery(
                operation_type="select",
                sql=f"SELECT id FROM contacts WHERE {predicate}",
                explanation="Finds matching contacts.",
                clarification_question="",
            )
        )
        result = post_with_gemini(client, stub).json()
        assert result["status"] == "executed"
        assert result["row_count"] == 2
        assert result["suggestions"] == []


def test_fuzzy_matching_suggests_distinct_values_and_requires_confirmation(client):
    assert upload_fuzzy_contacts(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id, name FROM contacts WHERE name = 'jon' ORDER BY id",
            explanation="Finds matching contacts.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub).json()

    assert response["status"] == "suggestions_required"
    assert response["rows"] == []
    assert {item["suggested_value"] for item in response["suggestions"]} == {
        "John",
        "Joan",
    }
    assert len(response["suggestions"]) == 2
    assert all(item["similarity"] >= 75 for item in response["suggestions"])
    assert all(item["suggested_value"] for item in response["suggestions"])

    forged = client.post(
        "/api/query/fuzzy-confirm",
        headers=HEADERS,
        json={
            "query_id": response["query_id"],
            "filter_index": 0,
            "selected_value": "DROP TABLE contacts",
        },
    )
    assert forged.status_code == 409

    confirmed = client.post(
        "/api/query/fuzzy-confirm",
        headers=HEADERS,
        json={
            "query_id": response["query_id"],
            "filter_index": 0,
            "selected_value": "John",
        },
    )

    assert confirmed.status_code == 200
    result = confirmed.json()
    assert result["status"] == "executed"
    assert result["rows"] == [
        {"id": 1, "name": "John"},
        {"id": 2, "name": "John"},
    ]
    assert "LOWER(name) = LOWER('John')" in result["sql"]
    assert "LIKE" not in result["sql"].upper()


@pytest.mark.parametrize(
    "predicate",
    [
        "name LIKE '%jhn%'",
        "name ILIKE 'jhn%'",
        "LOWER(name) = LOWER('jon')",
        "LOWER(name) LIKE LOWER('%jhn%')",
        "name LIKE 'J_xn'",
    ],
)
def test_fuzzy_matching_supports_like_ilike_and_lower_filters(
    client, predicate
):
    assert upload_fuzzy_contacts(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=f"SELECT id, name FROM contacts WHERE {predicate} ORDER BY id",
            explanation="Finds matching contacts.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub).json()

    assert response["status"] == "suggestions_required"
    assert "John" in {
        suggestion["suggested_value"] for suggestion in response["suggestions"]
    }
    confirmation = client.post(
        "/api/query/fuzzy-confirm",
        headers=HEADERS,
        json={
            "query_id": response["query_id"],
            "filter_index": next(
                suggestion["filter_index"]
                for suggestion in response["suggestions"]
                if suggestion["suggested_value"] == "John"
            ),
            "selected_value": "John",
        },
    )

    assert confirmation.status_code == 200
    assert [row["name"] for row in confirmation.json()["rows"]] == [
        "John",
        "John",
    ]


def test_fuzzy_matching_suggests_from_multiple_columns_in_join(client):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                ("people.csv", b"person_key,name\n1,John\n2,Alice\n", "text/csv"),
            ),
            (
                "files",
                (
                    "cities.csv",
                    b"person_key,city\n1,Newark\n2,Boston\n",
                    "text/csv",
                ),
            ),
        ],
    )
    assert upload.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT p.name, c.city FROM people AS p "
                "JOIN cities AS c ON p.person_key = c.person_key "
                "WHERE p.name = 'Jon' OR c.city LIKE 'Nwark%'"
            ),
            explanation="Finds matching people and cities.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "people", "person_key", "cities", "person_key"
                )
            ],
        )
    )

    response = post_with_gemini(client, stub).json()

    assert response["status"] == "suggestions_required"
    assert {
        (suggestion["column_name"], suggestion["suggested_value"])
        for suggestion in response["suggestions"]
    } == {("name", "John"), ("city", "Newark")}
    city_suggestion = next(
        suggestion
        for suggestion in response["suggestions"]
        if suggestion["column_name"] == "city"
    )
    confirmed = client.post(
        "/api/query/fuzzy-confirm",
        headers=HEADERS,
        json={
            "query_id": response["query_id"],
            "filter_index": city_suggestion["filter_index"],
            "selected_value": "Newark",
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["rows"] == [{"name": "John", "city": "Newark"}]


@pytest.mark.parametrize("typo", ["Jhn", "Johnn", "Jomn"])
def test_fuzzy_matching_detects_missing_extra_and_incorrect_characters(typo):
    suggestions = suggest_similar_values(
        TextFilterTarget(
            index=0,
            table_name="contacts",
            column_name="name",
            search_value=typo,
        ),
        ["John"],
    )

    assert [suggestion.suggested_value for suggestion in suggestions] == ["John"]


def test_fuzzy_matching_returns_normal_empty_result_when_no_candidates_are_close(
    client,
):
    assert upload_fuzzy_contacts(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id FROM contacts WHERE name = 'zzzz'",
            explanation="Finds matching contacts.",
            clarification_question="",
        )
    )

    result = post_with_gemini(client, stub).json()

    assert result["status"] == "executed"
    assert result["row_count"] == 0
    assert result["suggestions"] == []


def test_fuzzy_candidates_are_limited_to_the_filtered_dataset(client):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                ("people.csv", b"name\nJohn\nJoan\n", "text/csv"),
            ),
            (
                "files",
                ("cities.csv", b"city_name\nNew York\nNewark\n", "text/csv"),
            ),
        ],
    )
    assert upload.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT city_name FROM cities WHERE city_name = 'Nwe York'",
            explanation="Finds matching cities.",
            clarification_question="",
        )
    )

    result = post_with_gemini(client, stub).json()

    assert result["status"] == "suggestions_required"
    assert [item["suggested_value"] for item in result["suggestions"]] == [
        "New York"
    ]
    assert result["suggestions"][0]["column_name"] == "city_name"


def test_fuzzy_candidate_limit_is_configurable(client, monkeypatch):
    assert upload_fuzzy_contacts(client).status_code == 201
    manager = app.dependency_overrides[get_dataset_manager]()
    original_lookup = manager.distinct_text_values
    observed_limits = []

    def capture_candidate_limit(
        workspace_id, table_name, column_name, limit, timeout_seconds
    ):
        observed_limits.append(limit)
        return original_lookup(
            workspace_id,
            table_name,
            column_name,
            limit,
            timeout_seconds,
        )

    monkeypatch.setattr(manager, "distinct_text_values", capture_candidate_limit)
    monkeypatch.setattr(
        query_api, "get_settings", lambda: Settings(fuzzy_candidate_limit=1)
    )
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id FROM contacts WHERE name = 'jon'",
            explanation="Finds matching contacts.",
            clarification_question="",
        )
    )

    result = post_with_gemini(client, stub).json()

    assert result["status"] in {"executed", "suggestions_required"}
    assert observed_limits == [1]


def test_distinct_value_cache_invalidates_after_confirmed_mutation(client):
    assert upload_fuzzy_contacts(client).status_code == 201
    manager = app.dependency_overrides[get_dataset_manager]()
    workspace_id = UUID(WORKSPACE_ID)
    second_manager = DatasetManager(manager.database_root)
    old_values = second_manager.distinct_text_values(
        workspace_id, "contacts", "name", 2000, 5
    )
    assert "John" in old_values
    assert "Jake" not in old_values

    update = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE contacts SET name = 'Jake' WHERE id = 1",
            explanation="Updates a contact.",
            clarification_question="",
        )
    )
    preview = post_with_gemini(client, update, "Update a contact").json()
    assert preview["status"] == "preview_required"
    confirmation = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )
    assert confirmation.status_code == 200

    new_values = second_manager.distinct_text_values(
        workspace_id, "contacts", "name", 2000, 5
    )
    assert "Jake" in new_values
    assert "John" in new_values


def test_candidate_cache_does_not_survive_dataset_reupload(client):
    assert upload_fuzzy_contacts(client).status_code == 201
    manager = app.dependency_overrides[get_dataset_manager]()
    workspace_id = UUID(WORKSPACE_ID)
    second_manager = DatasetManager(manager.database_root)
    assert "John" in second_manager.distinct_text_values(
        workspace_id, "contacts", "name", 2000, 5
    )

    deletion_preview = client.post(
        "/api/datasets/contacts/delete-preview", headers=HEADERS
    ).json()
    deleted = client.request(
        "DELETE",
        "/api/datasets/contacts",
        headers=HEADERS,
        json={"confirmation_token": deletion_preview["confirmation_token"]},
    )
    assert deleted.status_code == 200
    uploaded = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[("files", ("contacts.csv", b"id,name\n1,Zoe\n", "text/csv"))],
    )
    assert uploaded.status_code == 201

    assert second_manager.distinct_text_values(
        workspace_id, "contacts", "name", 2000, 5
    ) == ["Zoe"]


def test_write_operations_never_trigger_fuzzy_matching(client, monkeypatch):
    assert upload_fuzzy_contacts(client).status_code == 201
    manager = app.dependency_overrides[get_dataset_manager]()

    def unexpected_candidate_lookup(*args, **kwargs):
        pytest.fail("write operations must not trigger fuzzy matching")

    monkeypatch.setattr(manager, "distinct_text_values", unexpected_candidate_lookup)
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE contacts SET name = 'Sam' WHERE name = 'jon'",
            explanation="Updates a contact.",
            clarification_question="",
        )
    )

    result = post_with_gemini(client, stub, "Update a contact").json()

    assert result["status"] == "preview_required"
    assert result["rows"] == []
    assert result["suggestions"] == []


def test_query_endpoint_returns_clarification_without_execution(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="clarification",
            sql="",
            explanation="The request needs another table.",
            clarification_question="Which table should be used?",
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    assert response.json()["status"] == "needs_clarification"
    assert response.json()["rows"] == []


def test_update_requires_confirmation_and_applies_once(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE sales SET amount = 25 WHERE id = 1",
            explanation="Corrects the first sales amount.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(client, stub, "Correct the first sales amount")

    assert preview.status_code == 200
    result = preview.json()
    assert result["status"] == "preview_required"
    assert result["requires_confirmation"] is True
    assert result["rows"] == [{"id": 1, "amount": 12.5}]
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()["rows"][0][
        "amount"
    ] == 12.5
    history = client.get("/api/history", headers=HEADERS).json()
    assert history["items"][0]["query_id"] == result["query_id"]
    assert history["items"][0]["status"] == "preview_required"

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": result["confirmation_token"]},
    )

    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "executed"
    history = client.get("/api/history", headers=HEADERS).json()
    assert history["total"] == 1
    assert history["items"][0]["status"] == "executed"
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()["rows"][0][
        "amount"
    ] == 25.0
    dataset = client.get("/api/datasets", headers=HEADERS).json()[0]
    assert dataset["row_count"] == 2
    replay = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": result["confirmation_token"]},
    )
    assert replay.status_code == 409


def test_insert_is_rolled_back_until_confirmation(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="insert",
            sql="INSERT INTO sales (id, amount) VALUES (3, 30)",
            explanation="Adds a sales record.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(client, stub, "Add a sales record")
    assert preview.status_code == 200
    result = preview.json()
    assert result["status"] == "preview_required"
    assert result["rows"] == [{"id": 3, "amount": 30.0}]
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()[
        "row_count"
    ] == 2

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": result["confirmation_token"]},
    )

    assert confirmed.status_code == 200
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()[
        "row_count"
    ] == 3


def test_delete_with_ananya_sharma_predicate_previews_and_deletes_exact_match(client):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                (
                    "customers.csv",
                    b"id,first_name,last_name\n"
                    b"1,Ananya,Sharma\n"
                    b"2,Ananya,Kapoor\n"
                    b"3,Ravi,Sharma\n",
                    "text/csv",
                ),
            )
        ],
    )
    assert upload.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="delete",
            sql=(
                "DELETE FROM customers WHERE first_name = 'ananya' "
                "AND last_name = 'sharma'"
            ),
            explanation="Deletes only the matching customer.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(
        client, stub, "Delete the customer Ananya Sharma"
    ).json()

    assert preview["status"] == "preview_required"
    assert preview["rows"] == [
        {"id": 1, "first_name": "Ananya", "last_name": "Sharma"}
    ]
    assert client.get(
        "/api/datasets/customers/preview", headers=HEADERS
    ).json()["row_count"] == 3

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )

    assert confirmed.status_code == 200
    remaining = client.get(
        "/api/datasets/customers/preview", headers=HEADERS
    ).json()
    assert remaining["row_count"] == 2
    assert [row["id"] for row in remaining["rows"]] == [2, 3]


def test_delete_without_where_requires_explicit_all_rows_request(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="delete",
            sql="DELETE FROM sales",
            explanation="Deletes every sales row.",
            clarification_question="",
        )
    )

    rejected = post_with_gemini(
        client, stub, "Delete sales data", active_table="sales"
    ).json()
    assert rejected["status"] == "rejected"

    preview = post_with_gemini(
        client,
        stub,
        "Delete all rows from the sales table",
        active_table="sales",
    ).json()
    assert preview["status"] == "preview_required"
    assert preview["row_count"] == 2
    assert [row["id"] for row in preview["rows"]] == [1, 2]
    assert client.get(
        "/api/datasets/sales/preview", headers=HEADERS
    ).json()["row_count"] == 2

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )
    assert confirmed.status_code == 200
    assert client.get(
        "/api/datasets/sales/preview", headers=HEADERS
    ).json()["row_count"] == 0


@pytest.mark.parametrize("export_format", ["csv", "xlsx"])
def test_dataset_download_after_upload_uses_live_table(client, export_format):
    assert upload_sales(client).status_code == 201

    response = client.get(
        f"/api/datasets/sales/download?format={export_format}",
        headers=HEADERS,
    )

    assert response.status_code == 200
    assert "sales-updated" in response.headers["content-disposition"]
    if export_format == "csv":
        rows = list(csv.reader(StringIO(response.text)))
        assert rows == [["id", "amount"], ["1", "12.5"], ["2", "20.0"]]
    else:
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        rows = list(workbook.active.values)
        assert rows[0] == ("id", "amount")
        assert [(int(row[0]), float(row[1])) for row in rows[1:]] == [
            (1, 12.5),
            (2, 20.0),
        ]
        workbook.close()


@pytest.mark.parametrize(
    ("operation_type", "sql", "question", "expected_rows"),
    [
        (
            "insert",
            "INSERT INTO sales (id, amount) VALUES (3, 30)",
            "Add a sales row",
            [["1", "12.5"], ["2", "20.0"], ["3", "30.0"]],
        ),
        (
            "update",
            "UPDATE sales SET amount = 25 WHERE id = 1",
            "Update sales amount",
            [["1", "25.0"], ["2", "20.0"]],
        ),
        (
            "delete",
            "DELETE FROM sales WHERE id = 1",
            "Delete a sales row",
            [["2", "20.0"]],
        ),
    ],
)
def test_download_after_confirmed_crud_contains_current_data(
    client, operation_type, sql, question, expected_rows
):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type=operation_type,
            sql=sql,
            explanation="Applies the requested sales change.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(client, stub, question)
    assert preview.status_code == 200
    assert preview.json()["status"] == "preview_required"
    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview.json()["confirmation_token"]},
    )
    assert confirmed.status_code == 200
    refreshed_preview = client.get(
        "/api/datasets/sales/preview", headers=HEADERS
    ).json()
    refreshed_metadata = client.get(
        "/api/datasets/sales", headers=HEADERS
    ).json()
    assert refreshed_preview["row_count"] == len(expected_rows)
    assert refreshed_metadata["row_count"] == len(expected_rows)

    csv_response = client.get(
        "/api/datasets/sales/download?format=csv", headers=HEADERS
    )
    assert csv_response.status_code == 200
    csv_rows = list(csv.reader(StringIO(csv_response.text)))
    assert csv_rows[0] == ["id", "amount"]
    assert csv_rows[1:] == expected_rows

    excel_response = client.get(
        "/api/datasets/sales/download?format=xlsx", headers=HEADERS
    )
    assert excel_response.status_code == 200
    workbook = load_workbook(BytesIO(excel_response.content), read_only=True)
    excel_rows = list(workbook.active.values)
    assert excel_rows[0] == ("id", "amount")
    assert [
        [str(int(row[0])), f"{float(row[1]):.1f}"] for row in excel_rows[1:]
    ] == expected_rows
    workbook.close()


def test_query_history_dashboard_and_saved_visualization(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id, amount FROM sales ORDER BY id",
            explanation="Shows sales by identifier.",
            clarification_question="",
        )
    )
    query = post_with_gemini(client, stub).json()

    history = client.get("/api/history?limit=10", headers=HEADERS)
    assert history.status_code == 200
    assert history.json()["total"] == 1
    assert history.json()["items"][0]["query_id"] == query["query_id"]
    assert history.json()["items"][0]["rows"] == query["rows"]
    dashboard = client.get("/api/dashboard", headers=HEADERS).json()
    assert dashboard["query_stats"] == {"successful": 1, "failed": 0}
    assert dashboard["recent_queries"][0]["question"] == "Show sales"

    saved = client.post(
        "/api/visualizations",
        headers=HEADERS,
        json={
            "name": "Sales by ID",
            "query_id": query["query_id"],
            "chart_type": "bar",
            "x_axis": "id",
            "y_axis": "amount",
        },
    )
    assert saved.status_code == 201
    assert saved.json()["rows"] == query["rows"]
    listed = client.get("/api/visualizations", headers=HEADERS)
    assert listed.status_code == 200
    assert listed.json()[0]["name"] == "Sales by ID"

    deleted = client.delete(
        f"/api/visualizations/{saved.json()['visualization_id']}",
        headers=HEADERS,
    )
    assert deleted.status_code == 204
    assert client.get("/api/visualizations", headers=HEADERS).json() == []
    assert client.get(
        "/api/history",
        headers={"X-Workspace-ID": "ad90857e-b87d-45a6-a2b9-23f3ad7cc2e8"},
    ).json()["total"] == 0


def test_create_table_confirmation_registers_generated_dataset(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="create_table",
            sql="CREATE TABLE notes (id INTEGER, note VARCHAR)",
            explanation="Creates an empty notes table.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(client, stub, "Create a notes table")
    assert preview.status_code == 200
    assert preview.json()["status"] == "preview_required"
    assert preview.json()["rows"] == []

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview.json()["confirmation_token"]},
    )
    assert confirmed.status_code == 200
    datasets = client.get("/api/datasets", headers=HEADERS).json()
    assert {dataset["table_name"] for dataset in datasets} == {"sales", "notes"}
    assert next(item for item in datasets if item["table_name"] == "notes")[
        "row_count"
    ] == 0
    assert confirmed.json()["affected_table"] == "notes"


def test_drop_table_requires_confirmation_and_removes_uploaded_dataset(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="drop_table",
            sql="DROP TABLE sales",
            explanation="Removes the sales table.",
            clarification_question="",
        )
    )

    implicit = post_with_gemini(
        client, stub, "Show me sales data", active_table="sales"
    ).json()
    assert implicit["status"] == "rejected"
    assert "explicit request" in implicit["error"]
    assert client.get("/api/datasets", headers=HEADERS).json()[0]["table_name"] == "sales"

    preview = post_with_gemini(
        client, stub, "Permanently delete the sales table", active_table="sales"
    )

    assert preview.status_code == 200
    result = preview.json()
    assert result["status"] == "preview_required"
    assert result["requires_confirmation"] is True
    assert result["affected_table"] == "sales"
    assert client.get("/api/datasets", headers=HEADERS).json()[0]["table_name"] == "sales"

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": result["confirmation_token"]},
    )

    assert confirmed.status_code == 200
    assert confirmed.json()["operation_type"] == "drop_table"
    assert confirmed.json()["affected_table"] == "sales"
    assert client.get("/api/datasets", headers=HEADERS).json() == []

    assert upload_sales(client).status_code == 201
    create_stub = StubGeminiService(
        GeneratedQuery(
            operation_type="create_table",
            sql="CREATE TABLE notes (id INTEGER)",
            explanation="Creates a generated table.",
            clarification_question="",
        )
    )
    created = post_with_gemini(client, create_stub, "Create notes").json()
    client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": created["confirmation_token"]},
    )
    generated_drop = StubGeminiService(
        GeneratedQuery(
            operation_type="drop_table",
            sql="DROP TABLE notes",
            explanation="Tries to remove a generated table.",
            clarification_question="",
        )
    )
    rejected = post_with_gemini(
        client, generated_drop, "Drop the notes table", active_table="notes"
    ).json()
    assert rejected["status"] == "rejected"
    assert "uploaded source datasets" in rejected["error"]
    assert client.get("/api/datasets", headers=HEADERS).json()[0]["table_name"] == "notes"


@pytest.mark.parametrize(
    ("operation_type", "sql"),
    [
        ("update", "UPDATE sales SET amount = 25 WHERE id > 0"),
        ("delete", "DELETE FROM sales WHERE id > 0"),
    ],
)
def test_large_mutations_are_flagged_and_wait_for_confirmation(
    client, monkeypatch, operation_type, sql
):
    assert upload_sales(client).status_code == 201
    monkeypatch.setattr(
        query_api,
        "get_settings",
        lambda: Settings(large_mutation_confirmation_threshold=1),
    )
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type=operation_type,
            sql=sql,
            explanation="Changes both sales rows.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(client, stub, "Change all sales rows").json()

    assert preview["status"] == "preview_required"
    assert preview["large_mutation"] is True
    assert preview["row_count"] == 2
    assert client.get("/api/datasets", headers=HEADERS).json()[0]["row_count"] == 2

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )

    assert confirmed.status_code == 200
    expected_count = 2 if operation_type == "update" else 0
    assert client.get("/api/datasets", headers=HEADERS).json()[0]["row_count"] == expected_count


def test_mutation_confirmation_rejects_stale_preview(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE sales SET amount = 25 WHERE id = 1",
            explanation="Corrects the first sales amount.",
            clarification_question="",
        )
    )
    preview = post_with_gemini(client, stub).json()
    manager = app.dependency_overrides[get_dataset_manager]()
    with manager._connection(UUID(WORKSPACE_ID)) as connection:
        connection.execute("UPDATE sales SET amount = 18 WHERE id = 1")

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )

    assert confirmed.status_code == 409
    assert "changed after preview" in confirmed.json()["detail"]
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()["rows"][0][
        "amount"
    ] == 18.0


def test_mutation_confirmation_expires(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE sales SET amount = 25 WHERE id = 1",
            explanation="Corrects the first sales amount.",
            clarification_question="",
        )
    )
    preview = post_with_gemini(client, stub).json()
    manager = app.dependency_overrides[get_dataset_manager]()
    with manager._connection(UUID(WORKSPACE_ID)) as connection:
        connection.execute(
            """
            UPDATE "_querypilot_pending_confirmations"
            SET expires_at = TIMESTAMP '2000-01-01 00:00:00'
            """
        )

    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview["confirmation_token"]},
    )

    assert confirmed.status_code == 409
    assert "expired" in confirmed.json()["detail"]
    history = client.get("/api/history", headers=HEADERS).json()
    assert history["items"][0]["status"] == "error"
    assert client.get("/api/datasets/sales/preview", headers=HEADERS).json()["rows"][0][
        "amount"
    ] == 12.5


@pytest.mark.parametrize(
    ("operation_type", "sql"),
    [
        ("update", "UPDATE sales SET amount = 1"),
        ("delete", "DELETE FROM sales"),
        ("insert", "INSERT INTO sales (id, amount) SELECT id, amount FROM sales"),
        ("create_table", "CREATE TABLE sales_copy AS SELECT * FROM sales"),
    ],
)
def test_query_endpoint_rejects_unsafe_write_operations(
    client, operation_type, sql
):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type=operation_type,
            sql=sql,
            explanation="An unsafe operation.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"


def test_query_endpoint_executes_data_supported_left_join(client):
    assert upload_customer_orders(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.name AS customer_name, SUM(o.amount) AS total_amount "
                "FROM customers c LEFT JOIN orders o "
                "ON c.customer_id = o.customer_id "
                "GROUP BY c.name ORDER BY total_amount DESC"
            ),
            explanation="Totals each customer's order amounts.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers",
                    "customer_id",
                    "orders",
                    "customer_id",
                    "left",
                    "Customer IDs connect customers to their orders.",
                )
            ],
        )
    )

    response = post_with_gemini(client, stub, "Show each customer's total spend")

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "executed", result.get("error") or result.get("clarification_question")
    assert result["columns"] == ["customer_name", "total_amount"]
    assert result["rows"] == [
        {"customer_name": "Ada", "total_amount": 150.0},
        {"customer_name": "Sam", "total_amount": 20.0},
    ]
    assert result["relationships"][0]["join_type"] == "left"


def test_joined_result_materializes_all_rows_for_crud_and_download(
    client, monkeypatch
):
    assert upload_customer_orders(client).status_code == 201
    settings = Settings(query_result_limit=1)
    monkeypatch.setattr(query_api, "get_settings", lambda: settings)
    join_sql = (
        "SELECT c.customer_id, c.name AS customer_name, "
        "o.order_id, o.amount FROM customers c "
        "LEFT JOIN orders o ON c.customer_id = o.customer_id "
        "ORDER BY o.order_id"
    )
    select_stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=join_sql,
            explanation="Shows customers with their orders.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id", "left"
                )
            ],
        )
    )
    query = post_with_gemini(client, select_stub, "Show customer orders").json()
    assert query["status"] == "executed"
    assert query["has_more"] is True
    assert len(query["rows"]) == 1

    preview = client.post(
        "/api/query/materialize-preview",
        headers=HEADERS,
        json={"query_id": query["query_id"], "name": "Customer Orders!"},
    )
    assert preview.status_code == 200, preview.json()
    preview_result = preview.json()
    dataset = preview_result["dataset"]
    assert dataset["table_name"] == "customer_orders"
    assert dataset["source_name"] == "Customer Orders!"
    assert dataset["row_count"] == 3
    assert dataset["file_format"] == "JOINED"
    assert dataset["source_tables"] == ["customers", "orders"]
    assert len(preview_result["rows"]) == 1
    assert client.get("/api/datasets", headers=HEADERS).json()
    assert dataset["table_name"] not in {
        item["table_name"] for item in client.get("/api/datasets", headers=HEADERS).json()
    }

    confirmed = client.post(
        "/api/query/materialize-confirm",
        headers=HEADERS,
        json={"confirmation_token": preview_result["confirmation_token"]},
    )
    assert confirmed.status_code == 200, confirmed.json()
    assert confirmed.json()["table_name"] == dataset["table_name"]
    assert confirmed.json()["source_name"] == "Customer Orders!"
    assert confirmed.json()["row_count"] == 3

    write_stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql=(
                f"UPDATE {dataset['table_name']} SET amount = 125 "
                "WHERE order_id = 10"
            ),
            explanation="Updates one materialized order.",
            clarification_question="",
        )
    )
    write_preview = post_with_gemini(
        client,
        write_stub,
        "Update order 10 in the joined dataset",
        active_table=dataset["table_name"],
    ).json()
    assert write_preview["status"] == "preview_required"
    updated = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": write_preview["confirmation_token"]},
    )
    assert updated.status_code == 200

    downloaded = client.get(
        f"/api/datasets/{dataset['table_name']}/download?format=csv",
        headers=HEADERS,
    )
    assert downloaded.status_code == 200
    rows = list(csv.reader(StringIO(downloaded.text)))
    assert rows[0] == ["customer_id", "customer_name", "order_id", "amount"]
    assert rows[1:] == [
        ["1", "Ada", "10", "125"],
        ["1", "Ada", "11", "50"],
        ["2", "Sam", "12", "20"],
    ]
    assert client.get(
        "/api/datasets/orders/preview", headers=HEADERS
    ).json()["rows"][0]["amount"] == 100.0


def test_joined_materialization_rejects_stale_preview(client):
    assert upload_customer_orders(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.customer_id, o.order_id, o.amount "
                "FROM customers c JOIN orders o "
                "ON c.customer_id = o.customer_id"
            ),
            explanation="Shows joined order rows.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id"
                )
            ],
        )
    )
    query = post_with_gemini(client, stub).json()
    preview = client.post(
        "/api/query/materialize-preview",
        headers=HEADERS,
        json={"query_id": query["query_id"]},
    )
    assert preview.status_code == 200, preview.json()

    manager = app.dependency_overrides[get_dataset_manager]()
    with manager._connection(UUID(WORKSPACE_ID)) as connection:
        connection.execute("UPDATE orders SET amount = 999 WHERE order_id = 10")

    confirmed = client.post(
        "/api/query/materialize-confirm",
        headers=HEADERS,
        json={"confirmation_token": preview.json()["confirmation_token"]},
    )
    assert confirmed.status_code == 409
    assert "changed after the joined-result preview" in confirmed.json()["detail"]
    assert preview.json()["dataset"]["table_name"] not in {
        item["table_name"] for item in client.get("/api/datasets", headers=HEADERS).json()
    }
    assert client.get(
        "/api/datasets/orders/preview", headers=HEADERS
    ).json()["rows"][0]["amount"] == 999.0


def test_joined_materialization_contains_all_rows_beyond_select_limit(client):
    assert upload_customer_orders(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.customer_id, o.order_id, o.amount "
                "FROM customers c JOIN orders o "
                "ON c.customer_id = o.customer_id "
                "ORDER BY o.order_id LIMIT 1"
            ),
            explanation="Shows one joined row.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id"
                )
            ],
        )
    )
    query = post_with_gemini(client, stub).json()
    assert query["status"] == "executed"
    assert len(query["rows"]) == 1
    assert "LIMIT 1" in query["sql"]

    preview = client.post(
        "/api/query/materialize-preview",
        headers=HEADERS,
        json={"query_id": query["query_id"]},
    )

    assert preview.status_code == 200, preview.json()
    assert preview.json()["dataset"]["row_count"] == 3


def test_single_dataset_select_cannot_be_materialized_as_join(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT id, amount FROM sales",
            explanation="Shows sales.",
            clarification_question="",
        )
    )
    query = post_with_gemini(client, stub).json()

    response = client.post(
        "/api/query/materialize-preview",
        headers=HEADERS,
        json={"query_id": query["query_id"]},
    )

    assert response.status_code == 409
    assert "join datasets" in response.json()["detail"]


def test_query_endpoint_rejects_mutation_that_targets_joined_sources(client):
    assert upload_customer_orders(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql=(
                "UPDATE customers SET name = 'Changed' FROM orders "
                "WHERE customers.customer_id = orders.customer_id"
            ),
            explanation="Attempts to update a joined result.",
            clarification_question="",
        )
    )

    response = post_with_gemini(
        client,
        stub,
        "Update customer names using the joined orders data",
        active_table="customers",
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert "joined or derived results" in response.json()["error"]
    assert client.get("/api/datasets/customers/preview", headers=HEADERS).json()[
        "rows"
    ][0]["name"] == "Ada"


def _upload_overlapping_department_datasets(client):
    return client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            (
                "files",
                (
                    "employees.csv",
                    b"employee_id,name,department,salary\n101,Ada,Sales,100\n",
                    "text/csv",
                ),
            ),
            (
                "files",
                (
                    "departments.csv",
                    b"department_id,department,location\n1,Sales,New York\n",
                    "text/csv",
                ),
            ),
        ],
    )


def test_active_dataset_context_resolves_duplicate_column_names(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql=(
                "UPDATE employees SET department = 'Engineering' "
                "WHERE employee_id = 101"
            ),
            explanation="Updates the selected employee record.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(
        client,
        stub,
        "Update department to Engineering where employee_id is 101.",
        active_table="employees",
    )

    assert stub.active_table == "employees"
    assert preview.status_code == 200
    assert preview.json()["status"] == "preview_required"
    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview.json()["confirmation_token"]},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["affected_table"] == "employees"
    assert client.get(
        "/api/datasets/employees/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Engineering"
    assert client.get(
        "/api/datasets/departments/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Sales"


def test_active_dataset_context_rejects_a_mismatched_generated_target(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql=(
                "UPDATE departments SET department = 'Engineering' "
                "WHERE department_id = 1"
            ),
            explanation="Attempts to update the wrong dataset.",
            clarification_question="",
        )
    )

    response = post_with_gemini(
        client,
        stub,
        "Update department to Engineering",
        active_table="employees",
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert "request context selects employees.csv" in response.json()["error"]
    assert client.get(
        "/api/datasets/employees/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Sales"
    assert client.get(
        "/api/datasets/departments/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Sales"


def test_delete_cannot_target_a_dataset_other_than_the_active_selection(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="delete",
            sql="DELETE FROM departments WHERE department_id = 1",
            explanation="Attempts to delete from another dataset.",
            clarification_question="",
        )
    )

    response = post_with_gemini(
        client,
        stub,
        "Delete employee 101 from the selected dataset",
        active_table="employees",
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert "request context selects employees.csv" in response.json()["error"]
    assert client.get(
        "/api/datasets/employees/preview", headers=HEADERS
    ).json()["row_count"] == 1
    assert client.get(
        "/api/datasets/departments/preview", headers=HEADERS
    ).json()["row_count"] == 1


def test_explicit_dataset_name_overrides_active_dataset(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql=(
                "UPDATE employees SET department = 'Engineering' "
                "WHERE employee_id = 101"
            ),
            explanation="Updates the explicitly named employee dataset.",
            clarification_question="",
        )
    )

    preview = post_with_gemini(
        client,
        stub,
        "Update employees.csv department to Engineering where employee_id is 101.",
        active_table="departments",
    )

    assert preview.status_code == 200
    assert preview.json()["status"] == "preview_required"
    confirmed = client.post(
        "/api/query/confirm",
        headers=HEADERS,
        json={"confirmation_token": preview.json()["confirmation_token"]},
    )
    assert confirmed.status_code == 200
    assert client.get(
        "/api/datasets/employees/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Engineering"
    assert client.get(
        "/api/datasets/departments/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Sales"


def test_ambiguous_dataset_write_requests_named_clarification(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="update",
            sql="UPDATE employees SET department = 'Engineering' WHERE employee_id = 101",
            explanation="Updates a department value.",
            clarification_question="",
        )
    )

    response = post_with_gemini(
        client,
        stub,
        "Update department to Engineering",
    )

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "needs_clarification"
    assert "employees.csv" in result["clarification_question"]
    assert "departments.csv" in result["clarification_question"]
    assert client.get(
        "/api/datasets/employees/preview", headers=HEADERS
    ).json()["rows"][0]["department"] == "Sales"


def test_ambiguous_select_column_uses_duckdb_binder_error(client):
    assert _upload_overlapping_department_datasets(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT department FROM employees e "
                "JOIN departments d ON e.department = d.department"
            ),
            explanation="Reads department names.",
            clarification_question="",
        )
    )

    response = post_with_gemini(
        client,
        stub,
        "Show department names from both datasets",
    )

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "error"
    assert "Binder Error" in result["error"]
    assert "department" in result["error"]


def test_query_endpoint_executes_duckdb_native_table_function(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT * FROM range(3)",
            explanation="Returns a DuckDB-generated range.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "executed"
    assert result["rows"] == [{"range": 0}, {"range": 1}, {"range": 2}]


def test_query_endpoint_returns_duckdb_binder_error(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT missing_column FROM sales",
            explanation="Attempts to select an unknown column.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "error"
    assert "Binder Error" in result["error"]
    assert "missing_column" in result["error"]


@pytest.mark.parametrize(
    ("join_sql", "join_type"),
    [
        ("INNER JOIN", "inner"),
        ("RIGHT JOIN", "right"),
        ("FULL OUTER JOIN", "full_outer"),
    ],
)
def test_query_endpoint_supports_join_types(client, join_sql, join_type):
    assert upload_customer_orders(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.name AS customer_name, o.amount AS order_amount "
                f"FROM customers c {join_sql} orders o "
                "ON c.customer_id = o.customer_id"
            ),
            explanation="Matches customers with orders.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id", join_type
                )
            ],
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    assert response.json()["status"] == "executed", response.json().get("error")
    assert response.json()["relationships"][0]["join_type"] == join_type


def test_query_endpoint_supports_chained_three_table_join(client):
    response = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            ("files", ("customers.csv", b"customer_id,name\n1,Ada\n2,Sam\n", "text/csv")),
            ("files", ("orders.csv", b"order_id,customer_id\n10,1\n11,2\n", "text/csv")),
            ("files", ("items.csv", b"order_id,quantity\n10,2\n10,3\n11,4\n", "text/csv")),
        ],
    )
    assert response.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.name AS customer_name, SUM(i.quantity) AS item_count "
                "FROM customers c "
                "JOIN orders o ON c.customer_id = o.customer_id "
                "JOIN items i ON o.order_id = i.order_id "
                "GROUP BY c.name ORDER BY customer_name"
            ),
            explanation="Totals item quantities for each customer.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id"
                ),
                join_relationship("orders", "order_id", "items", "order_id"),
            ],
        )
    )

    result = post_with_gemini(client, stub).json()

    assert result["status"] == "executed", result.get("error")
    assert result["rows"] == [
        {"customer_name": "Ada", "item_count": 5},
        {"customer_name": "Sam", "item_count": 4},
    ]


def test_query_endpoint_clarifies_many_to_many_join(client):
    client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            ("files", ("events.csv", b"group_id,event\n1,a\n1,b\n", "text/csv")),
            ("files", ("groups.csv", b"group_id,name\n1,x\n1,y\n", "text/csv")),
        ],
    )
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT e.event AS event_name, g.name AS group_name "
                "FROM events e JOIN groups g ON e.group_id = g.group_id"
            ),
            explanation="Matches events to groups.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "events", "group_id", "groups", "group_id"
                )
            ],
        )
    )

    response = post_with_gemini(client, stub, "Show events with their groups")

    assert response.status_code == 200
    assert response.json()["status"] == "needs_clarification"
    assert "repeated values" in response.json()["clarification_question"]
    assert response.json()["rows"] == []


@pytest.mark.parametrize(
    ("left_rows", "right_rows", "expected_question"),
    [
        ("customer_id\n1\n", "customer_id\n9\n", "No values overlap"),
        ("customer_id\nC-1\n", "customer_id\n1\n", "types differ"),
    ],
)
def test_query_endpoint_asks_when_join_evidence_is_weak(
    client, left_rows, right_rows, expected_question
):
    upload = client.post(
        "/api/upload",
        headers=HEADERS,
        files=[
            ("files", ("customers.csv", left_rows.encode(), "text/csv")),
            ("files", ("orders.csv", right_rows.encode(), "text/csv")),
        ],
    )
    assert upload.status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql=(
                "SELECT c.customer_id AS customer_key, "
                "o.customer_id AS order_key "
                "FROM customers c JOIN orders o "
                "ON c.customer_id = o.customer_id"
            ),
            explanation="Attempts to match the customer keys.",
            clarification_question="",
            relationships=[
                join_relationship(
                    "customers", "customer_id", "orders", "customer_id"
                )
            ],
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    assert response.json()["status"] == "needs_clarification"
    assert expected_question in response.json()["clarification_question"]


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (
            "DELETE FROM sales",
            "read-only",
        ),
        ("SELECT * FROM secret_table", "not available"),
        ("SELECT * FROM sales; DROP TABLE sales", "one SQL statement"),
        ("SELECT * FROM read_csv('secret.csv')", "not allowed"),
        ("SELECT read_text('secret.txt') FROM sales", "not allowed"),
        ("SELECT getenv('GEMINI_API_KEY') FROM sales", "not allowed"),
        ("SELECT http_get('https://example.com') FROM sales", "not allowed"),
    ],
)
def test_sql_validator_rejects_unsafe_or_unsupported_sql(sql, message):
    schemas = {
        "sales": [{"name": "id", "type": "BIGINT"}],
        "orders": [{"name": "id", "type": "BIGINT"}],
    }
    with pytest.raises(SQLValidationError, match=message):
        validate_select_sql(sql, schemas)


def test_sql_validator_preserves_select_structure_for_fetch_time_limits():
    schemas = {"sales": [{"name": "id", "type": "BIGINT"}]}

    defaulted = validate_select_sql("SELECT id FROM sales", schemas)
    assert "LIMIT" not in defaulted.sql.upper()

    capped = validate_select_sql(
        "SELECT id FROM sales LIMIT 10000",
        schemas,
    )
    assert capped.sql.endswith("LIMIT 10000")

    aggregate = validate_select_sql("SELECT COUNT(*) AS total FROM sales", schemas)
    assert "LIMIT" not in aggregate.sql.upper()


def test_sql_validator_only_normalizes_text_column_filters():
    schemas = {
        "records": [
            {"name": "label", "type": "VARCHAR"},
            {"name": "amount", "type": "DOUBLE"},
            {"name": "created_at", "type": "DATE"},
            {"name": "enabled", "type": "BOOLEAN"},
        ]
    }

    validated = validate_select_sql(
        "SELECT label FROM records WHERE label = 'MiXeD' "
        "AND amount = 12.5 AND created_at = '2025-01-02' AND enabled = TRUE",
        schemas,
    )

    where_sql = parse_one(validated.sql, read="duckdb").args["where"].this.sql(
        dialect="duckdb"
    )
    assert "LOWER(label) = LOWER('MiXeD')" in where_sql
    assert "amount = 12.5" in where_sql
    assert "created_at = '2025-01-02'" in where_sql
    assert "enabled = TRUE" in where_sql


@pytest.mark.parametrize(
    ("sql", "column_name"),
    [
        ("INSERT INTO sales (id, amount) VALUES ('wrong', 30)", "id"),
        ("UPDATE sales SET amount = 'wrong' WHERE id = 1", "amount"),
    ],
)
def test_sql_validator_rejects_literal_values_with_incompatible_column_types(
    sql, column_name
):
    schemas = {
        "sales": [
            {"name": "id", "type": "BIGINT"},
            {"name": "amount", "type": "DOUBLE"},
        ]
    }

    with pytest.raises(SQLValidationError, match=column_name):
        validate_query_sql(sql, schemas)


@pytest.mark.parametrize("operation_type", ["delete", "update"])
@pytest.mark.parametrize(
    ("predicate", "case_insensitive_text"),
    [
        ("first_name = 'Ananya' AND last_name = 'Sharma'", True),
        ("id <> 1 OR id >= 2", False),
        ("id < 3 AND id <= 4", False),
        ("id IN (1, 2)", False),
        ("age BETWEEN 18 AND 65", False),
        ("first_name LIKE 'An%'", True),
        ("first_name ILIKE 'an%'", True),
        ("deleted_at IS NULL", False),
        ("deleted_at IS NOT NULL", False),
        ("NOT (id = 1 OR backup_id = 2)", False),
        ("first_name = last_name", True),
    ],
)
def test_update_and_delete_accept_supported_where_expressions(
    operation_type, predicate, case_insensitive_text
):
    schemas = {
        "customers": [
            {"name": "id", "type": "BIGINT"},
            {"name": "backup_id", "type": "BIGINT"},
            {"name": "first_name", "type": "VARCHAR"},
            {"name": "last_name", "type": "VARCHAR"},
            {"name": "age", "type": "INTEGER"},
            {"name": "deleted_at", "type": "DATE"},
        ]
    }
    sql = (
        f"DELETE FROM customers WHERE {predicate}"
        if operation_type == "delete"
        else f"UPDATE customers SET first_name = 'Updated' WHERE {predicate}"
    )

    validated = validate_query_sql(sql, schemas)
    expected_where = parse_one(
        f"SELECT * FROM customers WHERE {predicate}"
    ).args["where"].this

    assert validated.operation_type == operation_type
    for generated_sql in (validated.sql, validated.preview_sql):
        actual_where = parse_one(generated_sql).args["where"].this
        if case_insensitive_text:
            assert "LOWER" in actual_where.sql(dialect="duckdb").upper()
        else:
            assert actual_where == expected_where


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        (
            "DELETE FROM customers WHERE lower(first_name) = 'ananya'",
            "Functions are not allowed",
        ),
        (
            "UPDATE customers SET first_name = lower('Ananya') WHERE id = 1",
            "Functions are not allowed",
        ),
        (
            "UPDATE customers SET first_name = 'Ananya' "
            "WHERE lower(first_name) = 'ananya'",
            "Functions are not allowed",
        ),
        (
            "UPDATE customers SET first_name = 'Updated' "
            "WHERE id IN (SELECT 1)",
            "Subqueries are not allowed",
        ),
        (
            "INSERT INTO customers (first_name) VALUES (lower('Ananya'))",
            "INSERT values must be literals",
        ),
    ],
)
def test_unsafe_write_functions_and_subqueries_remain_rejected(sql, message):
    schemas = {
        "customers": [
            {"name": "id", "type": "BIGINT"},
            {"name": "first_name", "type": "VARCHAR"},
        ],
        "users": [{"name": "id", "type": "BIGINT"}],
    }

    with pytest.raises(SQLValidationError, match=message):
        validate_query_sql(sql, schemas)


def test_sql_validator_normalizes_reversed_composite_join_keys():
    schemas = {
        "customers": [
            {"name": "customer_id", "type": "BIGINT"},
            {"name": "region", "type": "VARCHAR"},
        ],
        "orders": [
            {"name": "customer_id", "type": "BIGINT"},
            {"name": "region", "type": "VARCHAR"},
            {"name": "order_id", "type": "BIGINT"},
        ],
    }

    validated = validate_select_sql(
        "SELECT c.customer_id, o.order_id FROM customers c "
        "JOIN orders o ON o.customer_id = c.customer_id "
        "AND c.region = o.region",
        schemas,
    )

    assert len(validated.relationships) == 2
    assert {
        (relationship.left_table, relationship.right_table)
        for relationship in validated.relationships
    } == {("customers", "orders")}


@pytest.mark.parametrize(
    "sql",
    ["DROP DATABASE main", "DROP TABLE IF EXISTS sales", "DROP TABLE sales CASCADE"],
)
def test_sql_validator_rejects_unsupported_drop_variants(sql):
    schemas = {"sales": [{"name": "id", "type": "BIGINT"}]}

    with pytest.raises(SQLValidationError):
        validate_query_sql(sql, schemas)


def test_query_api_returns_generated_sql_when_validation_rejects(client):
    assert upload_sales(client).status_code == 201
    stub = StubGeminiService(
        GeneratedQuery(
            operation_type="select",
            sql="SELECT * FROM private_data",
            explanation="A generated query.",
            clarification_question="",
        )
    )

    response = post_with_gemini(client, stub)

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert "private_data" in response.json()["sql"]
    assert "not available" in response.json()["error"]


def test_gemini_requires_key_and_validates_structured_response():
    with pytest.raises(GeminiConfigurationError):
        asyncio.run(GeminiService("", "gemini-test").generate_query("question", []))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["x-goog-api-key"] == "test-key"
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert (
            "Active dataset table JSON: \"sales\""
            in body["contents"][0]["parts"][0]["text"]
        )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "operation_type": "select",
                                            "sql": "SELECT * FROM sales",
                                            "explanation": "Reads sales.",
                                            "clarification_question": "",
                                            "relationships": [],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    service = GeminiService(
        "test-key", "gemini-test", transport=httpx.MockTransport(handler)
    )
    generated = asyncio.run(service.generate_query("Show sales", [], "sales"))
    assert generated.operation_type == "select"
    assert generated.sql == "SELECT * FROM sales"


def test_gemini_retries_temporary_service_unavailable():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "operation_type": "select",
                                            "sql": "SELECT * FROM sales",
                                            "explanation": "Reads sales.",
                                            "clarification_question": "",
                                            "relationships": [],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    service = GeminiService(
        "test-key", "gemini-test", transport=httpx.MockTransport(handler)
    )
    generated = asyncio.run(service.generate_query("Show sales", []))

    assert attempts == 2
    assert generated.sql == "SELECT * FROM sales"


def test_gemini_reports_persistent_service_unavailable():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    service = GeminiService(
        "test-key", "gemini-test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(GeminiServiceError, match="temporarily unavailable"):
        asyncio.run(service.generate_query("Show sales", []))

    assert attempts == 3
