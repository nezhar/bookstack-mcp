"""The fake BookStack reports requests the endpoint registry does not list."""

from typing import Any

import httpx2

from .conftest import BASE_URL, unregistered


def _request(method: str, path: str, **kwargs: Any) -> httpx2.Request:
    return httpx2.Request(method, f"{BASE_URL}{path}", **kwargs)


def test_a_registered_request_passes() -> None:
    assert unregistered(_request("GET", "/api/pages/1")) == []
    assert unregistered(_request("PUT", "/api/pages/1", json={"markdown": "x", "tags": []})) == []


def test_an_endpoint_outside_the_registry_is_reported() -> None:
    assert unregistered(_request("GET", "/api/pages/1/export/zip")) == [
        "GET /api/pages/1/export/zip"
    ]
    assert unregistered(_request("DELETE", "/api/pages/1")) == ["DELETE /api/pages/1"]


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


def test_query_fields_count_and_list_parameters_do_not() -> None:
    listed = _request(
        "GET", "/api/pages", params={"count": 5, "offset": 0, "sort": "name", "filter[id]": 1}
    )
    assert unregistered(listed) == []
    search = _request("GET", "/api/search", params={"query": "x", "page": 2, "count": 5})
    assert unregistered(search) == []
    tags = _request("GET", "/api/tags/values-for-name", params={"name": "a", "value": "b"})
    assert unregistered(tags) == ["GET api/tags/values-for-name: field 'value'"]
