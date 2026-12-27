"""Operational API and baseline inference."""

import logging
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
from starlette.exceptions import HTTPException

from backend.csv_data import DatasetUnavailable, validate_snapshot_csv
from backend.errors import (
    error_response,
    http_error_handler,
    internal_error_handler,
    request_id,
    validation_error_handler,
)
from backend.operations import SnapshotCache
from backend.runtime import load_catboost_runtime
from backend.schemas import (
    ErrorResponse,
    OperationsResponse,
    PredictionRequest,
    PredictionResponse,
)

logger = logging.getLogger(__name__)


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
        application.state.bundle = None
        application.state.bundle_error = "dataset_unavailable"

        csv_path = os.getenv("HISTORY_CSV_PATH")
        bundle_path = os.getenv("CATBOOST_BUNDLE_PATH")
        snapshot = application.state.operations.snapshot

        if csv_path and snapshot is not None:
            try:
                dataset_version = await run_in_threadpool(
                    validate_snapshot_csv, Path(csv_path), snapshot
                )
            except DatasetUnavailable as error:
                application.state.operations = SnapshotCache()
                logger.error(
                    "Inference startup rejected: category=dataset type=%s", type(error).__name__
                )
            else:
                application.state.bundle_error = "model_unavailable"
                if bundle_path:
                    try:
                        history, bundle = await run_in_threadpool(
                            load_catboost_runtime,
                            Path(csv_path),
                            Path(bundle_path),
                            dataset_version=dataset_version,
                        )
                        application.state.history = history
                        application.state.bundle = bundle
                    except (ImportError, OSError) as error:
                        logger.error(
                            "Inference startup rejected: category=model_unavailable type=%s",
                            type(error).__name__,
                        )
                    except (ValueError, KeyError, TypeError, OverflowError):
                        application.state.bundle_error = "model_incompatible"
                        logger.error("Inference startup rejected: category=model")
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
    application.state.bundle_error = "dataset_unavailable"
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.add_exception_handler(Exception, internal_error_handler)
    application.add_exception_handler(HTTPException, http_error_handler)

    @application.middleware("http")
    async def identify_request(request: Request, call_next):
        identifier = request_id(request)
        response = await call_next(request)
        response.headers["X-Request-ID"] = identifier
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        logger.info(
            "HTTP request_id=%s method=%s status=%s",
            identifier,
            request.method,
            response.status_code,
        )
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
            content={"status": "not_ready", "reason": request.app.state.bundle_error},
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
            400: {"model": ErrorResponse},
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
        message = {
            "dataset_unavailable": "Данные операций пока недоступны",
            "model_incompatible": "Бандл модели повреждён или несовместим с данными",
            "model_unavailable": "Модель пока недоступна",
        }[code]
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


app = create_app()
