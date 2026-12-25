"""Кеш списка операций в памяти. Обновляется при перезапуске приложения."""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from backend.schemas import OperationsResponse, OperationSummary

MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_OPERATIONS = 100_000


class SnapshotOperation(OperationSummary):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OperationSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dataset_version: Annotated[str, StringConstraints(strip_whitespace=True, strict=True)] = Field(
        min_length=1
    )
    items: tuple[SnapshotOperation, ...] = Field(max_length=MAX_OPERATIONS)


@dataclass(frozen=True)
class SnapshotCache:
    snapshot: OperationSnapshot | None = None

    @classmethod
    def load(cls, path: str | None) -> "SnapshotCache":
        if not path:
            return cls()
        try:
            with Path(path).open("rb") as source:
                content = source.read(MAX_SNAPSHOT_BYTES + 1)
            if len(content) > MAX_SNAPSHOT_BYTES:
                return cls()
            snapshot = OperationSnapshot.model_validate_json(content)
            ids = [item.operation_id for item in snapshot.items]
            if len(ids) != len(set(ids)):
                return cls()
        except (OSError, ValueError):
            # Missing/corrupt data never becomes a fake empty successful list.
            return cls()
        return cls(snapshot=snapshot)

    def page(self, *, limit: int, offset: int) -> OperationsResponse | None:
        if self.snapshot is None:
            return None
        return OperationsResponse(
            dataset_version=self.snapshot.dataset_version,
            items=list(self.snapshot.items[offset : offset + limit]),
        )

    def find_operation(self, operation_id: str) -> SnapshotOperation | None:
        if self.snapshot is None:
            return None
        for item in self.snapshot.items:
            if item.operation_id == operation_id:
                return item
        return None
