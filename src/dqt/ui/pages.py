"""The DBA-facing screens, rendered server-side (`VIZ-3`).

`docs/PLAN-VIZ-UI.md` §3 lists the screens; this module is the first three.
They are built the same way the HTML report is — :mod:`dqt._html` for markup,
:mod:`dqt.viz` for charts — which is the plan's central idea: one renderer,
two delivery modes, so a severity colour or a score badge is decided in one
place.

**Every function here is pure.** It takes the plain dicts :mod:`dqt.ui.api`
returns and gives back a string. No request, no framework, no database — so
almost everything worth asserting about a screen can be asserted without
starting a server.

No JavaScript, deliberately. `docs/PLAN-VIZ-UI.md` §2.1 chose plain
server-rendered pages partly because they are keyboard accessible and
back-button correct *by construction*, and that stops being true the moment
something on the page needs script to be usable.

Example:
    from dqt.ui.pages import overview_page

    html = overview_page(
        runs=runs, run=runs[0], dimension_scores=scores,
        issues_by_severity=severities, issues_by_dimension=dimensions,
    )
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from dqt._html import Raw, collapsible, document, element, table
from dqt._theme import STYLESHEET
from dqt.common.models import get_args_of_dq_dimension
from dqt.fonts import embedded_font_face
from dqt.i18n import Language, ltr_span, translate
from dqt.ui._script import SCREEN_SCRIPT, THEME_BOOTSTRAP
from dqt.ui.health import age_hours, parse_started_at
from dqt.viz import (
    Chart,
    bar_chart,
    score_bar,
    scorecard,
    severity_indicator,
    sparkline,
    trend_line,
)

__all__ = [
    "fleet_page",
    "issues_page",
    "overview_page",
    "rule_history_page",
    "rules_page",
    "run_page",
    "trends_page",
    "wall_page",
]

#: How many issues a page shows. The size of a response must not depend on
#: how bad the data is -- the rule DQIssue evidence already follows.
ISSUE_PAGE_SIZE = 50

#: Keys the glossary can translate when they appear as chart labels.
#:
#: Severities and dimensions are vocabulary; a table name is not, and passing
#: one to the glossary would raise on data rather than on a programming
#: mistake.
TRANSLATABLE = frozenset(
    {
        "completeness",
        "validity",
        "uniqueness",
        "consistency",
        "referential_integrity",
        "timeliness",
        "info",
        "warning",
        "error",
        "critical",
    }
)

#: How each run status is rendered. The word is the part that always works.
_STATUS_CLASSES = {"success": "ok", "partial": "warn", "failed": "err"}


def _status_badge(status: str, language: Language) -> Raw:
    """Render a run status as a labelled badge.

    Args:
        status: The run's status. An unrecognised one renders as an error
            rather than being styled as healthy.

    Returns:
        The badge markup.

    Example:
        assert "failed" in _status_badge("failed")
    """
    label = translate(status, language) if status in _STATUS_CLASSES else status
    return element("span", label, attrs={"class": f"badge {_STATUS_CLASSES.get(status, 'err')}"})


def _chart_block(chart: Chart) -> Raw:
    """Place a chart beside the words that say the same thing.

    The equivalent is shown rather than hidden: a sighted reader gets the
    numbers without hovering, and nothing is maintained twice.

    Args:
        chart: The chart to place.

    Returns:
        The figure markup.

    Example:
        block = _chart_block(bar_chart([("a", 1)], title="t"))
    """
    return element(
        "figure",
        Raw(chart.svg),
        element("figcaption", chart.text, attrs={"class": "dqt-chart-text"}),
        attrs={"class": "dqt-figure"},
    )


def _run_header(run: Mapping[str, Any], language: Language) -> Raw:
    """Render the run's identity and status, above everything else.

    Position is part of the contract. A status badge below three tables is a
    badge nobody reads, and `docs/PLAN-VIZ-UI.md` §3 asks for a degraded run
    to be impossible to mistake for a healthy one.

    Args:
        run: A run dict from :mod:`dqt.ui.api`.

    Returns:
        The header markup.

    Example:
        header = _run_header(run)
    """
    version = run.get("dqt_version") or "unknown"
    return element(
        "div",
        element(
            "h1",
            f"{translate('run', language)} ",
            element("code", Raw(ltr_span(run["run_id"]))),
        ),
        element(
            "p",
            _status_badge(str(run.get("status", "")), language),
            Raw(" &middot; "),
            f"{translate('connection', language)} ",
            Raw(ltr_span(run.get("connection_id", ""))),
            Raw(" &middot; "),
            f"{translate('started', language)} ",
            _utc_time(run.get("started_at")),
            Raw(" &middot; DQT "),
            Raw(ltr_span(version)),
            attrs={"class": "meta"},
        ),
    )


def _dimension_cards(
    scores: Mapping[str, float | None],
    language: Language,
    trends: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> Raw:
    """Render one scorecard per dimension, measured or not.

    Every dimension in the vocabulary appears, including the ones nothing
    measured. Showing only what was measured invites a reader to assume the
    rest was fine.

    A dimension with history -- two or more runs, because one reading is not
    a direction -- gets a sparkline under its scorecard: the number answers
    "how are we", the line answers "which way are we going".

    Args:
        scores: Score per dimension; a missing or None entry means nothing
            measured it.
        trends: Per-dimension score history, oldest first, from
            ``get_dimension_score_history``; absent means no sparklines.

    Returns:
        The section markup.

    Example:
        cards = _dimension_cards({"completeness": 0.5})
    """
    history = trends or {}
    cards: list[object] = []
    for dimension in sorted(get_args_of_dq_dimension()):
        block: object = _chart_block(
            scorecard(translate(dimension, language), score=scores.get(dimension))
        )
        series = history.get(dimension, [])
        if len(series) >= 2:
            points = [(str(point.get("when", ""))[:10], float(point["score"])) for point in series]
            block = element(
                "div",
                block,
                _chart_block(sparkline(points, title=translate(dimension, language))),
            )
        cards.append(block)
    return element(
        "section",
        element("h2", translate("quality_by_dimension", language)),
        element("div", *cards, attrs={"class": "dqt-cards"}),
    )


def _counts_chart(counts: Mapping[str, int], *, title: str, language: Language) -> Raw:
    """Chart a mapping of counts.

    Args:
        counts: Label to count.
        title: Heading for the chart.

    Returns:
        The section markup.

    Example:
        section = _counts_chart({"error": 2}, title="Issues by severity")
    """
    chart = bar_chart(
        [
            (translate(label, language) if label in TRANSLATABLE else label, float(count))
            for label, count in sorted(counts.items())
        ],
        title=title,
    )
    return element("section", element("h2", title), _chart_block(chart))


def _breadcrumbs(*trail: tuple[str, str | None]) -> Raw:
    """Render a breadcrumb trail.

    No dead ends: every view links onward and back.

    Args:
        *trail: ``(label, href)`` pairs. A None href renders as plain text,
            which is what the current page should be.

    Returns:
        The navigation markup.

    Example:
        nav = _breadcrumbs(("Overview", "/ui"), ("Run", None))
    """
    parts: list[object] = []
    for index, (label, href) in enumerate(trail):
        if index:
            parts.append(Raw(" / "))
        parts.append(element("a", label, attrs={"href": href}) if href else label)
    return element("nav", *parts)


def _page(title: str, language: Language, *sections: object, head_extra: str = "") -> str:
    """Wrap sections in a complete, self-contained document.

    Args:
        title: Document title.
        *sections: Body content.
        head_extra: Trusted head markup, inserted verbatim (see
            :func:`dqt._html.document`).

    Returns:
        The page HTML.

    Example:
        html = _page("Overview", element("h1", "hi"))
    """
    # The font is prepended rather than appended so a reader's own stylesheet
    # overrides can still win, and so an English page pays nothing for it.
    # The theme bootstrap rides in the head before first paint, and the
    # enhancement script at the end of the body: JS is not required (PLAN-
    # VIZ-UI 2.4) -- both pieces only ever add to what works without them.
    return document(
        title=f"DQT - {title}",
        body=element("div", *sections, Raw(SCREEN_SCRIPT)),
        css=embedded_font_face(language) + STYLESHEET,
        language=language,
        head_extra=THEME_BOOTSTRAP + head_extra,
    )


def overview_page(
    *,
    runs: Sequence[Mapping[str, Any]],
    run: Mapping[str, Any] | None,
    dimension_scores: Mapping[str, float | None],
    issues_by_severity: Mapping[str, int],
    issues_by_dimension: Mapping[str, int],
    dimension_trends: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    language: Language = "en",
) -> str:
    """Render the overview: how is this run, and where do I look first.

    Args:
        runs: Recent runs, newest first.
        run: The run being summarised, or None when there are none.
        dimension_scores: Score per dimension; absent means not measured.
        issues_by_severity: Issue counts by severity.
        issues_by_dimension: Issue counts by dimension.
        dimension_trends: Per-dimension score history, oldest first, from
            ``get_dimension_score_history``; absent means no sparklines.
        language: Which language to render in. Persian lays the page out
            right-to-left, but identifiers and numbers keep their own
            direction -- a reordered table name is wrong while still looking
            like data.

    Returns:
        The page HTML.

    Example:
        html = overview_page(
            runs=[], run=None, dimension_scores={},
            issues_by_severity={}, issues_by_dimension={},
        )
    """
    if run is None:
        return _page(
            translate("overview", language),
            language,
            _breadcrumbs((translate("overview", language), None)),
            element("h1", "DQT"),
            element("p", translate("no_runs", language), attrs={"class": "empty"}),
        )

    recent = table(
        [
            translate("run", language),
            translate("status", language),
            translate("started", language),
            translate("connection", language),
        ],
        [
            [
                element(
                    "a",
                    Raw(ltr_span(entry["run_id"])),
                    attrs={"href": f"/ui/runs/{entry['run_id']}"},
                ),
                _status_badge(str(entry.get("status", "")), language),
                _utc_time(entry.get("started_at", "")),
                Raw(ltr_span(entry.get("connection_id", ""))),
            ]
            for entry in runs
        ],
    )

    return _page(
        translate("overview", language),
        language,
        _breadcrumbs((translate("overview", language), None)),
        _run_header(run, language),
        element(
            "nav",
            element("a", translate("trends", language), attrs={"href": "/ui/trends"}),
            " · ",
            element("a", translate("fleet", language), attrs={"href": "/ui/fleet"}),
            " · ",
            element("a", translate("wall", language), attrs={"href": "/ui/wall"}),
            " · ",
            element(
                "a",
                translate("compare_runs", language),
                attrs={"href": "/ui/compare"},
            ),
        ),
        _dimension_cards(dimension_scores, language, dimension_trends),
        _counts_chart(
            issues_by_dimension,
            title=translate("issues_by_dimension", language),
            language=language,
        ),
        _counts_chart(
            issues_by_severity,
            title=translate("issues_by_severity", language),
            language=language,
        ),
        element("h2", translate("recent_runs", language)),
        recent,
    )


def run_page(
    *,
    run: Mapping[str, Any],
    tables: Sequence[Mapping[str, Any]],
    dimension_scores: Mapping[str, float | None],
    issues_by_severity: Mapping[str, int],
    score_changes: Sequence[Mapping[str, object]] = (),
    excluded_tables: Sequence[Mapping[str, Any]] = (),
    language: Language = "en",
) -> str:
    """Render the explorer: which table is worst.

    Args:
        run: The run being explored.
        tables: Table summaries, each with at least ``table_name``.
        score_changes: Dimension scores that fell since the previous run,
            worst first. Empty when there was no previous run, which renders
            no section at all rather than an empty one.
        excluded_tables: Tables the include/exclude filters dropped, each with
            the reason.  Empty -- the common case -- renders no section.
        dimension_scores: Score per dimension; absent means not measured.
        issues_by_severity: Issue counts by severity.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = run_page(
            run=run, tables=[], dimension_scores={}, issues_by_severity={}
        )
    """
    rows: list[list[object]] = [
        [
            Raw(ltr_span(entry.get("schema_name") or "")),
            element(
                "a",
                Raw(ltr_span(entry.get("table_name") or "")),
                attrs={"href": _table_href(entry.get("schema_name"), entry.get("table_name"))},
            ),
            entry.get("issue_count", 0),
        ]
        for entry in tables
    ]
    body = (
        table(
            [
                translate("schema", language),
                translate("table", language),
                translate("issues", language),
            ],
            rows,
        )
        if rows
        else element("p", translate("no_tables", language), attrs={"class": "empty"})
    )
    # The table list folds: it is the explorer's reference material, and on
    # a wide schema it is the longest block on the page. The summary carries
    # the count, so a collapsed section still says how much it holds.
    tables_block: object = (
        collapsible(f"{translate('tables', language)} ({len(rows)})", body)
        if rows
        else element("div", element("h2", translate("tables", language)), body)
    )
    heading = f"{translate('run', language)} {run['run_id']}"

    return _page(
        heading,
        language,
        _breadcrumbs((translate("overview", language), "/ui"), (heading, None)),
        _run_header(run, language),
        _dimension_cards(dimension_scores, language),
        # Above the tables deliberately: "what got worse since last night" is
        # the first question a DBA opens this screen with, and burying it
        # under a table listing answers it last.
        score_changes_section(score_changes, language),
        _counts_chart(
            issues_by_severity,
            title=translate("issues_by_severity", language),
            language=language,
        ),
        element(
            "p",
            element(
                "a",
                "Columns",
                attrs={"href": f"/ui/runs/{run['run_id']}/columns"},
            ),
            attrs={"class": "meta"},
        ),
        tables_block,
        (
            collapsible(
                f"{translate('excluded_tables', language)} ({len(excluded_tables)})",
                _excluded_tables_section(excluded_tables, language),
                open=False,
            )
            if excluded_tables
            else Raw("")
        ),
        element(
            "p",
            element(
                "a",
                translate("view_issues", language),
                attrs={"href": f"/ui/runs/{run['run_id']}/issues"},
            ),
        ),
    )


def _searchable_table(
    headers: Sequence[str], rows: Sequence[Sequence[object]], language: Language
) -> Raw:
    """A table with its search input, wrapped together.

    The input is server-rendered -- so its placeholder is translated like
    everything else -- and hidden until the bootstrap script ran: without
    JS the table is simply the table it always was. The script wires the
    input to the table in the same block; filtering hides rows and never
    reorders or re-renders, which is why the page stays back-button
    correct. Sorting, by contrast, needs no markup at all: the script
    enhances every table's headers.

    Args:
        headers: Column headings, escaped.
        rows: Row values, each escaped unless wrapped in :class:`Raw`.
        language: Which language to render in.

    Returns:
        The block markup: input, then table.

    Example:
        block = _searchable_table(["a"], [["1"]], "en")
    """
    return element(
        "div",
        element(
            "input",
            attrs={
                "type": "search",
                "class": "table-search",
                "placeholder": translate("search", language),
                "aria-label": translate("search", language),
            },
        ),
        table(headers, rows),
        attrs={"class": "table-block"},
    )


def _utc_time(value: object) -> Raw:
    """A timestamp as a ``<time>`` element: ISO text now, relative words later.

    The server renders the absolute instant -- the truth with scripting off,
    and what a copy-paste or a search should carry. The enhancement script
    upgrades the text in place to "2 h ago" (in the page's language) and
    moves the absolute plus the reader's local time into the title, which is
    the phone-at-2am reading. The ``datetime`` attribute keeps the
    machine-readable instant for the upgrade to parse; an empty value simply
    renders an empty element the upgrade skips.

    Args:
        value: The stored timestamp, as the API returns it.

    Returns:
        The time element.

    Example:
        cell = _utc_time("2026-12-28T10:00:00+00:00")
    """
    text = str(value or "")
    return element(
        "time",
        Raw(ltr_span(text)),
        attrs={"class": "utc-time", "datetime": text},
    )


def _fleet_score_cell(entry: Mapping[str, Any]) -> Raw:
    """The fleet's score cell: the newest run's rollup mean, or n/a.

    A number, not a bar: this column is for scanning down many connections,
    and ``0.87`` reads faster than a rectangle at that density -- plus the
    table's sort script needs text it can parse.

    Args:
        entry: One fleet row, from ``get_fleet_summary``.

    Returns:
        The cell markup.

    Example:
        cell = _fleet_score_cell({"latest_score": 0.87})
    """
    score = entry.get("latest_score")
    if not isinstance(score, int | float):
        return Raw("n/a")
    return Raw(ltr_span(f"{float(score):.2f}"))


def fleet_page(*, fleet: Sequence[Mapping[str, Any]], language: Language = "en") -> str:
    """Render the fleet view: every connection's health at a glance.

    A DBA watching many databases needs one screen that answers "which
    connections exist and is each one healthy", instead of opening runs one by
    one.  Each row is a connection: how many runs it has, how many failed, the
    newest run's status, and a link through to that run.  A store with no runs
    yet renders the empty state rather than a blank table.

    Args:
        fleet: One row per connection, from ``get_fleet_summary``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = fleet_page(fleet=[])
    """
    rows: list[list[object]] = [
        [
            element(
                "a",
                Raw(ltr_span(str(entry.get("connection_id") or ""))),
                attrs={"href": f"/ui?connection={entry.get('connection_id')}"},
            ),
            entry.get("run_count", 0),
            entry.get("failed_count", 0),
            _status_badge(str(entry.get("latest_status", "")), language),
            _fleet_score_cell(entry),
            element(
                "a",
                _utc_time(entry.get("latest_started_at")),
                attrs={"href": f"/ui/runs/{entry.get('latest_run_id')}"},
            ),
        ]
        for entry in fleet
    ]
    body = (
        _searchable_table(
            [
                translate("connection", language),
                translate("runs", language),
                translate("failed_label", language),
                translate("status", language),
                translate("score", language),
                translate("last_run", language),
            ],
            rows,
            language,
        )
        if rows
        else element("p", translate("no_runs", language), attrs={"class": "empty"})
    )
    return _page(
        translate("fleet", language),
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("fleet", language), None),
        ),
        body,
    )


def wall_page(
    *,
    fleet: Sequence[Mapping[str, Any]],
    language: Language = "en",
    now: datetime | None = None,
    max_age_hours: float = 26.0,
) -> str:
    """Render the wallboard: every connection's state at a glance, needs first.

    The fleet table answers "which connections exist and are they healthy";
    the wall answers the wallboard question -- "what needs attention right
    now", big enough to read from across a room. Each connection is a tile:
    red when its newest run failed, or is too old to trust -- a pipeline that
    stopped running is an outage even when its last word was "success" --
    yellow when the newest run was partial, green otherwise. Tiles needing
    attention sort first; within a state, the oldest run leads, and an age
    that cannot be parsed sorts as the oldest there is, because nothing
    vouches for it.

    The page refreshes itself every 60 seconds -- a wall on a screen is not
    stood in front of by anyone pressing F5.

    Args:
        fleet: One row per connection, from ``get_fleet_summary``.
        language: Which language to render in.
        now: Reference instant for ages; None means the current time.
            Injectable so tests judge staleness deterministically.
        max_age_hours: How old the newest run may be before the tile is red.

    Returns:
        The page HTML.

    Example:
        html = wall_page(fleet=[])
    """
    reference = datetime.now(UTC) if now is None else now
    tiles: list[tuple[int, float | None, Raw]] = []
    for entry in fleet:
        connection_id = str(entry.get("connection_id") or "")
        latest_status = str(entry.get("latest_status") or "")
        started_raw = str(entry.get("latest_started_at") or "")
        age: float | None
        try:
            age = age_hours(parse_started_at(started_raw), reference)
        except ValueError:
            age = None
        stale = age is None or age > max_age_hours
        if stale or latest_status not in _STATUS_CLASSES or latest_status == "failed":
            rank, css = 0, "err"
        elif latest_status == "partial":
            rank, css = 1, "warn"
        else:
            rank, css = 2, "ok"
        children: list[object] = [
            element("div", Raw(ltr_span(connection_id)), attrs={"class": "wall-name"}),
            element(
                "div",
                _status_badge(latest_status, language),
                attrs={"class": "wall-status"},
            ),
        ]
        if stale:
            children.append(
                element("div", translate("stale", language), attrs={"class": "wall-stale"})
            )
        if age is not None:
            children.append(
                element(
                    "div",
                    f"{translate('last_run', language)}: {age:.1f}h",
                    attrs={"class": "wall-age"},
                )
            )
        children.append(
            element(
                "a",
                translate("runs", language),
                attrs={
                    "href": f"/ui?connection={entry.get('connection_id')}",
                    "class": "wall-link",
                },
            )
        )
        children.append(
            element(
                "a",
                Raw(ltr_span(str(entry.get("latest_run_id") or ""))),
                attrs={"href": f"/ui/runs/{entry.get('latest_run_id')}", "class": "wall-link"},
            )
        )
        tiles.append((rank, age, element("div", *children, attrs={"class": f"tile {css}"})))
    # Oldest first within a state: an unparseable age sorts as the oldest
    # there is, so a tile nobody can vouch for leads the wall.
    tiles.sort(key=lambda tile: (tile[0], -(float("inf") if tile[1] is None else tile[1])))
    body = (
        element("div", *(tile[2] for tile in tiles), attrs={"class": "wall"})
        if tiles
        else element("p", translate("no_runs", language), attrs={"class": "empty"})
    )
    return _page(
        translate("wall", language),
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("wall", language), None),
        ),
        body,
        head_extra='<meta http-equiv="refresh" content="60">\n',
    )


def _table_href(schema_name: object, table_name: object) -> str:
    """The dossier URL for a table, with the schema when known.

    Two schemas may hold the same table name, so the dossier carries the
    schema when there is one; without it the URL is the bare table name.

    Args:
        schema_name: The table's schema, or None/empty.
        table_name: The table's name.

    Returns:
        The href for the dossier screen.

    Example:
        assert _table_href("main", "orders") == "/ui/tables/orders?schema=main"
    """
    table = str(table_name or "")
    schema = str(schema_name or "")
    return f"/ui/tables/{table}?schema={schema}" if schema else f"/ui/tables/{table}"


def search_page(
    *,
    query: str,
    results: Mapping[str, Sequence[Mapping[str, Any]]],
    language: Language = "en",
) -> str:
    """Render search results: tables, rules and runs whose names match.

    The search answers "what does DQT know about X" by listing the three
    kinds of thing it knows about, each linking onward -- a table to its
    dossier, a rule to its history, a run to its explorer. An empty query
    prompts instead of showing nothing; a query with no matches says so
    rather than rendering three empty tables.

    Args:
        query: The query the user typed; empty renders the prompt state.
        results: Categories from ``search_entities``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = search_page(query="", results={})
    """
    query = query.strip()
    sections: list[object] = []
    if not query:
        sections.append(
            element("p", translate("search_prompt", language), attrs={"class": "empty"})
        )
    else:
        total = sum(len(rows) for rows in results.values())
        if not total:
            sections.append(
                element("p", translate("no_matches", language), attrs={"class": "empty"})
            )
        tables = list(results.get("tables", []))
        if tables:
            sections.append(element("h2", f"{translate('tables', language)} ({len(tables)})"))
            sections.append(
                table(
                    [translate("schema", language), translate("table", language)],
                    [
                        [
                            Raw(ltr_span(str(row.get("schema_name") or ""))),
                            element(
                                "a",
                                Raw(ltr_span(str(row.get("table_name") or ""))),
                                attrs={
                                    "href": _table_href(
                                        row.get("schema_name"), row.get("table_name")
                                    )
                                },
                            ),
                        ]
                        for row in tables
                    ],
                )
            )
        rules = list(results.get("rules", []))
        if rules:
            sections.append(element("h2", f"{translate('rules', language)} ({len(rules)})"))
            sections.append(
                table(
                    [translate("rule", language)],
                    [
                        [
                            element(
                                "a",
                                Raw(ltr_span(str(row.get("rule_name") or ""))),
                                attrs={"href": f"/ui/rules/{row.get('rule_name')}"},
                            )
                        ]
                        for row in rules
                    ],
                )
            )
        runs = list(results.get("runs", []))
        if runs:
            sections.append(element("h2", f"{translate('runs', language)} ({len(runs)})"))
            sections.append(
                table(
                    [
                        translate("run", language),
                        translate("started", language),
                        translate("status", language),
                    ],
                    [
                        [
                            element(
                                "a",
                                Raw(ltr_span(str(row.get("run_id") or ""))),
                                attrs={"href": f"/ui/runs/{row.get('run_id')}"},
                            ),
                            _utc_time(row.get("started_at")),
                            _status_badge(str(row.get("status") or ""), language),
                        ]
                        for row in runs
                    ],
                )
            )
    return _page(
        translate("search_results", language),
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("search_results", language), None),
        ),
        *sections,
    )


def dossier_page(
    *,
    table_name: str,
    schema_name: str | None,
    dossier: Mapping[str, Any],
    language: Language = "en",
) -> str:
    """Render one table's dossier: what DQT knows about it, in one page.

    The answer to "what do we know about this table" -- the question a DBA
    asks when onboarding a table or investigating an incident. Three
    sections, each an answer or an honest empty state: the runs that
    profiled it (newest first, linked), the newest of those runs' column
    statistics for this table, and that run's issues for it. A table nobody
    profiled is a page that says so, not a 404: "never profiled" is an
    answer about the table's history, and a different one from "no such
    table".

    Args:
        table_name: The table the dossier is about.
        schema_name: The schema, or None when the table was found by name.
        dossier: The assembled record from ``get_table_dossier``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = dossier_page(table_name="orders", schema_name=None,
                            dossier={"history": [], "columns": [], "issues": []})
    """
    identity = f"{schema_name}.{table_name}" if schema_name else table_name
    sections: list[object] = [element("h1", element("code", Raw(ltr_span(identity))))]

    sections.append(element("h2", translate("profiled_runs", language)))
    history = list(dossier.get("history", []))
    if history:
        sections.append(
            table(
                [
                    translate("run", language),
                    translate("started", language),
                    translate("status", language),
                ],
                [
                    [
                        element(
                            "a",
                            Raw(ltr_span(str(row.get("run_id") or ""))),
                            attrs={"href": f"/ui/runs/{row.get('run_id')}"},
                        ),
                        _utc_time(row.get("started_at")),
                        _status_badge(str(row.get("status") or ""), language),
                    ]
                    for row in history
                ],
            )
        )
    else:
        sections.append(
            element("p", translate("no_table_history", language), attrs={"class": "empty"})
        )

    columns = list(dossier.get("columns", []))
    if columns:
        latest_run = dossier.get("latest_run_id")
        sections.append(
            element(
                "h2",
                f"{translate('latest_columns', language)}"
                + (f" — {latest_run}" if latest_run else ""),
            )
        )
        sections.append(
            table(
                [translate("column", language), translate("score", language), "Nulls", "Distinct"],
                [
                    [
                        Raw(ltr_span(str(row.get("column_name") or ""))),
                        score_bar_cell(row.get("score")),
                        _or_absent(row.get("null_count")),
                        _or_absent(row.get("distinct_count")),
                    ]
                    for row in columns
                ],
            )
        )

    sections.append(element("h2", translate("latest_issues", language)))
    issues = list(dossier.get("issues", []))
    if issues:
        sections.append(
            table(
                [
                    translate("severity", language),
                    translate("dimension", language),
                    translate("column", language),
                    translate("message", language),
                ],
                [
                    [
                        _severity_cell(str(issue.get("severity", "")), language),
                        _translated_or_raw(str(issue.get("dimension", "")), language),
                        Raw(ltr_span(str(issue.get("column_name") or ""))),
                        issue.get("message", ""),
                    ]
                    for issue in issues
                ],
            )
        )
    else:
        sections.append(element("p", translate("no_issues", language), attrs={"class": "empty"}))

    return _page(
        identity,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (identity, None),
        ),
        *sections,
    )


def columns_page(
    run: Mapping[str, object],
    columns: Sequence[Mapping[str, object]],
    language: Language = "en",
) -> str:
    """Render the per-column detail for one run.

    The statistics the HTML report has shown since `F1`, on the surface a
    DBA actually watches. A value that was never computed renders as
    ``n/a``, matching the report exactly -- a blank cell would read as zero
    or as a broken template, and the two surfaces disagreeing about what
    "not measured" looks like is worse than either choice alone.

    Args:
        run: The run's summary row.
        columns: One mapping per column, from ``get_column_details``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = columns_page({"run_id": "r"}, [])
    """
    rows: list[list[object]] = [
        [
            column.get("schema_name") or "",
            column.get("table_name") or "",
            column.get("column_name") or "",
            column.get("semantic_type") or "n/a",
            _whole(column.get("null_count")),
            _or_absent(column.get("distinct_count")),
            _or_absent(column.get("min_value")),
            _or_absent(column.get("max_value")),
            _or_absent(column.get("mean_value")),
            score_bar_cell(column.get("score")),
        ]
        for column in columns
    ]

    body = (
        _searchable_table(
            [
                translate("schema", language),
                translate("table", language),
                translate("column", language),
                "Semantic",
                "Nulls",
                "Distinct",
                "Min",
                "Max",
                "Mean",
                translate("completeness", language),
            ],
            rows,
            language,
        )
        if rows
        else element("p", translate("no_tables", language))
    )

    return _page(
        f"Columns - {run['run_id']}",
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (
                f"{translate('run', language)} {run['run_id']}",
                f"/ui/runs/{run['run_id']}",
            ),
            ("Columns", None),
        ),
        _run_header(run, language),
        element("h2", "Columns"),
        body,
    )


def _score_text(value: object, signed: bool = False) -> str:
    """Format a score for display, or say it is missing.

    The store returns loosely-typed rows, so a score arriving as something
    other than a number means the row was written by a version that did not
    record it -- worth showing as absent rather than crashing the screen a
    DBA opened to find out what went wrong.

    Args:
        value: A score, or anything else.
        signed: Whether to show a leading ``+`` for an increase.

    Returns:
        The formatted score, or ``"n/a"``.

    Example:
        assert _score_text(0.5) == "0.50"
    """
    if not isinstance(value, int | float):
        return "n/a"
    return f"{float(value):+.2f}" if signed else f"{float(value):.2f}"


def _whole(value: object) -> object:
    """Render a count without a pointless decimal point.

    Counts arrive as floats because ``DQMetric.value`` is one. A null count
    of ``2.0`` on a screen reads as a measurement with precision it does not
    have.

    Args:
        value: A count, possibly None.

    Returns:
        The count as an integer where it is whole, else unchanged.

    Example:
        assert _whole(2.0) == 2
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return _or_absent(value)


def _or_absent(value: object) -> object:
    """Render a value, or ``n/a`` when it was never computed.

    Args:
        value: A statistic, possibly None.

    Returns:
        The value, or the string ``"n/a"``.

    Example:
        assert _or_absent(None) == "n/a"
    """
    return "n/a" if value is None else value


def score_bar_cell(score: object) -> Raw:
    """Render a score as a proportion bar, or as absent.

    Args:
        score: A score in ``[0, 1]``, or None.

    Returns:
        Markup for the cell.

    Example:
        cell = score_bar_cell(0.5)
    """
    if not isinstance(score, int | float):
        return Raw("n/a")
    return _chart_block(score_bar(float(score), label=""))


def score_changes_section(changes: Sequence[Mapping[str, object]], language: Language) -> Raw:
    """Render what fell since the previous run, or nothing at all.

    A run with no predecessor renders no section rather than an empty one.
    `F8` is careful to distinguish "no drift" from "zero drift", and an
    empty panel headed "Changed since the previous run" would undo that
    distinction at the last step -- it reads as "nothing changed", which is
    a different claim from "there was nothing to compare against".

    Args:
        changes: Falls, worst first, from ``get_score_changes``.
        language: Which language to render in.

    Returns:
        The section markup, or empty markup when there is nothing to say.

    Example:
        section = score_changes_section([], "en")
    """
    if not changes:
        return Raw("")

    # A change with no table is the whole database; one with a table but no
    # column is that table as a whole. Rendering either as an empty cell
    # reads as missing data rather than as the widest scope, which is the
    # opposite of what it means.
    rows: list[list[object]] = [
        [
            change.get("table_name") or "(all tables)",
            change.get("column_name") or "(whole table)",
            translate(str(change.get("dimension")), language),
            _score_text(change.get("previous_score")),
            _score_text(change.get("score")),
            _score_text(change.get("delta"), signed=True),
        ]
        for change in changes
    ]
    return Raw(
        element("h2", "Changed since the previous run")
        + table(
            [
                translate("table", language),
                translate("column", language),
                translate("dimension", language),
                "Was",
                "Now",
                "Change",
            ],
            rows,
        )
    )


def _excluded_tables_section(
    excluded_tables: Sequence[Mapping[str, Any]], language: Language
) -> Raw:
    """Render the tables this run excluded, or nothing at all.

    A run that skipped tables should say so on the explorer, the same way the
    HTML report does.  Without this the profiled tables read as the only ones
    there were, and a DBA cannot tell whether ``exclude_tables`` caught
    anything.  Empty when nothing was excluded -- most runs exclude nothing,
    and an empty panel would imply something is missing.

    The heading lives in the caller's collapsible summary, which carries the
    count; this renders the table itself.  The caller guards the empty case.

    Args:
        excluded_tables: Dropped tables, from ``get_run_excluded_tables``.
        language: Which language to render in.

    Returns:
        The section markup, or empty markup when nothing was excluded.

    Example:
        section = _excluded_tables_section([], "en")
    """
    rows: list[list[object]] = [
        [
            Raw(ltr_span(entry.get("schema_name") or "")),
            Raw(ltr_span(entry.get("table_name") or "")),
            entry.get("reason") or "",
        ]
        for entry in excluded_tables
    ]
    return table(
        [
            translate("schema", language),
            translate("table", language),
            translate("reason", language),
        ],
        rows,
    )


def issues_page(
    *,
    run: Mapping[str, Any],
    issues: Sequence[Mapping[str, Any]],
    total: int,
    language: Language = "en",
) -> str:
    """Render the issue list: what is wrong, and enough context to act.

    The list is bounded. Showing fifty of four thousand without saying so
    would be a lie by omission, so the count of what the bound hid is on the
    page.

    Args:
        run: The run the issues belong to.
        issues: The page of issues to show.
        total: How many issues the run has in all.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = issues_page(run=run, issues=[], total=0)
    """
    rows: list[list[object]] = [
        [
            _severity_cell(str(issue.get("severity", "")), language),
            _translated_or_raw(str(issue.get("dimension", "")), language),
            Raw(ltr_span(issue.get("table_name") or "")),
            Raw(ltr_span(issue.get("column_name") or "")),
            issue.get("message", ""),
        ]
        for issue in issues
    ]
    body = (
        _searchable_table(
            [
                translate("severity", language),
                translate("dimension", language),
                translate("table", language),
                translate("column", language),
                translate("message", language),
            ],
            rows,
            language,
        )
        if rows
        else element("p", translate("no_issues", language), attrs={"class": "empty"})
    )

    shown = element(
        "p",
        Raw(ltr_span(len(issues))),
        " / ",
        Raw(ltr_span(total)),
        attrs={"class": "meta"},
    )
    heading = f"{translate('issues', language)} - {run['run_id']}"

    return _page(
        heading,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (
                f"{translate('run', language)} {run['run_id']}",
                f"/ui/runs/{run['run_id']}",
            ),
            (translate("issues", language), None),
        ),
        _run_header(run, language),
        element("h2", translate("issues", language)),
        shown,
        element(
            "p",
            element(
                "a",
                translate("view_grouped", language),
                attrs={"href": f"/ui/runs/{run['run_id']}/issues/grouped"},
            ),
        ),
        body,
    )


