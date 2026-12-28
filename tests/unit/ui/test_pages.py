"""The screens, as strings (`VIZ-3`).

`docs/PLAN-VIZ-UI.md` §3 lists the screens. This is the first three of them —
Overview, Explorer, Column & Issue detail — and they are built the same way
the report is: `dqt._html` for markup, `dqt.viz` for charts, one renderer for
both delivery modes.

**The pages are pure functions.** They take the plain dicts `dqt.ui.api`
returns and give back a string. No request, no framework, no database, so
almost everything worth asserting about a screen can be asserted without
starting a server — which is what keeps a UI suite fast enough that people
run it.

Two properties matter more than the rest and each has its own class:

* **A degraded run cannot look healthy.** `docs/PLAN-VIZ-UI.md` §3: a dashboard
  that renders a failed run green is worse than no dashboard, and it is the
  same defect Phase 0 removed, wearing a nicer font.
* **The page works without colour and without JavaScript.** Plain
  server-rendered pages were chosen partly because they are keyboard
  accessible and back-button correct by construction; that stops being true
  the moment something on the page needs script to be usable.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from dqt.i18n import translate
from dqt.ui._script import SCREEN_SCRIPT, THEME_BOOTSTRAP
from dqt.ui.pages import (
    compare_form_page,
    compare_page,
    dossier_page,
    fleet_page,
    issues_grouped_page,
    issues_page,
    overview_page,
    run_page,
    search_page,
    wall_page,
)

#: A fixed "now" for wall tests: staleness is a property of the clock, so
#: the tests hand the clock instead of borrowing the wall clock's.
_NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)

_RUN: dict[str, Any] = {
    "run_id": "run-1",
    "connection_id": "warehouse",
    "started_at": "2026-09-05T09:00:00+00:00",
    "ended_at": "2026-09-05T09:01:00+00:00",
    "status": "success",
    "dqt_version": "0.1.0",
}

#: Hand-built. ``completeness`` scored 0.5; nothing measured the other five.
_SCORES: dict[str, float | None] = {
    "completeness": 0.5,
    "consistency": None,
    "referential_integrity": None,
    "timeliness": None,
    "uniqueness": None,
    "validity": None,
}

_SEVERITIES: dict[str, int] = {"error": 2, "warning": 1}
_DIMENSIONS: dict[str, int] = {"completeness": 2, "validity": 1}


def _run(**overrides: Any) -> dict[str, Any]:
    """Return the fixture run, optionally overridden.

    Args:
        **overrides: Fields to replace.

    Returns:
        A run dict as ``dqt.ui.api`` returns it.

    Example:
        failed = _run(status="failed")
    """
    return {**_RUN, **overrides}


def _overview(**overrides: Any) -> str:
    """Render the overview for the fixture run.

    Args:
        **overrides: Fields to replace on the run.

    Returns:
        The page HTML.

    Example:
        html = _overview(status="failed")
    """
    return overview_page(
        runs=[_run(**overrides)],
        run=_run(**overrides),
        dimension_scores=_SCORES,
        issues_by_severity=_SEVERITIES,
        issues_by_dimension=_DIMENSIONS,
    )


class TestADegradedRunCannotLookHealthy:
    """The failure that makes a dashboard worse than no dashboard."""

    def test_the_status_word_is_on_the_page(self) -> None:
        """Not a colour, not an icon alone -- the word the run itself used."""
        assert "failed" in _overview(status="failed")

    def test_a_failed_run_does_not_render_like_a_successful_one(self) -> None:
        """The floor. If one assertion in this file survives, it is this one."""
        assert _overview(status="failed") != _overview(status="success")

    def test_a_partial_run_is_distinct_from_a_failed_one(self) -> None:
        """ "Some of it worked" and "none of it did" lead to different actions."""
        assert _overview(status="partial") != _overview(status="failed")

    def test_the_status_is_near_the_top_rather_than_buried(self) -> None:
        """A badge below three tables is a badge nobody reads.

        Asserted as a position rather than only as presence, because "it is
        on the page somewhere" is exactly how a warning gets missed.
        """
        html = _overview(status="failed")

        assert html.index("failed") < html.index("Quality by dimension")


class TestTheOverviewAnswersItsQuestion:
    """One question per screen: how is this run, and where do I look first."""

    def test_every_dimension_has_a_card(self) -> None:
        """Six, including the five nothing measured.

        Showing only what was measured invites the reader to assume the rest
        was fine -- the same reasoning as the report's scorecards.

        Compared against the glossary rather than the raw key: `VIZ-4` gave
        English a row of its own, so ``referential_integrity`` renders as
        "referential integrity". Asserting the underscored key would be
        asserting that the page leaks an internal identifier.
        """
        html = _overview()

        for dimension in _SCORES:
            assert translate(dimension, "en") in html

    def test_an_unmeasured_dimension_says_so_and_draws_no_bar(self) -> None:
        """ "Not measured" and "perfect" are the two readings most easily confused."""
        html = _overview()

        assert "not measured" in html.lower()
        assert "dqt-unmeasured" in html

    def test_the_issue_counts_are_charted(self) -> None:
        """Two completeness and one validity, from the fixture literal."""
        html = _overview()

        assert "completeness 2" in html
        assert "validity 1" in html

    def test_the_overview_links_to_the_trends_screen(self) -> None:
        """The trends screen is one click from the hub, not only by typing its
        URL -- the overview is where a DBA starts, so the link belongs here."""
        assert "/ui/trends" in _overview()

    def test_the_overview_links_to_the_fleet_screen(self) -> None:
        """The fleet screen is one click from the hub, like trends."""
        assert "/ui/fleet" in _overview()

    def test_the_overview_links_to_the_wall(self) -> None:
        """The wallboard is one click from the hub, like trends and fleet."""
        assert "/ui/wall" in _overview()

    def test_the_overview_links_to_the_comparison(self) -> None:
        assert "/ui/compare" in _overview()

    def test_the_overview_draws_a_sparkline_where_history_exists(self) -> None:
        """The dimension cards show the trend, not only the current score:
        two or more runs make a direction, one does not."""
        html = overview_page(
            runs=[_RUN],
            run=_RUN,
            dimension_scores={"completeness": 0.9},
            issues_by_severity={},
            issues_by_dimension={},
            dimension_trends={
                "completeness": [
                    {"when": "2026-09-01", "score": 0.5},
                    {"when": "2026-09-02", "score": 0.9},
                ]
            },
        )

        assert 'class="dqt-spark"' in html

    def test_a_dimension_without_history_gets_no_sparkline(self) -> None:
        html = overview_page(
            runs=[_RUN],
            run=_RUN,
            dimension_scores={"completeness": 0.9},
            issues_by_severity={},
            issues_by_dimension={},
        )

        assert 'class="dqt-spark"' not in html

    def test_the_runs_table_marks_its_timestamps_as_time_elements(self) -> None:
        """Absolute ISO stays the no-JS truth; the <time> element is the
        hook the enhancement script upgrades to relative words -- the
        phone-at-2am reading."""
        html = _overview()

        assert "<time " in html
        assert 'class="utc-time"' in html

    def test_the_fleet_marks_its_last_run_timestamp(self) -> None:
        html = fleet_page(fleet=[_entry("conn-a")])

        assert 'class="utc-time"' in html

    def test_the_connection_is_named(self) -> None:
        """A DBA with several connections needs to know which one this is."""
        assert "warehouse" in _overview()

    def test_the_dqt_version_is_shown(self) -> None:
        """Scores are only comparable within a version line (`NEW-S`).

        Recording it and then not showing it would waste the column.
        """
        assert "0.1.0" in _overview()


class TestTheExplorerListsTables:
    """Screen 2: which table is worst, and when was it last looked at."""

    def test_each_table_is_listed_with_its_counts(self) -> None:
        """Numbers come from the caller, already aggregated by the database."""
        html = run_page(
            run=_run(),
            tables=[
                {"table_name": "orders", "schema_name": "main", "issue_count": 3},
                {"table_name": "customers", "schema_name": "main", "issue_count": 0},
            ],
            dimension_scores=_SCORES,
            issues_by_severity=_SEVERITIES,
        )

        assert "orders" in html
        assert "customers" in html
        assert ">3<" in html

    def test_a_run_with_no_tables_says_so(self) -> None:
        """An empty table body reads as a rendering failure."""
        html = run_page(
            run=_run(),
            tables=[],
            dimension_scores=_SCORES,
            issues_by_severity={},
        )

        assert "no tables" in html.lower()

    def test_the_run_page_lists_excluded_tables_with_reasons(self) -> None:
        """Tables the filters dropped are shown on the explorer, with why.

        A run that set ``exclude_tables`` should say what it skipped, the same
        way the HTML report does -- otherwise the explorer implies the profiled
        tables were the only ones there ever were.
        """
        html = run_page(
            run=_run(),
            tables=[{"table_name": "orders", "schema_name": "main", "issue_count": 0}],
            dimension_scores=_SCORES,
            issues_by_severity=_SEVERITIES,
            excluded_tables=[
                {
                    "schema_name": "main",
                    "table_name": "tmp_log",
                    "reason": "table 'tmp_log' matches exclude_tables",
                },
            ],
        )

        assert "Excluded tables" in html
        assert "tmp_log" in html

    def test_the_tables_section_is_collapsible_with_its_count(self) -> None:
        """Folding is native <details>, and the summary carries the count so
        a collapsed section still says how much it holds."""
        html = run_page(
            run=_run(),
            tables=[{"table_name": "orders", "schema_name": "main", "issue_count": 3}],
            dimension_scores=_SCORES,
            issues_by_severity=_SEVERITIES,
        )

        assert "<details" in html
        assert "Tables (1)" in html
        assert "orders" in html

    def test_excluded_tables_collapse_by_default(self) -> None:
        """Reference material starts folded; the count in the summary is the
        signal that something was excluded."""
        html = run_page(
            run=_run(),
            tables=[],
            dimension_scores=_SCORES,
            issues_by_severity={},
            excluded_tables=[
                {
                    "schema_name": "main",
                    "table_name": "tmp_log",
                    "reason": "table 'tmp_log' matches exclude_tables",
                },
            ],
        )

        assert "<details>" in html
        assert "Excluded tables (1)" in html


class TestTheFleetViewShowsEveryConnection:
    """The fleet screen: each connection's health at a glance."""

    def test_each_connection_is_listed_with_its_health(self) -> None:
        """Counts, the latest status, and a link through to the newest run."""
        html = fleet_page(
            fleet=[
                {
                    "connection_id": "pg-prod",
                    "run_count": 3,
                    "failed_count": 1,
                    "latest_run_id": "run-9",
                    "latest_status": "failed",
                    "latest_started_at": "2026-09-05T09:00:00+00:00",
                },
            ],
        )

        assert "pg-prod" in html
        assert ">3<" in html
        assert "failed" in html
        assert "run-9" in html

    def test_an_empty_fleet_says_so(self) -> None:
        """No runs recorded is an answer, not a blank page."""
        assert "no runs" in fleet_page(fleet=[]).lower()

    def test_a_tile_links_to_its_filtered_runs(self) -> None:
        """The fleet table is the fleet; the tile's runs link is the
        per-database overview, one click from the wall."""
        html = fleet_page(fleet=[_entry("conn-a")])

        assert 'href="/ui?connection=conn-a"' in html

    def test_the_fleet_table_shows_the_latest_score(self) -> None:
        """The score column: the newest run's rollup mean, a number a DBA
        can scan and the table script can sort."""
        html = fleet_page(fleet=[{**_entry("conn-a"), "latest_score": 0.87}])

        assert "0.87" in html
        assert translate("score", "en") in html

    def test_a_connection_without_rollups_shows_na(self) -> None:
        html = fleet_page(fleet=[{**_entry("conn-a"), "latest_score": None}])

        assert "n/a" in html


