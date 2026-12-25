"""Общие тестовые бандлы для проверок модели и HTTP API."""

import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_runtime_environment(monkeypatch):
    for name in ("OPERATIONS_SNAPSHOT_PATH", "HISTORY_CSV_PATH", "CATBOOST_BUNDLE_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def historical_bundle_directory(tmp_path: Path) -> Path:
    np = pytest.importorskip("numpy")
    pd = pytest.importorskip("pandas")
    catboost = pytest.importorskip("catboost")

    from antifraud.features.historical import FeaturePreprocessor, get_feature_config
    from antifraud.models.baseline_bundle import DECISION_RULE, sha256_file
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
        "label_delay_days": 7,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path
