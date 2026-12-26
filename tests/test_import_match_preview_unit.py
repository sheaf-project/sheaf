"""Unit tests for the details a preview quotes about each member in a file.

No docker stack. `member_details` takes values straight out of an uploaded
file and hands back what a client will display, so the limits it applies
are what is pinned here: strings only, cut to display size, a colour that is
safe to put in a style, and a description that is a short plain-text excerpt.
"""

from __future__ import annotations

from sheaf.services.import_match_preview import member_details

_EMPTY = {
    "display_name": None,
    "pronouns": None,
    "color": None,
    "pluralkit_id": None,
    "description": None,
}


def test_nothing_in_nothing_out():
    assert member_details() == _EMPTY


def test_values_pass_through_trimmed():
    assert member_details(
        display_name="  Ashley ",
        pronouns=" they/them ",
        color="#AABBCC",
        pluralkit_id=" abcde ",
        description="A short bio.",
    ) == {
        "display_name": "Ashley",
        "pronouns": "they/them",
        "color": "#aabbcc",
        "pluralkit_id": "abcde",
        "description": "A short bio.",
    }


def test_anything_that_is_not_a_string_is_dropped():
    """A file can put any JSON value anywhere. None of these is text to show,
    and none may be stringified into the response."""
    for junk in (5, 1.5, True, ["a"], {"a": "b"}):
        assert member_details(
            display_name=junk,
            pronouns=junk,
            color=junk,
            pluralkit_id=junk,
            description=junk,
        ) == _EMPTY


def test_blank_strings_are_dropped():
    assert member_details(
        display_name="   ", pronouns="", pluralkit_id=" ", description=" \n\t "
    ) == _EMPTY


def test_only_a_plain_hex_colour_survives():
    """Clients put the colour in a style, so anything that is not exactly
    #rrggbb is refused rather than passed along."""
    assert member_details(color="#12ab9F")["color"] == "#12ab9f"
    for bad in (
        "red",
        "#fff",
        "#12345",
        "#1234567",
        "123456",
        "#12345g",
        "#123456; background: url(//evil.example)",
        " #123456",
        "rgb(1,2,3)",
    ):
        assert member_details(color=bad)["color"] is None, bad


def test_long_names_and_pronouns_are_cut_to_their_column_width():
    details = member_details(display_name="d" * 500, pronouns="p" * 500)
    assert details["display_name"] == "d" * 100
    assert details["pronouns"] == "p" * 100


def test_a_pluralkit_id_longer_than_one_can_be_is_not_shown_as_one():
    assert member_details(pluralkit_id="abcdefgh")["pluralkit_id"] == "abcdefgh"
    assert member_details(pluralkit_id="abcdefghi")["pluralkit_id"] is None
    assert (
        member_details(pluralkit_id="11111111-aaaa-4aaa-8aaa-000000000001")[
            "pluralkit_id"
        ]
        is None
    )


def test_the_description_is_a_short_excerpt_with_whitespace_collapsed():
    text = "First line.\n\n   Second   line.\t" + "word " * 200
    excerpt = member_details(description=text)["description"]
    assert excerpt.startswith("First line. Second line. word word")
    assert "\n" not in excerpt and "  " not in excerpt
    assert excerpt.endswith("…")
    assert len(excerpt) <= 241


def test_a_short_description_is_not_marked_as_cut():
    assert member_details(description="Just this.")["description"] == "Just this."


def test_markdown_in_a_description_stays_text():
    """Nothing is rendered or resolved: an image embed comes back as the
    characters it was written with, cut like any other text."""
    embed = "![x](/v1/files/avatars/someone-else/secret.png) **bold** <script>"
    assert member_details(description=embed)["description"] == embed


def test_a_huge_description_costs_no_more_than_a_small_one():
    """Only the start is looked at, so megabytes of text are not collapsed
    in full for the sake of a sentence."""
    excerpt = member_details(description="x" * 5_000_000)["description"]
    assert excerpt == "x" * 240 + "…"