def _entry(
    connection_id: str,
    *,
    status: str = "success",
    started: str = "2026-12-28T10:00:00+00:00",
    run_id: str = "run-9",
) -> dict[str, Any]:
    """One fleet row as ``load_fleet_summary`` returns it.

    Args:
        connection_id: The connection's identity.
        status: The newest run's status.
        started: The newest run's start, ISO 8601.
        run_id: The newest run's identity.

    Returns:
        A fleet-summary row.

    Example:
        row = _entry("pg-prod", status="failed")
    """
    return {
        "connection_id": connection_id,
        "run_count": 3,
        "failed_count": 0,
        "latest_run_id": run_id,
        "latest_status": status,
        "latest_started_at": started,
    }


class TestTheWall:
    """The wallboard: every connection's state at a glance, needs first."""

    def test_each_connection_gets_a_tile_in_its_own_state(self) -> None:
        """Failed and stale are red, partial is yellow, fresh success is
        green -- and the attention-getting states come first."""
        html = wall_page(
            fleet=[
                _entry("fresh-ok"),
                _entry("broken", status="failed"),
                _entry("partial-one", status="partial"),
                _entry("stale-ok", started="2026-12-01T10:00:00+00:00"),
            ],
            now=_NOW,
            max_age_hours=26.0,
        )

        assert "fresh-ok" in html
        assert "broken" in html
        assert "partial-one" in html
        assert "stale-ok" in html
        assert html.count('class="tile err"') == 2
        assert html.count('class="tile warn"') == 1
        assert html.count('class="tile ok"') == 1
        # Every tile carries the per-database overview link, not only the
        # fleet table's.
        assert 'href="/ui?connection=fresh-ok"' in html
        # Needs first: both red tiles precede the yellow, which precedes green.
        assert html.index("broken") < html.index("partial-one") < html.index("fresh-ok")
        assert html.index("stale-ok") < html.index("partial-one")

    def test_a_stale_tile_says_so(self) -> None:
        """A green-looking status that is merely old is still an outage of
        the pipeline -- the tile must say why it is red."""
        html = wall_page(fleet=[_entry("stale-ok", started="2026-12-01T10:00:00+00:00")], now=_NOW)

        assert translate("stale", "en") in html

    def test_a_corrupt_timestamp_is_treated_as_needs_attention(self) -> None:
        """An age that cannot be computed cannot be vouched for: the tile is
        red, and says stale, rather than crashing the whole wall."""
        html = wall_page(fleet=[_entry("corrupt", started="last tuesday")], now=_NOW)

        assert 'class="tile err"' in html
        assert translate("stale", "en") in html

    def test_the_wall_auto_refreshes(self) -> None:
        """A wallboard on a screen updates itself; nobody stands there to
        press F5."""
        assert 'http-equiv="refresh"' in wall_page(fleet=[])

    def test_a_tile_links_through_to_the_latest_run(self) -> None:
        html = wall_page(fleet=[_entry("conn-a", run_id="run-42")], now=_NOW)

        assert 'href="/ui/runs/run-42"' in html

    def test_an_empty_fleet_says_so(self) -> None:
        assert "no runs" in wall_page(fleet=[]).lower()

    def test_the_wall_renders_in_persian(self) -> None:
        html = wall_page(fleet=[_entry("conn-a")], language="fa", now=_NOW)

        assert 'dir="rtl"' in html
        assert translate("wall", "fa") in html


