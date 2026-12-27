"""Read and validate the CSV contract without optional ML dependencies."""

import csv
import hashlib
import math
import re
from datetime import datetime
from decimal import Decimal, DecimalException
from pathlib import Path

from backend.operations import OperationSnapshot

REQUIRED_COLUMNS = {
    "TRANSACTION_ID",
    "CUSTOMER_ID",
    "TERMINAL_ID",
    "TX_DATETIME",
    "TX_AMOUNT",
    "TX_FRAUD",
}
ID_PATTERN = re.compile(r"0|[1-9][0-9]*")
TIME_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}")


class DatasetUnavailable(ValueError):
    """The configured CSV and operation snapshot cannot be used together."""


def parse_amount(value: str) -> float:
    # Python float is the shared conversion for builder, validator and pandas loader.
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("CSV amount must be finite and nonnegative")
    return number


def parse_binary_label(value: str) -> int:
    if not isinstance(value, str):
        raise ValueError("CSV labels must be binary numbers")
    value = value.strip()
    if value in ("0", "1"):
        return int(value)
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
        raise ValueError("CSV labels must be binary numbers")
    try:
        number = Decimal(value)
    except DecimalException as error:
        raise ValueError("CSV label cannot be parsed") from error
    if number not in (0, 1):
        raise ValueError("CSV labels must be exactly zero or one")
    return int(number)


def parse_operation_row(row: dict[str, str]) -> dict[str, str | float]:
    for name in ("TRANSACTION_ID", "CUSTOMER_ID", "TERMINAL_ID"):
        value = row[name]
        if not isinstance(value, str) or not ID_PATTERN.fullmatch(value) or int(value) > 2**63 - 1:
            raise ValueError("CSV IDs must be canonical nonnegative int64 integers")
    raw_time = row["TX_DATETIME"]
    if not isinstance(raw_time, str) or not TIME_PATTERN.fullmatch(raw_time):
        raise ValueError("CSV timestamps must have second precision without timezone")
    timestamp = datetime.fromisoformat(raw_time)
    if not datetime(1677, 9, 21, 0, 12, 44) <= timestamp <= datetime(2262, 4, 11, 23, 47, 16):
        raise ValueError("CSV timestamp is outside the runtime nanosecond range")
    parse_binary_label(row["TX_FRAUD"])
    return {
        "operation_id": row["TRANSACTION_ID"],
        "event_time": timestamp.isoformat(timespec="seconds"),
        "amount": parse_amount(row["TX_AMOUNT"]),
        "customer_id": row["CUSTOMER_ID"],
        "terminal_id": row["TERMINAL_ID"],
    }


def validate_snapshot_csv(path: Path, snapshot: OperationSnapshot) -> str:
    """Check every CSV row and every selected card before publishing the queue."""
    try:
        with path.open("rb") as source:
            version = hashlib.file_digest(source, "sha256").hexdigest()
        if snapshot.dataset_version != version:
            raise ValueError("Snapshot dataset version differs from CSV")
        wanted = {item.operation_id: item.model_dump() for item in snapshot.items}
        seen = set()
        matched = set()
        with path.open(encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            columns = reader.fieldnames or []
            if not REQUIRED_COLUMNS.issubset(columns) or len(columns) != len(set(columns)):
                raise ValueError("Missing or duplicate CSV columns")
            for row in reader:
                if None in row:
                    raise ValueError("Unexpected CSV columns")
                operation = parse_operation_row(row)
                identifier = operation["operation_id"]
                if identifier in seen:
                    raise ValueError("Duplicate transaction ID")
                seen.add(identifier)
                if identifier in wanted:
                    if operation != wanted[identifier]:
                        raise ValueError("Snapshot operation fields differ from CSV")
                    matched.add(identifier)
        if matched != wanted.keys():
            raise ValueError("Snapshot operations are absent from CSV")
        return version
    except (OSError, ValueError, KeyError, TypeError, OverflowError, csv.Error) as error:
        raise DatasetUnavailable("Invalid or unavailable inference dataset") from error
