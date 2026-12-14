import importlib
import re
import tomllib
from importlib.metadata import requires, version
from pathlib import Path

import lab_evals
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SUBPACKAGES = ["commands", "scorers"]


def test_lab_evals_exposes_installed_version():
    assert lab_evals.__version__ == version("lab-evals")


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", lab_evals.__version__)


@pytest.mark.parametrize("name", SUBPACKAGES)
def test_subpackage_imports(name):
    module = importlib.import_module(f"lab_evals.{name}")
    assert module.__name__ == f"lab_evals.{name}"
    # A directory without __init__.py imports as a namespace package (__file__ is None).
    assert module.__file__ is not None, f"lab_evals/{name}/__init__.py is missing"


def test_langfuse_is_an_extra_that_the_default_environment_leaves_out():
    """Checks what is declared, not what is installed: uploading a run leaves the extra behind."""
    lines = [line for line in requires("lab-evals") or [] if line.startswith("langfuse")]
    assert len(lines) == 1
    assert re.search(r"extra == ['\"]langfuse['\"]", lines[0])
    root = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    everything = [*root["project"]["dependencies"], *root["dependency-groups"]["dev"]]
    assert "lab-evals" in everything
    assert not [line for line in everything if "langfuse" in line]


@pytest.mark.anyio
async def test_anyio_backend_is_asyncio(anyio_backend):
    assert anyio_backend == "asyncio"
