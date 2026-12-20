"""``generate-cases``: write the questions made from templates, one file per split and category.

Every category with a module in ``lab_evals.templates`` gets ``<root>/<split>/<category>.jsonl``
with as many questions as ``COMPOSITION`` asks, from the seed in ``SEEDS``. The same seeds always
give the same bytes, so the committed files can be checked by running it again.
"""

import argparse
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from lab_evals.cases import CASES_ROOT, COMPOSITION, write_cases
from lab_evals.templates import generate, template_categories
from lab_evals.types import Split

SEEDS: Mapping[Split, int] = MappingProxyType({"test": 2, "dev": 1})
"""The seed of each split, in the order the splits are written. A new seed gives a fresh set."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "generate-cases", help="write the questions that come from templates"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=CASES_ROOT,
        help="the directory with dev/ and test/ (default: this workstream's cases/)",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    root: Path = args.root
    for category in template_categories():
        written: list[str] = []
        for split, seed in SEEDS.items():
            # A prompt in both splits is refused when they load, so dev avoids test's prompts.
            cases = generate(category, split, COMPOSITION[split][category], seed, avoid=written)
            written.extend(case.prompt for case in cases)
            path = root / split / f"{category}.jsonl"
            write_cases(path, cases)
            print(path)
    return 0
