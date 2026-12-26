"""GFM-aware discovery and rewriting of Markdown image nodes.

The API stores Markdown source, so rendering it to HTML just to enforce an
image policy would destroy the user's formatting.  ``markdown-it-py`` gives us
the image grammar the web renderer uses.  A small wrapper around its image rule
records source spans, allowing targeted edits while leaving prose, links, code
spans, and code blocks byte-for-byte unchanged.

Superset invariant (why this parser must over-recognize):
    This function is the single choke point every image rail funnels through -
    validation, SSRF checks, and stripping all trust it to enumerate every
    image a client could render.  The web renderer (``react-markdown`` +
    ``remark-gfm``) accepts a GFM superset of CommonMark.  If the server parsed
    a *narrower* grammar than the client, an image the client renders could
    slip past every rail while still displaying to viewers - a bypass-the-rail
    hole, not a cosmetic mismatch.  So the set of images this module extracts
    MUST be a superset of what the client renders.  Concretely: the CommonMark
    preset reads ``[^1]: ![a](/x.png)`` as a link reference definition and
    swallows the image as a URL string, so remark-gfm would render an image the
    server never saw.  Enabling the footnote plugin closes that gap.  The other
    GFM block constructs (tables, task lists, strikethrough, autolinks) need no
    plugin here: markdown-it-py's inline image rule already fires inside their
    paragraph content, so their images are detected regardless of whether the
    block wrapper is recognized.  Footnote definitions are the only construct
    that block-consumes a line the client would still mine for an image.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from markdown_it import MarkdownIt
from markdown_it.rules_inline.image import image as _parse_image
from markdown_it.rules_inline.state_inline import StateInline
from mdit_py_plugins.footnote import footnote_plugin


@dataclass(frozen=True)
class MarkdownImage:
    """A rendered image and its location in the original Markdown source."""

    start: int
    end: int
    url: str
    alt: str
    title: str | None


def _image_with_source_span(state: StateInline, silent: bool) -> bool:
    start = state.pos
    token_count = len(state.tokens)
    matched = _parse_image(state, silent)
    if matched and not silent and len(state.tokens) > token_count:
        state.tokens[-1].meta["source_span"] = (start, state.pos)
    return matched


_MARKDOWN = MarkdownIt("commonmark", {"store_labels": True})
_MARKDOWN.inline.ruler.at("image", _image_with_source_span)
# Footnote definitions are the one GFM construct that would otherwise hide an
# image from us (see the module docstring's superset invariant): CommonMark
# eats ``[^1]: ![a](/x.png)`` as a link reference definition, but remark-gfm
# renders the image.  Enabling the plugin keeps the server's image set a
# superset of the client's.
_MARKDOWN.use(footnote_plugin)
# The plugin also brings inline footnotes (``^[text]``), which are not GFM: the
# web renderer shows the ``^[`` and ``]`` as text and renders what is between
# them in place, images included. Parsing them here would move those images
# into a footnote this module never walks, so the rule stays off. It is also
# the only way into a plugin bug: an inline footnote that mentions a defined
# footnote (``^[see [^1]]``) leaves that footnote's bookkeeping overwritten,
# and the next reference to it raises KeyError.
_MARKDOWN.disable("footnote_inline")


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    index = 0
    while index < len(text):
        if text[index] == "\r":
            index += 2 if text[index : index + 2] == "\r\n" else 1
            offsets.append(index)
        elif text[index] == "\n":
            index += 1
            offsets.append(index)
        else:
            index += 1
    offsets.append(len(text))
    return offsets


def _inline_source_map(
    text: str,
    content: str,
    line_map: list[int],
    offsets: list[int],
) -> list[int] | None:
    """Map block-normalized inline content positions to original offsets.

    Block parsing removes list/quote/heading markers before inline parsing.
    Each remaining content line is otherwise a literal substring of its
    source line, so align line-by-line and retain an offset for every content
    character. Returning ``None`` lets the caller take a conservative raw
    block fallback for an unexpected parser normalization.
    """

    raw_start = offsets[line_map[0]]
    raw_end = offsets[line_map[1]]
    raw = text[raw_start:raw_end]
    mapping: list[int] = []
    raw_cursor = 0
    for piece in content.splitlines(keepends=True):
        has_newline = piece.endswith("\n")
        body = piece[:-1] if has_newline else piece
        found = raw.find(body, raw_cursor)
        if found < 0:
            return None
        mapping.extend(raw_start + found + index for index in range(len(body)))
        raw_cursor = found + len(body)
        if has_newline:
            newline = next(
                (
                    index
                    for index in range(raw_cursor, len(raw))
                    if raw[index] in "\r\n"
                ),
                -1,
            )
            if newline == -1:
                return None
            mapping.append(raw_start + newline)
            raw_cursor = newline + (
                2 if raw[newline : newline + 2] == "\r\n" else 1
            )

    return mapping if len(mapping) == len(content) else None


def _image_from_token(token, start: int, end: int) -> MarkdownImage:
    return MarkdownImage(
        start=start,
        end=end,
        url=token.attrGet("src") or "",
        alt=token.content,
        title=token.attrGet("title"),
    )


def _raw_block_images(raw: str, raw_start: int, env: dict) -> Iterator[MarkdownImage]:
    """Conservative fallback when block content cannot be source-aligned."""

    tokens = []
    _MARKDOWN.inline.parse(raw, _MARKDOWN, env, tokens)
    for token in tokens:
        if token.type != "image" or "source_span" not in token.meta:
            continue
        start, end = token.meta["source_span"]
        yield _image_from_token(token, raw_start + start, raw_start + end)


# Every image, in this parser and in the web renderer alike, opens with these
# two characters side by side.
_IMAGE_OPENER = "!["


def iter_markdown_images(text: str | None) -> Iterator[MarkdownImage]:
    """Yield images the CommonMark renderer recognizes, in source order.

    Text that does not contain ``![`` is answered without parsing. That is an
    exact shortcut, not an approximation:

    * The only producer of an image token is the inline image rule, and it
      matches only at a ``!`` immediately followed by ``[``.
    * The inline rules never see those two characters adjacent unless the
      source has them adjacent. Block parsing hands the inline parser slices of
      source lines with their container markers (``>``, list bullets, heading
      hashes, indentation) removed from the front and the line breaks kept
      between them, and the only rewriting before that is of line endings and
      NULs, so nothing between a ``!`` and a ``[`` is ever deleted. Escapes and
      character references (``!\\[``, ``!&#91;``) produce literal text, not
      syntax.

    The same holds for the web renderer, whose image construct also starts at
    ``![``, so the shortcut cannot hide an image a client would draw.

    It matters because the parse is pure Python and costs far more than
    everything else done to a row on the way out (decrypting it included), and
    because every serialisation of a member, system, or journal entry comes
    through here to sign its image URLs. Most text has no image in it.
    ``tests/test_markdown_images_fast_path.py`` holds the shortcut to the
    parser's own answer.
    """

    if not text or _IMAGE_OPENER not in text:
        return
    yield from _parse_markdown_images(text)


def _parse_markdown_images(text: str) -> Iterator[MarkdownImage]:
    """The full parse behind `iter_markdown_images`, with no shortcut."""

    env: dict = {}
    block_tokens = _MARKDOWN.parse(text, env)
    offsets = _line_offsets(text)
    seen: set[tuple[int, int]] = set()
    for block_token in block_tokens:
        if block_token.type != "inline" or not block_token.map:
            continue
        mapping = _inline_source_map(
            text,
            block_token.content,
            block_token.map,
            offsets,
        )
        if mapping is None:
            raw_start = offsets[block_token.map[0]]
            raw_end = offsets[block_token.map[1]]
            images = _raw_block_images(text[raw_start:raw_end], raw_start, env)
        else:
            mapped_images = []
            for token in block_token.children or []:
                if token.type != "image" or "source_span" not in token.meta:
                    continue
                relative_start, relative_end = token.meta["source_span"]
                if relative_end <= relative_start:
                    continue
                mapped_images.append(
                    _image_from_token(
                        token,
                        mapping[relative_start],
                        mapping[relative_end - 1] + 1,
                    )
                )
            images = iter(mapped_images)

        for image in images:
            span = (image.start, image.end)
            if span not in seen:
                seen.add(span)
                yield image


def render_markdown_image(image: MarkdownImage, url: str) -> str:
    """Return equivalent inline Markdown with a replacement destination."""

    # ``alt`` is the parser's raw source slice, not rendered text. Keeping it
    # raw preserves escapes (notably ``\]``) and balanced nested brackets.
    title = ""
    if image.title:
        escaped = image.title.replace("\\", "\\\\").replace('"', '\\"')
        title = f' "{escaped}"'
    return f"![{image.alt}]({url}{title})"


def rewrite_markdown_images(
    text: str | None,
    replace: Callable[[MarkdownImage], str | None],
) -> str | None:
    """Apply source-preserving replacements to rendered image nodes.

    ``replace`` returns a full Markdown replacement, ``""`` to remove the
    node, or ``None`` to leave the original source untouched.
    """

    if text is None:
        return None
    edits = [
        (image.start, image.end, replacement)
        for image in iter_markdown_images(text)
        if (replacement := replace(image)) is not None
    ]
    for start, end, replacement in reversed(edits):
        text = text[:start] + replacement + text[end:]
    return text
