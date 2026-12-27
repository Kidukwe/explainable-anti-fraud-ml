"""Dataset validation cannot depend on the presence of the optional model runtime."""

import builtins
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.csv_data import parse_amount, parse_binary_label


@pytest.fixture
def dataset_inputs(tmp_path, monkeypatch):
    csv_path = tmp_path / "history.csv"
    csv_path.write_text(
        "TRANSACTION_ID,TX_DATETIME,TX_AMOUNT,CUSTOMER_ID,TERMINAL_ID,TX_FRAUD\n"
        + "".join(f"{i},2018-05-10 10:00:00,280,10,20,0\n" for i in range(5)),
        encoding="utf-8",
    )
    bundle_path = tmp_path / "bundle"
    bundle_path.mkdir()
    snapshot_path = tmp_path / "snapshot.json"
    monkeypatch.setenv("HISTORY_CSV_PATH", str(csv_path))
    monkeypatch.setenv("OPERATIONS_SNAPSHOT_PATH", str(snapshot_path))
    return csv_path, bundle_path, snapshot_path


def build_snapshot(csv_path, bundle_path, snapshot_path):
    (bundle_path / "manifest.json").write_text(
        json.dumps(
            {
                "dataset_version": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    (bundle_path / "verification.json").write_text(
        json.dumps(
            {
                "score_absolute_tolerance": 1e-12,
                "examples": [
                    {"operation_id": str(i), "expected_score": 0.1, "expected_decision": False}
                    for i in range(5)
                ],
            }
        ),
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_verification_snapshot.py"
    subprocess.run(
        [
            sys.executable,
            str(script),
            "--csv",
            str(csv_path),
            "--bundle",
            str(bundle_path),
            "--output",
            str(snapshot_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("model_state", ["absent", "no_ml", "broken_bundle"])
@pytest.mark.parametrize("tampered", [False, True])
def test_data_checked_before_model_import(dataset_inputs, monkeypatch, model_state, tampered):
    csv_path, bundle_path, path = dataset_inputs
    build_snapshot(csv_path, bundle_path, path)
    if tampered:
        data = json.loads(path.read_text())
        data["items"][0]["amount"] = 999
        path.write_text(json.dumps(data), encoding="utf-8")
    imports = []
    original_import = builtins.__import__

    def no_ml(name, *args, **kwargs):
        if name.split(".")[0] in {"numpy", "pandas", "catboost"}:
            imports.append(name)
            if model_state == "no_ml":
                raise ImportError("ML dependencies are unavailable")
        return original_import(name, *args, **kwargs)

    if model_state != "absent":
        monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(bundle_path))
    monkeypatch.setattr(builtins, "__import__", no_ml)
    with TestClient(create_app()) as client:
        response = client.get("/api/v1/operations")
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 503
        if tampered:
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "dataset_unavailable"
            assert client.get("/readyz").json()["reason"] == "dataset_unavailable"
            assert imports == []
        else:
            assert response.status_code == 200
            assert response.json()["items"][0]["amount"] == 280
            assert client.get("/readyz").json()["reason"] in {
                "model_unavailable",
                "model_incompatible",
            }


@pytest.mark.parametrize(
    "amount",
    [
        "0.12345678901234567",
        "280.12345678901234567",
        "0.000000000000012345678901234567",
        "99999999999.999999999",
    ],
)
def test_builder_and_backend_share_amount_conversion(dataset_inputs, amount):
    csv_path, bundle_path, path = dataset_inputs
    csv_path.write_text(csv_path.read_text().replace(",280,", f",{amount},"), encoding="utf-8")
    build_snapshot(csv_path, bundle_path, path)
    with TestClient(create_app()) as client:
        response = client.get("/api/v1/operations")
        assert response.status_code == 200
        assert all(item["amount"] == parse_amount(amount) for item in response.json()["items"])


def test_model_runtime_preserves_builder_amount_precision(
    dataset_inputs, monkeypatch, historical_bundle_directory
):
    csv_path, bundle_path, snapshot_path = dataset_inputs
    amount = "280.12345678901234567"
    csv_path.write_text(csv_path.read_text().replace(",280,", f",{amount},"), encoding="utf-8")
    build_snapshot(csv_path, bundle_path, snapshot_path)
    manifest_path = historical_bundle_directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dataset_version"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(historical_bundle_directory))
    app = create_app()
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        assert app.state.history["TX_AMOUNT"].tolist() == [parse_amount(amount)] * 5
        assert client.post("/api/v1/predict", json={"operation_id": "0"}).status_code == 200


@pytest.mark.parametrize(
    "label", ["0_0", "0_1", "١", "1e-400", "1.00000000000000001", "1e99999999999999999999999"]
)
def test_nonbinary_or_nonstandard_labels_are_rejected_before_model(dataset_inputs, label):
    csv_path, bundle_path, path = dataset_inputs
    build_snapshot(csv_path, bundle_path, path)
    csv_path.write_text(csv_path.read_text().replace(",20,0\n", f",20,{label}\n"), encoding="utf-8")
    snapshot = json.loads(path.read_text())
    snapshot["dataset_version"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    with TestClient(create_app()) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/v1/operations").status_code == 503
        assert client.get("/readyz").json()["reason"] == "dataset_unavailable"


@pytest.mark.parametrize("label", ["0.0", "1e0"])
def test_valid_label_notation_is_consistent_in_model_runtime(
    dataset_inputs, monkeypatch, historical_bundle_directory, label
):
    csv_path, bundle_path, path = dataset_inputs
    csv_path.write_text(csv_path.read_text().replace(",20,0\n", f",20,{label}\n"), encoding="utf-8")
    build_snapshot(csv_path, bundle_path, path)
    manifest_path = historical_bundle_directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dataset_version"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setenv("CATBOOST_BUNDLE_PATH", str(historical_bundle_directory))
    application = create_app()
    with TestClient(application) as client:
        assert client.get("/readyz").status_code == 200
        assert application.state.history["TX_FRAUD"].tolist() == [parse_binary_label(label)] * 5
        assert client.post("/api/v1/predict", json={"operation_id": "0"}).status_code == 200
