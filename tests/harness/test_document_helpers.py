"""harness/tools/documents.py shared line-document helpers (C6)."""

from __future__ import annotations

from gotham.harness.tools.documents import (
    build_word_index,
    group_blocks,
    read_line_range,
    search_lines,
)

LINES = ["alpha beta", "gamma", "beta delta", "", "omega beta"]


def test_word_index_keeps_words_of_four_letters_or_more():
    idx = build_word_index(["Beta beta xyz", "gamma"])
    assert idx == {"beta": [0, 0], "gamma": [1]}


def test_group_blocks_joins_matches_within_twice_the_context():
    assert group_blocks([1, 3, 9], 1) == [[1, 3], [9]]
    assert group_blocks([1, 3, 9], 0) == [[1], [3], [9]]
    assert group_blocks([4], 2) == [[4]]


def _invalid(total: int) -> str:
    return f"bad range, {total} lines"


def test_read_line_range():
    assert read_line_range(LINES, 2, 3, width=3, invalid=_invalid) == (
        "Lines 2-3 of 5:\n    2: gam\n    3: bet"
    )
    assert (
        read_line_range(LINES, 0, 2, width=3, invalid=_invalid) == "bad range, 5 lines"
    )
    assert (
        read_line_range(LINES, 3, 2, width=3, invalid=_invalid) == "bad range, 5 lines"
    )
    assert (
        read_line_range(LINES, 4, 6, width=3, invalid=_invalid) == "bad range, 5 lines"
    )


def test_search_lines_marks_matches_with_context_and_tags():
    out = search_lines(
        LINES,
        build_word_index(LINES),
        "beta",
        0,
        width=20,
        block_tag=lambda first: "EX" if first == 4 else "",
    )
    assert out == "\n".join(
        [
            "── lines 1-1 ──",
            ">>>     1: alpha beta",
            "── lines 3-3 ──",
            ">>>     3: beta delta",
            "── lines 5-5 (EX) ──",
            ">>>     5: omega beta",
        ]
    )


def test_search_lines_limits_blocks_and_reports_misses():
    many = [f"word{i} line" for i in range(5)]
    idx = build_word_index(many)
    out = search_lines(many, idx, "line", 0, width=10, max_blocks=2)
    assert out.splitlines()[-1] == "... (3 more blocks)"
    assert (
        search_lines(many, idx, "zzzz", 1, width=10)
        == "No lines found matching 'zzzz'."
    )
    assert (
        search_lines(many, idx, "  ", 1, width=10)
        == "Empty query — provide a search term."
    )
