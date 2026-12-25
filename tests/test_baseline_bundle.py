import json
from pathlib import Path

import pytest

from antifraud.models.baseline_bundle import (
    DECISION_RULE,
    FEATURE_SCHEMA_VERSION,
    MODEL_FORMAT,
    load_baseline_bundle,
    sha256_file,
)


@pytest.fixture
def bundle_directory(tmp_path: Path) -> Path:
    model_path = tmp_path / "model.json"
    model_path.write_text(json.dumps({"coefficient": 1.0, "intercept": -2.0}))
    manifest = {
        "model_version": "test-model",
        "model_format": MODEL_FORMAT,
        "model_sha256": sha256_file(model_path),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "dataset_version": "test-data",
        "decision_rule": DECISION_RULE,
        "features": ["TX_AMOUNT"],
        "positive_class": 1,
        "threshold": 0.5,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


def test_bundle_scores_and_threshold(bundle_directory: Path) -> None:
    bundle = load_baseline_bundle(bundle_directory, dataset_version="test-data")
    assert bundle.predict_score(2.0) == bundle.threshold == 0.5
    assert bundle.predict_score(1.0) < bundle.threshold < bundle.predict_score(3.0)
    assert bundle.predict_score(10_000) == 1.0


@pytest.mark.parametrize("amount", [-1, float("nan"), float("inf"), None, "12", True])
def test_invalid_amount_is_rejected(bundle_directory: Path, amount: object) -> None:
    bundle = load_baseline_bundle(bundle_directory, dataset_version="test-data")
    with pytest.raises(ValueError, match="TX_AMOUNT"):
        bundle.predict_score(amount)


def test_bundle_requires_matching_dataset(bundle_directory: Path) -> None:
    with pytest.raises(ValueError, match="active dataset"):
        load_baseline_bundle(bundle_directory, dataset_version="different-data")


def test_bundle_rejects_modified_model(bundle_directory: Path) -> None:
    (bundle_directory / "model.json").write_text("{}")
    with pytest.raises(ValueError, match="SHA-256"):
        load_baseline_bundle(bundle_directory, dataset_version="test-data")
