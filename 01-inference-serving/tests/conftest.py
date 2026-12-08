import pytest


@pytest.fixture
def anyio_backend():
    """Run anyio-marked async tests on asyncio only (anyio ships with httpx)."""
    return "asyncio"
