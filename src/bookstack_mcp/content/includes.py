"""Page include tags in a page's stored HTML, read the way BookStack resolves them.

BookStack's HTML, plain-text and PDF exports, and the API's rendered `html`, replace
`{{@<page id>}}` and `{{@<page id>#<section id>}}` with the included page's stored HTML, as
the API user sees it (`PageContent::render` and `PageIncludeParser`, BookStack 26.05 and 26.09):

- A tag is `{{@`, an optional whitespace character and a digit, then anything up to the first
  `}}` on the same line, all within one text node of the parsed HTML. The page id is the digits
  after `{{@`. Entities are decoded and control characters dropped before the match, so
  `&#123;&#123;@5}}` is a tag; attribute values and comments are not searched.
- The content a tag adds is searched again, three passes in all (`MAX_DEPTH`): tags in the page,
  tags in what they include, and tags in what those include. Tags in the content the third pass
  adds stay as text.
- After a pass, `DOMNode::normalize` joins adjacent text nodes around some replaced tags. Text
  right before a tag, or at the end of included content, can then join the text next to it into
  a tag that is in no page: `{{@{{@7#s}}}}` names page 5 once section `s` of page 7 reads `5`.

`find_includes` errs on the side of finding too much. It reads the HTML as stored, with entities
decoded, and with control characters dropped; it takes `{{@` and its digits whether or not `}}`
follows; and it flags text that could join into a new tag. A caller that accepts every page id it
reports, and refuses HTML it flags as joinable, cannot meet a tag BookStack resolves that it did
not check.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

__all__ = ["MAX_DEPTH", "Includes", "find_includes"]

MAX_DEPTH = 3
"""How many times BookStack searches for tags: in a page, in what it includes, and in what those
include."""

_TAG_START = re.compile(r"\{\{@\s?([0-9]+)")
"""The start of a tag: BookStack's `{{@\\s?([0-9].*?)}}` without its need for a closing `}}`."""

# Text that a joined tag can start with: `{`, `{{`, `{{@`, or `{{@` with its whitespace and
# digits so far. Flagged right before a tag (it joins with what replaces the tag) and right before
# markup or the end (the end of included content joins with the text after its tag).
_JOINABLE = re.compile(r"(?:\{|\{\{@\s?[0-9]*)(?=<|\Z|\{\{@\s?[0-9])")

# Characters libxml2 drops while parsing (XML 1.0 forbids them), which can close a gap in a tag.
_DROPPED = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


@dataclass(frozen=True, slots=True)
class Includes:
    """What a page's stored HTML can include."""

    page_ids: frozenset[int]
    """Every page a tag in the HTML may name."""
    joinable: bool
    """Text next to a tag, or at the end of a run of text, could join into a new tag."""


def find_includes(stored_html: str) -> Includes:
    """The pages `stored_html` (a page's `raw_html`) can include, and whether it is joinable."""
    page_ids: set[int] = set()
    joinable = False
    for text in _readings(stored_html):
        page_ids.update(int(match[1]) for match in _TAG_START.finditer(text))
        joinable = joinable or _JOINABLE.search(text) is not None
    return Includes(frozenset(page_ids), joinable)


def _readings(stored_html: str) -> set[str]:
    """The HTML as stored and with entities decoded, each also without dropped characters."""
    decoded = html.unescape(stored_html)
    return {stored_html, decoded, _DROPPED.sub("", stored_html), _DROPPED.sub("", decoded)}
