"""The contract test runs on the integration tests' BookStack fixture (`tests/integration`)."""

from integration.conftest import (  # noqa: F401 - the fixtures and the skip hook
    admin_client,
    bookstack,
    pytest_collection_modifyitems,
)
