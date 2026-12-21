"""``check-cases``: load both splits, print what they hold and their hashes, list every problem."""

import argparse
import sys
from pathlib import Path

from lab_evals.cases import (
    CASES_ROOT,
    COMPOSITION,
    SPLITS,
    CaseError,
    count_by_category,
    dataset_sha256,
    load_cases,
)
from lab_evals.scorers import load_scorers
from lab_evals.types import Case, Split


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "check-cases", help="check the test questions and print their counts and hashes"
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=CASES_ROOT,
        help="the directory with dev/ and test/ (default: this workstream's cases/)",
    )
    # The old name, kept working but left out of --help.
    parser.add_argument(
        "--root", dest="cases", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--complete",
        action="store_true",
        help="also require every category to have exactly as many questions as COMPOSITION",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    root: Path = args.cases
    if not root.is_dir():
        print(f"{root} is not a directory", file=sys.stderr)
        return 1
    scorers = load_scorers()
    loaded: dict[Split, tuple[Case, ...]] = {}
    problems: list[str] = []
    for split in SPLITS:
        try:
            loaded[split] = load_cases(root, split, scorers)
        except CaseError as exc:
            problems.extend(str(problem) for problem in exc.problems)

    print(f"{'split':<6}{'category':<14}{'cases':>6}{'complete':>10}")
    for split, cases in loaded.items():
        for category, count in count_by_category(cases).items():
            wanted = COMPOSITION[split][category]
            print(f"{split:<6}{category:<14}{count:>6}{wanted:>10}")
            if args.complete and count != wanted:
                problems.append(f"{split}: category {category} has {count} cases, not {wanted}")
    for split, cases in loaded.items():
        print(f"{split} dataset_sha256 {dataset_sha256(cases)}")

    if problems:
        print(f"{len(problems)} problem(s):", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    return 0
