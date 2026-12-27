"""HTTP, snapshot cache and CatBoost inference behavior."""

import hashlib
import json
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.schemas import ErrorResponse, OperationsResponse, PredictionResponse


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("OPERATIONS_SNAPSHOT_PATH", raising=False)
    with TestClient(create_app()) as session:
        yield session


@pytest.mark.parametrize(
    ("payload", "code", "field"),
    [
        ({}, "required", "operation_id"),
        ({"operation_id": ""}, "empty", "operation_id"),
        ({"operation_id": "   "}, "empty", "operation_id"),
        ({"operation_id": 456}, "invalid_type", "operation_id"),
        ({"operation_id": None}, "invalid_type", "operation_id"),
        ({"operation_id": "456", "extra": "secret"}, "extra_forbidden", "body"),
    ],
)
def test_invalid_prediction_uses_public_error_contract(client, payload, code, field):
    response = client.post("/api/v1/predict", json=payload)
    assert response.status_code == 422
    body = ErrorResponse.model_validate(response.json())
    assert body.error.code == "validation_error"
    assert body.error.details[0].code == code
    assert body.error.details[0].field == field
    assert str(UUID(body.request_id)) == response.headers["X-Request-ID"]
    assert "detail" not in response.json()
    assert "secret" not in response.text


