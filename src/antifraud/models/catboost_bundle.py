"""Load the exported MLAF-13 CatBoost model and score a transaction amount."""

import json
from dataclasses import dataclass
from pathlib import Path

from catboost import CatBoostClassifier

from antifraud.models.baseline_bundle import (
    DECISION_RULE,
    FEATURE_SCHEMA_VERSION,
    finite_number,
    sha256_file,
)

MODEL_FORMAT = "catboost-cbm-v1"
FEATURES = ["TX_AMOUNT"]


@dataclass(frozen=True)
class CatBoostBundle:
    model: CatBoostClassifier
    model_version: str
    feature_schema_version: str
    dataset_version: str
    threshold: float

    def predict_score(self, amount: float) -> float:
        amount = finite_number(amount, "TX_AMOUNT")
        if amount < 0:
            raise ValueError("TX_AMOUNT must be nonnegative")
        return float(self.model.predict_proba([[amount]])[0, 1])


def load_catboost_bundle(directory: Path, *, dataset_version: str) -> CatBoostBundle:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["model_format"] != MODEL_FORMAT:
        raise ValueError("Unsupported CatBoost model format")
    if manifest["dataset_version"] != dataset_version:
        raise ValueError("Bundle is incompatible with the active dataset")
    if (
        manifest["feature_schema_version"] != FEATURE_SCHEMA_VERSION
        or manifest["features"] != FEATURES
        or manifest["positive_class"] != 1
    ):
        raise ValueError("Incompatible feature schema or positive class")
    if manifest["decision_rule"] != DECISION_RULE:
        raise ValueError("Unsupported decision rule")
    threshold = finite_number(manifest["threshold"], "threshold")
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be in [0, 1]")

    model_path = directory / "model.cbm"
    if sha256_file(model_path) != manifest["model_sha256"]:
        raise ValueError("Model SHA-256 mismatch")
    model = CatBoostClassifier()
    model.load_model(str(model_path), format="cbm")
    if model.feature_names_ != FEATURES or model.classes_.tolist() != [0, 1]:
        raise ValueError("Saved model features or classes differ from the manifest")
    return CatBoostBundle(
        model=model,
        model_version=manifest["model_version"],
        feature_schema_version=manifest["feature_schema_version"],
        dataset_version=manifest["dataset_version"],
        threshold=threshold,
    )
