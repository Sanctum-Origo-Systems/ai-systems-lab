"""Questions made from templates with a fixed seed, so the right answer is computed, not typed.

A category's templates live in the module of that name in this package, as ``TEMPLATES``: a
tuple of functions ``(rng: random.Random) -> Draft``. Adding a file here is enough to add a
category. If the published questions ever end up in a model's training data, another seed gives
a fresh set.

Only the ``random.Random`` passed in may decide anything: no clock, no global random state and no
iteration over sets, so the same arguments always give the same questions.
"""

import importlib
import pkgutil
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from lab_evals.cases import CATEGORIES, SPLITS, prompt_key
from lab_evals.types import Case, Category, Split

MAX_REDRAWS = 1000
"""How many repeated prompts ``generate`` draws again before it gives up."""

MAX_COUNT = 999
"""Ids have three digits."""


@dataclass(frozen=True, kw_only=True)
class Draft:
    """One question a template made, before it has an id."""

    prompt: str
    expected: Mapping[str, Any]
    scorer: str
    max_tokens: int


Template = Callable[[random.Random], Draft]


def template_categories() -> tuple[Category, ...]:
    """The categories that have a module in this package, in the order of ``Category``."""
    found = {module.name for module in pkgutil.iter_modules(__path__)}
    return tuple(category for category in CATEGORIES if category in found)


def templates(category: Category) -> tuple[Template, ...]:
    """The templates of ``category``. Raises ValueError if it is not one, or has none."""
    if category not in CATEGORIES:
        raise ValueError(f"category must be one of {', '.join(CATEGORIES)}, not {category!r}")
    if category not in template_categories():
        raise ValueError(f"category {category} has no templates")
    found = tuple(importlib.import_module(f"{__name__}.{category}").TEMPLATES)
    if not found:
        raise ValueError(f"category {category} has no templates")
    return found


def generate(
    category: Category, split: Split, count: int, seed: int, *, avoid: Iterable[str] = ()
) -> tuple[Case, ...]:
    """``count`` questions of ``category`` for ``split``, with ids from ``<category>-<split>-001``.

    Question ``n`` comes from template ``n mod len(TEMPLATES)``, so every template is used in
    every run of ``len(TEMPLATES)`` questions. No two prompts are equal after ``prompt_key``,
    and none equals one in ``avoid``, such as the other split's: a repeat is drawn again from
    the same template. Raises ValueError for an unknown category or split, a count outside 0 to
    MAX_COUNT, or more than MAX_REDRAWS repeats.
    """
    if split not in SPLITS:
        raise ValueError(f"split must be one of {', '.join(SPLITS)}, not {split!r}")
    if not 0 <= count <= MAX_COUNT:
        raise ValueError(f"count must be 0 to {MAX_COUNT}, not {count}")
    found = templates(category)
    rng = random.Random(seed)
    seen = {prompt_key(prompt) for prompt in avoid}
    redraws = 0
    cases: list[Case] = []
    for number in range(1, count + 1):
        template = found[(number - 1) % len(found)]
        draft = template(rng)
        while prompt_key(draft.prompt) in seen:
            redraws += 1
            if redraws > MAX_REDRAWS:
                raise ValueError(
                    f"{category}: {count} different prompts not reached after {MAX_REDRAWS} redraws"
                )
            draft = template(rng)
        seen.add(prompt_key(draft.prompt))
        cases.append(
            Case(
                id=f"{category}-{split}-{number:03d}",
                category=category,
                split=split,
                prompt=draft.prompt,
                max_tokens=draft.max_tokens,
                scorer=draft.scorer,
                expected=draft.expected,
            )
        )
    return tuple(cases)
