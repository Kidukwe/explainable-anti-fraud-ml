"""Generate a synthetic FDH dataset from the local author notebook."""

import argparse
import ast
import hashlib
import json
import math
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
    parser.add_argument("--n-customers", type=int, default=50, help="Number of customers.")
    parser.add_argument("--n-terminals", type=int, default=30, help="Number of terminals.")
    parser.add_argument("--nb-days", type=int, default=7, help="Number of simulated days.")
    parser.add_argument("--r", type=float, default=30, help="Radius of available terminals.")
    args = parser.parse_args()
    if min(args.n_customers, args.n_terminals, args.nb_days) < 1:
        parser.error("--n-customers, --n-terminals and --nb-days must be positive")
    if args.nb_days > 1 and (args.n_customers < 3 or args.n_terminals < 2):
        parser.error("Multi-day fraud scenarios require at least 3 customers and 2 terminals")
    if not math.isfinite(args.r) or args.r <= 0:
        parser.error("--r must be positive and finite")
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
        n_customers=args.n_customers,
        n_terminals=args.n_terminals,
        nb_days=args.nb_days,
        r=args.r,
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
    with args.output.open("rb") as output:
        print(f"CSV SHA-256: {hashlib.file_digest(output, 'sha256').hexdigest()}")


if __name__ == "__main__":
    main()