def issues_grouped_page(
    *,
    run: Mapping[str, Any],
    groups: Sequence[Mapping[str, Any]],
    total: int,
    language: Language = "en",
) -> str:
    """Render the run's issues grouped: the dozen, not the four thousand.

    A run with four thousand issues is usually a few dozen problems wearing
    many coats, and a DBA triaging at speed wants the dozen: one row per
    (table, column, dimension, severity), with the count and one sample
    message, ordered by what hurts most. Table names link to their dossier.
    The full list stays one click away -- grouping is a lens, not a
    replacement.

    Args:
        run: The run the issues belong to.
        groups: Grouped rows from ``get_issue_groups``.
        total: How many issues the groups cover in all -- the groups
            partition the set, so this is the sum of the counts.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = issues_grouped_page(run=run, groups=[], total=0)
    """
    rows: list[list[object]] = [
        [
            _severity_cell(str(group.get("severity", "")), language),
            _translated_or_raw(str(group.get("dimension", "")), language),
            element(
                "a",
                Raw(ltr_span(str(group.get("table_name") or ""))),
                attrs={"href": _table_href(group.get("schema_name"), group.get("table_name"))},
            ),
            Raw(ltr_span(str(group.get("column_name") or ""))),
            Raw(ltr_span(group.get("issue_count", 0))),
            str(group.get("sample_message") or ""),
        ]
        for group in groups
    ]
    body = (
        _searchable_table(
            [
                translate("severity", language),
                translate("dimension", language),
                translate("table", language),
                translate("column", language),
                translate("count", language),
                translate("sample", language),
            ],
            rows,
            language,
        )
        if rows
        else element("p", translate("no_issues", language), attrs={"class": "empty"})
    )
    covered = element(
        "p",
        Raw(ltr_span(len(groups))),
        " / ",
        Raw(ltr_span(total)),
        attrs={"class": "meta"},
    )
    heading = f"{translate('issues_grouped', language)} - {run['run_id']}"

    return _page(
        heading,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (
                f"{translate('run', language)} {run['run_id']}",
                f"/ui/runs/{run['run_id']}",
            ),
            (translate("issues_grouped", language), None),
        ),
        _run_header(run, language),
        covered,
        body,
        element(
            "p",
            element(
                "a",
                translate("view_list", language),
                attrs={"href": f"/ui/runs/{run['run_id']}/issues"},
            ),
        ),
    )


