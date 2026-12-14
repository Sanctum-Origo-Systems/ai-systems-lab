"""``python -m lab_evals <command>``. The commands are the modules in ``lab_evals.commands``."""

import argparse
import importlib
import pkgutil
import sys
from collections.abc import Sequence

from lab_evals import commands


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lab_evals",
        description="Repeatable tests of how good a model's answers are.",
    )
    subparsers = parser.add_subparsers(title="commands", metavar="<command>")
    for name in sorted(module.name for module in pkgutil.iter_modules(commands.__path__)):
        importlib.import_module(f"{commands.__name__}.{name}").register(subparsers)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code. Without a command, print help and return 2."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
