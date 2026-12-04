"""Generate a small FDH dataset from the local author notebook."""

import argparse
import ast
import hashlib
import json
import random
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
NOTEBOOK = PROJECT_ROOT / "artifacts/fdh-source/SimulatedDataset.ipynb"
FDH_FUNCTIONS = {
    "generate_customer_profiles_table",
    "generate_terminal_profiles_table",
    "get_list_terminals_within_radius",
    "generate_transactions_table",
    "generate_dataset",
    "add_frauds",
}
CSV_COLUMNS = [
    "TRANSACTION_ID",
    "TX_DATETIME",
    "CUSTOMER_ID",
    "TERMINAL_ID",
    "TX_AMOUNT",
    "TX_TIME_SECONDS",
    "TX_TIME_DAYS",
    "TX_FRAUD",
    "TX_FRAUD_SCENARIO",
]


def load_fdh_functions(notebook_bytes: bytes) -> dict:
    """Load the six generator definitions without running the demo cells."""
    definitions = {}
    for cell in json.loads(notebook_bytes)["cells"]:
        source = "".join(cell["source"]).strip()
        if cell["cell_type"] != "code" or not source.startswith("def "):
            continue
        for node in ast.parse(source, filename=str(NOTEBOOK)).body:
            if not isinstance(node, ast.FunctionDef) or node.name not in FDH_FUNCTIONS:
                continue
            if node.name in definitions:
                raise ValueError(f"Duplicate FDH function: {node.name}")
            definitions[node.name] = node

    missing = FDH_FUNCTIONS - definitions.keys()
    if missing:
        raise ValueError(f"Missing FDH functions: {', '.join(sorted(missing))}")

    namespace = {"np": np, "pd": pd, "random": random, "time": time}
    module = ast.Module(body=list(definitions.values()), type_ignores=[])
    exec(compile(module, str(NOTEBOOK), "exec"), namespace)
    return namespace


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Path to a new CSV file.")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"Output already exists: {args.output}")
    if not NOTEBOOK.is_file():
        parser.error(f"Place the pinned FDH notebook at {NOTEBOOK}")

    notebook_bytes = NOTEBOOK.read_bytes()
    fdh = load_fdh_functions(notebook_bytes)
    print(f"Python {sys.version.split()[0]}, NumPy {np.__version__}, pandas {pd.__version__}")
    print(f"FDH notebook SHA-256: {hashlib.sha256(notebook_bytes).hexdigest()}")

    # Keep the upstream date default and seed rules.
    customers, terminals, transactions = fdh["generate_dataset"](
        n_customers=50, n_terminals=30, nb_days=7, r=30
    )
    print(f"Before labeling: {transactions.shape}")
    transactions = fdh["add_frauds"](customers, terminals, transactions)
    print(f"After labeling: {transactions.shape}")
    print(f"Fraud transactions: {transactions['TX_FRAUD'].sum()}")
    scenarios = transactions["TX_FRAUD_SCENARIO"].value_counts().reindex(range(4), fill_value=0)
    print(f"Final scenario counts: {scenarios.to_dict()}")
    print(f"Period: {transactions['TX_DATETIME'].min()} to {transactions['TX_DATETIME'].max()}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    ordered = transactions.sort_values(["TX_DATETIME", "TRANSACTION_ID"])
    with args.output.open("x", encoding="utf-8", newline="") as output:
        ordered.to_csv(
            output,
            columns=CSV_COLUMNS,
            index=False,
            lineterminator="\n",
            date_format="%Y-%m-%d %H:%M:%S",
            float_format="%.2f",
        )
    print(f"CSV: {args.output.resolve()}")
    print(f"CSV SHA-256: {hashlib.sha256(args.output.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
