"""Behavior and anti-leakage tests for MLAF-24 point-in-time historical features."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

from antifraud.features.historical import (  # noqa: E402
    FeaturePreprocessor,
    compute_historical_features,
    compute_operation_historical_features,
    get_feature_config,
)


def _frame(rows: list[dict[str, object]]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    df["TX_DATETIME"] = pd.to_datetime(df["TX_DATETIME"])
    return df


def test_strict_less_than_and_exact_window_boundaries() -> None:
    t = pd.Timestamp("2018-05-15 12:00:00").to_pydatetime()
    df = _frame(
        [
            # Outside 30d window
            {
                "TRANSACTION_ID": 1,
                "TX_DATETIME": t - timedelta(days=30, seconds=1),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 100.0,
                "TX_FRAUD": 1,
            },
            # Exact 30d left bound, matured fraud
            {
                "TRANSACTION_ID": 2,
                "TX_DATETIME": t - timedelta(days=30),
                "CUSTOMER_ID": 99,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 50.0,
                "TX_FRAUD": 1,
            },
            # Outside 7d customer window, inside 30d matured terminal window (not fraud)
            {
                "TRANSACTION_ID": 3,
                "TX_DATETIME": t - timedelta(days=7, seconds=1),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 999.0,
                "TX_FRAUD": 0,
            },
            # Exact 7d left bound for customer AND exact 7d maturation bound (s + 7d == t)
            {
                "TRANSACTION_ID": 4,
                "TX_DATETIME": t - timedelta(days=7),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 30.0,
                "TX_FRAUD": 1,
            },
            # Immature label by 1 second (s + 7d == t + 1s): NOT counted in terminal_fraud_count_30d
            {
                "TRANSACTION_ID": 5,
                "TX_DATETIME": t - timedelta(days=7) + timedelta(seconds=1),
                "CUSTOMER_ID": 99,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 40.0,
                "TX_FRAUD": 1,
            },
            # Outside 24h by 1 second, inside 7d for customer
            {
                "TRANSACTION_ID": 6,
                "TX_DATETIME": t - timedelta(hours=24, seconds=1),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 60.0,
                "TX_FRAUD": 1,
            },
            # Exact 24h left bound for both customer and terminal
            {
                "TRANSACTION_ID": 7,
                "TX_DATETIME": t - timedelta(hours=24),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 90.0,
                "TX_FRAUD": 1,
            },
            # Target transaction at t
            {
                "TRANSACTION_ID": 8,
                "TX_DATETIME": t,
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 25.0,
                "TX_FRAUD": 1,
            },
            # Simultaneous transaction at t: MUST be excluded (s < t strictly)
            {
                "TRANSACTION_ID": 9,
                "TX_DATETIME": t,
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 500.0,
                "TX_FRAUD": 1,
            },
            # Future transaction at t + 1s: MUST be excluded
            {
                "TRANSACTION_ID": 10,
                "TX_DATETIME": t + timedelta(seconds=1),
                "CUSTOMER_ID": 10,
                "TERMINAL_ID": 20,
                "TX_AMOUNT": 800.0,
                "TX_FRAUD": 1,
            },
        ]
    )

    feats = compute_historical_features(df, include_label_features=True, label_delay_days=7)
    row_target = feats.loc[df["TRANSACTION_ID"].eq(8)].iloc[0]
    row_simul = feats.loc[df["TRANSACTION_ID"].eq(9)].iloc[0]

    # For customer 10 at t:
    # - 24h window [t-24h, t): tx 7 only -> count = 1
    # - 7d window [t-7d, t): tx 4 (30), tx 6 (60), tx 7 (90) -> mean = 60.0
    assert row_target["customer_tx_count_24h"] == 1
    assert row_target["customer_tx_amount_mean_7d"] == pytest.approx(60.0, abs=0.0)
    # Simultaneous tx 9 at exact same t sees identical history (does NOT see tx 8!)
    assert row_simul["customer_tx_count_24h"] == 1
    assert row_simul["customer_tx_amount_mean_7d"] == pytest.approx(60.0, abs=0.0)

    # For terminal 20 at t:
    # - 24h window [t-24h, t): tx 7 only -> count = 1
    # - 30d matured fraud [t-30d, t-7d]: tx 2 (1) + tx 4 (1) = 2 (tx 1 too old, tx 5/6/7 immature)
    assert row_target["terminal_tx_count_24h"] == 1
    assert row_target["terminal_fraud_count_30d"] == 2
    assert row_simul["terminal_tx_count_24h"] == 1
    assert row_simul["terminal_fraud_count_30d"] == 2


def test_empty_history_and_immature_only_history() -> None:
    t = pd.Timestamp("2018-05-10 08:00:00").to_pydatetime()
    df = _frame(
        [
            # Immature fraud on terminal 200
            {
                "TRANSACTION_ID": 100,
                "TX_DATETIME": t - timedelta(days=2),
                "CUSTOMER_ID": 55,
                "TERMINAL_ID": 200,
                "TX_AMOUNT": 150.0,
                "TX_FRAUD": 1,
            },
            # First operation of customer 100 on terminal 200
            {
                "TRANSACTION_ID": 101,
                "TX_DATETIME": t,
                "CUSTOMER_ID": 100,
                "TERMINAL_ID": 200,
                "TX_AMOUNT": 12.5,
                "TX_FRAUD": 0,
            },
            # Customer 55 at t has tx 100 in 7d window (2d ago), none in 24h
            {
                "TRANSACTION_ID": 102,
                "TX_DATETIME": t,
                "CUSTOMER_ID": 55,
                "TERMINAL_ID": 300,
                "TX_AMOUNT": 18.0,
                "TX_FRAUD": 0,
            },
        ]
    )

    feats = compute_historical_features(df, include_label_features=True, label_delay_days=7)
    first_cust = feats.loc[df["TRANSACTION_ID"].eq(101)].iloc[0]
    assert first_cust["customer_tx_count_24h"] == 0
    assert math.isnan(first_cust["customer_tx_amount_mean_7d"])
    assert first_cust["terminal_tx_count_24h"] == 0
    assert first_cust["terminal_fraud_count_30d"] == 0

    second_cust = feats.loc[df["TRANSACTION_ID"].eq(102)].iloc[0]
    assert second_cust["customer_tx_count_24h"] == 0
    assert second_cust["customer_tx_amount_mean_7d"] == pytest.approx(150.0, abs=0.0)
    assert second_cust["terminal_tx_count_24h"] == 0
    assert second_cust["terminal_fraud_count_30d"] == 0


def test_label_leakage_invariance_and_label_free_config_b() -> None:
    t = pd.Timestamp("2018-06-01 10:00:00").to_pydatetime()
    base = _frame(
        [
            {
                "TRANSACTION_ID": 1,
                "TX_DATETIME": t - timedelta(days=10),
                "CUSTOMER_ID": 1,
                "TERMINAL_ID": 2,
                "TX_AMOUNT": 20.0,
                "TX_FRAUD": 1,
            },
            {
                "TRANSACTION_ID": 2,
                "TX_DATETIME": t - timedelta(days=3),
                "CUSTOMER_ID": 1,
                "TERMINAL_ID": 2,
                "TX_AMOUNT": 30.0,
                "TX_FRAUD": 0,
            },
            {
                "TRANSACTION_ID": 3,
                "TX_DATETIME": t,
                "CUSTOMER_ID": 1,
                "TERMINAL_ID": 2,
                "TX_AMOUNT": 40.0,
                "TX_FRAUD": 0,
            },
            {
                "TRANSACTION_ID": 4,
                "TX_DATETIME": t + timedelta(hours=1),
                "CUSTOMER_ID": 1,
                "TERMINAL_ID": 2,
                "TX_AMOUNT": 50.0,
                "TX_FRAUD": 0,
            },
        ]
    )

    # Flip immature (id=2), target (id=3), and future (id=4) labels.
    flipped = base.copy()
    flipped.loc[flipped["TRANSACTION_ID"].isin([2, 3, 4]), "TX_FRAUD"] = 1

    f_base = compute_historical_features(base, include_label_features=True)
    f_flip = compute_historical_features(flipped, include_label_features=True)
    pd.testing.assert_series_equal(
        f_base.loc[base["TRANSACTION_ID"].eq(3), "terminal_fraud_count_30d"],
        f_flip.loc[flipped["TRANSACTION_ID"].eq(3), "terminal_fraud_count_30d"],
    )

    # Config B works without TX_FRAUD column at all.
    no_labels = base.drop(columns=["TX_FRAUD"])
    f_no_labels = compute_historical_features(no_labels, include_label_features=False)
    assert "terminal_fraud_count_30d" not in f_no_labels.columns
    pd.testing.assert_frame_equal(f_no_labels, f_base.drop(columns=["terminal_fraud_count_30d"]))


def test_batch_and_single_operation_features_match_exactly() -> None:
    df = _frame(
        [
            {
                "TRANSACTION_ID": 11,
                "TX_DATETIME": "2018-05-01 00:00:00",
                "CUSTOMER_ID": 7,
                "TERMINAL_ID": 8,
                "TX_AMOUNT": 10.12,
                "TX_FRAUD": 1,
            },
            {
                "TRANSACTION_ID": 12,
                "TX_DATETIME": "2018-05-08 00:00:00",
                "CUSTOMER_ID": 7,
                "TERMINAL_ID": 8,
                "TX_AMOUNT": 25.34,
                "TX_FRAUD": 0,
            },
            {
                "TRANSACTION_ID": 13,
                "TX_DATETIME": "2018-05-08 12:00:00",
                "CUSTOMER_ID": 7,
                "TERMINAL_ID": 8,
                "TX_AMOUNT": 41.56,
                "TX_FRAUD": 0,
            },
            {
                "TRANSACTION_ID": 14,
                "TX_DATETIME": "2018-05-09 00:00:00",
                "CUSTOMER_ID": 9,
                "TERMINAL_ID": 8,
                "TX_AMOUNT": 5.00,
                "TX_FRAUD": 0,
            },
        ]
    )
    # Shuffle input order to ensure batch does not rely on pre-sorted rows.
    shuffled = df.sample(frac=1.0, random_state=42).reset_index(drop=True)
    batch = compute_historical_features(shuffled, include_label_features=True)

    for idx, row in shuffled.iterrows():
        op_feats = compute_operation_historical_features(
            shuffled, int(row["TRANSACTION_ID"]), include_label_features=True
        )
        for col in batch.columns:
            batch_val = batch.loc[idx, col]
            op_val = op_feats[col]
            if op_val is None:
                assert math.isnan(batch_val)
            else:
                assert float(batch_val) == op_val


def test_preprocessor_fit_transform_and_validation() -> None:
    cfg = get_feature_config("C")
    train_df = pd.DataFrame(
        {
            "TX_AMOUNT": [10.0, 20.0, 30.0, 40.0],
            "customer_tx_count_24h": [0, 1, 2, 3],
            "customer_tx_amount_mean_7d": [np.nan, 15.0, 25.0, 100.0],
            "terminal_tx_count_24h": [0, 0, 1, 2],
            "terminal_fraud_count_30d": [0, 0, 1, 0],
        }
    )
    preprocessor = FeaturePreprocessor.fit(train_df, cfg, strategy="median")
    assert preprocessor.impute_values == {"customer_tx_amount_mean_7d": 25.0}

    roundtrip = FeaturePreprocessor.from_schema_dict(preprocessor.to_schema_dict())
    raw, transformed, vec = roundtrip.transform_row(
        {
            "TX_AMOUNT": np.float64(50.0),
            "customer_tx_count_24h": np.int64(0),
            "customer_tx_amount_mean_7d": None,
            "terminal_tx_count_24h": 0,
            "terminal_fraud_count_30d": 0,
        }
    )
    assert raw["customer_tx_amount_mean_7d"] is None
    assert transformed["customer_tx_amount_mean_7d"] == 25.0
    assert vec == [50.0, 0.0, 25.0, 0.0, 0.0]

    with pytest.raises(ValueError, match="TX_AMOUNT"):
        roundtrip.transform_row(
            {
                "TX_AMOUNT": float("nan"),
                "customer_tx_count_24h": 0,
                "customer_tx_amount_mean_7d": 10.0,
                "terminal_tx_count_24h": 0,
                "terminal_fraud_count_30d": 0,
            }
        )

    with pytest.raises(ValueError, match="nonnegative"):
        roundtrip.transform_row(
            {
                "TX_AMOUNT": 10.0,
                "customer_tx_count_24h": -1,
                "customer_tx_amount_mean_7d": 10.0,
                "terminal_tx_count_24h": 0,
                "terminal_fraud_count_30d": 0,
            }
        )