class TestSearchAndSort:
    """Instant search rides with the table it filters; sorting is JS's, and
    the page is complete without it (PLAN-VIZ-UI §2.4)."""

    def test_the_issues_page_offers_a_search_box(self) -> None:
        html = issues_page(
            run=_run(),
            issues=[
                {
                    "severity": "error",
                    "dimension": "completeness",
                    "table_name": "t",
                    "column_name": "c",
                    "message": "m",
                }
            ],
            total=1,
        )

        assert 'class="table-search"' in html
        assert "Search" in html  # the placeholder, in the page's language

    def test_the_search_placeholder_is_translated(self) -> None:
        html = issues_page(
            run=_run(),
            issues=[
                {
                    "severity": "error",
                    "dimension": "completeness",
                    "table_name": "t",
                    "column_name": "c",
                    "message": "m",
                }
            ],
            total=1,
            language="fa",
        )

        assert translate("search", "fa") in html

    def test_an_empty_table_gets_no_search_box(self) -> None:
        """Nothing to search is not a search problem: the empty state says
        so, and a filter box over nothing would promise a feature."""
        html = issues_page(run=_run(), issues=[], total=0)

        assert 'class="table-search"' not in html

    def test_the_fleet_and_columns_pages_carry_search_too(self) -> None:
        fleet_html = fleet_page(fleet=[_entry("conn-a")])
        assert 'class="table-search"' in fleet_html

    def test_the_sort_and_search_controls_are_js_gated(self) -> None:
        """The cues only exist when JS can act on them: the search box is
        hidden, and the pointer cursor and sort marks live under html.js,
        the bootstrap's own stamp."""
        html = issues_page(
            run=_run(),
            issues=[
                {
                    "severity": "error",
                    "dimension": "completeness",
                    "table_name": "t",
                    "column_name": "c",
                    "message": "m",
                }
            ],
            total=1,
        )

        assert "html.js .table-search" in html
        assert 'th[aria-sort="ascending"]' in html

    def test_the_script_wires_sorting_and_search(self) -> None:
        assert "aria-sort" in SCREEN_SCRIPT
        assert "table-search" in SCREEN_SCRIPT

    def test_the_script_swaps_bodies_on_live_pages(self) -> None:
        """The overview and fleet re-fetch themselves; the swap keeps the
        scroll position and re-wires the search inputs."""
        assert "data-live" in SCREEN_SCRIPT
        assert "DOMParser" in SCREEN_SCRIPT
        assert "wireSearch" in SCREEN_SCRIPT

    def test_the_script_relaxes_timestamps_into_relative_words(self) -> None:
        """The upgrade needs its words in the page's own language; the small
        en/fa vocabulary ships inside the script, keyed off <html lang>."""
        assert "utc-time" in SCREEN_SCRIPT
        assert "همین حالا" in SCREEN_SCRIPT


