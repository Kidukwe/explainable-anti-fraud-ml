"""Point-in-time historical feature pipeline and train-fitted preprocessing."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from antifraud.models.baseline_bundle import finite_number

ALL_HISTORICAL_FEATURES: tuple[str, ...] = (
    "TX_AMOUNT",
    "customer_tx_count_24h",
    "customer_tx_amount_mean_7d",
    "terminal_tx_count_24h",
    "terminal_fraud_count_30d",
)
NULLABLE_FEATURES: frozenset[str] = frozenset({"customer_tx_amount_mean_7d"})
NONNEGATIVE_FEATURES: frozenset[str] = frozenset(ALL_HISTORICAL_FEATURES)

HOUR_NS = 3_600 * 10**9
DAY_NS = 24 * HOUR_NS
WINDOW_24H_NS = 24 * HOUR_NS
WINDOW_7D_NS = 7 * DAY_NS
WINDOW_30D_NS = 30 * DAY_NS
DEFAULT_LABEL_DELAY_DAYS = 7


@dataclass(frozen=True)
class FeatureConfig:
    """Named feature configuration for MLAF-24 comparison."""

    config_id: str
    name: str
    feature_schema_version: str
    features: tuple[str, ...]
    uses_labels: bool


FEATURE_CONFIGS: dict[str, FeatureConfig] = {
    "A": FeatureConfig(
        config_id="A",
        name="amount_only",
        feature_schema_version="fdh-amount-v1",
        features=("TX_AMOUNT",),
        uses_labels=False,
    ),
    "B": FeatureConfig(
        config_id="B",
        name="event_history",
        feature_schema_version="fdh-historical-events-v1",
        features=(
            "TX_AMOUNT",
            "customer_tx_count_24h",
            "customer_tx_amount_mean_7d",
            "terminal_tx_count_24h",
        ),
        uses_labels=False,
    ),
    "C": FeatureConfig(
        config_id="C",
        name="event_and_terminal_fraud_history",
        feature_schema_version="fdh-historical-v1",
        features=(
            "TX_AMOUNT",
            "customer_tx_count_24h",
            "customer_tx_amount_mean_7d",
            "terminal_tx_count_24h",
            "terminal_fraud_count_30d",
        ),
        uses_labels=True,
    ),
}

FEATURE_DEFINITIONS: dict[str, dict[str, object]] = {
    "TX_AMOUNT": {
        "source": "TX_AMOUNT",
        "type": "number",
        "nullable": False,
        "minimum": 0,
        "description": "Transaction amount at event time.",
    },
    "customer_tx_count_24h": {
        "source": "CUSTOMER_ID, TX_DATETIME",
        "type": "integer",
        "nullable": False,
        "minimum": 0,
        "window": "[t - 24h, t)",
        "description": "Customer transaction count in strictly prior 24 hours; 0 on empty history.",
    },
    "customer_tx_amount_mean_7d": {
        "source": "CUSTOMER_ID, TX_DATETIME, TX_AMOUNT",
        "type": "number",
        "nullable": True,
        "minimum": 0,
        "window": "[t - 7d, t)",
        "description": (
            "Customer mean TX_AMOUNT in strictly prior 7 days; null on empty history, "
            "imputed with train median."
        ),
    },
    "terminal_tx_count_24h": {
        "source": "TERMINAL_ID, TX_DATETIME",
        "type": "integer",
        "nullable": False,
        "minimum": 0,
        "window": "[t - 24h, t)",
        "description": "Terminal transaction count in strictly prior 24 hours; 0 on empty history.",
    },
    "terminal_fraud_count_30d": {
        "source": "TERMINAL_ID, TX_DATETIME, TX_FRAUD",
        "type": "integer",
        "nullable": False,
        "minimum": 0,
        "window": "[t - 30d, t) with s + label_delay <= t",
        "description": (
            "Matured terminal fraud count in prior 30 days; immature labels excluded and not "
            "treated as zero-label confirmation."
        ),
    },
}


def get_feature_config(config_id: str) -> FeatureConfig:
    if config_id not in FEATURE_CONFIGS:
        raise ValueError(f"Unknown feature configuration: {config_id}")
    return FEATURE_CONFIGS[config_id]


def _timestamps_ns(series: pd.Series) -> np.ndarray:
    parsed = pd.to_datetime(series)
    if parsed.isna().any():
        raise ValueError("TX_DATETIME must not contain missing values")
    return pd.DatetimeIndex(parsed).as_unit("ns").asi8


def _validate_history_frame(
    df: pd.DataFrame,
    *,
    require_labels: bool,
    require_unique_ids: bool = True,
) -> None:
    required = {"TRANSACTION_ID", "TX_DATETIME", "CUSTOMER_ID", "TERMINAL_ID", "TX_AMOUNT"}
    if require_labels:
        required.add("TX_FRAUD")
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    if df[["TRANSACTION_ID", "CUSTOMER_ID", "TERMINAL_ID"]].isna().any().any():
        raise ValueError("Identifier columns must not contain missing values")
    if require_unique_ids and df["TRANSACTION_ID"].duplicated().any():
        raise ValueError("TRANSACTION_ID must be unique")

    amounts = df["TX_AMOUNT"].to_numpy(dtype=np.float64)
    if not np.isfinite(amounts).all() or (amounts < 0).any():
        raise ValueError("TX_AMOUNT must contain finite nonnegative values")

    if require_labels:
        frauds = df["TX_FRAUD"]
        if frauds.isna().any() or not frauds.isin([0, 1]).all():
            raise ValueError("TX_FRAUD must contain only 0 or 1")


def compute_historical_features(
    df: pd.DataFrame,
    *,
    include_label_features: bool = True,
    label_delay_days: int = DEFAULT_LABEL_DELAY_DAYS,
) -> pd.DataFrame:
    """Compute point-in-time historical features for every row in `df`.

    All windows strictly use historical events `s < t`. Label-based terminal
    history additionally requires matured labels `s + label_delay_days <= t`.
    """
    if label_delay_days < 0:
        raise ValueError("label_delay_days must be nonnegative")
    if df.empty:
        cols = [
            "TX_AMOUNT",
            "customer_tx_count_24h",
            "customer_tx_amount_mean_7d",
            "terminal_tx_count_24h",
        ]
        if include_label_features:
            cols.append("terminal_fraud_count_30d")
        return pd.DataFrame(columns=cols, index=df.index)

    _validate_history_frame(df, require_labels=include_label_features)
    ts = _timestamps_ns(df["TX_DATETIME"])
    amounts = df["TX_AMOUNT"].to_numpy(dtype=np.float64)
    customers = df["CUSTOMER_ID"].to_numpy(dtype=np.int64)
    terminals = df["TERMINAL_ID"].to_numpy(dtype=np.int64)
    tx_ids = df["TRANSACTION_ID"].to_numpy(dtype=np.int64)

    n = len(df)
    cust_count_24h = np.zeros(n, dtype=np.int64)
    cust_mean_7d = np.full(n, np.nan, dtype=np.float64)

    order_c = np.lexsort((tx_ids, ts, customers))
    c_sorted = customers[order_c]
    ts_c = ts[order_c]
    amt_c = amounts[order_c]
    cuts_c = np.flatnonzero(np.diff(c_sorted)) + 1
    starts_c = np.concatenate(([0], cuts_c))
    ends_c = np.concatenate((cuts_c, [n]))

    c_cnt_sorted = np.zeros(n, dtype=np.int64)
    c_mean_sorted = np.full(n, np.nan, dtype=np.float64)
    fsum = math.fsum

    for start, end in zip(starts_c, ends_c, strict=True):
        t_slice = ts_c[start:end]
        a_list = amt_c[start:end].tolist()
        right = np.searchsorted(t_slice, t_slice, side="left")
        left_24h = np.searchsorted(t_slice, t_slice - WINDOW_24H_NS, side="left")
        left_7d = np.searchsorted(t_slice, t_slice - WINDOW_7D_NS, side="left")
        c_cnt_sorted[start:end] = right - left_24h
        for idx in range(end - start):
            li = int(left_7d[idx])
            ri = int(right[idx])
            if ri > li:
                c_mean_sorted[start + idx] = fsum(a_list[li:ri]) / (ri - li)

    cust_count_24h[order_c] = c_cnt_sorted
    cust_mean_7d[order_c] = c_mean_sorted

    term_count_24h = np.zeros(n, dtype=np.int64)
    term_fraud_30d = np.zeros(n, dtype=np.int64) if include_label_features else None

    order_t = np.lexsort((tx_ids, ts, terminals))
    t_sorted = terminals[order_t]
    ts_t = ts[order_t]
    cuts_t = np.flatnonzero(np.diff(t_sorted)) + 1
    starts_t = np.concatenate(([0], cuts_t))
    ends_t = np.concatenate((cuts_t, [n]))

    t_cnt_sorted = np.zeros(n, dtype=np.int64)
    if include_label_features:
        frauds = df["TX_FRAUD"].to_numpy(dtype=np.int64)
        fr_t = frauds[order_t]
        t_fr_sorted = np.zeros(n, dtype=np.int64)
        delay_ns = label_delay_days * DAY_NS
    else:
        fr_t = None
        t_fr_sorted = None
        delay_ns = 0

    for start, end in zip(starts_t, ends_t, strict=True):
        t_slice = ts_t[start:end]
        right_24h = np.searchsorted(t_slice, t_slice, side="left")
        left_24h = np.searchsorted(t_slice, t_slice - WINDOW_24H_NS, side="left")
        t_cnt_sorted[start:end] = right_24h - left_24h

        if include_label_features and fr_t is not None and t_fr_sorted is not None:
            f_slice = fr_t[start:end]
            pref_f = np.concatenate(([0], np.cumsum(f_slice)))
            left_30d = np.searchsorted(t_slice, t_slice - WINDOW_30D_NS, side="left")
            right_matured = np.minimum(
                right_24h,
                np.searchsorted(t_slice, t_slice - delay_ns, side="right"),
            )
            valid = right_matured > left_30d
            counts = np.zeros(end - start, dtype=np.int64)
            counts[valid] = pref_f[right_matured[valid]] - pref_f[left_30d[valid]]
            t_fr_sorted[start:end] = counts

    term_count_24h[order_t] = t_cnt_sorted
    result = pd.DataFrame(
        {
            "TX_AMOUNT": amounts,
            "customer_tx_count_24h": cust_count_24h,
            "customer_tx_amount_mean_7d": cust_mean_7d,
            "terminal_tx_count_24h": term_count_24h,
        },
        index=df.index,
    )
    if include_label_features and term_fraud_30d is not None and t_fr_sorted is not None:
        term_fraud_30d[order_t] = t_fr_sorted
        result["terminal_fraud_count_30d"] = term_fraud_30d
    return result


def compute_point_in_time_features_for_event(
    history_df: pd.DataFrame,
    *,
    event_time: pd.Timestamp | str,
    amount: float,
    customer_id: int,
    terminal_id: int,
    include_label_features: bool = True,
    label_delay_days: int = DEFAULT_LABEL_DELAY_DAYS,
) -> dict[str, float | None]:
    """Compute raw point-in-time features for a single event from `history_df`."""
    if label_delay_days < 0:
        raise ValueError("label_delay_days must be nonnegative")
    amount_val = finite_number(amount, "TX_AMOUNT")
    if amount_val < 0:
        raise ValueError("TX_AMOUNT must be nonnegative")
    ts_target = pd.Timestamp(event_time)
    if pd.isna(ts_target):
        raise ValueError("event_time must be a valid timestamp")
    t_ns = int(ts_target.as_unit("ns").value)

    _validate_history_frame(
        history_df,
        require_labels=include_label_features,
        require_unique_ids=False,
    )

    cust_rows = history_df.loc[history_df["CUSTOMER_ID"].eq(customer_id)]
    if cust_rows.empty:
        cust_count_24h = 0
        cust_mean_7d: float | None = None
    else:
        ts_c = _timestamps_ns(cust_rows["TX_DATETIME"])
        cust_count_24h = int(((ts_c >= t_ns - WINDOW_24H_NS) & (ts_c < t_ns)).sum())
        mask_7d = (ts_c >= t_ns - WINDOW_7D_NS) & (ts_c < t_ns)
        if mask_7d.any():
            selected_amounts = cust_rows["TX_AMOUNT"].to_numpy(dtype=np.float64)[mask_7d]
            cust_mean_7d = math.fsum(selected_amounts.tolist()) / len(selected_amounts)
        else:
            cust_mean_7d = None

    term_rows = history_df.loc[history_df["TERMINAL_ID"].eq(terminal_id)]
    if term_rows.empty:
        term_count_24h = 0
        term_fraud_30d = 0
    else:
        ts_t = _timestamps_ns(term_rows["TX_DATETIME"])
        term_count_24h = int(((ts_t >= t_ns - WINDOW_24H_NS) & (ts_t < t_ns)).sum())
        if include_label_features:
            delay_ns = label_delay_days * DAY_NS
            mask_30d = (ts_t >= t_ns - WINDOW_30D_NS) & (ts_t < t_ns) & (ts_t <= t_ns - delay_ns)
            term_fraud_30d = int(term_rows["TX_FRAUD"].to_numpy(dtype=np.int64)[mask_30d].sum())
        else:
            term_fraud_30d = 0

    features: dict[str, float | None] = {
        "TX_AMOUNT": amount_val,
        "customer_tx_count_24h": float(cust_count_24h),
        "customer_tx_amount_mean_7d": cust_mean_7d,
        "terminal_tx_count_24h": float(term_count_24h),
    }
    if include_label_features:
        features["terminal_fraud_count_30d"] = float(term_fraud_30d)
    return features


def compute_operation_historical_features(
    history_df: pd.DataFrame,
    operation_id: str | int,
    *,
    include_label_features: bool = True,
    label_delay_days: int = DEFAULT_LABEL_DELAY_DAYS,
) -> dict[str, float | None]:
    """Compute raw point-in-time features for `operation_id` inside `history_df`."""
    _validate_history_frame(
        history_df,
        require_labels=include_label_features,
        require_unique_ids=True,
    )
    target_id = int(str(operation_id).strip())
    matches = history_df.loc[history_df["TRANSACTION_ID"].eq(target_id)]
    if matches.empty:
        raise KeyError(f"Operation {operation_id!r} not found")
    row = matches.iloc[0]
    return compute_point_in_time_features_for_event(
        history_df,
        event_time=row["TX_DATETIME"],
        amount=float(row["TX_AMOUNT"]),
        customer_id=int(row["CUSTOMER_ID"]),
        terminal_id=int(row["TERMINAL_ID"]),
        include_label_features=include_label_features,
        label_delay_days=label_delay_days,
    )


@dataclass(frozen=True)
class FeaturePreprocessor:
    """Train-fitted missing-value handler and validator for a feature schema."""

    config_id: str
    feature_schema_version: str
    features: tuple[str, ...]
    imputation_strategy: str
    impute_values: dict[str, float]
    label_delay_days: int = DEFAULT_LABEL_DELAY_DAYS

    @classmethod
    def fit(
        cls,
        train_features: pd.DataFrame,
        config: FeatureConfig,
        *,
        strategy: str = "median",
        label_delay_days: int = DEFAULT_LABEL_DELAY_DAYS,
    ) -> FeaturePreprocessor:
        if strategy not in {"median", "mean"}:
            raise ValueError(f"Unsupported imputation strategy: {strategy}")
        missing_cols = sorted(set(config.features) - set(train_features.columns))
        if missing_cols:
            raise ValueError(f"Missing columns in train_features: {', '.join(missing_cols)}")

        impute_values: dict[str, float] = {}
        for name in config.features:
            series = train_features[name]
            if name in NULLABLE_FEATURES:
                valid = series.dropna().to_numpy(dtype=np.float64)
                if len(valid) == 0:
                    raise ValueError(f"Cannot fit imputer for {name}: all train values are missing")
                if not np.isfinite(valid).all() or (valid < 0).any():
                    raise ValueError(f"{name} must contain finite nonnegative values")
                fill = float(np.median(valid) if strategy == "median" else np.mean(valid))
                impute_values[name] = fill
            else:
                values = series.to_numpy(dtype=np.float64)
                if not np.isfinite(values).all() or (values < 0).any():
                    raise ValueError(f"{name} must contain finite nonnegative values")
        return cls(
            config_id=config.config_id,
            feature_schema_version=config.feature_schema_version,
            features=config.features,
            imputation_strategy=strategy,
            impute_values=impute_values,
            label_delay_days=label_delay_days,
        )

    def to_schema_dict(self) -> dict[str, object]:
        return {
            "config_id": self.config_id,
            "feature_schema_version": self.feature_schema_version,
            "features": list(self.features),
            "imputation_strategy": self.imputation_strategy,
            "impute_values": dict(self.impute_values),
            "label_delay_days": self.label_delay_days,
            "feature_definitions": {name: FEATURE_DEFINITIONS[name] for name in self.features},
        }

    @classmethod
    def from_schema_dict(cls, payload: Mapping[str, object]) -> FeaturePreprocessor:
        config_id = str(payload["config_id"])
        config = get_feature_config(config_id)
        features = tuple(str(name) for name in payload["features"])
        if features != config.features:
            raise ValueError("Feature list in schema does not match configuration")
        if payload["feature_schema_version"] != config.feature_schema_version:
            raise ValueError("Incompatible feature_schema_version")
        raw_impute = payload["impute_values"]
        if not isinstance(raw_impute, Mapping):
            raise ValueError("impute_values must be a mapping")
        impute_values = {
            str(key): finite_number(val, f"impute_values[{key}]") for key, val in raw_impute.items()
        }
        expected_nullable = [name for name in features if name in NULLABLE_FEATURES]
        if sorted(impute_values) != sorted(expected_nullable):
            raise ValueError("impute_values keys do not match nullable features")
        for key, val in impute_values.items():
            if val < 0:
                raise ValueError(f"impute_values[{key}] must be nonnegative")
        return cls(
            config_id=config_id,
            feature_schema_version=config.feature_schema_version,
            features=features,
            imputation_strategy=str(payload["imputation_strategy"]),
            impute_values=impute_values,
            label_delay_days=int(payload["label_delay_days"]),
        )

    def transform_row(
        self, raw_features: Mapping[str, float | int | None]
    ) -> tuple[dict[str, float | None], dict[str, float], list[float]]:
        """Validate and transform one raw feature mapping for offline/API inference."""
        raw_out: dict[str, float | None] = {}
        transformed_out: dict[str, float] = {}
        vector: list[float] = []
        for name in self.features:
            if name not in raw_features:
                raise ValueError(f"Missing required feature: {name}")
            value = raw_features[name]
            if isinstance(value, np.bool_):
                raise ValueError(f"{name} must be a finite number")
            if isinstance(value, np.integer):
                value = int(value)
            elif isinstance(value, np.floating):
                value = float(value)
            is_missing = value is None or (isinstance(value, float) and math.isnan(value))
            if is_missing:
                if name not in NULLABLE_FEATURES:
                    raise ValueError(f"{name} must be a finite number")
                raw_out[name] = None
                filled = self.impute_values[name]
                transformed_out[name] = filled
                vector.append(filled)
                continue
            num = finite_number(value, name)
            if name in NONNEGATIVE_FEATURES and num < 0:
                raise ValueError(f"{name} must be nonnegative")
            raw_out[name] = num
            transformed_out[name] = num
            vector.append(num)
        return raw_out, transformed_out, vector

    def transform_frame(self, raw_df: pd.DataFrame) -> pd.DataFrame:
        """Validate and transform a DataFrame of raw features in exact schema order."""
        missing_cols = sorted(set(self.features) - set(raw_df.columns))
        if missing_cols:
            raise ValueError(f"Missing required feature columns: {', '.join(missing_cols)}")

        transformed: dict[str, np.ndarray] = {}
        for name in self.features:
            arr = raw_df[name].to_numpy(dtype=np.float64, copy=True)
            if name in NULLABLE_FEATURES:
                nan_mask = np.isnan(arr)
                non_nan = arr[~nan_mask]
                if not np.isfinite(non_nan).all() or (non_nan < 0).any():
                    raise ValueError(f"{name} must contain finite nonnegative values or NaN")
                arr[nan_mask] = self.impute_values[name]
            else:
                if not np.isfinite(arr).all() or (arr < 0).any():
                    raise ValueError(f"{name} must contain finite nonnegative values")
            transformed[name] = arr
        return pd.DataFrame(transformed, index=raw_df.index)