def _delta_cell(delta: object, *, higher_is_better: bool = True) -> Raw:
    """A delta as a signed, direction-coloured number.

    Scores go up when quality improves, so a positive delta is green; issue
    counts go up when quality worsens, so the caller inverts for those.
    Zero is neutral, and a missing delta (one run never measured the
    dimension) is n/a -- never a fabricated zero.

    Args:
        delta: The difference, or None when not computable.
        higher_is_better: True for scores; False for issue counts.

    Returns:
        The cell markup.

    Example:
        cell = _delta_cell(0.05)
    """
    if not isinstance(delta, int | float):
        return Raw("n/a")
    value = float(delta)
    good = value > 0 if higher_is_better else value < 0
    bad = value < 0 if higher_is_better else value > 0
    css = "ok" if good else "err" if bad else ""
    sign = "+" if value > 0 else ""
    return Raw(element("span", f"{sign}{value:.2f}", attrs={"class": f"badge {css}".strip()}))


def compare_form_page(*, runs: Sequence[Mapping[str, Any]], language: Language = "en") -> str:
    """The comparison's starting point: pick two runs.

    Two selects over the recent runs, preselected with the two newest --
    the comparison a DBA usually wants ("last night vs the night before"),
    adjustable to any pair. Fewer than two stored runs is an answer, not a
    broken form.

    Args:
        runs: Recent runs, newest first, from ``list_runs``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = compare_form_page(runs=[])
    """
    run_list = list(runs)
    if len(run_list) < 2:
        return _page(
            translate("compare_runs", language),
            language,
            _breadcrumbs(
                (translate("overview", language), "/ui"),
                (translate("compare_runs", language), None),
            ),
            element("p", translate("need_two_runs", language), attrs={"class": "empty"}),
        )

    def _options(selected: str) -> list[object]:
        options: list[object] = []
        for run in run_list:
            run_id = str(run.get("run_id", ""))
            attrs: dict[str, str] = {"value": run_id}
            if run_id == selected:
                attrs["selected"] = "selected"
            options.append(element("option", Raw(ltr_span(run_id)), attrs=attrs))
        return options

    form = element(
        "form",
        element("p", translate("pick_two_runs", language)),
        element(
            "label",
            "A ",
            element(
                "select",
                *_options(str(run_list[0].get("run_id", ""))),
                attrs={"name": "a"},
            ),
        ),
        element(
            "label",
            "B ",
            element(
                "select",
                *_options(str(run_list[1].get("run_id", ""))),
                attrs={"name": "b"},
            ),
        ),
        element("button", translate("compare", language), attrs={"type": "submit"}),
        attrs={"action": "/ui/compare", "method": "get"},
    )
    return _page(
        translate("compare_runs", language),
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("compare_runs", language), None),
        ),
        form,
    )


