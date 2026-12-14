import importlib
import re
from importlib.metadata import PackageNotFoundError, requires, version

import lab_evals
import pytest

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


def test_langfuse_is_an_extra_and_not_installed_by_default():
    lines = [line for line in requires("lab-evals") or [] if line.startswith("langfuse")]
    assert len(lines) == 1
    assert re.search(r"extra == ['\"]langfuse['\"]", lines[0])
    with pytest.raises(PackageNotFoundError):
        version("langfuse")


@pytest.mark.anyio
async def test_anyio_backend_is_asyncio(anyio_backend):
    assert anyio_backend == "asyncio"
