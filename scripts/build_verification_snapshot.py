import argparse
import csv
import json
from datetime import datetime
from pathlib import Path

from antifraud.models.baseline_bundle import sha256_file
from backend.operations import OperationSnapshot


def load_operation_ids(verification_path: Path) -> list[str]:
    verification = json.loads(verification_path.read_text(encoding="utf-8"))
    return [example["operation_id"] for example in verification["examples"]]


def find_csv_rows(csv_path: Path, operation_ids: list[str]) -> list[dict[str, str]]:
    wanted_ids = set(operation_ids)
    found_rows = []

    with csv_path.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            if row["TRANSACTION_ID"] in wanted_ids:
                found_rows.append(row)

    return found_rows


def build_snapshot_items(csv_path: Path, operation_ids: list[str]) -> list[dict[str, str | float]]:
    rows = find_csv_rows(csv_path, operation_ids)
    found_ids = {row["TRANSACTION_ID"] for row in rows}
    missing_ids = set(operation_ids) - found_ids

    if missing_ids:
        raise ValueError(f"В CSV не найдены ID: {', '.join(sorted(missing_ids))}")
    if len(found_ids) != len(rows):
        raise ValueError("В CSV повторяются ID контрольных операций")

    return [
        {
            "operation_id": row["TRANSACTION_ID"],
            "event_time": datetime.fromisoformat(row["TX_DATETIME"]).isoformat(timespec="seconds"),
            "amount": float(row["TX_AMOUNT"]),
            "customer_id": row["CUSTOMER_ID"],
            "terminal_id": row["TERMINAL_ID"],
        }
        for row in rows
    ]


def build_verification_snapshot(csv_path: Path, bundle_path: Path, output_path: Path) -> None:
    manifest = json.loads((bundle_path / "manifest.json").read_text(encoding="utf-8"))

    dataset_version = sha256_file(csv_path)
    if dataset_version != manifest["dataset_version"]:
        raise ValueError("SHA-256 CSV не совпадает с версией датасета в бандле")

    operation_ids = load_operation_ids(bundle_path / "verification.json")
    snapshot = OperationSnapshot(
        dataset_version=dataset_version,
        items=build_snapshot_items(csv_path, operation_ids),
    )

    content = snapshot.model_dump_json(indent=2)
    with output_path.open("x", encoding="utf-8") as destination:
        destination.write(content + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Собрать snapshot для проверки baseline через API."
    )
    parser.add_argument("--csv", type=Path, required=True, help="Путь к исходному CSV")
    parser.add_argument("--bundle", type=Path, required=True, help="Папка бандла")
    parser.add_argument("--output", type=Path, required=True, help="Путь к новому JSON")
    args = parser.parse_args()

    build_verification_snapshot(args.csv, args.bundle, args.output)


if __name__ == "__main__":
    main()
