"""Train, evaluate and export the baseline integration bundle for MLAF-8."""

import argparse
import hashlib
import json
import platform
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import sklearn
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score

from antifraud.evaluation.queue import evaluate_queue, select_daily_top_k
from antifraud.models.baseline_bundle import (
    DECISION_RULE,
    FEATURE_SCHEMA_VERSION,
    MODEL_FORMAT,
    load_baseline_bundle,
    logistic_score,
    sha256_file,
)

FEATURES = ["TX_AMOUNT"]
SPLIT = {
    "train": ("2018-05-01", "2018-07-01"),
    "validation": ("2018-07-08", "2018-08-01"),
    "test": ("2018-08-08", "2018-10-01"),
}
LABEL_DELAY_DAYS = 7


def load_data(csv_path: Path, manifest_path: Path) -> tuple[pd.DataFrame, str]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest["task"], manifest["stage"]) != ("MLAF-12", "full"):
        raise ValueError("Expected the full MLAF-12 data manifest")
    run = manifest["runs"][0]
    version = sha256_file(csv_path)
    if version != run["sha256"]:
        raise ValueError("CSV SHA-256 mismatch with MLAF-12 manifest")
    df = pd.read_csv(
        csv_path,
        usecols=["TRANSACTION_ID", "TX_DATETIME", "TX_AMOUNT", "TX_FRAUD", "TX_FRAUD_SCENARIO"],
        parse_dates=["TX_DATETIME"],
    )
    if len(df) != run["rows"]:
        raise ValueError("CSV row count differs from the manifest")
    return df, version


def evaluate(scored: pd.DataFrame) -> dict:
    queue = select_daily_top_k(scored)
    tp, fp, fn, precision, recall = evaluate_queue(scored, queue)
    by_scenario = {}
    for scenario in (1, 2, 3):
        fraud = scored["TX_FRAUD"].eq(1) & scored["TX_FRAUD_SCENARIO"].eq(scenario)
        total = int(fraud.sum())
        found = int((queue["TX_FRAUD"].eq(1) & queue["TX_FRAUD_SCENARIO"].eq(scenario)).sum())
        by_scenario[str(scenario)] = {
            "fraud": total,
            "tp": found,
            "recall": found / total if total else None,
        }
    return {
        "rows": len(scored),
        "fraud": tp + fn,
        "fraud_rate": (tp + fn) / len(scored),
        "k": len(queue),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": len(scored) - tp - fp - fn,
        "precision_at_k": precision,
        "recall_at_k": recall,
        "average_precision": float(average_precision_score(scored["TX_FRAUD"], scored["score"])),
        "by_scenario": by_scenario,
    }


def threshold_metrics(scored: pd.DataFrame, threshold: float) -> dict:
    selected = scored.loc[scored["score"].ge(threshold)]
    tp, fp, fn, precision, recall = evaluate_queue(scored, selected)
    return {
        "selected": len(selected),
        "selected_rate": len(selected) / len(scored),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": len(scored) - tp - fp - fn,
        "precision": precision,
        "recall": recall,
    }


def window(df: pd.DataFrame, name: str) -> pd.DataFrame:
    start, end = map(pd.Timestamp, SPLIT[name])
    return df.loc[df["TX_DATETIME"].between(start, end, inclusive="left")].copy()


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def score_amounts(frame: pd.DataFrame, model: LogisticRegression) -> np.ndarray:
    scores = np.fromiter(
        (
            logistic_score(amount, float(model.coef_[0, 0]), float(model.intercept_[0]))
            for amount in frame["TX_AMOUNT"]
        ),
        dtype=float,
    )
    np.testing.assert_allclose(
        scores, model.predict_proba(frame[FEATURES])[:, 1], atol=1e-12, rtol=0
    )
    return scores


