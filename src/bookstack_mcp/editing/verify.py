# Portions ported from pnocera/bookstack-mcp-server v2.1.1 (src/utils/page-content.ts,
# src/tools/pages.ts), used under the MIT License:
#
# Copyright (c) 2025 BookStack MCP Server Contributors
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Check, after a write, that BookStack stored what was sent.

BookStack rewrites stored HTML (ids on headings and paragraphs, formatting), so the
comparison is on normalised text, not bytes. Fragments carrying markup are compared on
the markup itself, with BookStack's rewrites undone on both sides.
"""

import array
import bisect
import dataclasses
import functools
import itertools
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from bookstack_mcp.editing._markup import (
    bookstack_ids,
    compare_pages,
    element_ids,
    exact_markup,
    given_ids,
    ids_around,
    kept_ids,
    kept_ids_around,
    markup,
    pieces_around,
    read_on,
    same_page,
    shown_text,
    start_tags,
    uploaded_image,
    well_formed,
    well_nested,
)
from bookstack_mcp.editing._text import plain_text
from bookstack_mcp.editing.append import prepare_content
from bookstack_mcp.editing.replace import EditLike
from bookstack_mcp.editing.source import SourceField

_SPACE = re.compile(r"\s+")
# A tag, comment, declaration or processing instruction.
_TAG = re.compile(r"<[A-Za-z/!?][^>]*>")
# A `<` that starts markup, closed or not; any other `<` is text.
_OPENS_MARKUP = re.compile(r"<[A-Za-z/!?]")
# BookStack finds embedded images in markdown with `!\[.*?]\(.*?(data:image\/.{1,6};base64,)`
# (PageContent::extractBase64ImagesFromMarkdown); the data URI runs on to the next `)`,
# space, line feed or `"`. That pattern backtracks heavily, so it is followed step by step.
_MD_DATA_URI = re.compile(r"data:image/.{1,6};base64,")
_MD_DATA_URI_END = re.compile(r'[) \n"]')
_MD_URL = re.compile(r'[^\s)"]*')
_MARKER = "\x00"
# Up to this many fragments are counted in a text one by one, each in a pass at C speed;
# more in one pass over it, but for long ones: a fragment at least ``_LONG`` characters long
# and a ``_SHARE``-th of the text's is counted on its own too, at a cost its length bounds.
_ONE_BY_ONE = 32
_LONG = 1024
_SHARE = 256
# A ``bkmrk`` id, or the start of one, in an edit's text.
_BOOKMARK = re.compile(r"bkmrk[^\s\"'<>]*")


@dataclass(frozen=True, slots=True)
class Removed:
    """A fragment that may occur at most ``remaining`` times in the stored text.

    Occurrences are counted on normalised text, or with ``raw`` on the raw text with
    whitespace collapsed (for markup-only changes, whose normalised text is unchanged),
    or with ``exact`` as the text is (for changes only whitespace or ``bkmrk`` ids show):
    markdown raw, HTML on its markup with whitespace and the ``bkmrk`` ids in ``ids`` kept.
    With ``shown``, ``tag`` or ``lines`` it is counted as ``Added`` counts it (``tag`` with
    ``loose``), and with ``across`` in the text an HTML page shows read on across tags
    (``read_on``).
    """

    fragment: str
    remaining: int = 0
    raw: bool = False
    exact: bool = False
    ids: frozenset[str] = frozenset()
    shown: bool = False
    lines: bool = False
    across: bool = False
    tag: bool = False
    loose: bool = False


@dataclass(frozen=True, slots=True)
class Added:
    """A fragment that must occur at least ``at_least`` times in the stored text.

    With ``exact`` the text is searched as it is, as ``Removed`` counts it. On HTML, with
    ``shown`` it is counted in the text the page shows, with ``raw`` in its markup (there
    with those of the ``bkmrk`` ids in ``ids`` that ``kept_ids`` gives for the page), and
    with ``tag``, a whole start tag, among the page's start tags (``start_tags``, with
    ``loose``). On markdown, with
    ``lines`` it is whole lines, counted where the page has them as whole lines.
    """

    fragment: str
    at_least: int
    exact: bool = False
    ids: frozenset[str] = frozenset()
    shown: bool = False
    raw: bool = False
    tag: bool = False
    loose: bool = False
    lines: bool = False


@dataclass(frozen=True, slots=True)
class Checks:
    """Fragments that must appear in the stored text, and removed fragments that must not.

    ``must_grow`` is for inserted text that may already be on the page: the stored text
    must hold more copies of it than before the write.

    ``must_change`` is the page as it was before a write that changes it: a stored text
    identical to it means the write did not land, whatever the fragments say.

    ``must_equal`` is for a full replacement: the stored text must be that text, allowing
    for BookStack's rewrites (trimmed ends and uploaded embedded images, and for HTML ids,
    in-page links, quoting and character references).

    ``must_show`` is for HTML text that edits left in the page's text: it must be in the
    stored text's text, not just somewhere in its markup, such as in an attribute.

    ``ids_gone`` is for HTML: the ``bkmrk`` ids that edits took off the page and BookStack
    does not give again. No element of the stored text may have one.

    ``ids_given`` is for HTML too: the id BookStack gives each element of the page edits
    wrote, in page order (``element_ids``). When set, the stored text's elements must have
    just these, so an id on another element, or an element that keeps an id it should have
    lost, shows.

    ``ids_kept`` is for HTML too: the ``bkmrk`` ids that BookStack keeps (``kept_ids``) on
    the start tags edits wrote. Each must be on the stored page, so an edit of the text in
    one, which shows nowhere else, is checked.
    """

    must_contain: list[str]
    must_not_contain: list[Removed]
    must_grow: list[Added] = dataclasses.field(default_factory=list)
    must_change: str | None = None
    must_equal: str | None = None
    must_show: list[str] = dataclasses.field(default_factory=list)
    ids_gone: frozenset[str] = frozenset()
    ids_given: tuple[str | None, ...] | None = None
    ids_kept: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Verification:
    """``verified`` is true when every check passed; ``unverified_count`` counts failures.

    ``dropped_images`` counts embedded ``data:image`` images of a full replacement that
    BookStack stored without a source, because it could not upload them.
    """

    verified: bool
    unverified_count: int
    dropped_images: int = 0


def normalise(text: str, field: SourceField) -> str:
    """For HTML strip tags and decode common entities; then collapse whitespace and trim."""
    if field == "html":
        return plain_text(text)
    return _collapse(text)


def contains(haystack: str, fragment: str, field: SourceField) -> bool:
    """Whether ``fragment`` occurs in ``haystack`` once both are normalised.

    On HTML, a fragment holding a tag (``<b>a</b>``, ``<hr>``) must occur in the markup,
    so added formatting is checked and not just its text. A fragment that is not visible
    text, such as an attribute (``href="new"``), may match the markup too.
    """
    needle = normalise(fragment, field)
    if field != "html":
        return (needle or _collapse(fragment)) in _collapse(haystack)
    in_markup = markup(fragment) in markup(haystack)
    if not needle or _has_tag(fragment):
        return in_markup
    return needle in normalise(haystack, field) or in_markup


def checks_for_edits(
    before: str, after: str, edits: Sequence[EditLike], field: SourceField
) -> Checks:
    """Build the checks for a chain of edits that turned ``before`` into ``after``.

    Each non-empty ``new_string`` still present in ``after`` must be stored. An
    ``old_string`` is checked when the new text cannot prove the edit landed (its
    ``new_string`` is empty, was overwritten by a later edit, already existed in
    ``before``, or was there already where the edit applied, as when it shortens text an
    earlier edit wrote) and ``after`` holds fewer of it than ``before``, or none, or the
    edit took some of it where it applied: the stored text may then hold no more of it
    than ``after``. Counting, not presence, keeps removed text that also occurs elsewhere
    checkable.

    Edits of a chain can stand in for each other: two edits may write the same text, and
    a later edit may take, extend or write again text an earlier one wrote, so the text
    each wrote can be on the page with one of them lost. So new text that proves an edit
    must be stored as often as ``after`` holds it, and around each place where ``after``
    differs from ``before`` (whichever edits made the change) the whole pieces of the page
    that ``after`` holds more often than ``before`` must be stored as often, and those it
    holds less often no more often: for markdown the lines the change touches, for HTML the
    text between tags, and the start tags written there.

    Occurrences are counted on normalised text, except when the old text's
    normalised form is empty, contained in the new one's (a markup-only change such as
    a link's ``href`` or ``<b>`` to ``<em>``) or not visible in ``before``'s normalised
    text (an attribute; on HTML an earlier edit's, when ``after`` does not show it either):
    those are counted on the raw text, which still shows whether the write stuck. An edit
    whose change shows only in whitespace (nesting a markdown list item, re-indenting a
    ``<pre>``, a no-break space) or in the ``bkmrk`` ids it sets is counted exactly, old and
    new text alike, so each edit of a chain is checked on its own.

    When the edits change the page, the stored text must also differ from ``before``,
    so a write that was ignored never passes, even when every fragment check would. For
    HTML only BookStack's own rewrites do not count as a change: whitespace, character
    references that stand for other characters, and escaped versus real tags do.

    On HTML, new text without tags that is in ``after``'s text must be in the stored text's
    text, so text that another edit of the chain put in an attribute does not stand in for
    it. And each ``bkmrk`` id that ``before`` or an edit holds, or a start tag held once an
    edit wrote text into it, and that BookStack does not give ``after``, must be off the
    stored page: an edit that takes an id away, or sets one (whole or by cutting into a tag)
    that a later edit takes away, may show nowhere else. Likewise each ``bkmrk`` id that
    BookStack keeps on a start tag written at a change must be on it.
    """
    steps, places, met = _replay(before, after, edits, html=field == "html")
    must_contain = [e.new_string for e in edits if e.new_string and e.new_string in after]
    must_show: list[str] = []
    ids_gone: frozenset[str] = frozenset()
    if field == "html":
        text = shown_text(after)
        must_show = [f for f in must_contain if _in_text(f, text)]
        must_contain = [f for f in must_contain if not _in_text(f, text)]
        named = {i for e in edits for i in _BOOKMARK.findall(f"{e.old_string} {e.new_string}")}
        ids_gone = (bookstack_ids(before) | named) - given_ids(after)
        # Of the ids only the pages between the edits held: those on ``after``'s tags are
        # kept or replaced as ``given_ids`` has it.
        if between := met - ids_gone - given_ids(after):
            ids_gone |= between - bookstack_ids(after)
    must_not_contain: list[Removed] = []
    must_grow: list[Added] = []
    proofs: dict[str, None] = {}
    for e, (wrote, took) in zip(edits, steps, strict=True):
        if (
            e.new_string
            and e.new_string in after
            and wrote
            and not contains(before, e.new_string, field)
        ):
            proofs[e.new_string] = None
            continue
        old_text = normalise(e.old_string, field)
        markup_only = not old_text or old_text in normalise(e.new_string, field)
        made = e.old_string not in before  # by an earlier edit
        hidden = (
            bool(old_text)
            and old_text not in normalise(before, field)
            and (not made or (field == "html" and old_text not in normalise(after, field)))
        )
        exact, ids = _counted_exactly(e.old_string, e.new_string, field)
        removed = Removed(e.old_string, raw=markup_only or hidden, exact=exact, ids=ids)
        counted = [removed]
        if made and hidden and not (markup_only or exact):
            # Old text an earlier edit wrote may stand in the text or in markup. It is counted
            # in both, so a copy in an attribute or a comment does not hide it in the text.
            counted.append(dataclasses.replace(removed, raw=False))
        for each in counted:
            left = _count(after, each, field)
            # Other edits may write the old text again, so ``before`` may hold no more of it.
            if left == 0 or took or left < _count(before, each, field):
                must_not_contain.append(dataclasses.replace(each, remaining=left))
        if exact:
            added = Added(e.new_string, 0, exact=True, ids=ids)
            # BookStack trims the ends of what it stores.
            wanted = _grown(after.strip(), added, field)
            if wanted > _grown(before, added, field):
                must_grow.append(dataclasses.replace(added, at_least=wanted))
    for fragment in proofs:
        # Presence proves one copy, but two edits may write the same text.
        shown = fragment in must_show
        added = Added(fragment, 0, shown=shown, raw=field == "html" and not shown)
        wanted = _grown(after, added, field)
        if wanted > 1:
            must_grow.append(dataclasses.replace(added, at_least=wanted))
    in_ids = _in_kept_ids(after, must_contain) if field == "html" else {}
    ids_given = None
    if in_ids:
        must_contain = [f for f in must_contain if f not in in_ids]
        must_grow += in_ids.values()
        # Text in ids is no proof of where they are: each element of the stored page must
        # have the id BookStack gives it.
        ids_given = element_ids(after)
    ids_kept: frozenset[str] = frozenset()
    if len(edits) > 1:
        tags = field == "html" and any(_has_tag(e.new_string) for e in edits)
        grown, taken = _around(before, after, places, field, tags=tags)
        must_grow += grown
        must_not_contain += taken
        # Where libxml2 may build the elements otherwise, its ids may not be where they seem.
        if field == "html" and well_nested(after):
            ids_kept = frozenset(i for a, b, _, _ in places for i in kept_ids_around(after, a, b))
    changed = after != before if field == "markdown" else not same_page(before, after)
    return Checks(
        must_contain,
        must_not_contain,
        must_grow,
        must_change=before if changed else None,
        must_show=must_show,
        ids_gone=ids_gone,
        ids_given=ids_given,
        ids_kept=ids_kept,
    )


def _in_kept_ids(after: str, fragments: list[str]) -> dict[str, Added]:
    """The HTML ``fragments`` that ``after``'s markup holds only with the ids ``kept_ids``
    gives for it, such as an id an edit renamed: each to be stored as often, counted so.
    Markup without ``bkmrk`` ids, as ``contains`` reads it, never holds them."""
    found: dict[str, Added] = {}
    # Where libxml2 may read a tag otherwise, or build the elements otherwise than written,
    # its ids may not be where they seem.
    if not (kept := kept_ids(after)) or not (well_formed(after) and well_nested(after)):
        return found
    for fragment in fragments:
        if contains(after, fragment, "html"):
            continue
        added = Added(fragment, 0, raw=True, ids=kept)
        if wanted := _grown(after, added, "html"):
            found[fragment] = dataclasses.replace(added, at_least=wanted)
    return found


def _replay(
    before: str, after: str, edits: Sequence[EditLike], *, html: bool = False
) -> tuple[list[tuple[bool, bool]], list[tuple[int, int, int, int]], frozenset[str]]:
    """Apply ``edits`` to ``before`` again, following which text each one wrote.

    Returns, for each edit, whether the text holds more of its new text after it than
    before it, and less of its old text; where ``after`` differs from ``before``: the
    start and end of the text written at each change (or the place of a deletion), and of
    the text of ``before`` it replaced (or the place of an insertion), in page order; and
    with ``html``, the ``bkmrk`` ids on the start tags that reach into the text each edit
    but the last wrote where that may be in a tag, in the page as that edit left it
    (``ids_around``).
    """
    text = before
    # The text as runs: `(start, length)` of `before`'s text, or `(-1, length)` of written text.
    runs = [(0, len(before))] if before else []
    steps: list[tuple[bool, bool]] = []
    met: set[str] = set()
    for index, edit in enumerate(edits):
        old, new = edit.old_string, edit.new_string
        starts = _places(text, old, edit.replace_all)
        kept = [0, *(start + len(old) for start in starts)]
        changed = new.join(text[a:b] for a, b in zip(kept, [*starts, len(text)], strict=True))
        wrote = bool(new) and _gained(text, changed, starts, len(old), len(new), new)
        steps.append((wrote, _gained(changed, text, starts, len(new), len(old), old)))
        if html and index < len(edits) - 1:
            # Where written text ends up in a start tag, its id may be one that no other text
            # holds, and that a lost later edit leaves on the page.
            shift = len(new) - len(old)
            written = [(a + k * shift, a + k * shift + len(new)) for k, a in enumerate(starts)]
            if in_tags := _in_tags(changed, written):
                met |= ids_around(changed, in_tags)
        runs = _rerun(runs, starts, len(old), len(new), len(text))
        text = changed
    return steps, _changed(runs, len(before)) if text == after else [], frozenset(met)


def _in_tags(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int, int]]:
    """The ``spans`` of ``text`` (in order, apart) that may reach into a tag, where the last
    angle bracket before their start or their end opens one: each with the last ``<``
    before it, and joined to the one before when that is the same, in one pass over
    ``text``."""
    found: list[tuple[int, int, int]] = []
    lt = gt = -1  # the last `<` and `>` before `at`
    at = 0
    for start, end in spans:
        lt, gt = max(lt, text.rfind("<", at, start)), max(gt, text.rfind(">", at, start))
        begin, opened = lt, lt > gt
        lt, gt = max(lt, text.rfind("<", start, end)), max(gt, text.rfind(">", start, end))
        at = end
        if not (opened or lt > gt):
            continue
        if found and found[-1][0] == begin:
            found[-1] = (begin, found[-1][1], end)
        else:
            found.append((begin, start, end))
    return found


def _places(text: str, old: str, every: bool) -> list[int]:
    """Where an edit replaces ``old`` in ``text``: the first occurrence, or with ``every``
    each one ``str.replace`` replaces."""
    first = text.find(old)
    if first == -1 or not every:
        return [] if first == -1 else [first]
    places = [first]
    while (at := text.find(old, places[-1] + len(old))) != -1:
        places.append(at)
    return places


def _gained(
    text: str, changed: str, starts: list[int], length: int, new_length: int, fragment: str
) -> bool:
    """Whether ``changed`` holds more of ``fragment`` than ``text``, where ``changed`` has
    ``new_length`` characters at each of ``starts`` in place of ``length`` ones of ``text``.
    With one place, only occurrences that reach into it can differ, so only the text around
    it is searched."""
    if len(starts) != 1:
        return _overlapping(changed, fragment) > _overlapping(text, fragment)
    start, reach = starts[0], len(fragment) - 1
    lo = max(0, start - reach)
    return _overlapping(changed[lo : start + new_length + reach], fragment) > _overlapping(
        text[lo : start + length + reach], fragment
    )


def _rerun(
    runs: list[tuple[int, int]], starts: list[int], old: int, new: int, length: int
) -> list[tuple[int, int]]:
    """``runs`` of a text ``length`` long after ``old`` characters at each of ``starts``
    became ``new`` written ones."""
    offsets = [0]
    for _, size in runs:
        offsets.append(offsets[-1] + size)
    out: list[tuple[int, int]] = []

    def keep(lo: int, hi: int) -> None:
        index = max(0, bisect.bisect_right(offsets, lo) - 1)
        while index < len(runs) and offsets[index] < hi:
            start, size = runs[index]
            a, b = max(lo, offsets[index]), min(hi, offsets[index] + size)
            if b > a:
                _add_run(out, (start + a - offsets[index] if start >= 0 else -1, b - a))
            index += 1

    at = 0
    for start in starts:
        keep(at, start)
        if new:
            _add_run(out, (-1, new))
        at = start + old
    keep(at, length)
    return out


def _add_run(runs: list[tuple[int, int]], run: tuple[int, int]) -> None:
    """Append ``run``, joined to the last run when it continues it."""
    if runs:
        start, size = runs[-1]
        if (start < 0 and run[0] < 0) or (start >= 0 and start + size == run[0]):
            runs[-1] = (start, size + run[1])
            return
    runs.append(run)


def _changed(runs: list[tuple[int, int]], length: int) -> list[tuple[int, int, int, int]]:
    """Where the text held as ``runs`` differs from the ``length`` characters it was made
    from: the start and end of the text written at each change (or the place of a
    deletion), and of the text it replaced (or the place of an insertion)."""
    places: list[tuple[int, int, int, int]] = []
    in_before = in_text = 0
    written: int | None = None  # where the text written at the current change starts
    for start, size in runs:
        if start < 0:
            written = in_text if written is None else written
            in_text += size
            continue
        if start != in_before or written is not None:
            places.append((in_text if written is None else written, in_text, in_before, start))
            written = None
        in_before, in_text = start + size, in_text + size
    if in_before != length or written is not None:
        places.append((in_text if written is None else written, in_text, in_before, length))
    return places


def _around(
    before: str,
    after: str,
    places: list[tuple[int, int, int, int]],
    field: SourceField,
    *,
    tags: bool = False,
) -> tuple[list[Added], list[Removed]]:
    """For each place where ``after`` differs from ``before``, the whole pieces of ``after``
    around the text written there that it holds more often than ``before``, each to be
    stored as often, and the whole pieces of ``before`` around the text replaced there that
    ``after`` holds less often, each to be stored no more often.

    For markdown, the lines the changes touch, but for those that hold an embedded image,
    whose data URI BookStack replaces with the upload's URL. For HTML, the text pieces and
    start tags ``pieces_around`` gives, though the start tags replaced only where libxml2
    surely reads and builds ``after`` as written (``well_formed``, ``well_nested``), but for
    names with a stray quote, which make a tag differ from the one replaced either way: else the
    changed text may cut through tags and character references, and BookStack's parser may
    drop, close or mend the tags it leaves. All pieces are counted together, in one pass over
    each page. With ``tags``, for HTML edits that wrote tags, the text pieces replaced are
    counted read on across tags too.
    """
    html = field == "html"
    # Where libxml2 may build the elements otherwise, which links BookStack points elsewhere
    # is not known: in-page links are counted whatever their target.
    loose = html and not (well_nested(after) and well_nested(before))
    written = dict.fromkeys(
        _pieces_around(after, [(a, b) for a, b, _, _ in places], field, loose=loose)
    )
    sure = html and well_formed(after, stray_quotes=True) and well_nested(after)
    replaced = dict.fromkeys(
        piece
        for piece in _pieces_around(before, [(c, d) for _, _, c, d in places], field, loose=loose)
        if piece[1] or not html or sure
    )
    pieces = [
        Added(fragment, 0, shown=shown, tag=html and not shown, loose=loose, lines=not html)
        for fragment, shown in [*written, *replaced]
    ]
    now, then = _counts([after, before], pieces, field)
    grown, taken = [], []
    for index, (piece, have, had) in enumerate(zip(pieces, now, then, strict=True)):
        if index < len(written) and have > had:
            grown.append(dataclasses.replace(piece, at_least=have))
        elif index >= len(written) and have < had:
            taken.append(
                Removed(
                    piece.fragment,
                    have,
                    shown=piece.shown,
                    lines=piece.lines,
                    tag=piece.tag,
                    loose=piece.loose,
                )
            )
    if html and tags:
        # Text a lost edit left may read on across a tag another edit wrote: the pieces taken
        # are counted so too, each to be stored no more often than ``after`` holds it so.
        across = [dataclasses.replace(r, across=True) for r in taken if r.shown]
        (left,) = _counts([after], across, field)
        taken += [dataclasses.replace(r, remaining=n) for r, n in zip(across, left, strict=True)]
    return grown, taken


def _pieces_around(
    text: str, spans: list[tuple[int, int]], field: SourceField, *, loose: bool = False
) -> list[tuple[str, bool]]:
    """The pieces of ``text`` around each of ``spans``, in page order: ``pieces_around``'s for
    HTML, for markdown each run of lines the spans touch."""
    if field == "html":
        return [
            piece for start, end in spans for piece in pieces_around(text, start, end, loose=loose)
        ]
    blocks: list[tuple[int, int]] = []
    for start, end in spans:
        # A span on the lines of the last run joins it, without searching them again.
        if blocks and start <= blocks[-1][1]:
            if end > blocks[-1][1]:
                blocks[-1] = (blocks[-1][0], _line_end(text, end))
            continue
        blocks.append((text.rfind("\n", 0, start) + 1, _line_end(text, end)))
    runs = (run for a, b in blocks for run in _without_embedded_images(text[a:b]))
    return [(lines, False) for lines in runs if lines.strip()]


def _without_embedded_images(lines: str) -> list[str]:
    """The runs of whole ``lines`` left once those that hold an embedded image are taken out:
    BookStack replaces its data URI with the upload's URL."""
    if not _embedded_image_uris(lines):
        return [lines]
    runs: list[str] = []
    kept: list[str] = []
    for line in [*lines.split("\n"), None]:
        if line is not None and not _embedded_image_uris(line):
            kept.append(line)
        elif kept:
            runs.append("\n".join(kept))
            kept = []
    return runs


def _line_end(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end == -1 else end


def _in_text(fragment: str, text: str) -> bool:
    """Whether HTML ``fragment`` is text without markup that ``text``, a page's shown text,
    holds. Markup left open counts too: ``a<!--`` hides what follows it, not just ``a``."""
    needle = shown_text(fragment)
    return bool(needle) and _OPENS_MARKUP.search(fragment) is None and needle in text


def _shows(haystack: str, fragment: str) -> bool:
    """Whether HTML ``fragment``, text without tags, is in the text ``haystack`` shows, its
    character references read as BookStack stores them (``&eacute;`` as ``é``)."""
    return shown_text(fragment) in shown_text(haystack)


def _counted_exactly(old: str, new: str, field: SourceField) -> tuple[bool, frozenset[str]]:
    """Whether an edit is counted exactly, because its change does not show otherwise, and
    for HTML the ``bkmrk`` ids kept for it.

    That is a markdown edit that changes only whitespace, and an HTML edit whose markup
    changes only in whitespace or no-break spaces, or else only in the ``bkmrk`` ids its new
    text sets. Ids it takes away are left out: BookStack gives the element a new one, which
    may be the same.
    """
    if old == new:
        return False, frozenset()
    if field != "html":
        return _collapse(old) == _collapse(new) != "", frozenset()
    if not markup(old) or markup(old) != markup(new):
        return False, frozenset()
    if exact_markup(old) != exact_markup(new):
        return True, frozenset()
    ids = bookstack_ids(new)
    return exact_markup(old, ids) != exact_markup(new, ids), ids


def checks_for_insert(content: str, field: SourceField, before: str | None = None) -> Checks:
    """Build the checks for an insert: the content, as ``insert`` wrote it, must be stored.

    With ``before``, the page before the insert, the stored page must instead hold one more
    copy of the content than ``before`` did, so text already on the page proves nothing.
    """
    prepared = prepare_content(content, field)
    if before is None:
        return Checks([prepared], [])
    return Checks([], [], [Added(prepared, _occurrences(before, prepared, field) + 1)])


def verify(stored: str, field: SourceField, checks: Checks) -> Verification:
    """Run ``checks`` against the source read back after the write. Never raises."""
    missing = sum(1 for f in checks.must_contain if not contains(stored, f, field))
    missing += sum(1 for f in checks.must_show if not _shows(stored, f))
    (counts,) = _counts([stored], [*checks.must_not_contain, *checks.must_grow], field)
    taken, grown = counts[: len(checks.must_not_contain)], counts[len(checks.must_not_contain) :]
    present = sum(1 for r, n in zip(checks.must_not_contain, taken, strict=True) if n > r.remaining)
    if checks.ids_gone or checks.ids_kept:
        ids = bookstack_ids(stored)
        present += len(checks.ids_gone & ids)
        missing += len(checks.ids_kept - ids)
    if checks.ids_given is not None:
        present += element_ids(stored) != checks.ids_given
    short = sum(1 for a, n in zip(checks.must_grow, grown, strict=True) if n < a.at_least)
    equal, dropped = (
        (True, 0) if checks.must_equal is None else _equal(stored, checks.must_equal, field)
    )
    failures = missing + present + short + int(not equal)
    if failures == 0 and stored == checks.must_change:
        failures = 1  # every other check passed, but the page is as it was
    return Verification(failures == 0, failures, dropped)


def _counts(
    texts: Sequence[str], fragments: Sequence[Removed | Added], field: SourceField
) -> list[list[int]]:
    """For each of ``texts``, ``_count`` or ``_grown`` of each of ``fragments`` in it: those
    counted in the text an HTML page shows or in a page's lines all in one pass over it."""
    counts = [[0] * len(fragments) for _ in texts]
    shown: list[int] = []
    across: list[int] = []
    lines: list[int] = []
    for index, fragment in enumerate(fragments):
        if field == "html" and isinstance(fragment, Removed) and fragment.across:
            across.append(index)
        elif field == "html" and fragment.shown:
            shown.append(index)
        elif fragment.lines:
            lines.append(index)
        else:
            for row, text in zip(counts, texts, strict=True):
                if isinstance(fragment, Removed):
                    row[index] = _count(text, fragment, field)
                else:
                    row[index] = _grown(text, fragment, field)
    if shown:
        needles = [shown_text.__wrapped__(fragments[i].fragment) for i in shown]
        _count_all(counts, shown, [shown_text(text) for text in texts], needles)
    if across:
        needles = [read_on(shown_text.__wrapped__(fragments[i].fragment)) for i in across]
        _count_all(counts, across, [read_on(shown_text(text)) for text in texts], needles)
    if lines:
        needles = [_lines(fragments[i].fragment) for i in lines]
        _count_all(counts, lines, [_page_lines(text) for text in texts], needles, by_line=True)
    return counts


def _count_all(
    counts: list[list[int]],
    indices: list[int],
    haystacks: list[str],
    needles: list[str],
    *,
    by_line: bool = False,
) -> None:
    """Set ``counts[h][indices[n]]`` to how often ``needles[n]`` occurs in ``haystacks[h]``,
    overlaps included: a few needles, or long ones, one by one, more in one pass over each
    haystack, and those of whole lines (each with a line feed at either end, like the
    haystacks) line by line, as runs of whole lines."""
    long = max(_LONG, max(map(len, haystacks), default=0) // _SHARE)
    together: list[int] = []
    for at, needle in enumerate(needles):
        if len(needles) <= _ONE_BY_ONE or len(needle) >= long:
            for row, haystack in zip(counts, haystacks, strict=True):
                row[indices[at]] = _overlapping(haystack, needle)
        else:
            together.append(at)
    if not together:
        return
    if by_line:
        found = _counted(
            [h[1:-1].split("\n") for h in haystacks],
            [needles[at][1:-1].split("\n") for at in together],
        )
    else:
        found = _counted(haystacks, [needles[at] for at in together])
    for row, numbers in zip(counts, found, strict=True):
        for at, number in zip(together, numbers, strict=True):
            row[indices[at]] = number


def _counted(
    haystacks: Sequence[Sequence[str]], needles: Sequence[Sequence[str]]
) -> list[list[int]]:
    """How often each of ``needles`` occurs in each of ``haystacks``, overlaps included, in
    time linear in the length of the haystacks and of the needles: sequences of characters,
    or of lines.

    The needles are found in one pass over each haystack, along an Aho-Corasick automaton of
    them: each item read leads to the state of the longest needle prefix the haystack read
    ends in. A needle ends at an item wherever its state, or a state whose fallback chain
    reaches it, is the one read, so the counts of the states are summed down those chains.

    The automaton has a state for each item of the needles, so each takes little room: only
    a state with more than one way on has a table of them. From any other the one way on,
    by the item ``labels`` keeps for it, is the next state, made with it for the same needle.
    """
    root: dict[str, int] = {}
    tables: list[dict[str, int] | None] = [root]
    labels: list[str | None] = [None]
    ends: list[int] = []  # the state each needle ends in
    for needle in needles:
        state = 0
        for at, item in enumerate(needle):
            table = tables[state]
            if table is None:
                if labels[state] == item:
                    state += 1
                    continue
                # A second way on from here: the state gets a table.
                label = labels[state]
                table = tables[state] = {} if label is None else {label: state + 1}
            else:
                following = table.get(item)
                if following is not None:
                    state = following
                    continue
            # The rest of the needle is new: its states, one after the other, made at once.
            table[item] = len(tables)
            rest = needle[at + 1 :]
            tables.extend(itertools.repeat(None, len(rest) + 1))
            labels.extend(rest)
            labels.append(None)
            state = len(tables) - 1
            break
        ends.append(state)

    def step(state: int, item: str) -> int:
        """The state ``item`` leads to from ``state``, or -1."""
        table = tables[state]
        if table is None:
            return state + 1 if labels[state] == item else -1
        return table.get(item, -1)

    size = len(tables)
    fallback = array.array("q", bytes(8 * size))  # the state of each one's longest proper suffix
    order = array.array("q", root.values())  # the states by depth, but for the first
    index = 0
    while index < len(order):  # grows while it is read
        state = order[index]
        index += 1
        table, label = tables[state], labels[state]
        if table is None:
            ways: Iterable[tuple[str, int]] = () if label is None else ((label, state + 1),)
        else:
            ways = table.items()
        for item, following in ways:
            back = fallback[state]
            while back and step(back, item) < 0:
                back = fallback[back]
            fallback[following] = max(step(back, item), 0)
            order.append(following)
    found = []
    for haystack in haystacks:
        visits = array.array("q", bytes(8 * size))
        state = 0
        for item in haystack:
            while True:  # ``step``, written out: this runs for every item
                table = tables[state]
                if table is None:
                    if labels[state] == item:
                        state += 1
                        break
                elif (following := table.get(item)) is not None:
                    state = following
                    break
                if not state:
                    break
                state = fallback[state]
            visits[state] += 1
        for state in reversed(order):
            visits[fallback[state]] += visits[state]
        found.append(
            [visits[end] if needle else 0 for end, needle in zip(ends, needles, strict=True)]
        )
    return found


def _count(text: str, removed: Removed, field: SourceField) -> int:
    """Count ``removed.fragment`` in ``text`` on normalised, collapsed raw or exact text,
    or as ``Added`` counts it."""
    if removed.across and field == "html":
        fragment = read_on(shown_text.__wrapped__(removed.fragment))
        return _overlapping(read_on(shown_text(text)), fragment)
    if removed.shown or removed.tag or removed.lines:
        piece = Added(
            removed.fragment,
            0,
            shown=removed.shown,
            tag=removed.tag,
            loose=removed.loose,
            lines=removed.lines,
        )
        return _grown(text, piece, field)
    if removed.exact:
        fragment = _exact_form(removed.fragment, field, removed.ids)
        return _exact_form(text, field, removed.ids).count(fragment)
    if not removed.raw:
        return normalise(text, field).count(normalise(removed.fragment, field))
    needle = _collapse(removed.fragment)
    if not needle:  # whitespace only: count it exactly
        return text.count(removed.fragment)
    if field == "html":
        return markup(text).count(markup(removed.fragment))
    return _collapse(text).count(needle)


def _grown(text: str, added: Added, field: SourceField) -> int:
    if added.exact:
        fragment = _exact_form(added.fragment, field, added.ids)
        return _overlapping(_exact_form(text, field, added.ids), fragment)
    if field == "html" and added.shown:
        # Many fragments, each read once: they would push the page out of the cache.
        return _overlapping(shown_text(text), shown_text.__wrapped__(added.fragment))
    if field == "html" and added.raw:
        ids = added.ids & kept_ids(text) if added.ids else added.ids
        return _overlapping(markup(text, ids), markup(added.fragment, added.ids))
    if field == "html" and added.tag:
        return start_tags(text, added.loose)[added.fragment]
    if added.lines:
        return _overlapping(_page_lines(text), _lines(added.fragment))
    return _occurrences(text, added.fragment, field)


def _exact_form(text: str, field: SourceField, ids: frozenset[str]) -> str:
    """``text`` as an exact count reads it: markdown as it is, HTML as its exact markup."""
    return exact_markup(text, ids) if field == "html" else text


def _occurrences(text: str, fragment: str, field: SourceField) -> int:
    """Count ``fragment`` in ``text``, overlaps included, the way ``contains`` compares them."""
    if field == "html" and (_has_tag(fragment) or not normalise(fragment, field)):
        return _overlapping(markup(text), markup(fragment))
    return _overlapping(_normalised(text, field), normalise(fragment, field))


def _lines(text: str) -> str:
    """``text`` trimmed, each line with its whitespace collapsed and trimmed, each line
    feed kept, and one more at either end: whole lines of a text, so read, are found in
    the text so read."""
    return "\n" + "\n".join(_collapse(line) for line in text.strip().split("\n")) + "\n"


@functools.lru_cache(maxsize=4)
def _page_lines(text: str) -> str:
    """``_lines``, kept for the page texts that many fragments are counted in."""
    return _lines(text)


@functools.lru_cache(maxsize=4)
def _normalised(text: str, field: SourceField) -> str:
    """``normalise``, kept for the page texts that many fragments are counted in."""
    return normalise(text, field)


def _has_tag(fragment: str) -> bool:
    """Whether ``fragment`` holds a tag. A tag ends at a `>`, so the search stops at the
    last one: past it, every `<` would be tried to the end of the text."""
    return _TAG.search(fragment, 0, fragment.rfind(">") + 1) is not None


def _overlapping(haystack: str, needle: str) -> int:
    """Count ``needle`` in ``haystack``, overlaps included, in time linear in their lengths.

    Copies that overlap are a period of ``needle`` apart, so once two do, the copies along
    the run from one are those a period apart as far as the text keeps the period, counted
    at once; where the run ends, no copy starts until the next one could overlap the last by
    less than a period."""
    if not needle:
        return 0
    size, period, tail = len(needle), 0, ""
    count, at = 0, haystack.find(needle)
    while at != -1:
        count += 1
        if not period:
            following = haystack.find(needle, at + 1)
            if following == -1 or following >= at + size:
                at = following
                continue
            period = _period(needle)
            tail = needle[size - period :]
        further = 0
        # Most runs are short: the first two periods are followed one by one.
        if haystack.startswith(tail, at + size):
            further = 1
            if haystack.startswith(tail, at + size + period):
                further = 2 + _repeats(haystack, at + size + 2 * period, period)
        count += further
        at = haystack.find(needle, at + further * period + max(period, size - period) + 1)
    return count


def _repeats(text: str, start: int, period: int) -> int:
    """How many times over ``text`` from ``start`` on repeats the ``period`` characters
    before it: found by comparing pieces that double in length, then halving the one that
    differs, so in time linear in their length, in a number of steps its logarithm bounds."""
    limit = (len(text) - start) // period
    matched, step = 0, 1
    while matched < limit:
        step = min(step, limit - matched)
        at = start + matched * period
        if text[at : at + step * period] != text[at - period : at + (step - 1) * period]:
            break
        matched += step
        step *= 2
    else:
        return matched
    low, high = matched, matched + step  # repeats `low` times over, not `high` times
    while high - low > 1:
        middle = (low + high) // 2
        at = start + low * period
        if text[at : start + middle * period] == text[at - period : start + (middle - 1) * period]:
            low = middle
        else:
            high = middle
    return low


@functools.lru_cache(maxsize=64)
def _period(text: str) -> int:
    """The shortest period of ``text``: the least ``p`` with ``text[i] == text[i + p]``."""
    border, borders = 0, [0] * len(text)  # each prefix's longest proper border
    for i in range(1, len(text)):
        while border and text[i] != text[border]:
            border = borders[border - 1]
        if text[i] == text[border]:
            border += 1
        borders[i] = border
    return len(text) - border


def _equal(stored: str, sent: str, field: SourceField) -> tuple[bool, int]:
    """Whether the stored text is the text sent, allowing for BookStack's save-time changes,
    and how many embedded images BookStack dropped.

    BookStack trims leading and trailing whitespace from every request field (Laravel's
    TrimStrings) and replaces embedded ``data:image`` URIs with the URL of the uploaded image,
    or with nothing when it cannot upload it. It keeps markdown otherwise as sent, so markdown
    is compared exactly inside: indentation, blank lines and hard line breaks carry meaning.
    """
    if field == "html":
        return compare_pages(stored, sent)
    stored, sent = stored.strip(), sent.strip()
    pieces = _around_embedded_images(sent)
    if not stored.startswith(pieces[0]):
        return False, 0
    same, dropped, at = True, 0, len(pieces[0])
    for piece in pieces[1:]:
        # The piece after a data URI starts where BookStack stopped reading it, so the URL
        # it put in its place ends there too.
        url = _MD_URL.match(stored, at)
        end = url.end() if url else at
        dropped += end == at
        same = same and uploaded_image(stored[at:end])
        if not stored.startswith(piece, end):
            return False, dropped
        at = end + len(piece)
    return same and at == len(stored), dropped


def _around_embedded_images(markdown: str) -> list[str]:
    """Split ``markdown`` around the data URIs of its embedded images, where BookStack
    replaces them: every occurrence of each URI, wherever it is, one URI after another."""
    uris = _embedded_image_uris(markdown)
    if not uris or _MARKER in markdown:
        return [markdown]
    spans = _replaced_spans(markdown, uris)
    if spans is None:
        for uri in uris:
            markdown = markdown.replace(uri, _MARKER)
        return markdown.split(_MARKER)
    pieces, at = [], 0
    for start, end in spans:
        pieces.append(markdown[at:start])
        at = end
    pieces.append(markdown[at:])
    return pieces


def _replaced_spans(markdown: str, uris: list[str]) -> list[tuple[int, int]] | None:
    """Where replacing each of ``uris`` everywhere in turn replaces them, found in one pass
    over ``markdown`` rather than one per URI; ``None`` when a run (below) holds another.

    A data URI can only occur where one starts, as the start of the run from there to the
    next ``)``, space, line feed or ``"`` (past the ``data:image/...;base64,`` that starts it).
    While no run holds another, the runs lie apart, and the URI replaced in a run is the
    first of ``uris`` that starts it.
    """
    runs: list[tuple[int, str]] = []
    at = run_end = 0
    while (start := markdown.find("data:image/", at)) != -1:
        at = start + 1
        found = _MD_DATA_URI.match(markdown, start)
        if found is None:
            continue
        if start < run_end:
            return None
        end = _MD_DATA_URI_END.search(markdown, found.end())
        run_end = len(markdown) if end is None else end.start()
        runs.append((start, markdown[start:run_end]))
    first: dict[str, int] = {}
    for index, uri in enumerate(uris):
        first.setdefault(uri, index)
    # Sorted, the URIs a run starts with come before it, each starting the next, and every
    # entry between starts with them too: a stack holds them as the sweep reaches the run.
    entries = sorted(
        [(uri, False, index) for uri, index in first.items()]
        + [(run, True, number) for number, (_, run) in enumerate(runs)]
    )
    chain: list[tuple[str, int, int]] = []  # each URI, and the first URI's index and length
    replaced: dict[int, int] = {}  # run number -> length of the URI replaced in it
    for text, is_run, value in entries:
        while chain and not text.startswith(chain[-1][0]):
            chain.pop()
        if is_run:
            if chain:
                replaced[value] = chain[-1][2]
        elif chain and chain[-1][1] < value:
            chain.append((text, chain[-1][1], chain[-1][2]))
        else:
            chain.append((text, value, len(text)))
    return [(runs[n][0], runs[n][0] + length) for n, length in sorted(replaced.items())]


def _embedded_image_uris(markdown: str) -> list[str]:
    """The data URIs BookStack's pattern finds, in order, in linear time.

    A match starts at a ``![``, takes the first ``](`` after it on the same line, then the
    first data URI start after that on the line. When a ``![`` has none, no later one on its
    line has either, so the search goes on at the next line.
    """
    uris: list[str] = []
    if "data:image/" not in markdown:
        return uris
    at = 0
    while (start := markdown.find("![", at)) != -1:
        line_end = markdown.find("\n", start)
        line_end = len(markdown) if line_end == -1 else line_end
        close = markdown.find("](", start + 2, line_end)
        found = None
        if close != -1:
            candidate = markdown.find("data:image/", close + 2, line_end)
            while candidate != -1 and found is None:
                found = _MD_DATA_URI.match(markdown, candidate)
                candidate = markdown.find("data:image/", candidate + 1, line_end)
        if found is None:
            at = line_end + 1
            continue
        end = _MD_DATA_URI_END.search(markdown, found.end())
        uris.append(markdown[found.start() : len(markdown) if end is None else end.start()])
        at = found.end()
    return uris


def _collapse(text: str) -> str:
    return _SPACE.sub(" ", text).strip()
