import json
from pathlib import Path

import pytest


@pytest.fixture
def catboost_bundle_directory(tmp_path: Path) -> Path:
    catboost = pytest.importorskip("catboost")
    from antifraud.models.baseline_bundle import (
        DECISION_RULE,
        FEATURE_SCHEMA_VERSION,
        sha256_file,
    )
    from antifraud.models.catboost_bundle import FEATURES, MODEL_FORMAT

    model = catboost.CatBoostClassifier(
        iterations=4,
        depth=2,
        random_seed=42,
        thread_count=1,
        allow_writing_files=False,
        verbose=False,
    )
    pool = catboost.Pool(
        [[1.0], [2.0], [200.0], [300.0]],
        label=[0, 0, 1, 1],
        feature_names=FEATURES,
    )
    model.fit(pool)
    model.save_model(str(tmp_path / "model.cbm"))
    manifest = {
        "model_format": MODEL_FORMAT,
        "model_version": "test-catboost",
        "model_sha256": sha256_file(tmp_path / "model.cbm"),
        "dataset_version": "test-dataset",
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "features": FEATURES,
        "positive_class": 1,
        "threshold": 0.5,
        "decision_rule": DECISION_RULE,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


def test_reload_and_shap(catboost_bundle_directory: Path) -> None:
    catboost = pytest.importorskip("catboost")
    from antifraud.models.catboost_bundle import load_catboost_bundle

    bundle = load_catboost_bundle(catboost_bundle_directory, dataset_version="test-dataset")
    pool = catboost.Pool([[200.0]], feature_names=["TX_AMOUNT"])
    assert bundle.predict_score(200.0) == pytest.approx(bundle.model.predict_proba(pool)[0, 1])
    values = bundle.model.get_feature_importance(pool, type="ShapValues")
    margin = bundle.model.predict(pool, prediction_type="RawFormulaVal")[0]
    assert values[0].sum() == pytest.approx(margin)
    with pytest.raises(ValueError, match="TX_AMOUNT"):
        bundle.predict_score(float("nan"))


def test_bundle_rejects_wrong_dataset(catboost_bundle_directory: Path) -> None:
    from antifraud.models.catboost_bundle import load_catboost_bundle

    with pytest.raises(ValueError, match="active dataset"):
        load_catboost_bundle(catboost_bundle_directory, dataset_version="other-dataset")


def test_bundle_rejects_modified_model(catboost_bundle_directory: Path) -> None:
    from antifraud.models.catboost_bundle import load_catboost_bundle

    (catboost_bundle_directory / "model.cbm").write_bytes(b"invalid")
    with pytest.raises(ValueError, match="SHA-256"):
        load_catboost_bundle(catboost_bundle_directory, dataset_version="test-dataset")
