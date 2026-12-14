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
`&#x;` or a bare `&#`, and up to 2.13 it drops `</` and `<?` on the spot when no name follows
them, without waiting for a `>` (`{</{@5}}` reads `{{@5}}`). A page may hold an include when its
content, as stored or with character references decoded (invalid ones removed, dropped
characters removed), each of those again with every reference-like `&...;` removed, valid or
not, and each of all those again with every `</` and `<?` removed (and those that removing them
brings together, until none is left), has

- `{{`, or
- a `{` right before markup (`{<`) and, anywhere after it, a `{` right after markup (`>{`), or
- the word `charset` while the stored HTML has a `<meta` tag: only a `<meta>` element changes the
  encoding, and it needs that word in an attribute, where references are decoded too.

This refuses some pages that hold no include, such as one showing `{{` in a code sample, and
cannot pass a page in which BookStack resolves one.

`may_hold_include_tag` is narrower in one point: the braces count only where an `@` may follow
them, as it does in every tag. Its `@` meets the second brace under the same conditions as the
two braces meet, so in the same readings there is `{{@`, or `{{` and `@` with markup between
them (`{{<` and, anywhere after it, `>@`), or the braces with markup between them and then
either `{@` or markup and `@`. Templating text such as `{{ name }}` passes it; `{{@` anywhere,
in text, an attribute or a comment, does not, and neither does the `<meta>` rule's charset.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable

__all__ = ["may_hold_include", "may_hold_include_tag", "readings"]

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
    return _may_hold(content, _braces_may_meet)


def may_hold_include_tag(content: str) -> bool:
    """True when BookStack could find a page include tag in `content`, judged by where `{{@`
    may form rather than `{{` (see the module's description): narrower than `may_hold_include`,
    and as sure never to pass a page in which BookStack resolves an include."""
    return _may_hold(content, _tag_may_form)


def _may_hold(content: str, may_form: Callable[[str], bool]) -> bool:
    texts = readings(content)
    texts |= {_REFERENCE_LIKE.sub("", text) for text in texts}
    texts |= {_without_vanishing_markup(text) for text in texts}
    if _has_meta_tag(content) and any("charset" in text.lower() for text in texts):
        return True
    return any(may_form(text) for text in texts)


def _has_meta_tag(content: str) -> bool:
    """A `<meta` that libxml2 may read as a tag: references never form one, dropped characters
    might."""
    return any("<meta" in text.lower() for text in (content, _DROPPED.sub("", content)))


def _braces_may_meet(text: str) -> bool:
    if "{{" in text:
        return True
    before_markup = text.find("{<")
    return before_markup >= 0 and text.find(">{", before_markup + 1) >= 0


def _tag_may_form(text: str) -> bool:
    """Whether `{`, `{` and `@` follow each other in `text`, each next to the one before it or
    with markup (`<` up to a later `>`) between them. Each step takes the earliest place the
    next can start from, so a few searches cover every way."""
    if "{{@" in text:
        return True
    braces = text.find("{{<")  # markup between the braces and the @
    if braces >= 0 and text.find(">@", braces + 3) >= 0:
        return True
    split = text.find("{<")  # markup between the braces...
    if split < 0:
        return False
    if text.find(">{@", split + 2) >= 0:  # ...and the @ right after the second
        return True
    second = text.find(">{<", split + 2)  # ...and markup before the @ too
    return second >= 0 and text.find(">@", second + 3) >= 0


def _without_vanishing_markup(text: str) -> str:
    """`text` without every `</` and `<?`, which libxml2 up to 2.13 drops when no name follows
    them, and without those that removing them brings together: `<</?/` reads as nothing."""
    if "</" not in text and "<?" not in text:
        return text
    return _MARKUP_RUN.sub(_reduce_run, text)


# Runs of the characters `</` and `<?` are made of: only within one can removing a pair bring
# another together.
_MARKUP_RUN = re.compile(r"[</?]{2,}")


def _reduce_run(run: re.Match[str]) -> str:
    kept: list[str] = []
    for character in run.group():
        if character != "<" and kept and kept[-1] == "<":
            kept.pop()
        else:
            kept.append(character)
    return "".join(kept)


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
