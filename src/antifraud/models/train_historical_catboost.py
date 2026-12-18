"""Compare CatBoost historical configurations A, B, and C, then export the selected bundle."""

from __future__ import annotations

import argparse
import hashlib
import platform
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import catboost
import numpy as np
import pandas as pd
import sklearn
from catboost import CatBoostClassifier

from antifraud.features.historical import (
    FEATURE_CONFIGS,
    FeatureConfig,
    FeaturePreprocessor,
    compute_historical_features,
)
from antifraud.models.baseline_bundle import (
    DECISION_RULE,
    load_baseline_bundle,
    sha256_file,
)
from antifraud.models.historical_catboost_bundle import (
    MODEL_FORMAT,
    load_historical_catboost_bundle,
)
from antifraud.models.train_catboost import (
    BASE_PARAMETERS,
    CANDIDATE_DEPTHS,
    LABEL_DELAY_DAYS,
    SPLIT,
    evaluate,
    read_json,
    window,
    write_json,
)

REQUIRED_COLUMNS = [
    "TRANSACTION_ID",
    "TX_DATETIME",
    "CUSTOMER_ID",
    "TERMINAL_ID",
    "TX_AMOUNT",
    "TX_FRAUD",
    "TX_FRAUD_SCENARIO",
]


@dataclass(frozen=True)
class FrozenConfigCandidate:
    """Validation-frozen model and preprocessor for one feature configuration."""

    config: FeatureConfig
    depth: int
    model: CatBoostClassifier
    preprocessor: FeaturePreprocessor
    threshold: float
    validation_scores: np.ndarray
    validation_metrics: dict
    depth_candidates: list[dict]


def load_full_fdh_data(csv_path: Path, manifest_path: Path) -> tuple[pd.DataFrame, str]:
    """Load the validated MLAF-12 full dataset with entity IDs for history features."""
    manifest = read_json(manifest_path)
    if (manifest["task"], manifest["stage"]) != ("MLAF-12", "full"):
        raise ValueError("Expected the full MLAF-12 manifest")
    run = manifest["runs"][0]
    dataset_version = sha256_file(csv_path)
    if dataset_version != run["sha256"]:
        raise ValueError("CSV SHA-256 mismatch")
    data = pd.read_csv(
        csv_path,
        usecols=REQUIRED_COLUMNS,
        parse_dates=["TX_DATETIME"],
    )
    if len(data) != run["rows"]:
        raise ValueError("CSV row count differs from manifest")
    if data["TRANSACTION_ID"].duplicated().any():
        raise ValueError("CSV contains duplicate TRANSACTION_ID values")
    if not np.isfinite(data["TX_AMOUNT"]).all() or data["TX_AMOUNT"].lt(0).any():
        raise ValueError("TX_AMOUNT must contain finite nonnegative values")
    return data, dataset_version


def _select_verification_indices(
    validation: pd.DataFrame,
    raw_features: pd.DataFrame,
    scores: np.ndarray,
    threshold: float,
    config: FeatureConfig,
) -> list[int]:
    indices = [
        int(np.argmin(scores)),
        int(np.argmin(np.abs(scores - threshold))),
        int(np.argmax(scores)),
    ]
    if "customer_tx_amount_mean_7d" in config.features:
        missing_mask = raw_features["customer_tx_amount_mean_7d"].isna().to_numpy()
        if missing_mask.any():
            indices.append(int(np.flatnonzero(missing_mask)[0]))
    if "terminal_fraud_count_30d" in config.features:
        matured_fraud_mask = (raw_features["terminal_fraud_count_30d"] > 0).to_numpy()
        if matured_fraud_mask.any():
            # Pick a high-scoring matured terminal-fraud example for clear verification.
            sub_idx = np.flatnonzero(matured_fraud_mask)
            best_pos = int(sub_idx[int(np.argmax(scores[sub_idx]))])
            indices.append(best_pos)
    return list(dict.fromkeys(indices))


