"""Rights and grant entries: the model behind BOOKSTACK_MCP_SCOPE and BOOKSTACK_MCP_GRANT."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from bookstack_mcp.config import LADDER, GrantEntry, format_rights, parse_scope


def grant(kind: str, item_id: int, rights: str) -> GrantEntry:
    return GrantEntry.model_validate({"kind": kind, "id": item_id, "rights": set(rights)})


def test_ladder_maps_modes_to_rights() -> None:
    assert format_rights(LADDER["read"]) == "r"
    assert format_rights(LADDER["write"]) == "rcu"
    assert format_rights(LADDER["delete"]) == "rcud"


def test_rights_print_in_fixed_order() -> None:
    assert format_rights(frozenset({"d", "r", "u"})) == "rud"
    assert format_rights(frozenset()) == ""


def test_write_rights_imply_read() -> None:
    assert grant("book", 1, "cu").rights == frozenset({"r", "c", "u"})


def test_empty_rights_stay_empty() -> None:
    assert grant("page", 4, "").rights == frozenset()


def test_entries_print_as_kind_id_rights() -> None:
    assert str(grant("chapter", 7, "ur")) == "chapter:7=ru"
    assert str(grant("page", 42, "")) == "page:42="


def test_create_on_a_page_is_refused() -> None:
    with pytest.raises(ValidationError, match="nothing is created inside a page"):
        grant("page", 42, "rc")


def test_read_only_keeps_only_read() -> None:
    assert grant("shelf", 3, "rcud").read_only().rights == frozenset({"r"})
    assert grant("page", 3, "").read_only().rights == frozenset()


def test_parse_scope_gives_grant_entries() -> None:
    assert parse_scope("shelf:3=read,book:12=write,book:14=delete") == (
        grant("shelf", 3, "r"),
        grant("book", 12, "rcu"),
        grant("book", 14, "rcud"),
    )
