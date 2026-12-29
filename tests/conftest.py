"""
pytest configuration for ka9q-python tests
"""
import os

import pytest


def pytest_addoption(parser):
    """Add command line options for tests"""
    parser.addoption(
        "--radiod-host",
        action="store",
        default=os.environ.get("RADIOD_HOST", "bee1-status.local"),
        help="Hostname of radiod instance to test against (for integration tests). "
             "Override per-run with --radiod-host=<host> or RADIOD_HOST=<host>."
    )


@pytest.fixture(scope="session")
def radiod_address(request):
    """Address of the radiod instance to test against.

    Resolution order: --radiod-host CLI option > $RADIOD_HOST env > $RADIOD_ADDRESS env > default.
    """
    return (
        request.config.getoption("--radiod-host")
        or os.environ.get("RADIOD_ADDRESS")
        or "bee1-status.local"
    )


@pytest.fixture(autouse=True)
def _send_without_confirming(monkeypatch):
    """No radiod answers in a unit test, so do not wait for its reply.
    tests/test_confirm.py has one that does, and passes confirm=True."""
    from ka9q.control import RadiodControl
    monkeypatch.setattr(RadiodControl, "CONFIRM", False)
