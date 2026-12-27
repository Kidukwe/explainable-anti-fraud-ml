"""Load versioned MLAF-24 CatBoost historical bundles and run offline/API scoring and SHAP."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from catboost import CatBoostClassifier, Pool

from antifraud.features.historical import (
    FeaturePreprocessor,
    compute_operation_historical_features,
    get_feature_config,
)
from antifraud.models.baseline_bundle import DECISION_RULE, finite_number, sha256_file

MODEL_FORMAT = "catboost-cbm-v1"


@dataclass(frozen=True)
class HistoricalCatBoostBundle:
    """Loaded CatBoost model with train-fitted preprocessor and frozen metadata."""

    model: CatBoostClassifier
    model_version: str
    config_id: str
    feature_schema_version: str
    dataset_version: str
    threshold: float
    preprocessor: FeaturePreprocessor

    @property
    def features(self) -> tuple[str, ...]:
        return self.preprocessor.features

    def transform_features(
        self, raw_features: Mapping[str, float | int | None]
    ) -> tuple[dict[str, float | None], dict[str, float], list[float]]:
        return self.preprocessor.transform_row(raw_features)

    def predict_score(self, raw_features: Mapping[str, float | int | None]) -> float:
        _, _, vector = self.transform_features(raw_features)
        return float(self.model.predict_proba([vector])[0, 1])

    def predict_batch(self, raw_df: pd.DataFrame) -> np.ndarray:
        transformed = self.preprocessor.transform_frame(raw_df)
        return self.model.predict_proba(transformed[list(self.features)])[:, 1]

    def explain_raw_margin(
        self,
        raw_features: Mapping[str, float | int | None],
        *,
        additivity_atol: float = 1e-8,
    ) -> dict[str, object]:
        raw_out, transformed_out, vector = self.transform_features(raw_features)
        pool = Pool([vector], feature_names=list(self.features))
        shap_values = self.model.get_feature_importance(pool, type="ShapValues")[0]
        raw_margin = float(self.model.predict(pool, prediction_type="RawFormulaVal")[0])
        base_value = float(shap_values[-1])
        contributions = {
            name: float(val) for name, val in zip(self.features, shap_values[:-1], strict=True)
        }
        additivity_error = abs(base_value + sum(contributions.values()) - raw_margin)
        if additivity_error > additivity_atol:
            raise ValueError(
                f"SHAP additivity check failed: error={additivity_error} > {additivity_atol}"
            )
        return {
            "raw_features": raw_out,
            "transformed_features": transformed_out,
            "output_scale": "raw_margin",
            "positive_class": 1,
            "raw_margin": raw_margin,
            "base_value": base_value,
            "contributions": contributions,
            "additivity_error": float(additivity_error),
        }

    def score_operation(
        self, history_df: pd.DataFrame, operation_id: str | int
    ) -> dict[str, object]:
        config = get_feature_config(self.config_id)
        all_raw = compute_operation_historical_features(
            history_df,
            operation_id,
            include_label_features=config.uses_labels,
            label_delay_days=self.preprocessor.label_delay_days,
        )
        raw_subset = {name: all_raw[name] for name in self.features}
        raw_out, transformed_out, vector = self.transform_features(raw_subset)
        score = float(self.model.predict_proba([vector])[0, 1])
        return {
            "operation_id": str(int(str(operation_id).strip())),
            "score": score,
            "threshold": self.threshold,
            "decision": score >= self.threshold,
            "model_version": self.model_version,
            "feature_schema_version": self.feature_schema_version,
            "dataset_version": self.dataset_version,
            "raw_features": raw_out,
            "transformed_features": transformed_out,
        }


def load_historical_catboost_bundle(
    directory: Path, *, dataset_version: str
) -> HistoricalCatBoostBundle:
    """Load and verify a versioned CatBoost bundle and its feature schema."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["model_format"] != MODEL_FORMAT:
        raise ValueError("Unsupported CatBoost model format")
    if manifest["dataset_version"] != dataset_version:
        raise ValueError("Bundle is incompatible with the active dataset")

    schema_path = directory / "feature_schema.json"
    if sha256_file(schema_path) != manifest["feature_schema_sha256"]:
        raise ValueError("Feature schema SHA-256 mismatch")
    schema_payload = json.loads(schema_path.read_text(encoding="utf-8"))
    preprocessor = FeaturePreprocessor.from_schema_dict(schema_payload)

    if (
        manifest["config_id"] != preprocessor.config_id
        or manifest["feature_schema_version"] != preprocessor.feature_schema_version
        or manifest["features"] != list(preprocessor.features)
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
    if model.feature_names_ != list(preprocessor.features) or model.classes_.tolist() != [0, 1]:
        raise ValueError("Saved model features or classes differ from the manifest")

    return HistoricalCatBoostBundle(
        model=model,
        model_version=manifest["model_version"],
        config_id=preprocessor.config_id,
        feature_schema_version=preprocessor.feature_schema_version,
        dataset_version=manifest["dataset_version"],
        threshold=threshold,
        preprocessor=preprocessor,
    )
