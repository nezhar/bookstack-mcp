"""Every BookStack API endpoint the server calls, and the request fields it sends to each.

The client and the tools build their request paths from these entries
(`PAGES_READ.path(12)` is `/pages/12`), so this module lists everything the server asks
BookStack for. Two checks keep the list honest:

- The protocol tests fail a test whose tool sends a request to an endpoint missing here or
  missing from the BookStack version under test, or a field its entry does not list (`find`).
- The contract test (`tests/contract`) reads BookStack's own API docs (`GET /api/docs.json`)
  and fails when an endpoint or a field listed here is missing from them (`check_docs`). The
  nightly workflow runs it against every BookStack version in its matrix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, get_type_hints

from bookstack_mcp.client.version import Features

Method = Literal["GET", "POST", "PUT", "DELETE"]

_PLACEHOLDER = re.compile(r"\{\w+\}")
_FEATURES = frozenset(name for name, hint in get_type_hints(Features).items() if hint is bool)
"""What `needs` and `field_needs` may name: the yes-or-no fields of `Features`."""


@dataclass(frozen=True, eq=False)
class Endpoint:
    """One endpoint, as BookStack's API docs list it.

    `uri` is BookStack's route with its placeholders (`api/pages/{id}`). `fields` are the
    request fields the server sends that BookStack validates: the JSON or form body of a
    write, the query of a search. `listing` marks BookStack's list endpoints, which also take
    the list parameters (`count`, `offset`, `sort`, `filter[...]`) its API docs do not list as
    fields. `needs` names the `Features` flag a version needs for the endpoint, and
    `field_needs` the flag for each field that only newer versions take. `large_answer` marks
    the endpoints whose JSON answer may be large: one with a page's content, or with an item's
    whole contents, which BookStack does not page. The client reads those up to
    `BOOKSTACK_MCP_MAX_JSON_BYTES` and every other JSON answer up to `MAX_SMALL_JSON_BYTES`
    (`client.http`).
    """

    method: Method
    uri: str
    fields: frozenset[str] = frozenset()
    needs: str | None = None
    field_needs: Mapping[str, str] = field(default_factory=dict)
    listing: bool = False
    large_answer: bool = False

    def __str__(self) -> str:
        return f"{self.method} {self.uri}"

    def path(self, *ids: int) -> str:
        """The path for `BookStackClient`, relative to `/api`, with `ids` in the placeholders.

        `PAGES_READ.path(12)` is `/pages/12`, `PAGES_LIST.path()` is `/pages`.
        """
        placeholders = _PLACEHOLDER.findall(self.uri)
        if len(ids) != len(placeholders):
            raise TypeError(f"{self} takes {len(placeholders)} ids, got {len(ids)}")
        values = iter(ids)
        filled = _PLACEHOLDER.sub(lambda _: str(next(values)), self.uri)
        return "/" + filled.removeprefix("api/")

    def matches(self, method: str, path: str) -> bool:
        """Whether a request (`GET`, `/api/pages/12`) goes to this endpoint."""
        pattern = "/" + "[^/]+".join(re.escape(part) for part in _PLACEHOLDER.split(self.uri))
        return method.upper() == self.method and re.fullmatch(pattern, path) is not None

    def available(self, features: Features) -> bool:
        """Whether a BookStack version with `features` has this endpoint."""
        return self.needs is None or bool(getattr(features, self.needs))

    def fields_on(self, features: Features) -> frozenset[str]:
        """The fields a BookStack version with `features` takes."""
        return frozenset(
            name
            for name in self.fields
            if name not in self.field_needs or getattr(features, self.field_needs[name])
        )


_registered: list[Endpoint] = []


def _add(
    method: Method,
    uri: str,
    fields: Iterable[str] = (),
    *,
    needs: str | None = None,
    field_needs: Mapping[str, str] | None = None,
    listing: bool = False,
    large_answer: bool = False,
) -> Endpoint:
    endpoint = Endpoint(
        method, uri, frozenset(fields), needs, dict(field_needs or {}), listing, large_answer
    )
    if listing and method != "GET":
        raise ValueError(f"{endpoint}: only GET endpoints list")
    if listing and large_answer:
        raise ValueError(f"{endpoint}: a list page is never a large answer")
    flags = set(endpoint.field_needs.values()) | ({needs} if needs is not None else set())
    if not flags <= _FEATURES:
        raise ValueError(
            f"{endpoint}: {sorted(flags - _FEATURES)} are not yes-or-no Features fields"
        )
    if not endpoint.field_needs.keys() <= endpoint.fields:
        raise ValueError(f"{endpoint}: field_needs names fields it does not send")
    if any((e.method, e.uri) == (method, uri) for e in _registered):
        raise ValueError(f"{endpoint} is registered twice")
    _registered.append(endpoint)
    return endpoint


SYSTEM_READ = _add("GET", "api/system")

SHELVES_LIST = _add("GET", "api/shelves", listing=True)
# A shelf, book or chapter read lists all its books, chapters or pages, without paging.
SHELVES_READ = _add("GET", "api/shelves/{id}", large_answer=True)
SHELVES_UPDATE = _add("PUT", "api/shelves/{id}", ("name", "description", "tags", "books"))
SHELVES_DELETE = _add("DELETE", "api/shelves/{id}")

BOOKS_LIST = _add("GET", "api/books", listing=True)
BOOKS_CREATE = _add("POST", "api/books", ("name", "description", "tags", "default_template_id"))
BOOKS_READ = _add("GET", "api/books/{id}", large_answer=True)
BOOKS_UPDATE = _add("PUT", "api/books/{id}", ("name", "description", "tags"))
BOOKS_DELETE = _add("DELETE", "api/books/{id}")

CHAPTERS_LIST = _add("GET", "api/chapters", listing=True)
CHAPTERS_CREATE = _add(
    "POST",
    "api/chapters",
    ("book_id", "name", "description", "tags", "priority", "default_template_id"),
)
CHAPTERS_READ = _add("GET", "api/chapters/{id}", large_answer=True)
CHAPTERS_UPDATE = _add("PUT", "api/chapters/{id}", ("book_id", "name", "description", "tags"))
CHAPTERS_DELETE = _add("DELETE", "api/chapters/{id}")

_PAGE_FIELDS = ("book_id", "chapter_id", "name", "markdown", "html", "tags", "priority")
PAGES_LIST = _add("GET", "api/pages", listing=True)
# A page read, and a page create or update, answer with the page's content (three times).
PAGES_CREATE = _add(
    "POST",
    "api/pages",
    (*_PAGE_FIELDS, "changelog"),
    field_needs={"changelog": "changelog"},
    large_answer=True,
)
PAGES_READ = _add("GET", "api/pages/{id}", large_answer=True)
PAGES_UPDATE = _add(
    "PUT",
    "api/pages/{id}",
    (*_PAGE_FIELDS, "changelog"),
    field_needs={"changelog": "changelog"},
    large_answer=True,
)
PAGES_DELETE = _add("DELETE", "api/pages/{id}")

EXPORTS: Mapping[tuple[str, str], Endpoint] = {
    (kind, fmt): _add("GET", f"api/{kind}s/{{id}}/export/{fmt}")
    for kind in ("page", "chapter", "book")
    for fmt in ("markdown", "plaintext", "html", "pdf")
}
"""The exports by (kind, format): `EXPORTS["page", "pdf"]` is `GET api/pages/{id}/export/pdf`."""
PAGES_EXPORT_MARKDOWN = EXPORTS["page", "markdown"]

ATTACHMENTS_LIST = _add("GET", "api/attachments", listing=True)
ATTACHMENTS_CREATE = _add("POST", "api/attachments", ("name", "uploaded_to", "link", "file"))
ATTACHMENTS_READ = _add("GET", "api/attachments/{id}")

COMMENTS_CREATE = _add(
    "POST", "api/comments", ("page_id", "html", "reply_to", "content_ref"), needs="comments_api"
)
COMMENTS_UPDATE = _add("PUT", "api/comments/{id}", ("archived",), needs="comments_api")

IMAGE_GALLERY_LIST = _add("GET", "api/image-gallery", listing=True)
IMAGE_GALLERY_CREATE = _add("POST", "api/image-gallery", ("type", "uploaded_to", "image", "name"))
IMAGE_GALLERY_READ = _add("GET", "api/image-gallery/{id}")
IMAGE_GALLERY_DATA = _add("GET", "api/image-gallery/{id}/data", needs="image_data")
IMAGE_GALLERY_UPDATE = _add("PUT", "api/image-gallery/{id}", ("name", "image"))

REVISIONS_LIST = _add("GET", "api/revisions", needs="revisions_api", listing=True)
REVISIONS_READ = _add("GET", "api/revisions/{id}", needs="revisions_api", large_answer=True)

_SEARCH_FIELDS = ("query", "page", "count")
SEARCH_ALL = _add("GET", "api/search", _SEARCH_FIELDS)
SEARCH_BOOK = _add("GET", "api/search/book/{id}", _SEARCH_FIELDS, needs="scoped_search")
SEARCH_CHAPTER = _add("GET", "api/search/chapter/{id}", _SEARCH_FIELDS, needs="scoped_search")

TAGS_LIST_NAMES = _add("GET", "api/tags/names", needs="tags_api", listing=True)
TAGS_LIST_VALUES = _add(
    "GET", "api/tags/values-for-name", ("name",), needs="tags_api", listing=True
)

ENDPOINTS: tuple[Endpoint, ...] = tuple(_registered)
"""Every endpoint above."""


def find(method: str, path: str) -> Endpoint | None:
    """The registered endpoint a request (`GET`, `/api/pages/12`) goes to, if any."""
    return next((e for e in ENDPOINTS if e.matches(method, path)), None)


def check_docs(
    docs: object, features: Features, endpoints: Sequence[Endpoint] = ENDPOINTS
) -> list[str]:
    """What BookStack's API docs contradict in `endpoints`; empty when nothing does.

    `docs` is the body of `GET /api/docs.json` from a BookStack with `features`: an object
    keyed by model (`pages`, `search`, ...), each a list of endpoints with `method`, `uri`
    and `body_params` (each field BookStack validates, with its rules, or null). Every
    endpoint the version has must be listed with its method, and every field it takes must
    be in `body_params` where the docs list them.
    """
    listed: dict[tuple[object, object], Mapping[str, object]] = {}
    if isinstance(docs, Mapping):
        for group in docs.values():
            for entry in group if isinstance(group, list) else ():
                if isinstance(entry, Mapping):
                    listed[(entry.get("method"), entry.get("uri"))] = entry
    if not listed:
        return ["The API docs list no endpoints: not the docs.json format this check reads."]
    problems: list[str] = []
    for endpoint in endpoints:
        if not endpoint.available(features):
            continue
        entry = listed.get((endpoint.method, endpoint.uri))
        if entry is None:
            methods = sorted(str(m) for m, uri in listed if uri == endpoint.uri)
            also = f" (it lists {', '.join(methods)} {endpoint.uri})" if methods else ""
            problems.append(f"{endpoint}: not in BookStack's API docs{also}.")
            continue
        params = entry.get("body_params")
        if not isinstance(params, Mapping):
            continue
        problems += [
            f"{endpoint}: BookStack does not take the field {name!r} "
            f"(it takes {', '.join(sorted(map(str, params)))})."
            for name in sorted(endpoint.fields_on(features) - params.keys())
        ]
    return problems