def test_malformed_json_does_not_expose_raw_request(client):
    response = client.post(
        "/api/v1/predict",
        content='{"private@example.test":',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["details"][0]["code"] == "invalid_json"
    assert "private@example.test" not in response.text
    assert "input" not in response.text


def test_model_absence_never_becomes_a_cached_success(client):
    first = client.post("/api/v1/predict", json={"operation_id": " 456 "})
    second = client.post("/api/v1/predict", json={"operation_id": "457"})
    for response in (first, second):
        assert response.status_code == 503
        body = ErrorResponse.model_validate(response.json())
        assert body.error.code == "dataset_unavailable"
        assert body.request_id == response.headers["X-Request-ID"]
        assert response.headers["Cache-Control"] == "no-store"
        assert "score" not in response.json()
    assert first.json()["request_id"] != second.json()["request_id"]


def test_unconfigured_snapshot_is_not_a_successful_empty_queue(client):
    response = client.get("/api/v1/operations")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dataset_unavailable"
    assert "items" not in response.json()


def write_snapshot(path, *, version="test-snapshot-v1", ids=("2", "10")):
    # Explicitly synthetic fixtures; no training data or model output is used.
    data = {
        "dataset_version": version,
        "items": [
            {
                "operation_id": identifier,
                "event_time": "2026-01-01T10:00:00",
                "amount": 0,
                "customer_id": "test-customer",
                "terminal_id": "test-terminal",
            }
            for identifier in ids
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def test_snapshot_is_loaded_once_and_replaced_only_at_next_startup(tmp_path):
    path = tmp_path / "operations.json"
    original = write_snapshot(path)
    application = create_app(snapshot_path=str(path))
    with TestClient(application) as client:
        assert client.get("/api/v1/operations").json() == original
        write_snapshot(path, version="test-snapshot-v2", ids=("42",))
        assert client.get("/api/v1/operations").json() == original
        path.unlink()
        assert client.get("/api/v1/operations").json() == original
        assert client.get("/readyz").status_code == 503
    replacement = write_snapshot(path, version="test-snapshot-v2", ids=("42",))
    with TestClient(application) as restarted:
        assert restarted.get("/api/v1/operations").json() == replacement


def test_empty_snapshot_returns_a_real_empty_list(tmp_path):
    path = tmp_path / "empty.json"
    expected = write_snapshot(path, ids=())
    with TestClient(create_app(snapshot_path=str(path))) as client:
        response = client.get("/api/v1/operations")
        assert response.status_code == 200
        assert OperationsResponse.model_validate(response.json()).items == []
        assert response.json() == expected


def test_snapshot_pagination_preserves_source_order(tmp_path):
    path = tmp_path / "operations.json"
    write_snapshot(path)
    with TestClient(create_app(snapshot_path=str(path))) as client:
        page = client.get("/api/v1/operations?limit=1&offset=1")
        assert page.status_code == 200
        assert [row["operation_id"] for row in page.json()["items"]] == ["10"]
        assert client.get("/api/v1/operations?offset=2").json()["items"] == []


@pytest.mark.parametrize("query", ["limit=0", "limit=1001", "offset=-1", "limit=abc"])
def test_invalid_page_is_rejected_before_data_access(client, query):
    response = client.get(f"/api/v1/operations?{query}")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("failure", ["missing", "invalid_json", "duplicate", "label", "version"])
def test_unusable_snapshot_returns_503_without_paths_or_records(tmp_path, failure):
    path = tmp_path / "private-dataset.json"
    if failure == "invalid_json":
        path.write_text("not-json", encoding="utf-8")
    elif failure == "duplicate":
        write_snapshot(path, ids=("2", " 2 "))
    elif failure == "label":
        data = write_snapshot(path)
        data["items"][0]["TX_FRAUD"] = 1
        path.write_text(json.dumps(data), encoding="utf-8")
    elif failure == "version":
        write_snapshot(path, version="  ")
    with TestClient(create_app(snapshot_path=str(path))) as client:
        response = client.get("/api/v1/operations")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "dataset_unavailable"
        assert str(path) not in response.text
        assert "test-customer" not in response.text
        assert client.get("/healthz").status_code == 200


def test_oversized_snapshot_is_not_cached(tmp_path, monkeypatch):
    from backend import operations

    path = tmp_path / "operations.json"
    write_snapshot(path)
    monkeypatch.setattr(operations, "MAX_SNAPSHOT_BYTES", 10)
    with TestClient(create_app(snapshot_path=str(path))) as client:
        assert client.get("/api/v1/operations").status_code == 503


def test_unexpected_error_is_sanitized(tmp_path):
    path = tmp_path / "empty.json"
    write_snapshot(path, ids=())
    application = create_app(snapshot_path=str(path))

    class BrokenCache:
        def page(self, **kwargs):
            raise RuntimeError("private/path and secret record")

    with TestClient(application, raise_server_exceptions=False) as client:
        application.state.operations = BrokenCache()
        response = client.get("/api/v1/operations")
        assert response.status_code == 500
        body = ErrorResponse.model_validate(response.json())
        assert body.error.code == "internal_error"
        assert body.request_id == response.headers["X-Request-ID"]
        assert "secret" not in response.text
        assert "private/path" not in response.text


def test_openapi_documents_actual_error_shapes(client):
    paths = client.get("/openapi.json").json()["paths"]
    predict = paths["/api/v1/predict"]["post"]
    for status in ("400", "422", "503", "500"):
        schema = predict["responses"][status]["content"]["application/json"]["schema"]
        assert schema["$ref"].endswith("/ErrorResponse")
    assert "503" in paths["/api/v1/operations"]["get"]["responses"]


def test_prediction_looks_up_operation_in_snapshot(tmp_path):
    path = tmp_path / "operations.json"
    write_snapshot(path)
    with TestClient(create_app(snapshot_path=str(path))) as client:
        response = client.post("/api/v1/predict", json={"operation_id": "999"})
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "operation_not_found"
        found = client.post("/api/v1/predict", json={"operation_id": "10"})
        assert found.status_code == 503
        assert found.json()["error"]["code"] == "dataset_unavailable"


@pytest.mark.parametrize(
    ("manifest", "expected_code"),
    [
        (None, "model_unavailable"),
        ("{", "model_incompatible"),
        (
            json.dumps(
                {
                    "model_format": "catboost-cbm-v1",
                    "feature_schema_version": "fdh-historical-v1",
                    "dataset_version": "different-snapshot",
                }
            ),
            "model_incompatible",
        ),
    ],
    ids=["missing-file", "damaged-json", "incompatible-dataset"],
)
def test_bundle_load_failure_keeps_api_available(tmp_path, monkeypatch, manifest, expected_code):
    pytest.importorskip("pandas")
    pytest.importorskip("catboost")

    snapshot_path = tmp_path / "operations.json"
    snapshot = write_snapshot(snapshot_path, ids=("10",))
    snapshot["items"][0].update(customer_id="1", terminal_id="1")
    bundle_path = tmp_path / "bundle"
    bundle_path.mkdir()
    if manifest is not None:
        (bundle_path / "manifest.json").write_text(manifest, encoding="utf-8")
    csv_path = tmp_path / "history.csv"
    csv_path.write_text(
        "TRANSACTION_ID,TX_DATETIME,TX_AMOUNT,CUSTOMER_ID,TERMINAL_ID,TX_FRAUD\n"
        "10,2026-01-01 10:00:00,0,1,1,0\n",
        encoding="utf-8",
    )
    snapshot["dataset_version"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
    monkeypatch.setenv("HISTORY_CSV_PATH", str(csv_path))
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(bundle_path))

    with TestClient(create_app(snapshot_path=str(snapshot_path))) as client:
        assert client.get("/healthz").status_code == 200
        response = client.post("/api/v1/predict", json={"operation_id": "10"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == expected_code
        assert str(bundle_path) not in response.text


def test_loaded_bundle_serves_scores_and_reports_ready(
    tmp_path, monkeypatch, historical_bundle_directory
):
    from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle

    csv_path = tmp_path / "history.csv"
    csv_path.write_text(
        "TRANSACTION_ID,TX_DATETIME,TX_AMOUNT,CUSTOMER_ID,TERMINAL_ID,TX_FRAUD\n"
        "2,2018-05-01 10:00:00,20,10,20,1\n"
        "10,2018-05-10 10:00:00,280,10,20,0\n",
        encoding="utf-8",
    )
    dataset_version = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    snapshot_path = tmp_path / "operations.json"
    snapshot = write_snapshot(snapshot_path, version=dataset_version)
    for row, event_time, amount in zip(
        snapshot["items"],
        ["2018-05-01T10:00:00", "2018-05-10T10:00:00"],
        [20, 280],
        strict=True,
    ):
        row.update(event_time=event_time, amount=amount, customer_id="10", terminal_id="20")
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    manifest_path = historical_bundle_directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["dataset_version"] = dataset_version
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    bundle = load_historical_catboost_bundle(
        historical_bundle_directory, dataset_version=dataset_version
    )
    expected_scores = {
        operation_id: bundle.predict_score(
            {
                "TX_AMOUNT": amount,
                "customer_tx_count_24h": 0,
                "customer_tx_amount_mean_7d": None,
                "terminal_tx_count_24h": 0,
                "terminal_fraud_count_30d": fraud_count,
            }
        )
        for operation_id, amount, fraud_count in [("2", 20, 0), ("10", 280, 1)]
    }
    monkeypatch.setenv("HISTORY_CSV_PATH", str(csv_path))
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(historical_bundle_directory))

    with TestClient(create_app(snapshot_path=str(snapshot_path))) as client:
        readiness = client.get("/readyz")
        assert readiness.status_code == 200
        assert readiness.json() == {"status": "ready"}
        for operation_id, expected in expected_scores.items():
            response = client.post("/api/v1/predict", json={"operation_id": operation_id})
            assert response.status_code == 200
            result = PredictionResponse.model_validate(response.json())
            assert result.operation_id == operation_id
            assert result.score == pytest.approx(expected, rel=0, abs=1e-12)
            assert result.threshold == manifest["threshold"]
            assert result.dataset_version == manifest["dataset_version"]
            assert result.model_version == manifest["model_version"]
            assert result.feature_schema_version == manifest["feature_schema_version"]
            assert result.request_id == response.headers["X-Request-ID"]
            assert result.explanation.shap.status == "unavailable"


def test_missing_ml_import_keeps_health_available_without_ml_fixture(tmp_path, monkeypatch):
    import builtins

    path = tmp_path / "snapshot.json"
    snapshot = write_snapshot(path, ids=("10",))
    csv_path = tmp_path / "history.csv"
    csv_path.write_text(
        "TRANSACTION_ID,TX_DATETIME,TX_AMOUNT,CUSTOMER_ID,TERMINAL_ID,TX_FRAUD\n"
        "10,2026-01-01 10:00:00,0,1,1,0\n",
        encoding="utf-8",
    )
    snapshot["dataset_version"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    snapshot["items"][0].update(customer_id="1", terminal_id="1")
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    monkeypatch.setenv("HISTORY_CSV_PATH", str(csv_path))
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(tmp_path / "bundle"))
    original_import = builtins.__import__

    def without_optional_ml(name, *args, **kwargs):
        if name == "pandas":
            raise ImportError("ML extra is not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_optional_ml)
    with TestClient(create_app(snapshot_path=str(path))) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").json()["reason"] == "model_unavailable"
        response = client.post("/api/v1/predict", json={"operation_id": "10"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "model_unavailable"
