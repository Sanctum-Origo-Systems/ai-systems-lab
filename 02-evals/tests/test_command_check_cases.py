"""``check-cases``: ``--cases DIR`` like every other command, ``--root DIR`` as a hidden alias."""

import shutil

import pytest
from lab_evals.__main__ import main
from lab_evals.cases import CASES_ROOT, SPLITS


@pytest.fixture
def cases_copy(tmp_path):
    copy = tmp_path / "cases"
    for split in SPLITS:
        shutil.copytree(CASES_ROOT / split, copy / split)
    return copy


def test_cases_and_root_give_the_same_result(cases_copy, capsys):
    assert main(["check-cases", "--cases", str(cases_copy)]) == 0
    with_cases = capsys.readouterr()
    assert main(["check-cases", "--root", str(cases_copy)]) == 0
    with_root = capsys.readouterr()

    assert with_cases == with_root
    assert "test dataset_sha256 " in with_cases.out


@pytest.mark.parametrize("option", ["--cases", "--root"])
def test_the_option_names_the_folder_it_checks(tmp_path, capsys, option):
    missing = tmp_path / "no-such-folder"

    assert main(["check-cases", option, str(missing)]) == 1
    assert f"{missing} is not a directory" in capsys.readouterr().err


def test_help_shows_cases_and_hides_root(capsys):
    with pytest.raises(SystemExit):
        main(["check-cases", "--help"])

    out = capsys.readouterr().out
    assert "--cases" in out
    assert "--root" not in out
