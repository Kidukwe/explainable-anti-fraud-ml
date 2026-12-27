"""Regression scenarios reported in the independent MLAF-8 review."""

import builtins
import hashlib
import json
import logging

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.schemas import OperationSummary


@pytest.fixture
def runtime_inputs(tmp_path, monkeypatch, historical_bundle_directory):
    csv_path = tmp_path / "history.csv"
    csv_path.write_text(
        "TRANSACTION_ID,TX_DATETIME,TX_AMOUNT,CUSTOMER_ID,TERMINAL_ID,TX_FRAUD\n"
        "2,2018-05-01 10:00:00,20,10,20,1\n"
        "10,2018-05-10 10:00:00,280,10,20,0\n",
        encoding="utf-8",
    )
    snapshot_path = tmp_path / "operations.json"
    snapshot = {
        "dataset_version": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
        "items": [
            {
                "operation_id": "10",
                "event_time": "2018-05-10T10:00:00",
                "amount": 280,
                "customer_id": "10",
                "terminal_id": "20",
            }
        ],
    }
    manifest_path = historical_bundle_directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dataset_version"] = snapshot["dataset_version"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
    monkeypatch.setenv("OPERATIONS_SNAPSHOT_PATH", str(snapshot_path))
    monkeypatch.setenv("HISTORY_CSV_PATH", str(csv_path))
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(historical_bundle_directory))
    return csv_path, snapshot_path, manifest_path


def assert_unavailable(code):
    with TestClient(create_app()) as client:
        assert client.get("/healthz").status_code == 200
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["reason"] == code
        prediction = client.post("/api/v1/predict", json={"operation_id": "10"})
        assert prediction.status_code == 503
        assert prediction.json()["error"]["code"] == code
        assert "score" not in prediction.json()
        if code == "dataset_unavailable":
            assert client.get("/api/v1/operations").status_code == 503


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount", 999),
        ("event_time", "2018-05-11T10:00:00"),
        ("customer_id", "99"),
        ("terminal_id", "99"),
        ("operation_id", "999"),
        ("operation_id", "abc"),
        ("operation_id", "010"),
    ],
)
def test_snapshot_must_match_every_csv_field(runtime_inputs, field, value):
    _, path, _ = runtime_inputs
    snapshot = json.loads(path.read_text())
    snapshot["items"][0][field] = value
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    assert_unavailable("dataset_unavailable")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("10,2018", "2,2018"),
        ("2018-05-01 10:00:00", "invalid"),
        (",20,10,20,1", ",-20,10,20,1"),
        (",20,10,20,1", ",NaN,10,20,1"),
        (",TX_FRAUD", ",OTHER_LABEL"),
        (",20,1\n", ",20,2\n"),
        (",20,1\n", ",20,0_0\n"),
        ("2,2018", "2.5,2018"),
        (",20,10,20,1", ",20,1.5,20,1"),
    ],
)
def test_invalid_history_never_becomes_ready(runtime_inputs, old, new):
    csv_path, snapshot_path, manifest_path = runtime_inputs
    original = csv_path.read_text()
    assert old in original
    csv_path.write_text(original.replace(old, new), encoding="utf-8")
    # Keep hashes consistent so the data validation itself is exercised.
    version = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    for path in (snapshot_path, manifest_path):
        payload = json.loads(path.read_text())
        payload["dataset_version"] = version
        path.write_text(json.dumps(payload), encoding="utf-8")
    assert_unavailable("dataset_unavailable")


@pytest.mark.parametrize("value", [None, "", 12, True])
def test_invalid_model_version_is_rejected_at_startup(runtime_inputs, value):
    _, _, path = runtime_inputs
    manifest = json.loads(path.read_text())
    manifest["model_version"] = value
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert_unavailable("model_incompatible")


@pytest.mark.parametrize(
    ("location", "value"),
    [
        ("schema", 0),
        ("schema", -1),
        ("schema", 7.5),
        ("schema", "7"),
        ("manifest", 0),
        ("manifest", None),
    ],
)
def test_label_delay_cannot_silently_change(runtime_inputs, location, value):
    _, _, manifest_path = runtime_inputs
    manifest = json.loads(manifest_path.read_text())
    if location == "schema":
        path = manifest_path.parent / "feature_schema.json"
        schema = json.loads(path.read_text())
        schema["label_delay_days"] = value
        path.write_text(json.dumps(schema), encoding="utf-8")
        manifest["feature_schema_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    else:
        manifest["label_delay_days"] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert_unavailable("model_incompatible")


def test_native_catboost_error_keeps_liveness(runtime_inputs):
    _, _, manifest_path = runtime_inputs
    path = manifest_path.parent / "model.cbm"
    path.write_bytes(b"not a CatBoost model")
    manifest = json.loads(manifest_path.read_text())
    manifest["model_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert_unavailable("model_incompatible")


def test_missing_ml_dependency_keeps_liveness(runtime_inputs, monkeypatch):
    original_import = builtins.__import__

    def without_pandas(name, *args, **kwargs):
        if name == "pandas":
            raise ImportError("pandas is not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_pandas)
    assert_unavailable("model_unavailable")


def test_missing_csv_has_dataset_error(runtime_inputs):
    csv_path, _, _ = runtime_inputs
    csv_path.unlink()
    assert_unavailable("dataset_unavailable")


@pytest.mark.parametrize("amount", [True, False, "1.0"])
def test_operation_amount_rejects_coercion(amount):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        OperationSummary(
            operation_id="10",
            event_time="2018-05-10T10:00:00",
            amount=amount,
            customer_id="10",
            terminal_id="20",
        )


def test_invalid_utf8_uses_error_envelope_and_request_id(caplog):
    with TestClient(create_app()) as client, caplog.at_level(logging.WARNING):
        response = client.post(
            "/api/v1/predict",
            content=b'{"operation_id":"\xff"}',
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "invalid_request"
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert body["request_id"] in caplog.text
    assert "detail" not in body