class TestSearchAndDossierPages:
    """Search results link onward; the dossier answers in one page."""

    def test_an_empty_query_prompts_instead_of_showing_nothing(self) -> None:
        html = search_page(query="", results={})

        assert translate("search_prompt", "en") in html

    def test_no_matches_says_so(self) -> None:
        html = search_page(query="zzz", results={"tables": [], "rules": [], "runs": []})

        assert translate("no_matches", "en") in html

    def test_tables_rules_and_runs_link_onward(self) -> None:
        html = search_page(
            query="cust",
            results={
                "tables": [{"schema_name": "main", "table_name": "customers"}],
                "rules": [{"rule_name": "not_null_email"}],
                "runs": [
                    {
                        "run_id": "run-9",
                        "started_at": "2026-12-28T10:00:00+00:00",
                        "status": "success",
                    }
                ],
            },
        )

        assert 'href="/ui/tables/customers?schema=main"' in html
        assert 'href="/ui/rules/not_null_email"' in html
        assert 'href="/ui/runs/run-9"' in html

    def test_the_dossier_shows_history_columns_and_issues(self) -> None:
        html = dossier_page(
            table_name="orders",
            schema_name="main",
            dossier={
                "table_name": "orders",
                "schema_name": "main",
                "history": [
                    {
                        "run_id": "run-1",
                        "started_at": "2026-12-28T10:00:00+00:00",
                        "status": "success",
                    }
                ],
                "latest_run_id": "run-1",
                "columns": [
                    {
                        "column_name": "email",
                        "score": 0.9,
                        "null_count": 3,
                        "distinct_count": 7,
                        "table_name": "orders",
                        "schema_name": "main",
                    }
                ],
                "issues": [
                    {
                        "severity": "error",
                        "dimension": "completeness",
                        "column_name": "email",
                        "message": "null email",
                    }
                ],
            },
        )

        assert "main.orders" in html
        assert "run-1" in html
        assert "null email" in html

    def test_an_unprofiled_table_says_so(self) -> None:
        """The literal text, not ``translate`` against itself: a duplicated
        glossary key resolves both sides to the same wrong word and a
        tautological assertion would call that a pass."""
        html = dossier_page(
            table_name="ghosts",
            schema_name=None,
            dossier={
                "table_name": "ghosts",
                "schema_name": None,
                "history": [],
                "latest_run_id": None,
                "columns": [],
                "issues": [],
            },
        )

        assert "has not been profiled" in html


