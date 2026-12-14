"""may_hold_include: a page that BookStack could resolve an include in is never passed.

Each case marked "BookStack resolves" was rendered with BookStack's own include parser
(PageIncludeParser at v26.05.5 and v26.09.2 on libxml2), and an include was resolved. Those
marked libxml2 2.9 and 2.13 were read as BookStack reads a page (`HtmlDocument`, then
`PageIncludeParser`'s query and pattern) with PHP's DOM on libxml2 2.9.14 and 2.13.9.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from bookstack_mcp.content.includes import may_hold_include, may_hold_include_tag

# BookStack resolves an include in each of these.
RESOLVED = [
    "<p>{{@5}}</p>",
    "<p>{{@5#bkmrk-a}}</p>",
    "<p>{{@ 5}}</p>",
    # The page id is PHP's intval of the tag's text.
    "<p>{{@1e3}}</p>",
    "<p>{{@2e3}}</p>",
    "<p>{{@1.5e3}}</p>",
    "<p>{{@1e3#s}}</p>",
    # Markup libxml2 leaves out of the text it splits.
    "<p>{{@</span>5}}</p>",
    "<p>{{@</b >5}}</p>",
    "<p>{{@</3>5}}</p>",
    "<p>{{@<!doctype html>5}}</p>",
    "<p>{</span>{@5}}</p>",
    "<p>{<!doctype html>{@5}}</p>",
    "<p>{<html>{@5}}</p>",
    '<p>{</b x=">{@5}}</p>',
    '<p>&#123;</b x="&#123;">&#123;@5}}</p>',
    # References and characters libxml2 drops.
    "<p>{{@&#xD800;5}}</p>",
    "<p>{&#xD800;{@5}}</p>",
    "<p>{&#1;{@5}}</p>",
    "<p>{&#0;{@5}}</p>",
    "<p>{&#xFFFE;{@5}}</p>",
    "<p>{&#x110000;{@5}}</p>",
    "<p>{&#4294967419;{@5}}</p>",
    "<p>{\x01{@5}}</p>",
    # Malformed references libxml2 drops.
    "<p>{&#;{@9001}}</p>",
    "<p>{&#x;{@9001}}</p>",
    "<p>{&#X;{@5}}</p>",
    "<p>{&#{@5}}</p>",
    "<p>{&#x{@5}}</p>",
    "<p>{&#99999999;{@5}}</p>",
    "<p>{&#;</span>{@5}}</p>",
    "<p>&#123;&#;&#123;@5}}</p>",
    # References that decode to a brace.
    "<p>&#123;&#123;@5}}</p>",
    "<p>{&#123@5}}</p>",
    "<p>{&#x0007B;@5}}</p>",
    "<p>{&#00000000000123;@5}}</p>",
    # A <meta> that switches the encoding: "+AHsAew-" is "{{" in UTF-7.
    '<meta charset="utf-7"><p>+AHsAew-@5}}</p>',
    '<meta http-equiv="content-type" content="text/html; ch&#97;rset=utf-7"><p>+AHsAew-@5}}</p>',
    "<META CHARSET=utf-7><p>+AHsAew-@5}}</p>",
    '<meta charset="&#117;tf-7"><p>+AHsAew-@5}}</p>',
    '<p>x</p><svg><meta charset="utf-7"/></svg><p>+AHsAew-@5}}</p>',
    '<meta http-equiv="Content-Type" content="charset=utf-7"><p>+AHsAew-@5}}</p>',
    '<meta http-equiv="content-type" content="text/html; chars\x01et=utf-7"><p>+AHsAew-@5}}</p>',
    # libxml2 2.9 and 2.13 drop `</` and `<?` on the spot when no name follows them.
    "<p>{</{@5}}</p>",
    "<p>{<?{@5}}</p>",
    "<p>{{</@5}}</p>",
    "<p>{{<?@5}}</p>",
    "<p>{</{</@5}}</p>",
    "<p>{</</{@5}}</p>",
    "<p>{<?</{@5}}</p>",
    "<p>{</&#;{@5}}</p>",
    "<p>{&#;</{@5}}</p>",
    "<p>{\x01</{@5}}</p>",
    "<p>&#123;</&#123;@5}}</p>",
    # Saved as written by libxml2 2.9, which reads one comment; 2.13 ends the comment at
    # `<!--->` or `<!-->` and resolves the include after it.
    "<p><!--->{</{@5}}--></p>",
    "<p><!--->{{</@5}}--></p>",
    "<p><!--->{<?{@5}}--></p>",
    "<p><!-->{</{@5}}--></p>",
    # A real end tag stays markup while a lone `</` or `<?` beside it is dropped.
    "<p>{<?{</b>@5}}</p>",
    "<p>{</form>{<?@5}}</p>",
    "<p>&#123;</iframe></{@5}}</p>",
    "<p>{</b></{@5}}</p>",
    "<p>{</i><?{@5}}</p>",
    "<p>{</b>{</@5}}</p>",
    "<p>{{</b></@5}}</p>",
    "<p>{</span></</{@5}}</p>",
    "<p>{<?</b>{@5}}</p>",
    "<p><!--->{</b></{@5}}--></p>",
    "<p><!--->{<?{</b>@5}}--></p>",
    "<p><!--->{</b>{<?@5}}--></p>",
    "<p><!--->&#123;</i></{@5}}--></p>",
    "<p><!-->{</b></{@5}}--></p>",
]


@pytest.mark.parametrize("check", [may_hold_include, may_hold_include_tag])
@pytest.mark.parametrize("content", RESOLVED)
def test_content_bookstack_resolves_an_include_in_is_flagged(
    content: str, check: Callable[[str], bool]
) -> None:
    assert check(content)


@pytest.mark.parametrize(
    "content",
    [
        "<p>{{ variable }} in a template</p>",
        "<pre><code>{{</code></pre>",
        "&lbrace;&lbrace;",
        "<p>{<b>x</b>{</p>",
        "<p>{<!-- note -->{</p>",
        "<p>{&amp;{@5}}</p>",
        "<p>{&foo;{@5}}</p>",
        "<p>{&#xZZ;{@5}}</p>",
        "<p>{&ampx{@5}}</p>",
        '<meta name="x"><p>Charset: UTF-8</p>',
        "<me\x00ta><p>charset</p>",
    ],
)
def test_braces_that_could_meet_and_charsets_are_flagged(content: str) -> None:
    """Flagged though BookStack might not resolve anything: the rule errs on the safe side."""
    assert may_hold_include(content)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "<p>Plain text.</p>",
        "<p>{ {@5}}</p>",
        "<p>{\ufffd{@5}}</p>",
        "<p>{ x }</p><p>{ y }</p>",
        '<pre><code>{"a": {"b": 1}}</code></pre>',
        "<p>@5}} and {@5}}</p>",
        "<p>{</p><p>x</p>",
        "<p>a</p>>{ b",
        "<p>&#x7b; and &#x7b;</p>",
        # "charset" without a <meta> tag cannot change the encoding.
        "<p>Charset: UTF-8</p>",
        "<p>Content-Type: text/html; charset=utf-8</p><p>DEFAULT CHARSET=utf8mb4</p>",
        '<pre><code>&lt;meta charset="utf-8"&gt;</code></pre>',
    ],
)
def test_content_without_an_include_passes(content: str) -> None:
    assert not may_hold_include(content)


@pytest.mark.parametrize(
    "content",
    [
        "<p>{{@5}}</p>",
        "<!-- {{@5}} -->",
        '<p title="{{@5}}">x</p>',
        "<p>{{<b></b>@5}}</p>",
        "<p>{<i>x</i>{@5}}</p>",
        "<p>{<i>x</i>{<b>y</b>@5}}</p>",
        "<p>{{&#64;5}}</p>",
        "<p>&lbrace;&lbrace;&commat;5}}</p>",
        "<p>{&foo;{\x01@5}}</p>",
        '<meta charset="utf-7"><p>+AHsAewBA-5+AH0AfQ-</p>',
        '<meta name="x"><p>Charset: UTF-8</p>',
    ],
)
def test_a_tag_that_could_form_is_flagged(content: str) -> None:
    """Flagged though BookStack might not resolve some of them: the rule errs on the safe side,
    as `may_hold_include` does, for every way `{{@` may form."""
    assert may_hold_include_tag(content)


@pytest.mark.parametrize(
    "content",
    [
        "<p>{{ variable }} in a template</p>",
        "<pre><code>{{</code></pre>",
        "&lbrace;&lbrace;",
        "<p>{<b>x</b>{</p>",
        "<p>{<!-- note -->{</p>",
        "<p>{{ name }} and @mention</p>",
        "<p>{{ @5}}</p>",
        "<p>@5}} and {{</p>",
        "<p>{{x}}<b>@5</b></p>",
    ],
)
def test_braces_no_tag_can_start_with_pass_the_tag_check(content: str) -> None:
    assert may_hold_include(content)
    assert not may_hold_include_tag(content)
