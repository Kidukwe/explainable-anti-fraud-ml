"""Validate the five MLAF-24 controls before issuing any HTTP checks."""

import json
from pathlib import Path
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field, model_validator


class ControlExample(BaseModel):
    operation_id: str = Field(strict=True, pattern=r"^(0|[1-9][0-9]*)$")
    expected_score: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)
    expected_decision: bool = Field(strict=True)


class VerificationControls(BaseModel):
    examples: list[ControlExample] = Field(min_length=5, max_length=5)
    score_absolute_tolerance: float = Field(strict=True, gt=0, le=1e-12, allow_inf_nan=False)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({item.operation_id for item in self.examples}) != len(self.examples):
            raise ValueError("Control operation IDs must be unique")
        return self


def load_controls(path: Path) -> VerificationControls:
    return VerificationControls.model_validate_json(path.read_bytes())


def check_api(bundle_path: Path, base_url: str) -> None:
    controls = load_controls(bundle_path / "verification.json")
    manifest = json.loads((bundle_path / "manifest.json").read_text(encoding="utf-8"))
    for example in controls.examples:
        request = Request(
            f"{base_url.rstrip('/')}/api/v1/predict",
            data=json.dumps({"operation_id": example.operation_id}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=60) as response:
            result = json.load(response)
            if response.status != 200 or result["request_id"] != response.headers["X-Request-ID"]:
                raise ValueError("Unexpected HTTP status or request ID")
        if result["operation_id"] != example.operation_id:
            raise ValueError("Response refers to another operation")
        # Validate finite scores as well as equality; NaN must never pass a comparison.
        actual = ControlExample(
            operation_id=result["operation_id"],
            expected_score=result["score"],
            expected_decision=result["score"] >= result["threshold"],
        )
        difference = abs(actual.expected_score - example.expected_score)
        if difference > controls.score_absolute_tolerance:
            raise ValueError("API score differs from the control score")
        for field in ("threshold", "model_version", "feature_schema_version", "dataset_version"):
            if result[field] != manifest[field]:
                raise ValueError(f"API metadata differs from manifest: {field}")
        if actual.expected_decision != example.expected_decision:
            raise ValueError("API decision differs from the control decision")
        print(f"PASS ID={example.operation_id}, diff={difference:.3g}")
    print(f"Проверено контрольных операций: {len(controls.examples)}.")
