"""Contract and verification tests for MLAF-24 historical CatBoost bundles."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")


def test_load_score_operation_and_shap_raw_margin(historical_bundle_directory: Path) -> None:
    pytest.importorskip("catboost")
    from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle

    bundle = load_historical_catboost_bundle(
        historical_bundle_directory, dataset_version="test-dataset"
    )
    history = pd.DataFrame(
        [
            {
                "TRANSACTION_ID": 1,
                "TX_DATETIME": pd.Timestamp("2018-05-01 10:00:00"),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 20.0,
                "TX_FRAUD": 1,
            },
            {
                "TRANSACTION_ID": 2,
                "TX_DATETIME": pd.Timestamp("2018-05-10 10:00:00"),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 280.0,
                "TX_FRAUD": 0,
            },
            {
                "TRANSACTION_ID": 3,
                "TX_DATETIME": pd.Timestamp("2018-05-10 12:00:00"),
                "CUSTOMER_ID": 99,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 15.0,
                "TX_FRAUD": 0,
            },
        ]
    )

    op2 = bundle.score_operation(history, "2")
    assert op2["operation_id"] == "2"
    assert op2["raw_features"]["terminal_fraud_count_30d"] == 1.0
    assert op2["raw_features"]["customer_tx_amount_mean_7d"] is None
    assert op2["transformed_features"]["customer_tx_amount_mean_7d"] == 20.0
    assert op2["score"] == pytest.approx(bundle.predict_score(op2["raw_features"]), abs=1e-12)

    batch_scores = bundle.predict_batch(pd.DataFrame([op2["raw_features"]]))
    assert op2["score"] == pytest.approx(float(batch_scores[0]), abs=1e-12)

    shap_info = bundle.explain_raw_margin(op2["raw_features"])
    assert shap_info["output_scale"] == "raw_margin"
    assert shap_info["additivity_error"] <= 1e-8
    assert set(shap_info["contributions"]) == set(bundle.features)


def test_historical_bundle_rejects_tampered_schema_or_model(
    historical_bundle_directory: Path,
) -> None:
    pytest.importorskip("catboost")
    from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle

    schema_path = historical_bundle_directory / "feature_schema.json"
    original_schema = schema_path.read_text(encoding="utf-8")
    schema_path.write_text(original_schema.replace("20.0", "999.0"), encoding="utf-8")
    with pytest.raises(ValueError, match="Feature schema SHA-256"):
        load_historical_catboost_bundle(historical_bundle_directory, dataset_version="test-dataset")
    schema_path.write_text(original_schema, encoding="utf-8")

    with pytest.raises(ValueError, match="active dataset"):
        load_historical_catboost_bundle(
            historical_bundle_directory, dataset_version="other-dataset"
        )

    (historical_bundle_directory / "model.cbm").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Model SHA-256"):
        load_historical_catboost_bundle(historical_bundle_directory, dataset_version="test-dataset")