class TestTheGroupedIssuesView:
    """The dozen, not the four thousand: groups with counts and samples."""

    def test_groups_show_counts_samples_and_dossier_links(self) -> None:
        html = issues_grouped_page(
            run=_run(),
            groups=[
                {
                    "schema_name": "main",
                    "table_name": "orders",
                    "column_name": "email",
                    "dimension": "completeness",
                    "severity": "error",
                    "issue_count": 300,
                    "sample_message": "null email",
                },
            ],
            total=300,
        )

        assert "Grouped issues" in html
        assert "null email" in html
        assert ">300<" in html
        assert 'href="/ui/tables/orders?schema=main"' in html

    def test_the_grouped_page_links_back_to_the_full_list(self) -> None:
        html = issues_grouped_page(run=_run(), groups=[], total=0)

        assert 'href="/ui/runs/run-1/issues"' in html

    def test_the_issues_page_links_to_the_grouped_view(self) -> None:
        html = issues_page(
            run=_run(),
            issues=[
                {
                    "severity": "error",
                    "dimension": "completeness",
                    "table_name": "t",
                    "column_name": "c",
                    "message": "m",
                }
            ],
            total=1,
        )

        assert "/ui/runs/run-1/issues/grouped" in html


class TestTheComparisonView:
    """Two runs side by side: dimension deltas and issue diffs."""

    def test_the_form_preselects_the_two_newest_runs(self) -> None:
        html = compare_form_page(
            runs=[
                {"run_id": "r2", "started_at": "2026-12-02T10:00:00+00:00"},
                {"run_id": "r1", "started_at": "2026-12-01T10:00:00+00:00"},
                {"run_id": "r0", "started_at": "2026-11-01T10:00:00+00:00"},
            ]
        )

        # Two selects, one preselected each: r2 for A, r1 for B.
        assert html.count('selected="selected"') == 2
        assert 'value="r2"' in html
        assert 'value="r0"' in html

    def test_the_form_asks_for_two_runs_when_there_aren_two(self) -> None:
        html = compare_form_page(runs=[{"run_id": "r1"}])

        assert "At least two runs" in html

    def test_scores_show_signed_deltas_coloured_by_direction(self) -> None:
        html = compare_page(
            run_a={"run_id": "a"},
            run_b={"run_id": "b"},
            comparison={
                "dimensions": [
                    {"dimension": "completeness", "a": 0.9, "b": 0.95, "delta": 0.05},
                    {"dimension": "validity", "a": 0.8, "b": 0.7, "delta": -0.1},
                    {"dimension": "uniqueness", "a": None, "b": None, "delta": None},
                    {"dimension": "consistency", "a": 0.5, "b": 0.5, "delta": 0.0},
                ],
                "new_groups": [],
                "resolved_groups": [],
                "changed_groups": [],
            },
        )

        assert "+0.05" in html
        assert "-0.10" in html
        assert "badge ok" in html
        assert "badge err" in html
        assert "n/a" in html
        # Zero is neutral: no sign, no colour claim.
        assert "0.00" in html

    def test_new_resolved_and_changed_groups_render_their_sections(self) -> None:
        html = compare_page(
            run_a={"run_id": "a"},
            run_b={"run_id": "b"},
            comparison={
                "dimensions": [],
                "new_groups": [
                    {
                        "schema_name": None,
                        "table_name": "t",
                        "column_name": "e",
                        "dimension": "uniqueness",
                        "severity": "critical",
                        "issue_count": 3,
                        "sample_message": "dup",
                    }
                ],
                "resolved_groups": [
                    {
                        "schema_name": None,
                        "table_name": "t",
                        "column_name": "d",
                        "dimension": "validity",
                        "severity": "warning",
                        "issue_count": 1,
                        "sample_message": "old",
                    }
                ],
                "changed_groups": [
                    {
                        "dimension": "completeness",
                        "severity": "error",
                        "table_name": "t",
                        "column_name": "c",
                        "a_count": 1,
                        "b_count": 2,
                        "delta": 1,
                    }
                ],
            },
        )

        assert "New issues" in html
        assert "Resolved issues" in html
        assert "Changed issues" in html
        # A group that grew by one is a regression: signed, and red.
        assert "+1" in html
        assert "badge err" in html

    def test_empty_sections_say_so(self) -> None:
        html = compare_page(
            run_a={"run_id": "a"},
            run_b={"run_id": "b"},
            comparison={
                "dimensions": [],
                "new_groups": [],
                "resolved_groups": [],
                "changed_groups": [],
            },
        )

        assert "No new issues" in html
        assert "No resolved issues" in html
        assert "No changed issues" in html


