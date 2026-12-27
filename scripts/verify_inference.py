"""Compare a running API with all five MLAF-24 bundle controls."""

import argparse
from pathlib import Path

from backend.verification import check_api


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    check_api(args.bundle, args.base_url)


if __name__ == "__main__":
    main()
