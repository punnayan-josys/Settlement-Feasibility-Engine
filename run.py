"""CLI: evaluate one case folder and print the Result as JSON.

    python run.py cases/case1_feasible_even
"""

from __future__ import annotations

import json
import logging
import sys

from feasibility.engine import evaluate_offer
from feasibility.models import load_case


def main(argv: list[str]) -> int:
    verbose = "--verbose" in argv
    args = [arg for arg in argv[1:] if arg != "--verbose"]
    if len(args) != 1:
        print("usage: python run.py [--verbose] <case_dir>", file=sys.stderr)
        return 2
    if verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s:%(name)s:%(message)s")

    client, offer, rules = load_case(args[0])
    result = evaluate_offer(client, offer, rules)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