class TestTheIssueListIsReadableAndBounded:
    """Screen 3: what is wrong, and enough context to act."""

    def _issues(self, count: int = 3) -> list[dict[str, Any]]:
        """Build *count* issue dicts.

        Args:
            count: How many to build.

        Returns:
            Issue dicts as ``dqt.ui.api`` returns them.

        Example:
            issues = self._issues(2)
        """
        return [
            {
                "issue_id": f"i-{index}",
                "severity": "error",
                "dimension": "completeness",
                "schema_name": "main",
                "table_name": "orders",
                "column_name": "email",
                "message": f"problem {index}",
                "rule_name": "not-null-email",
            }
            for index in range(count)
        ]

    def test_every_issue_is_shown_with_its_message(self) -> None:
        """The message is the part a DBA acts on."""
        html = issues_page(run=_run(), issues=self._issues(2), total=2)

        assert "problem 0" in html
        assert "problem 1" in html

    def test_severity_is_carried_by_a_word_and_a_shape(self) -> None:
        """Colour alone is unreadable to roughly 8% of men."""
        html = issues_page(run=_run(), issues=self._issues(1), total=1)

        assert "error" in html
        assert "dqt-severity" in html

    def test_a_truncated_list_says_how_many_there_were(self) -> None:
        """Showing 50 of 4000 without saying so is a lie by omission.

        The list has to be bounded -- the size of a page must not depend on
        how bad the data is -- so the only honest option is to say what the
        bound hid.
        """
        html = issues_page(run=_run(), issues=self._issues(50), total=4000)

        assert "4000" in html

    def test_a_clean_run_says_there_is_nothing_wrong(self) -> None:
        """A blank table is ambiguous between clean and broken."""
        html = issues_page(run=_run(), issues=[], total=0)

        assert "no issues" in html.lower()