def _train_and_freeze_config(
    config: FeatureConfig,
    train_raw: pd.DataFrame,
    train_y: pd.Series,
    val_frame: pd.DataFrame,
    val_raw: pd.DataFrame,
    depths: tuple[int, ...],
) -> FrozenConfigCandidate:
    preprocessor = FeaturePreprocessor.fit(
        train_raw,
        config,
        strategy="median",
        label_delay_days=LABEL_DELAY_DAYS,
    )
    train_x = preprocessor.transform_frame(train_raw)
    val_x = preprocessor.transform_frame(val_raw)

    depth_runs = []
    for depth in depths:
        model = CatBoostClassifier(**BASE_PARAMETERS, depth=depth)
        model.fit(train_x, train_y)
        if model.classes_.tolist() != [0, 1]:
            raise ValueError("Expected positive class 1")
        scores = model.predict_proba(val_x)[:, 1]
        metrics = evaluate(val_frame, scores)
        depth_runs.append((depth, model, scores, metrics))
        print(
            f"config={config.config_id} ({config.name}) depth={depth}: "
            f"recall={metrics['recall_at_k']:.6f}, AP={metrics['average_precision']:.6f}",
            flush=True,
        )

    best_depth, best_model, best_val_scores, best_val_metrics = max(
        depth_runs,
        key=lambda item: (
            item[3]["recall_at_k"],
            item[3]["average_precision"],
            -item[0],
        ),
    )
    k = best_val_metrics["k"]
    threshold = float(pd.Series(best_val_scores).nlargest(k).iloc[-1])
    frozen_val_metrics = evaluate(val_frame, best_val_scores, threshold)
    print(
        f"Frozen config={config.config_id}: depth={best_depth}, "
        f"recall={frozen_val_metrics['recall_at_k']:.6f}, "
        f"AP={frozen_val_metrics['average_precision']:.6f}, threshold={threshold!r}",
        flush=True,
    )
    return FrozenConfigCandidate(
        config=config,
        depth=best_depth,
        model=best_model,
        preprocessor=preprocessor,
        threshold=threshold,
        validation_scores=best_val_scores,
        validation_metrics=frozen_val_metrics,
        depth_candidates=[
            {"config_id": config.config_id, "depth": item[0], "daily_queue": item[3]}
            for item in depth_runs
        ],
    )


def _check_control_references(
    baseline_directory: Path | None,
    control_catboost_directory: Path | None,
    dataset_version: str,
    validation: pd.DataFrame,
    test: pd.DataFrame,
    config_a_metrics: dict[str, dict],
) -> dict[str, object]:
    controls: dict[str, object] = {}
    if baseline_directory is not None:
        baseline = load_baseline_bundle(baseline_directory, dataset_version=dataset_version)
        baseline_manifest = read_json(baseline_directory / "manifest.json")
        if (
            baseline_manifest["split"] != SPLIT
            or baseline_manifest["daily_review_budget"] != 0.01
            or baseline_manifest["label_delay_days"] != LABEL_DELAY_DAYS
        ):
            raise ValueError("Baseline and MLAF-24 evaluation configurations differ")
        frozen_baseline = read_json(baseline_directory / "metrics.json")
        baseline_eval: dict[str, dict] = {}
        for name, frame in (("validation", validation), ("test", test)):
            scores = np.fromiter(
                (baseline.predict_score(amount) for amount in frame["TX_AMOUNT"]), dtype=float
            )
            values = evaluate(frame, scores, baseline.threshold)
            saved = frozen_baseline[name]["logistic_regression"]
            for key in ("rows", "fraud", "k", "tp", "fp", "fn", "tn"):
                if values[key] != saved[key]:
                    raise ValueError(f"Baseline differs from MLAF-4 at {name}/{key}")
            np.testing.assert_allclose(
                values["average_precision"], saved["average_precision"], rtol=0, atol=1e-12
            )
            baseline_eval[name] = values
        controls["baseline"] = {
            "model_version": baseline.model_version,
            "status": "MLAF-4 candidate pending independent acceptance",
            "validation": baseline_eval["validation"],
            "test": baseline_eval["test"],
        }

    if control_catboost_directory is not None:
        control_manifest = read_json(control_catboost_directory / "manifest.json")
        if control_manifest["dataset_version"] != dataset_version:
            raise ValueError("Control CatBoost bundle dataset_version mismatch")
        control_metrics = read_json(control_catboost_directory / "metrics.json")
        for name in ("validation", "test"):
            saved = control_metrics[name]["catboost"]
            actual = config_a_metrics[name]
            for key in ("rows", "fraud", "k", "tp", "fp", "fn", "tn"):
                if actual[key] != saved[key]:
                    raise ValueError(f"Config A differs from MLAF-13 at {name}/{key}")
            np.testing.assert_allclose(
                actual["average_precision"], saved["average_precision"], rtol=0, atol=1e-12
            )
        controls["control_catboost"] = {
            "model_version": control_manifest["model_version"],
            "status": "MLAF-13 Draft PR #14 candidate verified identical on Config A",
        }
    return controls


