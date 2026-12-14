"""The endpoint registry against the API docs of a real BookStack.

`GET /api/docs.json` lists every endpoint of the running version with its method and the
fields it validates (`body_params`). Every endpoint in `bookstack_mcp.client.endpoints` that
the version has must be there with its method, and every field the server sends must be
among the endpoint's fields where BookStack lists them. The nightly workflow runs this
against each BookStack version in its matrix; `tests/unit/test_endpoints.py` runs the same
check against samples of the docs.
"""

import httpx2
import pytest

from bookstack_mcp.client import endpoints
from bookstack_mcp.client.version import Features

pytestmark = pytest.mark.integration


def test_the_registry_matches_bookstack_api_docs(admin_client: httpx2.Client) -> None:
    system = admin_client.get("/system")
    assert system.status_code == 200, system.text[:500]
    docs = admin_client.get("/docs.json")
    assert docs.status_code == 200, docs.text[:500]

    problems = endpoints.check_docs(docs.json(), Features.from_version(system.json()["version"]))

    assert problems == [], "\n".join(problems)
