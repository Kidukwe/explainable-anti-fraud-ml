"""Contract and verification tests for MLAF-24 historical CatBoost bundles."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

from antifraud.features.historical import FeaturePreprocessor, get_feature_config  # noqa: E402
from antifraud.models.baseline_bundle import DECISION_RULE, sha256_file  # noqa: E402


@pytest.fixture
def historical_bundle_directory(tmp_path: Path) -> Path:
    catboost = pytest.importorskip("catboost")
    from antifraud.models.historical_catboost_bundle import MODEL_FORMAT

    config = get_feature_config("C")
    train_df = pd.DataFrame(
        {
            "TX_AMOUNT": [5.0, 10.0, 250.0, 300.0, 15.0, 260.0],
            "customer_tx_count_24h": [0, 1, 5, 6, 0, 3],
            "customer_tx_amount_mean_7d": [np.nan, 12.0, 20.0, 30.0, 14.0, 25.0],
            "terminal_tx_count_24h": [0, 1, 4, 8, 1, 5],
            "terminal_fraud_count_30d": [0, 0, 2, 3, 0, 2],
        }
    )
    preprocessor = FeaturePreprocessor.fit(train_df, config, strategy="median")
    transformed = preprocessor.transform_frame(train_df)

    model = catboost.CatBoostClassifier(
        iterations=6,
        depth=2,
        random_seed=42,
        thread_count=1,
        allow_writing_files=False,
        verbose=False,
    )
    pool = catboost.Pool(transformed, label=[0, 0, 1, 1, 0, 1], feature_names=list(config.features))
    model.fit(pool)
    model.save_model(str(tmp_path / "model.cbm"))

    schema_path = tmp_path / "feature_schema.json"
    schema_path.write_text(json.dumps(preprocessor.to_schema_dict()), encoding="utf-8")

    manifest = {
        "model_format": MODEL_FORMAT,
        "model_version": "test-catboost-hist-c",
        "model_sha256": sha256_file(tmp_path / "model.cbm"),
        "config_id": config.config_id,
        "feature_schema_version": config.feature_schema_version,
        "feature_schema_sha256": sha256_file(schema_path),
        "dataset_version": "test-dataset",
        "features": list(config.features),
        "positive_class": 1,
        "threshold": 0.5,
        "decision_rule": DECISION_RULE,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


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
