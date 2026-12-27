"""Control-file validation must prevent empty or duplicate verification passes."""

import io
import json

import pytest
from pydantic import ValidationError

from backend.verification import check_api, load_controls


@pytest.fixture
def controls():
    return {
        "examples": [
            {"operation_id": str(i), "expected_score": 0.2, "expected_decision": False}
            for i in range(5)
        ],
        "score_absolute_tolerance": 1e-12,
    }


@pytest.mark.parametrize("failure", ["empty", "four", "six", "duplicate", "non_numeric", "nan"])
def test_invalid_controls_rejected_before_any_http_request(
    tmp_path, controls, failure, monkeypatch
):
    if failure == "empty":
        controls["examples"] = []
    elif failure == "four":
        controls["examples"].pop()
    elif failure == "six":
        controls["examples"].append(dict(controls["examples"][0]))
    elif failure == "duplicate":
        controls["examples"][1]["operation_id"] = "0"
    elif failure == "non_numeric":
        controls["examples"][0]["operation_id"] = "abc"
    else:
        controls["examples"][0]["expected_score"] = float("nan")
    (tmp_path / "verification.json").write_text(json.dumps(controls), encoding="utf-8")

    def no_network(*args, **kwargs):
        pytest.fail("Invalid controls must be rejected before issuing HTTP requests")

    monkeypatch.setattr("backend.verification.urlopen", no_network)
    with pytest.raises(ValidationError):
        check_api(tmp_path, "http://unused.test")


def test_verifier_actually_requests_all_five_operations(tmp_path, controls, monkeypatch, capsys):
    (tmp_path / "verification.json").write_text(json.dumps(controls), encoding="utf-8")
    manifest = {
        "threshold": 0.5,
        "model_version": "test",
        "feature_schema_version": "test",
        "dataset_version": "test",
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ids = []

    def respond(request, **kwargs):
        operation_id = json.loads(request.data)["operation_id"]
        ids.append(operation_id)
        response = io.BytesIO(
            json.dumps(
                {
                    **manifest,
                    "operation_id": operation_id,
                    "score": 0.2,
                    "request_id": "test-request",
                }
            ).encode()
        )
        response.status = 200
        response.headers = {"X-Request-ID": "test-request"}
        return response

    monkeypatch.setattr("backend.verification.urlopen", respond)
    check_api(tmp_path, "http://unused.test")
    assert ids == [str(i) for i in range(5)]
    assert "Проверено контрольных операций: 5" in capsys.readouterr().out
    assert len(load_controls(tmp_path / "verification.json").examples) == 5


@pytest.mark.parametrize("tolerance", [1, 0.465, 1e-11, 0, -1, float("nan"), float("inf")])
def test_tolerance_cannot_weaken_contract(tmp_path, controls, monkeypatch, tolerance):
    controls["score_absolute_tolerance"] = tolerance
    (tmp_path / "verification.json").write_text(json.dumps(controls), encoding="utf-8")

    def no_network(*args, **kwargs):
        pytest.fail("Unsafe tolerance must be rejected before issuing HTTP requests")

    monkeypatch.setattr("backend.verification.urlopen", no_network)
    with pytest.raises(ValidationError):
        check_api(tmp_path, "http://unused.test")


@pytest.mark.parametrize("tolerance", [1e-12, 1e-13])
def test_documented_or_stricter_tolerance_is_accepted(tmp_path, controls, tolerance):
    controls["score_absolute_tolerance"] = tolerance
    path = tmp_path / "verification.json"
    path.write_text(json.dumps(controls), encoding="utf-8")
    assert load_controls(path).score_absolute_tolerance == tolerance
