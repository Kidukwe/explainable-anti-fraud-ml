"""Validate the immutable inference inputs before publishing startup readiness."""

import json
from pathlib import Path


def load_catboost_runtime(csv_path: Path, bundle_path: Path, *, dataset_version: str):
    import pandas as pd
    from catboost import CatBoostError

    from antifraud.features.historical import DEFAULT_LABEL_DELAY_DAYS
    from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle
    from backend.csv_data import parse_amount, parse_binary_label

    history = pd.read_csv(
        csv_path, converters={"TX_AMOUNT": parse_amount, "TX_FRAUD": parse_binary_label}
    )
    history["TX_DATETIME"] = pd.to_datetime(history["TX_DATETIME"], format="mixed", errors="raise")

    manifest = json.loads((bundle_path / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be an object")
    for name in ("model_version", "dataset_version", "feature_schema_version"):
        if not isinstance(manifest.get(name), str) or not manifest[name].strip():
            raise ValueError("Bundle versions must be nonempty strings")
    schema = json.loads((bundle_path / "feature_schema.json").read_text(encoding="utf-8"))
    if not isinstance(schema, dict):
        raise ValueError("Feature schema must be an object")
    # MLAF-24 was trained with a seven-day delay; do not silently change its semantics.
    for metadata in (manifest, schema):
        delay = metadata.get("label_delay_days")
        if type(delay) is not int or delay != DEFAULT_LABEL_DELAY_DAYS:
            raise ValueError("Unsupported or inconsistent label delay")
    try:
        bundle = load_historical_catboost_bundle(bundle_path, dataset_version=dataset_version)
    except CatBoostError as error:
        raise ValueError("CatBoost model cannot be loaded") from error
    return history, bundle
