"""Whether a page's stored content may hold a page include, without reading tags as BookStack does.

BookStack's HTML, plain-text and PDF exports, its markdown export of a book, and the API's
rendered `html` replace page include tags (`{{@<page id>}}`, `{{@<page id>#<section>}}`) with the
included page's content, as the API user sees it (`PageContent::render`, `PageIncludeParser`,
BookStack 26.05 and 26.09). How BookStack reads a tag is hard to repeat exactly: the page id is
PHP's `intval` of the tag's text (`{{@1e3}}` is page 1000), the tags are found in libxml2's parse
of the stored HTML (character references decoded, invalid references and some control characters
dropped, stray markup such as `</span>` or `</3>` left out of the text it splits), and a
`<meta charset>` in the page switches the encoding it is read in (`+AHsAew-` is `{{` in UTF-7).

So `may_hold_include` does not look for tags at all. Every tag starts with `{{`, and its two braces
only meet in the text libxml2 builds when nothing but markup, dropped characters and references
that decode to nothing lies between them; libxml2 also drops malformed references such as `&#;`,
`&#x;` or a bare `&#`. A page may hold an include when its content, as stored or with character
references decoded (invalid ones removed, dropped characters removed), and each of those again
with every reference-like `&...;` removed, valid or not, has

- `{{`, or
- a `{` right before markup (`{<`) and, anywhere after it, a `{` right after markup (`>{`), or
- the word `charset` while the stored HTML has a `<meta` tag: only a `<meta>` element changes the
  encoding, and it needs that word in an attribute, where references are decoded too.

This refuses some pages that hold no include, such as one showing `{{` in a code sample, and
cannot pass a page in which BookStack resolves one.
"""

from __future__ import annotations

import html
import re

__all__ = ["may_hold_include", "readings"]

# Numeric character references, with or without the closing semicolon, as libxml2 reads them;
# without digits (`&#;`, `&#x`) libxml2 drops the reference.
_NUMERIC_REFERENCE = re.compile(r"&#(?:([0-9]+)|[xX]([0-9a-fA-F]+)|[xX]?);?")

# Anything that looks like a character reference, valid or not.
_REFERENCE_LIKE = re.compile(r"&[#A-Za-z0-9]*;?")

# Characters libxml2 drops from text: those XML 1.0 forbids.
_DROPPED = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def may_hold_include(content: str) -> bool:
    """True when BookStack could find a page include tag in `content`, a page's stored HTML or
    markdown."""
    texts = readings(content)
    texts |= {_REFERENCE_LIKE.sub("", text) for text in texts}
    if _has_meta_tag(content) and any("charset" in text.lower() for text in texts):
        return True
    return any(_braces_may_meet(text) for text in texts)


def _has_meta_tag(content: str) -> bool:
    """A `<meta` that libxml2 may read as a tag: references never form one, dropped characters
    might."""
    return any("<meta" in text.lower() for text in (content, _DROPPED.sub("", content)))


def _braces_may_meet(text: str) -> bool:
    if "{{" in text:
        return True
    before_markup = text.find("{<")
    return before_markup >= 0 and text.find(">{", before_markup + 1) >= 0


def readings(content: str) -> set[str]:
    """Stored HTML as stored and with character references decoded, each also without the
    characters libxml2 drops: every way BookStack's parse may read its text and attributes."""
    kept = _DROPPED.sub("", content)
    return {
        content,
        kept,
        _DROPPED.sub("", _decode(content)),
        _DROPPED.sub("", _decode(kept)),
    }


def _decode(text: str) -> str:
    """Decode character references; a numeric one libxml2 drops (zero, a surrogate, past
    U+10FFFF or a forbidden character) decodes to nothing, not to U+FFFD."""
    return html.unescape(_NUMERIC_REFERENCE.sub(_numeric, text))


def _numeric(match: re.Match[str]) -> str:
    decimal, hexadecimal = match.groups()
    digits = decimal if decimal is not None else hexadecimal
    if digits is None:  # no digits at all
        return ""
    if len(digits.lstrip("0")) > 8:  # far past U+10FFFF
        return ""
    code = int(digits, 10 if decimal is not None else 16)
    if code == 0 or code > 0x10FFFF:
        return ""
    character = chr(code)
    return "" if _DROPPED.fullmatch(character) else character
