"""`load_scorers` finds scorers by itself: a new scorer is a new file."""

import sys

import pytest
from lab_evals import scorers
from lab_evals.scorers import load_scorers

HEADER = """
class Throwaway:
    def __init__(self, name):
        self.name = name
"""


@pytest.fixture
def add_scorers(tmp_path, monkeypatch):
    """Drop a scorer module where `lab_evals.scorers` looks, and forget it afterwards."""
    monkeypatch.setattr(scorers, "__path__", [*scorers.__path__, str(tmp_path)])
    added = []

    def add(module: str, *names: str) -> None:
        items = "".join(f"Throwaway({name!r}), " for name in names)
        (tmp_path / f"{module}.py").write_text(f"{HEADER}\n\nSCORERS = ({items})\n")
        added.append(module)

    yield add
    for module in added:
        sys.modules.pop(f"{scorers.__name__}.{module}", None)
        vars(scorers).pop(module, None)


def test_a_new_scorer_module_is_found_without_any_other_edit(add_scorers):
    before = load_scorers()
    add_scorers("throwaway", "throwaway_a@1", "throwaway_b@3")

    found = load_scorers()

    assert found.keys() - before.keys() == {"throwaway_a", "throwaway_b"}
    assert found["throwaway_a"].name == "throwaway_a@1"
    assert found["throwaway_b"].name == "throwaway_b@3"


def test_two_modules_with_the_same_base_name_are_refused(add_scorers):
    add_scorers("throwaway_first", "throwaway@1")
    add_scorers("throwaway_second", "throwaway@2")

    with pytest.raises(ValueError, match="throwaway@2 in throwaway_second: throwaway@1"):
        load_scorers()


def test_the_same_base_name_twice_in_one_module_is_refused(add_scorers):
    add_scorers("throwaway", "throwaway@1", "throwaway@2")

    with pytest.raises(ValueError, match="throwaway@2"):
        load_scorers()


@pytest.mark.parametrize("name", ["judge", "judge@1"])
def test_a_scorer_named_judge_is_refused(add_scorers, name):
    add_scorers("throwaway", name)

    with pytest.raises(ValueError, match="judge is a reserved name"):
        load_scorers()


def test_a_module_without_scorers_is_an_error(add_scorers, tmp_path):
    add_scorers("throwaway", "throwaway@1")
    (tmp_path / "throwaway.py").write_text("SCORER = ()\n")

    with pytest.raises(AttributeError, match="SCORERS"):
        load_scorers()
