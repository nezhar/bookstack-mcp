"""The shared write path for tools that change a page's content.

`write_page` reads the page, lets the caller compute the new source from it, runs the
guards, writes only the source field and verifies what BookStack stored. `edit_page`,
`append_to_page` and `update_page` use it; this module declares no tools.

    def compute(source: PageSource) -> PageChange:
        text = insert(source.text, content, source.field)
        return PageChange(text, checks_for_insert(content, source.field))

    result = await write_page(deps, page_id, compute, changelog="Appended via bookstack-mcp")
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from bookstack_mcp.client import SystemInfo
from bookstack_mcp.client.endpoints import PAGES_READ, PAGES_UPDATE
from bookstack_mcp.client.errors import BookStackError
from bookstack_mcp.editing import diff
from bookstack_mcp.editing.errors import PageStale
from bookstack_mcp.editing.guards import check_shrink, check_stale
from bookstack_mcp.editing.source import PageSource, SourceField, select_source
from bookstack_mcp.editing.verify import Checks, verify
from bookstack_mcp.scope import ItemKind
from bookstack_mcp.tools._base import Deps, quote_error

__all__ = [
    "ChangeContext",
    "Compute",
    "Move",
    "PageChange",
    "PageWriteResult",
    "changelog_not_sent_note",
    "reread_failed_note",
    "write_page",
]


class ChangeContext(BaseModel):
    """Where one change landed, as an excerpt of the new source around it."""

    index: int = Field(description="The change's position in the request, from 0.")
    occurrences_replaced: int = Field(
        default=1, description="How many occurrences the change replaced."
    )
    context: str = Field(description="The new source around the (first) change.")


@dataclass(frozen=True, slots=True)
class Move:
    """Where a write moves a page under a grant: book `book`, into `chapter` (as read) when
    given; `via` names the item the destination was named by (the chapter)."""

    book: Any
    chapter: Mapping[str, Any] | None = None
    via: ItemKind | None = None

    async def check(self, deps: Deps, page_id: int, page: Mapping[str, Any]) -> None:
        """`Scope.require_move_item` for moving `page` (as read) here."""
        await deps.scope.require_move_item(
            "page", page, to_book=self.book, to_chapter=self.chapter, to_via=self.via
        )


@dataclass(frozen=True, slots=True)
class PageChange:
    """What a tool wants written, computed from the page's current source.

    - `text`: the complete new source.
    - `checks`: what must (not) be in the stored source afterwards (`editing.verify`).
    - `contexts`: where each change landed, returned to the model.
    - `field`: write the text as this field instead of the page's source field. Only for a
      deliberate format change (`update_page` with `allow_format_change`).
    """

    text: str
    checks: Checks
    contexts: Sequence[ChangeContext] = ()
    field: SourceField | None = None


Compute = Callable[[PageSource], PageChange]
"""Builds the change from the current source. May raise `EditingError` or `ToolError`."""


class PageWriteResult(BaseModel):
    """The outcome of a page write. Never contains the page content."""

    page_id: int
    name: str
    url: str
    source_field: SourceField = Field(description="The field written: markdown or html.")
    chars_before: int
    chars_after: int
    delta: int
    contexts: list[ChangeContext] = Field(description="Where each change landed.")
    diff: str = Field(description="Unified diff of the changed lines, cut when long.")
    dry_run: bool
    written: bool
    verified: bool | None = Field(
        description=(
            "Whether the re-read page holds the change; null when nothing was written or the "
            "page could not be read back."
        )
    )
    unverified_count: int = Field(description="How many verification checks failed.")
    updated_at: str | None = Field(description="The page's updated_at after the write.")
    revision_count: int | None = Field(description="The page's revision count after the write.")
    notes: list[str] = Field(default_factory=list)


def reread_failed_note(exc: BookStackError) -> str:
    """The note for a write whose re-read failed: it most likely landed, so don't repeat it."""
    return (
        f"The page was written, but reading it back to verify failed ({quote_error(exc)}). "
        "Read the page before retrying: the change is most likely stored, and repeating it "
        "could apply it twice."
    )


def changelog_not_sent_note(system: SystemInfo) -> str:
    """The note for a changelog given to a BookStack that does not take one, or that may.

    While the version is only assumed (BookStack did not answer, or answered without a
    version number), the instance may well be 26.09 or later: say that BookStack has not
    reported its version rather than name the assumed one.
    """
    if system.version_assumed:
        return (
            "changelog not sent: BookStack has not reported its version, and only 26.09 or "
            "later accepts one."
        )
    return (
        f"changelog not sent: BookStack {system.version} does not accept it (needs 26.09 or later)."
    )


