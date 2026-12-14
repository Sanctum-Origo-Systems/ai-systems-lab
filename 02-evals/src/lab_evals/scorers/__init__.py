"""The scorers that grade answers in code, one module each.

A scorer module defines ``SCORERS``, a tuple of ``lab_evals.types.Scorer`` objects. Adding a
file here is enough to add a scorer.
"""

import importlib
import pkgutil

from lab_evals.types import JUDGE, Scorer, scorer_base


def load_scorers() -> dict[str, Scorer]:
    """Every scorer in this package by base name, which is what ``Case.scorer`` holds.

    Raises ValueError if two scorers share a base name, or if one takes the judge's.
    """
    scorers: dict[str, Scorer] = {}
    for module_name in sorted(module.name for module in pkgutil.iter_modules(__path__)):
        module = importlib.import_module(f"{__name__}.{module_name}")
        for scorer in module.SCORERS:
            base = scorer_base(scorer.name)
            if base == JUDGE:
                raise ValueError(f"{scorer.name} in {module_name}: {JUDGE} is a reserved name")
            if base in scorers:
                raise ValueError(
                    f"{scorer.name} in {module_name}: {scorers[base].name} has the same base name"
                )
            scorers[base] = scorer
    return scorers
