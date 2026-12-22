"""``generate-cases``: write the questions made from templates, then every question's noisy twin.

Every category with a module in ``lab_evals.templates`` gets ``<root>/<split>/<category>.jsonl``
with as many questions as ``COMPOSITION`` asks, from the seed in ``SEEDS``. Then every category
whose clean file is there, typed by hand or just written, gets
``<root>/<split>/<category>-noisy.jsonl``: one noisy twin per question, from the same seed. The
same seeds always give the same bytes, so the committed files can be checked by running it again.
"""

import argparse
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from lab_evals.cases import CASES_ROOT, CATEGORIES, COMPOSITION, load_file, write_cases
from lab_evals.noise import SUFFIX, make_twin
from lab_evals.scorers import load_scorers
from lab_evals.templates import generate, template_categories
from lab_evals.types import Split

SEEDS: Mapping[Split, int] = MappingProxyType({"test": 2, "dev": 1})
"""The seed of each split, in the order the splits are written. A new seed gives a fresh set."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "generate-cases", help="write the questions that come from templates, and every noisy twin"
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
    scorers = load_scorers()
    for category in CATEGORIES:
        for split, seed in SEEDS.items():
            clean = root / split / f"{category}.jsonl"
            if not clean.is_file():
                continue
            twins = [make_twin(case, seed) for case in load_file(clean, split, scorers)]
            path = root / split / f"{category}{SUFFIX}.jsonl"
            write_cases(path, twins)
            print(path)
    return 0