def compare_page(
    *,
    run_a: Mapping[str, Any],
    run_b: Mapping[str, Any],
    comparison: Mapping[str, Any],
    language: Language = "en",
) -> str:
    """Render two runs side by side: dimension deltas and issue diffs.

    The answer to "did my fix work": scores that improved are green and
    scores that fell are red, biggest movers first; issue groups that
    appeared, disappeared, or changed count are each their own section. A
    link back to the picker stays on the page -- comparing another pair is
    the natural next question.

    Args:
        run_a: The older run (the "before").
        run_b: The newer run (the "after").
        comparison: The assembled record from ``get_run_comparison``.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = compare_page(run_a=run_a, run_b=run_b, comparison=comparison)
    """
    a_id = str(run_a.get("run_id", ""))
    b_id = str(run_b.get("run_id", ""))
    heading = f"{translate('compare_runs', language)} — {a_id} vs {b_id}"

    dimensions = list(comparison.get("dimensions", []))
    if dimensions:
        score_section: object = table(
            [
                translate("dimension", language),
                Raw(ltr_span(a_id)),
                Raw(ltr_span(b_id)),
                translate("delta", language),
            ],
            [
                [
                    _translated_or_raw(str(row.get("dimension", "")), language),
                    Raw(ltr_span(f"{float(row['a']):.2f}" if row.get("a") is not None else "n/a")),
                    Raw(ltr_span(f"{float(row['b']):.2f}" if row.get("b") is not None else "n/a")),
                    _delta_cell(row.get("delta")),
                ]
                for row in dimensions
            ],
        )
    else:
        score_section = element("p", translate("no_scores", language), attrs={"class": "empty"})

    def _group_table(groups: Sequence[Mapping[str, Any]]) -> object:
        return table(
            [
                translate("severity", language),
                translate("dimension", language),
                translate("table", language),
                translate("column", language),
                translate("count", language),
            ],
            [
                [
                    _severity_cell(str(group.get("severity", "")), language),
                    _translated_or_raw(str(group.get("dimension", "")), language),
                    element(
                        "a",
                        Raw(ltr_span(str(group.get("table_name") or ""))),
                        attrs={
                            "href": _table_href(group.get("schema_name"), group.get("table_name"))
                        },
                    ),
                    Raw(ltr_span(str(group.get("column_name") or ""))),
                    Raw(ltr_span(group.get("issue_count", 0))),
                ]
                for group in groups
            ],
        )

    new_groups = list(comparison.get("new_groups", []))
    resolved_groups = list(comparison.get("resolved_groups", []))
    changed_groups = list(comparison.get("changed_groups", []))

    changed_rows: list[list[object]] = [
        [
            _severity_cell(str(row.get("severity", "")), language),
            _translated_or_raw(str(row.get("dimension", "")), language),
            Raw(ltr_span(str(row.get("table_name") or ""))),
            Raw(ltr_span(str(row.get("column_name") or ""))),
            Raw(ltr_span(row.get("a_count", 0))),
            Raw(ltr_span(row.get("b_count", 0))),
            _delta_cell(row.get("delta"), higher_is_better=False),
        ]
        for row in changed_groups
    ]

    return _page(
        heading,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("compare_runs", language), "/ui/compare"),
        ),
        element(
            "h1",
            element("code", Raw(ltr_span(a_id))),
            " vs ",
            element("code", Raw(ltr_span(b_id))),
        ),
        element("h2", translate("quality_by_dimension", language)),
        score_section,
        element("h2", translate("new_issues", language)),
        _group_table(new_groups)
        if new_groups
        else element("p", translate("no_new_issues", language), attrs={"class": "empty"}),
        element("h2", translate("resolved_issues", language)),
        _group_table(resolved_groups)
        if resolved_groups
        else element("p", translate("no_resolved_issues", language), attrs={"class": "empty"}),
        element("h2", translate("changed_issues", language)),
        table(
            [
                translate("severity", language),
                translate("dimension", language),
                translate("table", language),
                translate("column", language),
                Raw(ltr_span(a_id)),
                Raw(ltr_span(b_id)),
                translate("delta", language),
            ],
            changed_rows,
        )
        if changed_groups
        else element("p", translate("no_changed_issues", language), attrs={"class": "empty"}),
        element(
            "p",
            element(
                "a",
                translate("pick_two_runs", language),
                attrs={"href": "/ui/compare"},
            ),
        ),
    )