class TestEveryPageIsNavigableAndSafe:
    """Shared layout properties, asserted once per page."""

    def _pages(self) -> list[str]:
        """Render one of each page.

        Returns:
            The three pages' HTML.

        Example:
            for html in self._pages(): ...
        """
        return [
            _overview(),
            run_page(run=_run(), tables=[], dimension_scores=_SCORES, issues_by_severity={}),
            issues_page(run=_run(), issues=[], total=0),
        ]

    def test_every_page_is_a_complete_document(self) -> None:
        """A fragment served as a page renders in quirks mode."""
        for html in self._pages():
            assert html.startswith("<!DOCTYPE html>")
            assert 'charset="UTF-8"' in html

    def test_every_page_carries_breadcrumbs_back_to_the_overview(self) -> None:
        """No dead ends: every view links onward and back."""
        for html in self._pages()[1:]:
            assert 'href="/ui"' in html

    def test_javascript_is_not_required(self) -> None:
        """`docs/PLAN-VIZ-UI.md` §2.4: JS is not required, not absent.

        The two enhancement scripts (theme bootstrap, control wiring) may
        ship -- they are trusted constants, stripped here -- but nothing
        else may: no ad-hoc script, no inline event handler. A page whose
        function lives in script is a page that breaks for every reader
        whose browser says no, and the rule exists for exactly those
        readers: content, navigation and ordering all work without it.
        """
        for html in self._pages():
            stripped = html.replace(THEME_BOOTSTRAP, "").replace(SCREEN_SCRIPT, "")
            assert "<script" not in stripped.lower()
            for handler in ("onclick", "onload", "onerror", "onmouseover"):
                assert handler not in stripped.lower(), handler

    def test_user_data_cannot_become_markup(self) -> None:
        """Connection ids, table names and messages all come from outside."""
        html = issues_page(run=_run(connection_id="<script>alert(1)</script>"), issues=[], total=0)

        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html


class TestTheFirstUseAndTheUnexpected:
    """Two states a screen has to handle without looking broken."""

    def test_an_empty_store_says_there_are_no_runs_yet(self) -> None:
        """The first thing a new user sees, and the easiest to get wrong.

        A dashboard with empty charts and blank tables reads as a failure.
        Saying "no runs recorded yet" says the tool is fine and there is
        simply nothing to show.
        """
        html = overview_page(
            runs=[],
            run=None,
            dimension_scores={},
            issues_by_severity={},
            issues_by_dimension={},
        )

        assert "no runs" in html.lower()
        assert "<!DOCTYPE html>" in html

    def test_an_unfamiliar_severity_still_renders(self) -> None:
        """A page is drawn after the fact, so it cannot refuse to draw.

        ``dqt.viz.severity_indicator`` raises on an unknown severity, which
        is right for a caller building a chart. A screen has to degrade
        instead: losing the whole page because one row carried an unexpected
        word would be a far worse outcome than losing the icon.
        """
        issue = {
            "severity": "catastrophic",
            "dimension": "validity",
            "table_name": "orders",
            "column_name": "email",
            "message": "m",
        }

        html = issues_page(run=_run(), issues=[issue], total=1)

        assert "catastrophic" in html
