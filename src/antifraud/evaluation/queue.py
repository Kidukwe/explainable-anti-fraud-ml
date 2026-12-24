"""Daily top-1% selection and aggregate metrics from MLAF-1."""

from math import ceil

import pandas as pd


def select_daily_top_k(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["day"] = df["TX_DATETIME"].dt.normalize()
    if df.empty:
        return df

    selected_days = []
    for _, day_df in df.groupby("day"):
        k = ceil(len(day_df) * 0.01)
        sorted_day = day_df.sort_values(
            by=["score", "TRANSACTION_ID"],
            ascending=[False, True],
        )
        selected_days.append(sorted_day.head(k))
    return pd.concat(selected_days, ignore_index=True)


def evaluate_queue(
    all_df: pd.DataFrame, queue_df: pd.DataFrame
) -> tuple[int, int, int, float | None, float | None]:
    tp = int(queue_df["TX_FRAUD"].sum())
    fp = len(queue_df) - tp
    fn = int(all_df["TX_FRAUD"].sum()) - tp
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    return tp, fp, fn, precision, recall