def _translated_or_raw(value: str, language: Language) -> str:
    """Translate *value* when it is vocabulary, and leave it alone otherwise.

    A dimension is vocabulary; a value that arrived from an older store, or
    from a future DQT, is data. Passing data to the glossary would raise on
    a row rather than on a programming mistake, and lose the page.

    Args:
        value: The word to render.
        language: Which language to render in.

    Returns:
        The translated word, or *value* unchanged.

    Example:
        assert _translated_or_raw("completeness", "en") == "completeness"
    """
    return translate(value, language) if value in TRANSLATABLE else value


def _severity_cell(severity: str, language: Language) -> Raw:
    """Render a severity as a shape and its word.

    Args:
        severity: The issue's severity.

    Returns:
        The cell markup. An unfamiliar severity renders as a plain label
        rather than raising: a page is rendered after the fact, and refusing
        to draw one would lose the whole screen.

    Example:
        cell = _severity_cell("error")
    """
    label = _translated_or_raw(severity, language)
    try:
        indicator = severity_indicator(severity)
    except ValueError:
        return element("span", label, attrs={"class": "badge"})
    return Raw(indicator.svg + element("span", label, attrs={"class": "badge"}))


def rules_page(
    *,
    run: Mapping[str, Any],
    results: Sequence[Mapping[str, Any]],
    language: Language = "en",
) -> str:
    """Render what each rule did in one run.

    The rules that matched nothing are called out above the table, in words.
    A rule whose scope no longer matches anything reports no failures, which
    reads exactly like a rule that passes -- and it sits in the same table,
    next to real passes, showing the same zero. A zero in a column of zeroes
    is invisible, so the warning has to be a sentence and it has to be first.

    Args:
        run: The run the results belong to.
        results: One summary per rule evaluated.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = rules_page(run=run, results=[])
    """
    orphans = [
        str(entry["rule_name"]) for entry in results if int(entry.get("targets_checked", 0)) == 0
    ]
    # Only when there is something to say. A permanent banner is a banner
    # people stop reading, which costs the attention this screen exists to buy.
    warning: list[object] = []
    if orphans:
        warning = [
            element(
                "p",
                translate("matched_nothing", language),
                " ",
                Raw(", ".join(ltr_span(name) for name in sorted(orphans))),
                attrs={"class": "badge warn"},
            )
        ]

    rows: list[list[object]] = [
        [
            element(
                "a",
                Raw(ltr_span(entry["rule_name"])),
                attrs={"href": f"/ui/rules/{entry['rule_name']}"},
            ),
            entry.get("targets_checked", 0),
            entry.get("targets_failed", 0),
            entry.get("targets_error", 0),
        ]
        for entry in results
    ]
    body = (
        table(
            [
                translate("rule", language),
                translate("targets_checked", language),
                translate("targets_failed", language),
                translate("targets_error", language),
            ],
            rows,
        )
        if rows
        else element("p", translate("no_rules", language), attrs={"class": "empty"})
    )

    heading = translate("rules", language)
    return _page(
        heading,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (
                f"{translate('run', language)} {run['run_id']}",
                f"/ui/runs/{run['run_id']}",
            ),
            (heading, None),
        ),
        _run_header(run, language),
        element("h2", heading),
        *warning,
        body,
    )


