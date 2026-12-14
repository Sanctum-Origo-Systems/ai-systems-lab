"""`python -m lab_evals` finds its commands by itself: a new command is a new file."""

import subprocess
import sys

import pytest
from lab_evals import commands
from lab_evals.__main__ import main

COMMAND = """
def register(subparsers):
    parser = subparsers.add_parser("{name}", help="{name} help")
    parser.add_argument("--code", type=int, default=0)
    parser.set_defaults(func=run)


def run(args):
    print("{name} ran")
    return args.code
"""


@pytest.fixture
def add_command(tmp_path, monkeypatch):
    """Drop a command module where `lab_evals.commands` looks, and forget it afterwards."""
    monkeypatch.setattr(commands, "__path__", [*commands.__path__, str(tmp_path)])
    added = []

    def add(module: str, name: str) -> None:
        (tmp_path / f"{module}.py").write_text(COMMAND.format(name=name))
        added.append(module)

    yield add
    for module in added:
        sys.modules.pop(f"{commands.__name__}.{module}", None)
        vars(commands).pop(module, None)


def test_without_a_command_it_prints_help_and_returns_2(capsys):
    assert main([]) == 2
    assert "usage: python -m lab_evals" in capsys.readouterr().out


def test_a_new_command_module_is_found_without_any_other_edit(add_command, capsys):
    add_command("throwaway", "throw-away")

    assert main(["throw-away"]) == 0
    assert capsys.readouterr().out == "throw-away ran\n"


def test_the_commands_exit_code_is_returned(add_command):
    add_command("throwaway", "throw-away")

    assert main(["throw-away", "--code", "3"]) == 3


def test_commands_are_listed_in_module_name_order(add_command, capsys):
    # Neither the order the files were added in nor the order of the command names.
    add_command("zz_second", "alpha")
    add_command("zz_first", "omega")

    assert main([]) == 2
    out = capsys.readouterr().out
    assert out.index("omega help") < out.index("alpha help")


def test_an_unknown_command_is_refused(add_command, capsys):
    add_command("throwaway", "throw-away")

    with pytest.raises(SystemExit) as exit_info:
        main(["no-such-command"])
    assert exit_info.value.code == 2
    assert "no-such-command" in capsys.readouterr().err


def test_it_runs_as_a_module_and_exits_with_mains_code():
    result = subprocess.run(
        [sys.executable, "-m", "lab_evals"], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 2
    assert "usage: python -m lab_evals" in result.stdout