async def write_page(
    deps: Deps,
    page_id: int,
    compute: Compute,
    *,
    changelog: str,
    dry_run: bool = False,
    expected_updated_at: str | None = None,
    allow_shrink: bool = False,
    extra_body: Mapping[str, Any] | None = None,
    rebuild: str = "change",
    on_reread: Callable[[Mapping[str, Any]], None] | None = None,
    changelog_given: bool = True,
    move_to: Move | None = None,
) -> PageWriteResult:
    """Read the page, apply `compute`, guard, write the source field and verify.

    1. `GET /pages/{id}`; refuse a page outside the scope or in a read-only book of it
       (`Deps.scope`), and a stale page when `expected_updated_at` is given.
    2. `select_source`, `compute`, then the shrink guard unless `allow_shrink`.
    3. With `dry_run`, return the sizes and the diff without writing.
    4. `PUT /pages/{id}` with only the source field (`markdown`, or `html` for `raw_html`
       sources), `changelog` on BookStack 26.09+, and `extra_body` (such as `name` or `tags`
       for `update_page`).
    5. Re-read the page and verify the stored source against the change's checks. A failed
       re-read is reported as written but unverified, never as a failed write, so the
       caller does not repeat a change that was stored.

    Calls for the same page run one at a time in this process (`Deps.page_locks`), so two
    of them cannot both read the old page and overwrite each other's change. A save from
    elsewhere between the read and the write cannot be prevented (the API has no
    conditional update); when the revision count shows one, the result says so.

    `move_to` is where `extra_body` moves the page, when it does (`update_page` under a
    scope): the move must not widen what the scope allows on the page (`Move.check`).

    `changelog_given=False` when `changelog` is the caller's default rather than a note the
    model gave: then no note says it was not sent to a BookStack before 26.09.

    `rebuild` names what the caller must redo after a stale refusal ("anchors" for
    edit_page). `on_reread` is called with the page as read back after the write, for
    callers that check more of it (`update_page`: metadata and editor). Errors from
    `compute` and the guards propagate for `tool_call` to map.
    """
    async with deps.page_locks(page_id):
        page = await deps.client.get_json(PAGES_READ.path(page_id))
        await deps.scope.require_item("page", page, need="u")
        if move_to is not None:
            await move_to.check(deps, page_id, page)
        try:
            check_stale(str(page.get("updated_at")), expected_updated_at)
        except PageStale as exc:
            raise ToolError(
                f"Page {page_id} changed since it was read: its updated_at is "
                f"{exc.page_updated_at}, but expected_updated_at was {exc.expected_updated_at}. "
                f"Read the page again and rebuild the {rebuild}.",
                log_level=logging.WARNING,
            ) from exc

        source = select_source(page)
        change = compute(source)
        write_field = change.field or source.field
        check_shrink(
            source.text,
            change.text,
            allow_shrink,
            before_field=source.field,
            after_field=write_field,
        )

        notes: list[str] = []
        result = PageWriteResult(
            page_id=page_id,
            name=str(page.get("name", "")),
            url=deps.links.page(page_id),
            source_field=write_field,
            chars_before=len(source.text),
            chars_after=len(change.text),
            delta=len(change.text) - len(source.text),
            contexts=list(change.contexts),
            diff=diff.summary(source.text, change.text),
            dry_run=dry_run,
            written=False,
            verified=None,
            unverified_count=0,
            updated_at=page.get("updated_at"),
            revision_count=page.get("revision_count"),
        )
        if dry_run:
            return result.model_copy(update={"notes": ["Dry run: nothing was written."]})

        body: dict[str, Any] = dict(extra_body or {})
        body[write_field] = change.text
        if deps.features.changelog:
            body["changelog"] = changelog
        elif changelog_given:
            notes.append(changelog_not_sent_note(deps.system))
        await deps.client.put_json(PAGES_UPDATE.path(page_id), body)

        try:
            stored_page = await deps.client.get_json(PAGES_READ.path(page_id))
        except BookStackError as exc:
            notes.append(reread_failed_note(exc))
            return result.model_copy(
                update={"written": True, "updated_at": None, "revision_count": None, "notes": notes}
            )
        if on_reread is not None:
            on_reread(stored_page)
        stored = select_source(stored_page)
        checks = change.checks
        if stored.field != write_field:
            verified, failures = (
                False,
                max(
                    1,
                    len(checks.must_contain) + len(checks.must_show) + len(checks.must_not_contain),
                ),
            )
            notes.append(
                f"The page was written as {write_field} but BookStack stored it as {stored.field}."
            )
        else:
            verification = verify(stored.text, stored.field, checks)
            verified, failures = verification.verified, verification.unverified_count
            if verification.dropped_images:
                notes.append(
                    f"BookStack dropped {verification.dropped_images} embedded image(s): it "
                    "stores an empty source when it cannot upload a data:image (the role lacks "
                    "image-create-all, the type is not supported, the image is over the upload "
                    "limit, or the data is not an image). Upload the image separately and link "
                    "its URL instead."
                )
        before, after = page.get("revision_count"), stored_page.get("revision_count")
        if isinstance(before, int) and isinstance(after, int) and after > before + 1:
            counted = f"its revision count went from {before} to {after}, not {before + 1}."
            # While the version is only assumed, the instance may be 26.12 or later.
            if deps.features.unique_revision_numbers or deps.system.version_assumed:
                notes.append(
                    f"Another save may have reached the page while this one was written: "
                    f"{counted} If so, one of the two may have overwritten the other; check the "
                    "page's revisions. The count also rises by more than one on a page's first "
                    "save since the upgrade to BookStack 26.12, if the upgrade renumbered "
                    "duplicate revision numbers of the page."
                )
            else:
                notes.append(
                    f"Another save reached the page while this one was written: {counted} One "
                    "of the two may have overwritten the other; check the page's revisions."
                )
        if not verified:
            notes.append(
                f"{failures} verification check(s) failed: the page was written, but the stored "
                "source does not show every change. Read the page to see what BookStack stored."
            )
        return result.model_copy(
            update={
                "name": str(stored_page.get("name", result.name)),
                "written": True,
                "verified": verified,
                "unverified_count": failures,
                "updated_at": stored_page.get("updated_at"),
                "revision_count": stored_page.get("revision_count"),
                "notes": notes,
            }
        )