def rule_history_page(
    *,
    rule_name: str,
    history: Sequence[Mapping[str, Any]],
    language: Language = "en",
) -> str:
    """Render one rule's results across runs.

    Charted oldest-first. The store returns history newest-first, which is
    right for a list and wrong for a time axis: plotting it as given would
    draw every improving rule as though it were getting worse.

    Args:
        rule_name: The rule being followed.
        history: Its results, newest first.
        language: Which language to render in.

    Returns:
        The page HTML.

    Example:
        html = rule_history_page(rule_name="r", history=[])
    """
    oldest_first = list(reversed(list(history)))
    chart = trend_line(
        [
            (
                str(entry.get("started_at", ""))[:10],
                _pass_rate(entry),
            )
            for entry in oldest_first
        ],
        title=f"{translate('rule', language)} {rule_name}",
    )

    rows: list[list[object]] = [
        [
            Raw(ltr_span(entry.get("run_id", ""))),
            Raw(ltr_span(entry.get("started_at", ""))),
            entry.get("targets_checked", 0),
            entry.get("targets_failed", 0),
            entry.get("targets_error", 0),
        ]
        for entry in history
    ]
    body = (
        table(
            [
                translate("run", language),
                translate("started", language),
                translate("targets_checked", language),
                translate("targets_failed", language),
                translate("targets_error", language),
            ],
            rows,
        )
        if rows
        else element("p", translate("no_history", language), attrs={"class": "empty"})
    )

    heading = f"{translate('rule', language)} {rule_name}"
    return _page(
        heading,
        language,
        _breadcrumbs(
            (translate("overview", language), "/ui"),
            (translate("history", language), None),
        ),
        element("h1", Raw(ltr_span(rule_name))),
        element("h2", translate("history", language)),
        _chart_block(chart),
        body,
    )


