"""Compare CatBoost and the MLAF-4 baseline, then export the chosen model."""

import argparse
import hashlib
import json
import platform
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import catboost
import numpy as np
import pandas as pd
import sklearn
from catboost import CatBoostClassifier, Pool
from sklearn.metrics import average_precision_score

from antifraud.evaluation.queue import evaluate_queue, select_daily_top_k
from antifraud.models.baseline_bundle import (
    DECISION_RULE,
    FEATURE_SCHEMA_VERSION,
    load_baseline_bundle,
    sha256_file,
)
from antifraud.models.catboost_bundle import FEATURES, MODEL_FORMAT, load_catboost_bundle

SPLIT = {
    "train": ["2018-05-01", "2018-07-01"],
    "validation": ["2018-07-08", "2018-08-01"],
    "test": ["2018-08-08", "2018-10-01"],
}
LABEL_DELAY_DAYS = 7
BASE_PARAMETERS = {
    "iterations": 250,
    "learning_rate": 0.05,
    "loss_function": "Logloss",
    "random_seed": 42,
    "task_type": "CPU",
    "thread_count": 4,
    "allow_writing_files": False,
    "verbose": False,
}
CANDIDATE_DEPTHS = (4, 6)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def load_data(csv_path: Path, manifest_path: Path) -> tuple[pd.DataFrame, str]:
    manifest = read_json(manifest_path)
    if (manifest["task"], manifest["stage"]) != ("MLAF-12", "full"):
        raise ValueError("Expected the full MLAF-12 manifest")
    run = manifest["runs"][0]
    dataset_version = sha256_file(csv_path)
    if dataset_version != run["sha256"]:
        raise ValueError("CSV SHA-256 mismatch")
    data = pd.read_csv(
        csv_path,
        usecols=["TRANSACTION_ID", "TX_DATETIME", "TX_AMOUNT", "TX_FRAUD", "TX_FRAUD_SCENARIO"],
        parse_dates=["TX_DATETIME"],
    )
    if len(data) != run["rows"]:
        raise ValueError("CSV row count differs from manifest")
    if not np.isfinite(data["TX_AMOUNT"]).all() or data["TX_AMOUNT"].lt(0).any():
        raise ValueError("TX_AMOUNT must contain finite nonnegative values")
    return data, dataset_version


def window(data: pd.DataFrame, name: str) -> pd.DataFrame:
    start, end = map(pd.Timestamp, SPLIT[name])
    return data.loc[data["TX_DATETIME"].between(start, end, inclusive="left")].copy()


def evaluate(data: pd.DataFrame, scores: np.ndarray, threshold: float | None = None) -> dict:
    scored = data.assign(score=scores)
    if not np.isfinite(scores).all():
        raise ValueError("Non-finite model scores")
    queue = select_daily_top_k(scored)
    tp, fp, fn, precision, recall = evaluate_queue(scored, queue)
    scenarios = {}
    for scenario in (1, 2, 3):
        fraud = data["TX_FRAUD"].eq(1) & data["TX_FRAUD_SCENARIO"].eq(scenario)
        found = queue["TX_FRAUD"].eq(1) & queue["TX_FRAUD_SCENARIO"].eq(scenario)
        total, detected = int(fraud.sum()), int(found.sum())
        scenarios[str(scenario)] = {
            "fraud": total,
            "tp": detected,
            "recall": detected / total if total else None,
        }
    result = {
        "rows": len(data),
        "fraud": tp + fn,
        "prevalence": (tp + fn) / len(data),
        "k": len(queue),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": len(data) - tp - fp - fn,
        "precision_at_k": precision,
        "recall_at_k": recall,
        "average_precision": float(average_precision_score(data["TX_FRAUD"], scores)),
        "by_scenario": scenarios,
    }
    if threshold is not None:
        above = scored.loc[scored["score"].ge(threshold)]
        tp, fp, fn, precision, recall = evaluate_queue(scored, above)
        result["threshold_metrics"] = {
            "selected": len(above),
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": len(data) - tp - fp - fn,
            "precision": precision,
            "recall": recall,
        }
    return result


