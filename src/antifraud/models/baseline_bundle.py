"""Runtime for the one-feature logistic regression baseline."""

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

MODEL_FORMAT = "logistic-regression-json-v1"
FEATURE_SCHEMA_VERSION = "fdh-amount-v1"
DECISION_RULE = "score >= threshold"


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def logistic_score(amount: float, coefficient: float, intercept: float) -> float:
    amount = finite_number(amount, "TX_AMOUNT")
    if amount < 0:
        raise ValueError("TX_AMOUNT must be nonnegative")
    margin = coefficient * amount + intercept
    # Evaluate the sigmoid without overflow for large negative margins.
    if margin >= 0:
        return 1 / (1 + math.exp(-margin))
    exp_margin = math.exp(margin)
    return exp_margin / (1 + exp_margin)


@dataclass(frozen=True)
class BaselineBundle:
    model_version: str
    feature_schema_version: str
    dataset_version: str
    threshold: float
    coefficient: float
    intercept: float

    def predict_score(self, amount: float) -> float:
        return logistic_score(amount, self.coefficient, self.intercept)


def load_baseline_bundle(directory: Path, *, dataset_version: str) -> BaselineBundle:
    """Load model metadata and coefficients; check compatibility with the active CSV."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["model_format"] != MODEL_FORMAT:
        raise ValueError("Unsupported model format")
    if manifest["feature_schema_version"] != FEATURE_SCHEMA_VERSION:
        raise ValueError("Incompatible feature schema")
    if manifest["dataset_version"] != dataset_version:
        raise ValueError("Bundle is incompatible with the active dataset")
    if manifest["decision_rule"] != DECISION_RULE:
        raise ValueError("Unsupported decision rule")
    if manifest["features"] != ["TX_AMOUNT"] or manifest["positive_class"] != 1:
        raise ValueError("Incompatible input features or positive class")
    threshold = finite_number(manifest["threshold"], "threshold")
    if not 0 <= threshold <= 1:
        raise ValueError("threshold must be in [0, 1]")

    model_bytes = (directory / "model.json").read_bytes()
    if hashlib.sha256(model_bytes).hexdigest() != manifest["model_sha256"]:
        raise ValueError("Model SHA-256 mismatch")
    model = json.loads(model_bytes)
    return BaselineBundle(
        model_version=manifest["model_version"],
        feature_schema_version=manifest["feature_schema_version"],
        dataset_version=manifest["dataset_version"],
        threshold=threshold,
        coefficient=finite_number(model["coefficient"], "coefficient"),
        intercept=finite_number(model["intercept"], "intercept"),
    )