def _pass_rate(entry: Mapping[str, Any]) -> float:
    """Return the share of a rule's targets that passed in one run.

    Args:
        entry: One history entry.

    Returns:
        A value in ``[0, 1]``. A rule that matched nothing scores 0.0 rather
        than 1.0: it did not pass, it did not run, and drawing it at the top
        of the chart would say the opposite.

    Example:
        assert _pass_rate({"targets_checked": 2, "targets_failed": 1}) == 0.5
    """
    checked = int(entry.get("targets_checked", 0))
    if checked <= 0:
        return 0.0
    bad = int(entry.get("targets_failed", 0)) + int(entry.get("targets_error", 0))
    return max(0.0, (checked - bad) / checked)


def _descriptive_band(scores: Sequence[float]) -> tuple[float, float] | None:
    """Return the plotted series' own spread as a ``(lower, upper)`` band.

    The trends screen's band is a *description* of the history it draws --
    the mean +/- one sample standard deviation, clipped to ``[0, 1]`` -- so a
    reader sees where the metric usually sits and whether the latest point
    falls outside it. It is not an anomaly verdict: verdicts are the configured
    engine's issues, reported in the run's issue table and alerts. Fewer than
    two observations have no spread to describe, so there is no band.

    Args:
        scores: The series' scores, in any order (mean and stdev are
            order-independent).

    Returns:
        The clipped band, or ``None`` when there are fewer than two scores.

    Example:
        band = _descriptive_band([0.9, 0.8, 0.9])
    """
    if len(scores) < 2:
        return None
    mean = statistics.mean(scores)
    spread = statistics.stdev(scores)
    return (max(0.0, mean - spread), min(1.0, mean + spread))


