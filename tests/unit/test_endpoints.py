"""The endpoint registry, and its check against BookStack's API docs.

`data/api-docs-<version>.json` are samples of `GET /api/docs.json` for each supported BookStack
version, built from BookStack's source at that tag the way `app/Api/ApiDocsGenerator.php`
builds the docs: the routes of `routes/api.php`, and each controller's validation rules as
`body_params`. They are trimmed to the models the server uses and to `name`, `uri`, `method`
and `body_params`. The contract test (`tests/contract`) runs the same check on a real
BookStack.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bookstack_mcp.client import endpoints
from bookstack_mcp.client.endpoints import (
    ENDPOINTS,
    PAGES_CREATE,
    PAGES_DELETE,
    PAGES_LIST,
    PAGES_READ,
    PAGES_UPDATE,
    REVISIONS_LIST,
    REVISIONS_READ,
    SEARCH_BOOK,
    Endpoint,
    check_docs,
)
from bookstack_mcp.client.version import Features, parse_version
from bookstack_mcp.tools import FEATURE_NAMES

DATA = Path(__file__).with_name("data")


def _docs(version: str) -> dict[str, Any]:
    path = DATA / f"api-docs-{version}.json"
    docs: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return docs


def _features(version: str) -> Features:
    return Features.from_version(version)


VERSIONS = sorted(
    (path.stem.removeprefix("api-docs-") for path in DATA.glob("api-docs-*.json")),
    key=parse_version,
)
OLDEST, NEWEST = VERSIONS[0], VERSIONS[-1]


def test_the_samples_span_versions_with_and_without_the_newer_features() -> None:
    assert not _features(OLDEST).scoped_search
    assert not _features(OLDEST).changelog
    assert _features(NEWEST).scoped_search
    assert _features(NEWEST).changelog
    assert _features(NEWEST).revisions_api
    assert not _features(VERSIONS[-2]).revisions_api


@pytest.mark.parametrize("version", VERSIONS)
def test_the_registry_matches_the_docs_of_each_supported_version(version: str) -> None:
    assert check_docs(_docs(version), _features(version)) == []


def _renamed(endpoint: Endpoint, old: str, new: str) -> Endpoint:
    field_needs = {new if name == old else name: f for name, f in endpoint.field_needs.items()}
    return dataclasses.replace(
        endpoint, fields=endpoint.fields - {old} | {new}, field_needs=field_needs
    )


def _fields() -> Iterator[Any]:
    for version in VERSIONS:
        for endpoint in ENDPOINTS:
            if endpoint.available(_features(version)):
                for name in sorted(endpoint.fields_on(_features(version))):
                    yield pytest.param(version, endpoint, name, id=f"{version} {endpoint} {name}")


@pytest.mark.parametrize(("version", "endpoint", "name"), list(_fields()))
def test_a_renamed_registry_field_fails_the_check(
    version: str, endpoint: Endpoint, name: str
) -> None:
    renamed = _renamed(endpoint, name, f"{name}_renamed")

    problems = check_docs(_docs(version), _features(version), [renamed])

    assert len(problems) == 1
    assert problems[0].startswith(f"{endpoint}: BookStack does not take the field '{name}_renamed'")


def _endpoints() -> Iterator[Any]:
    for endpoint in ENDPOINTS:
        yield pytest.param(endpoint, id=str(endpoint))


@pytest.mark.parametrize("endpoint", list(_endpoints()))
def test_a_renamed_registry_endpoint_fails_the_check(endpoint: Endpoint) -> None:
    moved = dataclasses.replace(endpoint, uri=endpoint.uri + "-renamed")

    problems = check_docs(_docs(NEWEST), _features(NEWEST), [moved])

    assert problems == [f"{moved}: not in BookStack's API docs."]


def test_a_wrong_method_fails_the_check_and_names_the_listed_ones() -> None:
    posted = dataclasses.replace(PAGES_READ, method="POST")

    problems = check_docs(_docs(NEWEST), _features(NEWEST), [posted])

    assert problems == [
        "POST api/pages/{id}: not in BookStack's API docs (it lists DELETE, GET, PUT "
        "api/pages/{id})."
    ]


def test_a_field_bookstack_renames_fails_the_check() -> None:
    docs = _docs(NEWEST)
    [update] = [e for e in docs["pages"] if e["method"] == "PUT"]
    update["body_params"]["markdown_text"] = update["body_params"].pop("markdown")

    problems = check_docs(docs, _features(NEWEST))

    [problem] = problems
    assert problem.startswith("PUT api/pages/{id}: BookStack does not take the field 'markdown'")
    assert "markdown_text" in problem


def test_an_endpoint_bookstack_drops_fails_the_check() -> None:
    docs = _docs(NEWEST)
    docs["pages"] = [e for e in docs["pages"] if e["uri"] != "api/pages/{id}/export/markdown"]

    assert check_docs(docs, _features(NEWEST)) == [
        "GET api/pages/{id}/export/markdown: not in BookStack's API docs."
    ]


def test_fields_are_not_checked_where_the_docs_list_none() -> None:
    docs = _docs(NEWEST)
    [update] = [e for e in docs["pages"] if e["method"] == "PUT"]
    update["body_params"] = None

    assert check_docs(docs, _features(NEWEST), [PAGES_UPDATE]) == []


def test_an_endpoint_a_version_lacks_is_skipped_only_with_its_feature_named() -> None:
    assert check_docs(_docs(OLDEST), _features(OLDEST), [SEARCH_BOOK]) == []

    ungated = dataclasses.replace(SEARCH_BOOK, needs=None)
    assert check_docs(_docs(OLDEST), _features(OLDEST), [ungated]) == [
        "GET api/search/book/{id}: not in BookStack's API docs."
    ]


def test_a_field_a_version_lacks_is_skipped_only_with_its_feature_named() -> None:
    assert check_docs(_docs(OLDEST), _features(OLDEST), [PAGES_CREATE, PAGES_UPDATE]) == []

    ungated = dataclasses.replace(PAGES_UPDATE, field_needs={})
    [problem] = check_docs(_docs(OLDEST), _features(OLDEST), [ungated])
    assert problem.startswith("PUT api/pages/{id}: BookStack does not take the field 'changelog'")


@pytest.mark.parametrize("docs", [{}, [], None, {"pages": "x"}, {"pages": [{"uri": 1}]}])
def test_docs_in_another_format_fail_the_check(docs: object) -> None:
    problems = check_docs(docs, _features(NEWEST))

    if docs == {"pages": [{"uri": 1}]}:
        assert len(problems) == len(ENDPOINTS)
    else:
        assert problems == [
            "The API docs list no endpoints: not the docs.json format this check reads."
        ]


def test_the_samples_are_not_changed_by_the_tests() -> None:
    docs = _docs(NEWEST)
    before = copy.deepcopy(docs)
    check_docs(docs, _features(NEWEST))
    assert docs == before


# -- paths and lookup ------------------------------------------------------------------


def test_path_fills_the_ids_in() -> None:
    assert PAGES_READ.path(12) == "/pages/12"
    assert PAGES_LIST.path() == "/pages"
    assert endpoints.EXPORTS["book", "pdf"].path(3) == "/books/3/export/pdf"


@pytest.mark.parametrize(("endpoint", "ids"), [(PAGES_READ, ()), (PAGES_LIST, (1,))])
def test_path_wants_one_id_per_placeholder(endpoint: Endpoint, ids: tuple[int, ...]) -> None:
    with pytest.raises(TypeError, match="ids"):
        endpoint.path(*ids)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/pages", PAGES_LIST),
        ("POST", "/api/pages", PAGES_CREATE),
        ("GET", "/api/pages/12", PAGES_READ),
        ("put", "/api/pages/12", PAGES_UPDATE),
        ("GET", "/api/search/book/3", SEARCH_BOOK),
        ("DELETE", "/api/pages/12", PAGES_DELETE),
        ("GET", "/api/revisions", REVISIONS_LIST),
        ("GET", "/api/revisions/5", REVISIONS_READ),
        ("PUT", "/api/revisions/5", None),
        ("DELETE", "/api/attachments/12", None),
        ("GET", "/api/pages/12/export/zip", None),
        ("GET", "/api/pages/12/", None),
        ("GET", "/pages/12", None),
    ],
)
def test_find_gives_the_endpoint_of_a_request(
    method: str, path: str, expected: Endpoint | None
) -> None:
    assert endpoints.find(method, path) is expected


def test_every_endpoint_is_registered_once_with_known_features() -> None:
    assert len({(e.method, e.uri) for e in ENDPOINTS}) == len(ENDPOINTS)
    for endpoint in ENDPOINTS:
        assert endpoint.needs is None or endpoint.needs in FEATURE_NAMES
        assert set(endpoint.field_needs.values()) <= FEATURE_NAMES
        assert set(endpoint.field_needs) <= endpoint.fields
        assert not endpoint.listing or endpoint.method == "GET"


def test_large_answers_hold_a_page_or_unpaged_contents() -> None:
    # The client reads these up to BOOKSTACK_MCP_MAX_JSON_BYTES, every other answer up to
    # MAX_SMALL_JSON_BYTES.
    assert {str(e) for e in ENDPOINTS if e.large_answer} == {
        "POST api/pages",
        "GET api/pages/{id}",
        "PUT api/pages/{id}",
        "GET api/revisions/{id}",
        "GET api/books/{id}",
        "GET api/chapters/{id}",
        "GET api/shelves/{id}",
    }
    with pytest.raises(ValueError, match="a list page is never a large answer"):
        endpoints._add("GET", "api/not-registered", listing=True, large_answer=True)


@pytest.mark.parametrize(
    "gates",
    [
        {"needs": "markdown"},
        {"field_needs": {"name": "markdown"}},
        {"needs": "no_such_feature"},
    ],
)
def test_the_registry_takes_only_yes_or_no_features(gates: dict[str, Any]) -> None:
    # `Features.markdown` holds the version's markdown rules: it is no feature an endpoint needs.
    with pytest.raises(ValueError, match="are not yes-or-no Features fields"):
        endpoints._add("GET", "api/not-registered", ("name",), **gates)


def test_the_registry_reaches_no_accounts_permissions_or_recovery_data() -> None:
    """Every request the server sends is in the registry (`RegistryCheck` holds the protocol
    tests to it). It reaches no users, roles, permissions, audit log, imports or recycle bin,
    changes no revision, and deletes only the four kinds `delete_item` takes."""
    off_limits = (
        "api/users",
        "api/roles",
        "api/content-permissions",
        "api/audit-log",
        "api/imports",
        "api/recycle-bin",
    )
    assert [str(e) for e in ENDPOINTS if e.uri.startswith(off_limits)] == []
    revisions = {str(e) for e in ENDPOINTS if e.uri.startswith("api/revisions")}
    assert revisions == {"GET api/revisions", "GET api/revisions/{id}"}
    assert sorted(str(e) for e in ENDPOINTS if e.method == "DELETE") == [
        "DELETE api/books/{id}",
        "DELETE api/chapters/{id}",
        "DELETE api/pages/{id}",
        "DELETE api/shelves/{id}",
    ]
