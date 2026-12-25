"""Operational API and baseline inference."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from backend.errors import (
    error_response,
    internal_error_handler,
    request_id,
    validation_error_handler,
)
from backend.operations import SnapshotCache
from backend.schemas import (
    ErrorResponse,
    OperationsResponse,
    PredictionRequest,
    PredictionResponse,
)


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "antifraud"


def create_app(*, snapshot_path: str | None = None) -> FastAPI:
    """Use a fresh snapshot cache for every application startup / worker process."""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        path = snapshot_path if snapshot_path is not None else os.getenv("OPERATIONS_SNAPSHOT_PATH")
        application.state.operations = await run_in_threadpool(SnapshotCache.load, path)
        application.state.history = None

        csv_path = os.getenv("HISTORY_CSV_PATH")
        bundle_path = os.getenv("CATBOOST_BUNDLE_PATH")
        snapshot = application.state.operations.snapshot

        if csv_path and bundle_path and snapshot is not None:
            try:
                history, bundle = await run_in_threadpool(
                    load_catboost_runtime,
                    Path(csv_path),
                    Path(bundle_path),
                )

                if bundle.dataset_version != snapshot.dataset_version:
                    raise ValueError("Snapshot и модель относятся к разным CSV")

                application.state.history = history
                application.state.bundle = bundle
            except OSError:
                application.state.bundle_error = "model_unavailable"
            except (ValueError, KeyError, TypeError, OverflowError):
                application.state.bundle_error = "model_incompatible"
        try:
            yield
        finally:
            application.state.operations = SnapshotCache()
            application.state.bundle = None
            application.state.bundle_error = "model_unavailable"
            application.state.history = None

    application = FastAPI(
        title="Ozon Anti-Fraud — учебный проект", version="0.1.0", lifespan=lifespan
    )
    application.state.operations = SnapshotCache()
    application.state.bundle = None
    application.state.history = None
    application.state.bundle_error = "model_unavailable"
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.add_exception_handler(Exception, internal_error_handler)

    @application.middleware("http")
    async def identify_request(request: Request, call_next):
        identifier = request_id(request)
        response = await call_next(request)
        response.headers["X-Request-ID"] = identifier
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/healthz", response_model=Health, tags=["operations"])
    def health() -> Health:
        """Liveness is independent of model and dataset availability."""
        return Health()

    @application.get(
        "/readyz", tags=["operations"], responses={503: {"description": "Inference unavailable"}}
    )
    def readiness(request: Request) -> JSONResponse:
        if (
            request.app.state.operations.snapshot is not None
            and request.app.state.bundle is not None
        ):
            return JSONResponse(content={"status": "ready"})
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": "model_not_implemented"},
        )

    @application.get("/api/v1/metrics", tags=["dashboard"], status_code=503)
    def metrics() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={
                "status": "not_available",
                "metrics": None,
                "reason": "evaluation_not_run",
            },
        )

    @application.get(
        "/api/v1/operations",
        response_model=OperationsResponse,
        tags=["inference"],
        responses={
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
        },
    )
    async def operations(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> OperationsResponse | JSONResponse:
        page = request.app.state.operations.page(limit=limit, offset=offset)
        if page is None:
            return error_response(
                request,
                status_code=503,
                code="dataset_unavailable",
                message="Данные операций пока недоступны",
            )
        return page

    @application.post(
        "/api/v1/predict",
        response_model=PredictionResponse,
        tags=["inference"],
        description=(
            "Если список операций загружен, неизвестный ID получает 404. "
            "Пока модель недоступна, остальные запросы с корректным телом получают 503."
        ),
        responses={
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
        },
    )
    async def predict(
        payload: PredictionRequest, request: Request
    ) -> PredictionResponse | JSONResponse:
        cache = request.app.state.operations
        operation = cache.find_operation(payload.operation_id)
        if cache.snapshot is not None and operation is None:
            return error_response(
                request,
                status_code=404,
                code="operation_not_found",
                message="Операция не найдена",
            )
        bundle = request.app.state.bundle
        history = request.app.state.history

        if operation is not None and bundle is not None and history is not None:
            result = await run_in_threadpool(
                bundle.score_operation,
                history,
                operation_id=operation.operation_id,
            )
            score = result["score"]
            return PredictionResponse(
                operation_id=operation.operation_id,
                request_id=request_id(request),
                prediction_id=str(uuid4()),
                dataset_version=bundle.dataset_version,
                model_version=bundle.model_version,
                feature_schema_version=bundle.feature_schema_version,
                score=score,
                threshold=bundle.threshold,
                explanation={
                    "shap": {"status": "unavailable", "reason": "xai_not_implemented"},
                    "llm": {"status": "unavailable", "reason": "shap_unavailable"},
                    "checks": {"status": "not_run", "reason": "llm_text_unavailable"},
                },
            )
        code = request.app.state.bundle_error
        message = (
            "Бандл модели повреждён или несовместим с данными"
            if code == "model_incompatible"
            else "Модель пока недоступна"
        )
        return error_response(
            request,
            status_code=503,
            code=code,
            message=message,
        )

    # API routes must be registered before the root static mount.
    application.mount(
        "/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="dashboard"
    )
    return application


def load_catboost_runtime(csv_path: Path, bundle_path: Path):
    import pandas as pd

    from antifraud.models.baseline_bundle import sha256_file
    from antifraud.models.historical_catboost_bundle import (
        load_historical_catboost_bundle,
    )

    dataset_version = sha256_file(csv_path)
    history = pd.read_csv(csv_path, parse_dates=["TX_DATETIME"])
    bundle = load_historical_catboost_bundle(
        bundle_path,
        dataset_version=dataset_version,
    )

    return history, bundle


app = create_app()