def trends_page(
    *,
    metric_trends: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    language: Language = "en",
) -> str:
    """Render the trends screen: how each metric's score moved across runs.

    ``dqt.ui.api.get_metric_score_trend`` returns one metric's oldest-first
    observations; :func:`dqt.viz.trend_line` draws them.  This assembles those
    into a page -- one chart per metric -- and stays pure like every other
    screen here, data in and HTML out, so the whole screen is testable without
    a server.

    Args:
        metric_trends: ``(label, observations)`` pairs.  *label* names the
            metric (usually ``table.column``); *observations* are
            ``get_metric_score_trend`` rows (``run_id`` / ``when`` / ``score``,
            oldest first).
        language: Which language to render in.  Persian lays the page out
            right-to-left; the charts themselves do not mirror, because a
            measurement is not text.

    Returns:
        The page HTML.  An empty *metric_trends* renders an empty state rather
        than a blank page.

    Example:
        html = trends_page(metric_trends=[("orders.email", [
            {"run_id": "r1", "when": "2026-09-01", "score": 0.5},
            {"run_id": "r2", "when": "2026-09-02", "score": 0.9},
        ])])
    """
    title = translate("trends", language)
    nav = _breadcrumbs((translate("overview", language), "/ui"), (title, None))
    if not metric_trends:
        return _page(
            title,
            language,
            nav,
            element("h1", title),
            element("p", translate("no_trends", language), attrs={"class": "empty"}),
        )
    figures = []
    for label, observations in metric_trends:
        scores = [float(row["score"]) for row in observations]
        figures.append(
            _chart_block(
                trend_line(
                    [
                        (str(row["when"])[:10], score)
                        for row, score in zip(observations, scores, strict=True)
                    ],
                    title=label,
                    band=_descriptive_band(scores),
                )
            )
        )
    return _page(
        title,
        language,
        nav,
        element("h1", title),
        *figures,
    )