def build_bundle(csv_path: Path, manifest_path: Path, output: Path) -> dict:
    if output.exists():
        raise FileExistsError(f"Bundle output already exists: {output}")
    data, dataset_version = load_data(csv_path, manifest_path)
    train, validation = window(data, "train"), window(data, "validation")
    delay = timedelta(days=LABEL_DELAY_DAYS)
    if train["TX_DATETIME"].max() + delay > pd.Timestamp(SPLIT["validation"][0]):
        raise ValueError("Train labels have not matured before validation")
    if validation["TX_DATETIME"].max() + delay > pd.Timestamp(SPLIT["test"][0]):
        raise ValueError("Validation labels have not matured before test")

    model = LogisticRegression(solver="lbfgs", max_iter=1000)
    model.fit(train[FEATURES], train["TX_FRAUD"])
    if model.classes_.tolist() != [0, 1]:
        raise ValueError("Expected binary target with positive class 1")
    validation["score"] = score_amounts(validation, model)
    reference_budget = len(select_daily_top_k(validation))
    # Freeze the global API cutoff at the K-th validation score.
    threshold = float(validation["score"].nlargest(reference_budget).iloc[-1])
    model_payload = {
        "coefficient": float(model.coef_[0, 0]),
        "intercept": float(model.intercept_[0]),
    }

    # Persist the chosen settings before scoring the test window.
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        stage = Path(staging)
        write_json(stage / "model.json", model_payload)
        model_sha256 = sha256_file(stage / "model.json")
        version_input = f"{dataset_version}:{model_sha256}:{threshold!r}:{FEATURE_SCHEMA_VERSION}"
        model_version = (
            f"baseline-logreg-v1-{hashlib.sha256(version_input.encode()).hexdigest()[:12]}"
        )
        manifest = {
            "model_version": model_version,
            "model_format": MODEL_FORMAT,
            "model_sha256": model_sha256,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "dataset_version": dataset_version,
            "target_definition": "TX_FRAUD: synthetic FDH label, 1 = fraud",
            "positive_class": 1,
            "score_definition": "Logistic regression sigmoid for class 1, "
            "range [0, 1]; higher = higher review priority; calibration unverified",
            "features": FEATURES,
            "input_schema": {"TX_AMOUNT": {"type": "number", "minimum": 0, "finite": True}},
            "preprocessing": "identity; missing/unknown or invalid amount rejected",
            "threshold": threshold,
            "decision_rule": DECISION_RULE,
            "threshold_selection": {
                "window": "validation",
                "method": "K-th largest validation score, K = sum of daily ceil(1% * N_day); "
                "ties at threshold are all positive",
                "reference_k": reference_budget,
            },
            "daily_review_budget": 0.01,
            "label_delay_days": LABEL_DELAY_DAYS,
            "split": SPLIT,
            "evaluation_status": "working_protocol_pending_MLAF-2_and_MLAF-3",
            "model_parameters": {"solver": "lbfgs", "max_iter": 1000},
            "training_dependencies": {
                "python": platform.python_version(),
                "numpy": np.__version__,
                "pandas": pd.__version__,
                "scikit-learn": sklearn.__version__,
            },
            "runtime_dependencies": {"python": "3.12", "third_party": []},
            "artifacts": ["model.json", "manifest.json", "metrics.json", "verification.json"],
        }
        write_json(stage / "manifest.json", manifest)
        bundle = load_baseline_bundle(stage, dataset_version=dataset_version)
        scores = np.fromiter(
            (bundle.predict_score(amount) for amount in validation["TX_AMOUNT"]), dtype=float
        )
        np.testing.assert_array_equal(scores, validation["score"])
        sklearn_scores = model.predict_proba(validation[FEATURES])[:, 1]
        examples = []
        for index in (
            validation["score"].idxmin(),
            (validation["score"] - threshold).abs().idxmin(),
            validation["score"].idxmax(),
        ):
            row = validation.loc[index]
            examples.append(
                {
                    "operation_id": str(int(row["TRANSACTION_ID"])),
                    "amount": float(row["TX_AMOUNT"]),
                    "expected_score": float(row["score"]),
                    "expected_decision": bool(row["score"] >= threshold),
                }
            )
        write_json(
            stage / "verification.json",
            {
                "examples": examples,
                "score_absolute_tolerance": 1e-12,
                "validation_rows_compared": len(validation),
                "max_absolute_difference_vs_sklearn": float(
                    np.max(np.abs(scores - sklearn_scores))
                ),
            },
        )

        test = window(data, "test")
        test["score"] = score_amounts(test, model)
        metrics = {}
        for name, frame in (("validation", validation), ("test", test)):
            metrics[name] = {
                "amount": evaluate(frame.assign(score=frame["TX_AMOUNT"])),
                "logistic_regression": evaluate(frame),
                "logistic_regression_threshold": threshold_metrics(frame, threshold),
            }
        write_json(stage / "metrics.json", metrics)
        stage.rename(output)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path, help="Full FDH CSV from MLAF-12")
    parser.add_argument("--manifest", default=Path("docs/data/data-manifest-full.json"), type=Path)
    parser.add_argument("--output", required=True, type=Path, help="New bundle directory")
    args = parser.parse_args()
    manifest = build_bundle(args.csv, args.manifest, args.output)
    print(f"Created {args.output}: {manifest['model_version']}")


if __name__ == "__main__":
    main()