def build_bundle(csv: Path, data_manifest: Path, baseline_directory: Path, output: Path) -> dict:
    if output.exists():
        raise FileExistsError(output)
    data, dataset_version = load_data(csv, data_manifest)
    baseline = load_baseline_bundle(baseline_directory, dataset_version=dataset_version)
    baseline_manifest = read_json(baseline_directory / "manifest.json")
    if (
        baseline_manifest["split"] != SPLIT
        or baseline_manifest["daily_review_budget"] != 0.01
        or baseline_manifest["label_delay_days"] != LABEL_DELAY_DAYS
    ):
        raise ValueError("Baseline and CatBoost evaluation configurations differ")
    train, validation = window(data, "train"), window(data, "validation")
    delay = timedelta(days=LABEL_DELAY_DAYS)
    if train["TX_DATETIME"].max() + delay > pd.Timestamp(SPLIT["validation"][0]) or validation[
        "TX_DATETIME"
    ].max() + delay > pd.Timestamp(SPLIT["test"][0]):
        raise ValueError("Labels have not matured before the next evaluation window")

    print(
        f"Dataset {dataset_version}; train={len(train)}, validation={len(validation)}", flush=True
    )
    candidates = []
    for depth in CANDIDATE_DEPTHS:
        model = CatBoostClassifier(**BASE_PARAMETERS, depth=depth)
        model.fit(train[FEATURES], train["TX_FRAUD"])
        if model.classes_.tolist() != [0, 1]:
            raise ValueError("Expected positive class 1")
        scores = model.predict_proba(validation[FEATURES])[:, 1]
        metrics = evaluate(validation, scores)
        candidates.append((depth, model, scores, metrics))
        print(
            f"depth={depth}: recall={metrics['recall_at_k']:.6f}, "
            f"AP={metrics['average_precision']:.6f}",
            flush=True,
        )
    depth, model, validation_scores, selection_metrics = max(
        candidates,
        key=lambda item: (
            item[3]["recall_at_k"],
            item[3]["average_precision"],
            -item[0],
        ),
    )
    # The entire model, features, and global threshold are now fixed before test.
    k = selection_metrics["k"]
    threshold = float(pd.Series(validation_scores).nlargest(k).iloc[-1])
    print(f"Frozen depth={depth}, threshold={threshold!r}", flush=True)

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        stage = Path(staging)
        model.save_model(str(stage / "model.cbm"), format="cbm")
        model_sha = sha256_file(stage / "model.cbm")
        version_input = f"{dataset_version}:{model_sha}:{threshold!r}:{FEATURE_SCHEMA_VERSION}"
        model_version = (
            f"catboost-amount-v1-{hashlib.sha256(version_input.encode()).hexdigest()[:12]}"
        )
        manifest = {
            "model_version": model_version,
            "model_format": MODEL_FORMAT,
            "model_sha256": model_sha,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "dataset_version": dataset_version,
            "baseline_model_version": baseline.model_version,
            "baseline_status": "MLAF-4 candidate pending independent acceptance",
            "target_definition": "TX_FRAUD: synthetic FDH label, 1 = fraud",
            "positive_class": 1,
            "score_definition": "CatBoost predict_proba for class 1; range [0, 1]; "
            "higher = higher review priority; calibration unverified",
            "features": FEATURES,
            "input_schema": {"TX_AMOUNT": {"type": "number", "minimum": 0, "finite": True}},
            "preprocessing": "identity; invalid or missing amount rejected",
            "threshold": threshold,
            "decision_rule": DECISION_RULE,
            "threshold_selection": {
                "window": "validation",
                "method": "K-th largest validation score; K = sum of daily ceil(1% * N_day); "
                "all ties at cutoff positive",
                "reference_k": k,
            },
            "daily_review_budget": 0.01,
            "label_delay_days": LABEL_DELAY_DAYS,
            "split": SPLIT,
            "model_parameters": {**BASE_PARAMETERS, "depth": depth},
            "model_selection": "validation recall@K, then AP, then smaller depth",
            "evaluation_status": "working protocol; MLAF-2/3 and baseline acceptance pending",
            "training_dependencies": {
                "python": platform.python_version(),
                "numpy": np.__version__,
                "pandas": pd.__version__,
                "scikit-learn": sklearn.__version__,
                "catboost": catboost.__version__,
            },
            "runtime_dependencies": {"python": "3.12", "catboost": catboost.__version__},
            "shap": {
                "method": "CatBoost native ShapValues",
                "output_scale": "raw_margin",
                "positive_class": 1,
                "background": "native tree path dependent, no external reference data",
                "additivity_absolute_tolerance": 1e-8,
            },
            "artifacts": ["model.cbm", "manifest.json", "metrics.json", "verification.json"],
        }
        write_json(stage / "manifest.json", manifest)
        bundle = load_catboost_bundle(stage, dataset_version=dataset_version)
        loaded_scores = bundle.model.predict_proba(validation[FEATURES])[:, 1]
        np.testing.assert_allclose(validation_scores, loaded_scores, rtol=0, atol=1e-12)

        indices = list(
            dict.fromkeys(
                [
                    int(np.argmin(validation_scores)),
                    int(np.argmin(np.abs(validation_scores - threshold))),
                    int(np.argmax(validation_scores)),
                ]
            )
        )
        examples = validation.iloc[indices]
        pool = Pool(examples[FEATURES])
        shap_values = bundle.model.get_feature_importance(pool, type="ShapValues")
        margins = bundle.model.predict(pool, prediction_type="RawFormulaVal")
        np.testing.assert_allclose(shap_values.sum(axis=1), margins, rtol=0, atol=1e-8)
        verification = []
        for position, index in enumerate(indices):
            row = validation.iloc[index]
            amount = float(row["TX_AMOUNT"])
            score = bundle.predict_score(amount)
            np.testing.assert_allclose(score, loaded_scores[index], rtol=0, atol=1e-12)
            verification.append(
                {
                    "operation_id": str(int(row["TRANSACTION_ID"])),
                    "amount": amount,
                    "expected_score": score,
                    "expected_decision": score >= threshold,
                    "raw_margin": float(margins[position]),
                    "base_value": float(shap_values[position, -1]),
                    "contribution": float(shap_values[position, 0]),
                }
            )
        write_json(
            stage / "verification.json",
            {
                "examples": verification,
                "validation_rows_compared": len(validation),
                "score_absolute_tolerance": 1e-12,
                "max_shap_additivity_error": float(
                    np.max(np.abs(shap_values.sum(axis=1) - margins))
                ),
            },
        )

        test = window(data, "test")
        comparison = {
            "validation_candidates": [
                {"depth": item[0], "daily_queue": item[3]} for item in candidates
            ],
        }
        frozen_baseline_metrics = read_json(baseline_directory / "metrics.json")
        for name, frame in (("validation", validation), ("test", test)):
            original_score = model.predict_proba(frame[FEATURES])[:, 1]
            boost_score = bundle.model.predict_proba(frame[FEATURES])[:, 1]
            np.testing.assert_allclose(original_score, boost_score, rtol=0, atol=1e-12)
            baseline_scores = np.fromiter(
                (baseline.predict_score(amount) for amount in frame["TX_AMOUNT"]), dtype=float
            )
            baseline_values = evaluate(frame, baseline_scores, baseline.threshold)
            saved_baseline = frozen_baseline_metrics[name]["logistic_regression"]
            for key in ("rows", "fraud", "k", "tp", "fp", "fn", "tn"):
                if baseline_values[key] != saved_baseline[key]:
                    raise ValueError(f"Baseline differs from MLAF-4 at {name}/{key}")
            np.testing.assert_allclose(
                baseline_values["average_precision"],
                saved_baseline["average_precision"],
                rtol=0,
                atol=1e-12,
            )
            comparison[name] = {
                "baseline": baseline_values,
                "catboost": evaluate(frame, boost_score, threshold),
            }
        write_json(stage / "metrics.json", comparison)
        stage.rename(output)
    print(f"Exported {model_version} to {output}", flush=True)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--baseline-bundle", required=True, type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("docs/data/data-manifest-full.json"))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build_bundle(args.csv, args.manifest, args.baseline_bundle, args.output)


if __name__ == "__main__":
    main()
