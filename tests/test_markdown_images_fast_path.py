"""The image scan answers text with no image in it without parsing it.

``iter_markdown_images`` sits behind every serialisation of a member, system
or journal entry (their image URLs are signed on the way out), so a list of
members used to cost one full pure-Python CommonMark parse per bio, on the
event loop, whether or not the bio held an image. Text without ``![`` now
skips the parser.

Two things are pinned here:

* the shortcut is taken - text without an image never reaches the parser;
* the shortcut is exact - over a generated corpus built to sit right on the
  boundary, it gives the answer the parser itself gives.

These run in-process without touching the live server.
"""

import random
import uuid

import pytest

from sheaf import markdown_images
from sheaf.files import resolve_description_urls, resolve_description_urls_public
from sheaf.markdown_images import (
    _parse_markdown_images,
    iter_markdown_images,
    rewrite_markdown_images,
)

BIO_WITHOUT_IMAGE = """## About

**Role:** caretaker. I handle the day to day (emails, *remembering to eat*).

- Tea, anything smoky
- Tabletop games - ask about my [current campaign](https://example.org/campaign)

> Please ask before hugging!

Footnotes are fine too[^1].

[^1]: Really! [See here](https://example.org/notes).
"""


def _parser_must_not_run(text: str):
    raise AssertionError(f"parsed text that holds no image: {text!r}")


def test_text_without_an_image_is_never_parsed(monkeypatch) -> None:
    monkeypatch.setattr(markdown_images, "_parse_markdown_images", _parser_must_not_run)
    owner = uuid.uuid4()

    assert list(iter_markdown_images(BIO_WITHOUT_IMAGE)) == []
    assert rewrite_markdown_images(BIO_WITHOUT_IMAGE, lambda image: "") == BIO_WITHOUT_IMAGE
    # What the read schemas call for every row they serialise.
    assert resolve_description_urls(BIO_WITHOUT_IMAGE, owner) == BIO_WITHOUT_IMAGE
    assert resolve_description_urls_public(BIO_WITHOUT_IMAGE, owner) == BIO_WITHOUT_IMAGE


def test_text_with_an_image_is_still_parsed() -> None:
    text = BIO_WITHOUT_IMAGE + "\n![portrait](/v1/files/avatars/a/b.png)\n"
    assert [image.url for image in iter_markdown_images(text)] == [
        "/v1/files/avatars/a/b.png"
    ]


# Text that comes as close to an image as it can without the two opening
# characters touching. The parser's own answer for each is "no image", which is
# what lets the shortcut skip it.
NEAR_MISSES = [
    pytest.param("!\n[a](/x.png)", id="line_break_between"),
    pytest.param("!\r\n[a](/x.png)", id="crlf_between"),
    pytest.param("!\r[a](/x.png)", id="bare_cr_between"),
    pytest.param("! [a](/x.png)", id="space_between"),
    pytest.param("!\t[a](/x.png)", id="tab_between"),
    pytest.param("!\x00[a](/x.png)", id="nul_between"),
    pytest.param("!\u200b[a](/x.png)", id="zero_width_space_between"),
    pytest.param("!\\[a](/x.png)", id="escaped_bracket"),
    pytest.param("\\!\\[a](/x.png)", id="both_escaped"),
    pytest.param("!&#91;a](/x.png)", id="bracket_as_character_reference"),
    pytest.param("&#33;[a](/x.png)", id="bang_as_character_reference"),
    pytest.param("!<!-- -->[a](/x.png)", id="html_comment_between"),
    pytest.param("> !\n> [a](/x.png)", id="blockquote_marker_between"),
    pytest.param("- !\n  [a](/x.png)", id="list_indent_between"),
    pytest.param("1. !\n   [a](/x.png)", id="ordered_list_indent_between"),
    pytest.param("> - !\n> - [a](/x.png)", id="nested_markers_between"),
    pytest.param("# !\n[a](/x.png)", id="heading_then_link"),
    pytest.param("!\n===\n[a](/x.png)", id="setext_heading_then_link"),
    pytest.param("x[^1]\n\n[^1]: !\n    [a](/x.png)", id="footnote_continuation_between"),
    pytest.param("[a!](/x.png)", id="bang_ends_link_text"),
    pytest.param("*a!*[b](/x.png)", id="emphasis_closes_between"),
    pytest.param("`!`[a](/x.png)", id="code_span_closes_between"),
    pytest.param("a!", id="bang_ends_the_text"),
    pytest.param("[a](/x.png)", id="plain_link"),
    pytest.param("[a]: /x.png\n\n[a] !", id="reference_link"),
]


@pytest.mark.parametrize("text", NEAR_MISSES)
def test_near_misses_hold_no_image_for_the_parser(text: str) -> None:
    assert "![" not in text
    assert list(_parse_markdown_images(text)) == []
    assert list(iter_markdown_images(text)) == []


# ---------------------------------------------------------------------------
# Generated corpus
# ---------------------------------------------------------------------------
#
# Lines assembled from fragments chosen to put ``!`` and ``[`` next to every
# kind of thing that could conceivably be removed from between them, behind
# every block container. Roughly half the documents end up containing ``![``
# and half do not, so both sides of the shortcut are exercised.

_FRAGMENTS = [
    "!", "!", "[a](/img.png)", "[a][r]", "[r]", "[a]", "(/img.png)", "![a](/img.png)",
    "![a][r]", "![r]", "word", "two words", "*em*", "**strong**", "`code`", "`",
    "\\", "\\!", "\\[", "&#33;", "&#91;", "<!-- -->", "<span>", "</span>", "|",
    "[^1]", "[^2]", "^[", "]", "[", "<https://example.org/>", "~~", "*", "_",
    "\t", "  ", "\x00", "\u200b", "",
]
_LINE_STARTS = [
    "", "", "", "", "> ", ">", "- ", "* ", "+ ", "1. ", "    ", "  ", "\t", "# ", "## ",
    "| ", "- [ ] ", "> - ", "> > ", "[^1]: ", "[^2]: ", "[r]: ", "    > ",
]
_WHOLE_LINES = [
    "", "", "", "---", "===", "|---|---|", "```", "~~~", "<div>", "</div>", "<!--", "-->",
    "[r]: /ref.png", "[^1]: note", "!", "[",
]
_JOINERS = ["", "", " ", "\t"]
_LINE_ENDINGS = ["\n", "\n", "\n", "\r\n", "\r"]


def _generated_document(rng: random.Random) -> str:
    lines = []
    for _ in range(rng.randint(1, 8)):
        if rng.random() < 0.2:
            lines.append(rng.choice(_WHOLE_LINES))
            continue
        joiner = rng.choice(_JOINERS)
        body = joiner.join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(1, 5)))
        lines.append(rng.choice(_LINE_STARTS) + body)
    return rng.choice(_LINE_ENDINGS).join(lines)


def test_shortcut_matches_the_parser_over_a_generated_corpus() -> None:
    rng = random.Random(20261226)
    without_opener = with_opener = images_found = 0
    for _ in range(4000):
        text = _generated_document(rng)
        parsed = list(_parse_markdown_images(text))
        assert list(iter_markdown_images(text)) == parsed, repr(text)
        if "![" in text:
            with_opener += 1
            images_found += len(parsed)
        else:
            without_opener += 1
            assert parsed == [], (
                f"the parser found an image in text without '![': {text!r}; "
                "the shortcut in iter_markdown_images would hide it from every rail"
            )
    # The corpus has to stand on both sides of the line to mean anything.
    assert without_opener > 1000
    assert with_opener > 1000
    assert images_found > 500