def build_experiment_bundle(
    csv: Path,
    data_manifest: Path,
    output: Path,
    *,
    baseline_directory: Path | None = None,
    control_catboost_directory: Path | None = None,
    depths: tuple[int, ...] = CANDIDATE_DEPTHS,
) -> dict:
    """Train and compare A/B/C on validation, freeze winner, verify, and export bundle."""
    if output.exists():
        raise FileExistsError(output)

    data, dataset_version = load_full_fdh_data(csv, data_manifest)
    train = window(data, "train")
    validation = window(data, "validation")
    test = window(data, "test")

    delay = timedelta(days=LABEL_DELAY_DAYS)
    if train["TX_DATETIME"].max() + delay > pd.Timestamp(SPLIT["validation"][0]) or validation[
        "TX_DATETIME"
    ].max() + delay > pd.Timestamp(SPLIT["test"][0]):
        raise ValueError("Labels have not matured before the next evaluation window")

    print(
        f"Dataset {dataset_version}; full={len(data)}, train={len(train)}, "
        f"validation={len(validation)}, test={len(test)}",
        flush=True,
    )

    raw_features_all = compute_historical_features(
        data,
        include_label_features=True,
        label_delay_days=LABEL_DELAY_DAYS,
    )
    train_raw = raw_features_all.loc[train.index]
    val_raw = raw_features_all.loc[validation.index]
    test_raw = raw_features_all.loc[test.index]

    frozen_configs: dict[str, FrozenConfigCandidate] = {}
    all_depth_candidates: list[dict] = []
    for config_id in ("A", "B", "C"):
        frozen = _train_and_freeze_config(
            FEATURE_CONFIGS[config_id],
            train_raw,
            train["TX_FRAUD"],
            validation,
            val_raw,
            depths=depths,
        )
        frozen_configs[config_id] = frozen
        all_depth_candidates.extend(frozen.depth_candidates)

    selected = max(
        frozen_configs.values(),
        key=lambda item: (
            item.validation_metrics["recall_at_k"],
            item.validation_metrics["average_precision"],
            -len(item.config.features),
            -item.depth,
        ),
    )
    print(
        f"Selected config={selected.config.config_id} ({selected.config.name}), "
        f"depth={selected.depth}, threshold={selected.threshold!r}",
        flush=True,
    )

    # Evaluate all frozen configurations on validation and test after selection is frozen.
    config_metrics_by_split: dict[str, dict[str, dict]] = {"validation": {}, "test": {}}
    for config_id, frozen in frozen_configs.items():
        config_metrics_by_split["validation"][config_id] = frozen.validation_metrics
        test_x = frozen.preprocessor.transform_frame(test_raw)
        test_scores = frozen.model.predict_proba(test_x)[:, 1]
        config_metrics_by_split["test"][config_id] = evaluate(test, test_scores, frozen.threshold)

    config_a_metrics = {
        "validation": config_metrics_by_split["validation"]["A"],
        "test": config_metrics_by_split["test"]["A"],
    }
    controls = _check_control_references(
        baseline_directory,
        control_catboost_directory,
        dataset_version,
        validation,
        test,
        config_a_metrics,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        stage = Path(staging)
        selected.model.save_model(str(stage / "model.cbm"), format="cbm")
        model_sha = sha256_file(stage / "model.cbm")

        schema_payload = selected.preprocessor.to_schema_dict()
        write_json(stage / "feature_schema.json", schema_payload)
        schema_sha = sha256_file(stage / "feature_schema.json")

        version_input = (
            f"{dataset_version}:{model_sha}:{schema_sha}:{selected.threshold!r}:"
            f"{selected.config.feature_schema_version}"
        )
        model_version = (
            f"catboost-hist-{selected.config.config_id.lower()}-v1-"
            f"{hashlib.sha256(version_input.encode()).hexdigest()[:12]}"
        )

        manifest = {
            "model_version": model_version,
            "model_format": MODEL_FORMAT,
            "model_sha256": model_sha,
            "config_id": selected.config.config_id,
            "config_name": selected.config.name,
            "feature_schema_version": selected.config.feature_schema_version,
            "feature_schema_sha256": schema_sha,
            "dataset_version": dataset_version,
            "baseline_model_version": (
                controls["baseline"]["model_version"] if "baseline" in controls else None
            ),
            "control_catboost_model_version": (
                controls["control_catboost"]["model_version"]
                if "control_catboost" in controls
                else None
            ),
            "target_definition": "TX_FRAUD: synthetic FDH label, 1 = fraud",
            "positive_class": 1,
            "score_definition": (
                "CatBoost predict_proba for class 1; range [0, 1]; "
                "higher = higher review priority; calibration unverified"
            ),
            "features": list(selected.config.features),
            "preprocessing": {
                "imputation_strategy": selected.preprocessor.imputation_strategy,
                "impute_values": dict(selected.preprocessor.impute_values),
                "fitted_on": "train",
                "point_in_time_rule": "strictly s < t; label maturation s + 7d <= t",
            },
            "threshold": selected.threshold,
            "decision_rule": DECISION_RULE,
            "threshold_selection": {
                "window": "validation",
                "method": (
                    "K-th largest validation score; K = sum of daily ceil(1% * N_day); "
                    "all ties at cutoff positive"
                ),
                "reference_k": selected.validation_metrics["k"],
            },
            "daily_review_budget": 0.01,
            "label_delay_days": LABEL_DELAY_DAYS,
            "split": SPLIT,
            "model_parameters": {**BASE_PARAMETERS, "depth": selected.depth},
            "model_selection": (
                "validation recall@K, then AP, then fewer features, then smaller depth"
            ),
            "evaluation_status": (
                "MLAF-24 experiment; test was previously evaluated in MLAF-4/MLAF-13"
            ),
            "training_dependencies": {
                "python": platform.python_version(),
                "numpy": np.__version__,
                "pandas": pd.__version__,
                "scikit-learn": sklearn.__version__,
                "catboost": catboost.__version__,
            },
            "runtime_dependencies": {
                "python": "3.12",
                "numpy": np.__version__,
                "pandas": pd.__version__,
                "catboost": catboost.__version__,
            },
            "shap": {
                "method": "CatBoost native ShapValues",
                "output_scale": "raw_margin",
                "positive_class": 1,
                "background": "native tree path dependent, no external reference data",
                "additivity_absolute_tolerance": 1e-8,
            },
            "artifacts": [
                "model.cbm",
                "feature_schema.json",
                "manifest.json",
                "metrics.json",
                "verification.json",
            ],
        }
        write_json(stage / "manifest.json", manifest)

        bundle = load_historical_catboost_bundle(stage, dataset_version=dataset_version)
        loaded_val_scores = bundle.predict_batch(val_raw)
        np.testing.assert_allclose(
            selected.validation_scores, loaded_val_scores, rtol=0, atol=1e-12
        )
        loaded_test_scores = bundle.predict_batch(test_raw)
        test_x = selected.preprocessor.transform_frame(test_raw)
        original_test_scores = selected.model.predict_proba(test_x)[:, 1]
        np.testing.assert_allclose(original_test_scores, loaded_test_scores, rtol=0, atol=1e-12)

        indices = _select_verification_indices(
            validation,
            val_raw,
            selected.validation_scores,
            selected.threshold,
            selected.config,
        )
        verification_examples = []
        max_additivity_error = 0.0
        for idx in indices:
            row = validation.iloc[idx]
            op_id = int(row["TRANSACTION_ID"])
            scored_op = bundle.score_operation(data, op_id)
            np.testing.assert_allclose(
                scored_op["score"], loaded_val_scores[idx], rtol=0, atol=1e-12
            )
            shap_info = bundle.explain_raw_margin(scored_op["raw_features"], additivity_atol=1e-8)
            max_additivity_error = max(max_additivity_error, float(shap_info["additivity_error"]))
            verification_examples.append(
                {
                    "operation_id": scored_op["operation_id"],
                    "tx_datetime": row["TX_DATETIME"].strftime("%Y-%m-%dT%H:%M:%S"),
                    "raw_features": scored_op["raw_features"],
                    "transformed_features": scored_op["transformed_features"],
                    "expected_score": scored_op["score"],
                    "expected_decision": scored_op["decision"],
                    "raw_margin": shap_info["raw_margin"],
                    "base_value": shap_info["base_value"],
                    "contributions": shap_info["contributions"],
                    "shap_additivity_error": shap_info["additivity_error"],
                }
            )

        write_json(
            stage / "verification.json",
            {
                "examples": verification_examples,
                "validation_rows_compared": len(validation),
                "test_rows_compared": len(test),
                "score_absolute_tolerance": 1e-12,
                "shap_additivity_tolerance": 1e-8,
                "max_shap_additivity_error": max_additivity_error,
            },
        )

        metrics_payload = {
            "dataset_version": dataset_version,
            "daily_review_budget": 0.01,
            "label_delay_days": LABEL_DELAY_DAYS,
            "split": SPLIT,
            "test_evaluation_limitation": (
                "The test window was previously evaluated in MLAF-4 (PR #12) and MLAF-13 "
                "(PR #14). Configuration, depth, imputation, and threshold were frozen strictly "
                "from train/validation before test scoring."
            ),
            "validation_candidates": all_depth_candidates,
            "selected_config": {
                "config_id": selected.config.config_id,
                "name": selected.config.name,
                "feature_schema_version": selected.config.feature_schema_version,
                "features": list(selected.config.features),
                "depth": selected.depth,
                "threshold": selected.threshold,
                "impute_values": dict(selected.preprocessor.impute_values),
            },
            "configurations": {
                cfg_id: {
                    "name": frozen.config.name,
                    "feature_schema_version": frozen.config.feature_schema_version,
                    "features": list(frozen.config.features),
                    "depth": frozen.depth,
                    "threshold": frozen.threshold,
                    "impute_values": dict(frozen.preprocessor.impute_values),
                    "validation": config_metrics_by_split["validation"][cfg_id],
                    "test": config_metrics_by_split["test"][cfg_id],
                }
                for cfg_id, frozen in frozen_configs.items()
            },
            "controls": controls,
        }
        write_json(stage / "metrics.json", metrics_payload)
        stage.rename(output)

    print(f"Exported {model_version} to {output}", flush=True)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("docs/data/data-manifest-full.json"))
    parser.add_argument("--baseline-bundle", type=Path, default=None)
    parser.add_argument("--control-catboost-bundle", type=Path, default=None)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    build_experiment_bundle(
        args.csv,
        args.manifest,
        args.output,
        baseline_directory=args.baseline_bundle,
        control_catboost_directory=args.control_catboost_bundle,
    )


if __name__ == "__main__":
    main()
