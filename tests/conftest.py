"""Fixtures shared by the integration tests (`tests/integration`) and the contract test
(`tests/contract`).

`bookstack` and `admin_client` are session fixtures defined once, here, so one run of both
directories boots and provisions one BookStack. The fixtures only the integration tests use,
and the helpers below, are in `tests/integration/conftest.py`.

Tests marked ``integration`` are skipped unless ``RUN_INTEGRATION=1``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator

import httpx2
import pytest
from integration.conftest import (
    ADMIN,
    ADMIN_EMAIL,
    BASE_URL,
    VIEWER,
    VIEWER_EMAIL,
    BookStackInstance,
    _compose,
    _dump_logs,
    _ensure_viewer,
    _expect,
    _provision_token,
    _wait_for_boot,
    api,
)

# Before tests/protocol/conftest.py imports fastmcp, as in the server: importing the package
# first keeps FastMCP from reading `.env` in the working directory.
import bookstack_mcp  # noqa: F401


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("RUN_INTEGRATION") == "1":
        return
    skip = pytest.mark.skip(reason="integration test; set RUN_INTEGRATION=1 (needs Docker)")
    for item in items:
        if item.get_closest_marker("integration") is not None:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def bookstack(request: pytest.FixtureRequest) -> Iterator[BookStackInstance]:
    if shutil.which("docker") is None:
        pytest.fail("RUN_INTEGRATION=1 but the docker CLI is not on PATH", pytrace=False)

    # Tear down in a finally so a failed boot or provisioning still honours BSMCP_IT_DOWN.
    setup_failed = True
    try:
        _compose("up", "-d")
        _wait_for_boot()

        instance = BookStackInstance(base_url=BASE_URL, admin=ADMIN, viewer=VIEWER)
        _provision_token(ADMIN_EMAIL, ADMIN)
        with instance.client(ADMIN) as admin:
            _expect(api(admin, "GET", "/books", params={"count": 1}), 200)
            _ensure_viewer(admin)
        _provision_token(VIEWER_EMAIL, VIEWER)
        setup_failed = False

        yield instance
    finally:
        if os.environ.get("BSMCP_IT_DOWN") == "1":
            # The stack is about to go; keep the BookStack logs of a failed run.
            if setup_failed or request.session.testsfailed:
                _dump_logs(request.config)
            _compose("down", "-v", check=False)


@pytest.fixture(scope="session")
def admin_client(bookstack: BookStackInstance) -> Iterator[httpx2.Client]:
    with bookstack.client(bookstack.admin) as client:
        yield client
