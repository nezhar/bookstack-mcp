"""The protocol tests' client reports requests the endpoint registry does not list."""

from typing import Any

import httpx2
import pytest

from bookstack_mcp.client import BookStackClient
from bookstack_mcp.client.version import Features

from .conftest import BASE_URL, MakeServer, RegistryCheck, unregistered


class OwnFake:
    """A module's own fake BookStack, as some protocol modules have: it answers every request
    itself, without the shared `FakeBookStack`."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.paths.append(request.url.path)
        return httpx2.Response(200, json={})


@pytest.fixture
def fake_bookstack() -> OwnFake:
    return OwnFake()


def _request(method: str, path: str, **kwargs: Any) -> httpx2.Request:
    return httpx2.Request(method, f"{BASE_URL}{path}", **kwargs)


def test_a_registered_request_passes() -> None:
    assert unregistered(_request("GET", "/api/pages/1")) == []
    assert unregistered(_request("PUT", "/api/pages/1", json={"markdown": "x", "tags": []})) == []


def test_an_endpoint_outside_the_registry_is_reported() -> None:
    assert unregistered(_request("GET", "/api/pages/1/export/zip")) == [
        "GET /api/pages/1/export/zip"
    ]
    assert unregistered(_request("DELETE", "/api/attachments/1")) == ["DELETE /api/attachments/1"]


def test_a_body_field_outside_the_registry_is_reported() -> None:
    request = _request("PUT", "/api/pages/1", json={"markdown": "x", "markdwn": "y"})
    assert unregistered(request) == ["PUT api/pages/{id}: field 'markdwn'"]


def test_form_fields_count_and_the_method_override_does_not() -> None:
    request = _request(
        "POST",
        "/api/attachments",
        data={"name": "a", "uploaded_to": "1", "_method": "POST", "extra": "x"},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert unregistered(request) == ["POST api/attachments: field 'extra'"]


def test_url_encoded_form_fields_count() -> None:
    request = _request("PUT", "/api/pages/1", data={"markdown": "x", "markdwn": "y"})
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert unregistered(request) == ["PUT api/pages/{id}: field 'markdwn'"]


def test_the_method_override_of_a_form_post_picks_the_endpoint() -> None:
    put = _request("POST", "/api/pages/1", data={"_method": "PUT", "markdown": "x"})
    assert unregistered(put) == []
    multipart = _request(
        "POST",
        "/api/pages/1",
        data={"_method": "put", "markdwn": "x"},
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert unregistered(multipart) == [
        "PUT api/pages/{id}: field 'file'",
        "PUT api/pages/{id}: field 'markdwn'",
    ]
    delete = _request("POST", "/api/pages/1", data={"_method": "DELETE"})
    assert unregistered(delete) == []
    delete = _request("POST", "/api/attachments/1", data={"_method": "DELETE"})
    assert unregistered(delete) == ["DELETE /api/attachments/1"]


def test_list_parameters_count_on_an_endpoint_that_does_not_list() -> None:
    request = _request("GET", "/api/pages/1", params={"count": 5, "filter[id]": 1})
    assert unregistered(request) == [
        "GET api/pages/{id}: field 'count'",
        "GET api/pages/{id}: field 'filter[id]'",
    ]


def test_query_fields_count_and_list_parameters_do_not() -> None:
    listed = _request(
        "GET", "/api/pages", params={"count": 5, "offset": 0, "sort": "name", "filter[id]": 1}
    )
    assert unregistered(listed) == []
    search = _request("GET", "/api/search", params={"query": "x", "page": 2, "count": 5})
    assert unregistered(search) == []
    tags = _request("GET", "/api/tags/values-for-name", params={"name": "a", "value": "b"})
    assert unregistered(tags) == ["GET api/tags/values-for-name: field 'value'"]


async def test_requests_to_a_module_s_own_fake_are_checked(
    bookstack_client: BookStackClient, registry_check: RegistryCheck, fake_bookstack: OwnFake
) -> None:
    await bookstack_client.get_json("/pages/1/export/zip")
    await bookstack_client.put_json("/pages/1", {"markdwn": "x"})
    assert fake_bookstack.paths == ["/api/pages/1/export/zip", "/api/pages/1"]
    with pytest.raises(AssertionError, match="register them there") as failed:
        registry_check.verify()
    assert "GET /api/pages/1/export/zip" in str(failed.value)
    assert "PUT api/pages/{id}: field 'markdwn'" in str(failed.value)
    registry_check.outside.clear()


def test_an_endpoint_the_version_lacks_is_reported() -> None:
    request = _request("GET", "/api/search/book/1", params={"query": "x"})
    assert unregistered(request) == []
    assert unregistered(request, Features.from_version("v26.05.5")) == [
        "GET api/search/book/{id}: not on this BookStack version (needs scoped_search)"
    ]


def test_a_field_the_version_lacks_is_reported() -> None:
    request = _request("PUT", "/api/pages/1", json={"markdown": "x", "changelog": "c"})
    assert unregistered(request) == []
    assert unregistered(request, Features.from_version("v26.05.5")) == [
        "PUT api/pages/{id}: field 'changelog'"
    ]


async def test_the_server_s_version_sets_what_the_check_allows(
    make_server: MakeServer, bookstack_client: BookStackClient, registry_check: RegistryCheck
) -> None:
    make_server(tools=[], version="v26.05.5")
    await bookstack_client.get_json("/search/book/1", {"query": "x"})
    assert registry_check.outside == [
        "GET api/search/book/{id}: not on this BookStack version (needs scoped_search)"
    ]
    registry_check.outside.clear()
