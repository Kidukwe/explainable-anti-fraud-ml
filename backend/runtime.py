"""Validate the immutable inference inputs before publishing startup readiness."""

import json
from pathlib import Path

from backend.operations import OperationSnapshot


class DatasetUnavailable(ValueError):
    """The configured CSV and operation snapshot cannot be used together."""


def load_catboost_runtime(csv_path: Path, bundle_path: Path, snapshot: OperationSnapshot):
    if not csv_path.is_file():
        raise DatasetUnavailable("History CSV is unavailable")

    import numpy as np
    import pandas as pd
    from catboost import CatBoostError

    from antifraud.features.historical import DEFAULT_LABEL_DELAY_DAYS
    from antifraud.models.baseline_bundle import sha256_file
    from antifraud.models.historical_catboost_bundle import load_historical_catboost_bundle

    try:
        dataset_version = sha256_file(csv_path)
        history = pd.read_csv(
            csv_path,
            dtype={name: "string" for name in ("TRANSACTION_ID", "CUSTOMER_ID", "TERMINAL_ID")},
        )
        required = {
            "TRANSACTION_ID",
            "CUSTOMER_ID",
            "TERMINAL_ID",
            "TX_DATETIME",
            "TX_AMOUNT",
            "TX_FRAUD",
        }
        if not required.issubset(history.columns):
            raise ValueError("Missing required history columns")
        for name in ("TRANSACTION_ID", "CUSTOMER_ID", "TERMINAL_ID"):
            values = history[name]
            if values.isna().any() or not values.str.fullmatch(r"0|[1-9][0-9]*").all():
                raise ValueError("History IDs must be canonical nonnegative integers")
            history[name] = values.astype("int64")
        if history["TRANSACTION_ID"].duplicated().any():
            raise ValueError("Duplicate transaction IDs")
        date_strings = history["TX_DATETIME"].astype("string")
        if (
            date_strings.isna().any()
            or not date_strings.str.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
            ).all()
        ):
            raise ValueError("History timestamps must use YYYY-MM-DD HH:MM:SS")
        timestamps = pd.to_datetime(date_strings, format="mixed", errors="raise")
        if (
            timestamps.isna().any()
            or timestamps.dt.tz is not None
            or not timestamps.eq(timestamps.dt.floor("s")).all()
        ):
            raise ValueError("History timestamps must be naive and precise to seconds")
        history["TX_DATETIME"] = timestamps
        amounts = pd.to_numeric(history["TX_AMOUNT"], errors="raise")
        if amounts.dtype.kind == "b" or not np.isfinite(amounts).all() or (amounts < 0).any():
            raise ValueError("History amounts must be finite nonnegative numbers")
        history["TX_AMOUNT"] = amounts.astype(float)
        if history["TX_FRAUD"].isna().any() or not history["TX_FRAUD"].isin([0, 1]).all():
            raise ValueError("History must contain binary labels")
        if snapshot.dataset_version != dataset_version:
            raise ValueError("Snapshot dataset version differs from CSV")
        rows = history.set_index("TRANSACTION_ID")
        for item in snapshot.items:
            if not item.operation_id.isascii() or not item.operation_id.isdecimal():
                raise ValueError("Snapshot operation ID is not numeric")
            identifier = int(item.operation_id)
            if str(identifier) != item.operation_id or identifier not in rows.index:
                raise ValueError("Snapshot operation is absent from CSV")
            row = rows.loc[identifier]
            if (
                row["TX_DATETIME"].isoformat(timespec="seconds") != item.event_time
                or float(row["TX_AMOUNT"]) != item.amount
                or str(int(row["CUSTOMER_ID"])) != item.customer_id
                or str(int(row["TERMINAL_ID"])) != item.terminal_id
            ):
                raise ValueError("Snapshot operation fields differ from CSV")
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        raise DatasetUnavailable("Invalid or unavailable inference dataset") from error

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
