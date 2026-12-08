import importlib
import re
from importlib.metadata import version

import lab_serving
import pytest

SUBPACKAGES = ["backends", "sim", "admission", "jobs", "worker", "autoscaler", "bench"]


def test_lab_serving_exposes_installed_version():
    assert lab_serving.__version__ == version("lab-serving")


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", lab_serving.__version__)


@pytest.mark.parametrize("name", SUBPACKAGES)
def test_subpackage_imports(name):
    module = importlib.import_module(f"lab_serving.{name}")
    assert module.__name__ == f"lab_serving.{name}"
    # A directory without __init__.py imports as a namespace package (__file__ is None).
    assert module.__file__ is not None, f"lab_serving/{name}/__init__.py is missing"


@pytest.mark.anyio
async def test_anyio_backend_is_asyncio(anyio_backend):
    assert anyio_backend == "asyncio"
