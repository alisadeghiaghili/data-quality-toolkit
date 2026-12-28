"""Tests for the escape-by-default HTML builder, ``dqt._html``.

The builder is small enough to read in one sitting and load-bearing enough
to deserve its own file: every screen and every report section is markup
made here, and the one rule that matters -- escape unless the caller says
``Raw`` -- is what keeps user data from becoming pages.
"""

from __future__ import annotations

from dqt._html import Raw, collapsible, element


class TestCollapsible:
    """Native <details>: collapsible without a line of JavaScript."""

    def test_it_opens_by_default(self) -> None:
        html = collapsible("Tables (2)", element("p", "rows"))

        assert html.startswith("<details")
        assert 'open="open"' in html
        assert "<summary>Tables (2)</summary>" in html
        assert "<p>rows</p>" in html

    def test_it_can_start_closed(self) -> None:
        html = collapsible("Excluded tables (1)", element("p", "rows"), open=False)

        assert html.startswith("<details>")
        assert "open" not in html

    def test_the_summary_is_escaped_like_any_other_child(self) -> None:
        """A summary built from user data must not become markup."""
        html = collapsible(element("a", "<script>"), element("p", "x"))

        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_it_composes_with_raw_content(self) -> None:
        """Report and screen sections pass pre-rendered markup through."""
        html = collapsible("Section", Raw("<table><tr><td>x</td></tr></table>"))

        assert "<table>" in html
