"""
dqt.ui.app
==========

Minimal FastAPI application skeleton for DQT.

Exposes **read-only** data-quality endpoints backed by the RunStore via
``dqt.ui.api``.  No service performance metrics, no masking, no MDM.

Endpoints
---------

* ``GET /runs``                         — list recent pipeline runs.
* ``GET /runs/{run_id}``                — summary for a single run.
* ``GET /runs/{run_id}/tables``         — tables profiled in a run.
* ``GET /runs/{run_id}/metrics``        — metrics for a run (filterable).
* ``GET /runs/{run_id}/issues``         — issues for a run (filterable).
* ``GET /health``                       — liveness probe.

Running the server::

    pip install fastapi uvicorn
    export DQT_STORE_PATH=dqt_runs.db
    uvicorn dqt.ui.app:app --reload

Or from Python::

    import uvicorn
    from dqt.ui.app import app
    uvicorn.run(app, host="127.0.0.1", port=8000)

Bind the loopback address, not ``0.0.0.0``
------------------------------------------

Both examples above reach only the machine the server runs on, and that is
deliberate. **This application has no authentication.** Read-only does not
mean harmless: what these endpoints return is schema names, table names,
column names and issue messages read out of whatever database DQT was
pointed at — a map of a production schema together with a list of where its
data is weakest.

Serving that on ``0.0.0.0`` publishes it to every network the host can reach.
If it needs to be reachable from elsewhere, put it behind something that
authenticates — a reverse proxy with access control, or an SSH tunnel — and
make that a deliberate decision rather than a default inherited from an
example.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import HTMLResponse, JSONResponse

    _FASTAPI_AVAILABLE = True
except ImportError:
    _FASTAPI_AVAILABLE = False

from dqt import __version__
from dqt._html import Raw, element
from dqt.i18n import Language, translate
from dqt.ui.api import (
    get_column_details,
    get_dimension_score_history,
    get_dimension_scores,
    get_fleet_summary,
    get_health_report,
    get_issue_counts_by_dimension,
    get_issue_counts_by_severity,
    get_issue_groups,
    get_metric_score_trend,
    get_rule_history,
    get_run_comparison,
    get_run_excluded_tables,
    get_run_issues,
    get_run_metrics,
    get_run_rule_results,
    get_run_summary,
    get_score_changes,
    get_table_dossier,
    list_runs,
    list_tables_for_run,
    search_entities,
)
from dqt.ui.auth import UITokenAuthMiddleware
from dqt.ui.health import UNHEALTHY, format_duration
from dqt.ui.pages import (
    ISSUE_PAGE_SIZE,
    columns_page,
    compare_form_page,
    compare_page,
    dossier_page,
    fleet_page,
    issues_grouped_page,
    issues_page,
    overview_page,
    rule_history_page,
    rules_page,
    run_page,
    search_page,
    trends_page,
    wall_page,
)

_DEFAULT_STORE = Path(os.environ.get("DQT_STORE_PATH", "dqt_runs.db"))

#: The default "newest run is recent enough" window: a daily pipeline gets
#: two hours of slack before the monitoring wall turns red.
_DEFAULT_MAX_AGE_HOURS = 26.0

if not _FASTAPI_AVAILABLE:
    raise ImportError(
        "FastAPI is required to run the DQT web UI. Install it with: pip install fastapi uvicorn"
    )

app = FastAPI(
    title="DQT — SQL Data Quality Toolkit",
    description=(
        "Read-only REST API for exploring DQT pipeline run results. "
        "Data-quality focused: profiling, diagnostics, metrics, issues."
    ),
    version=__version__,
)

# Optional token gate; inert unless DQT_UI_TOKEN is set (see dqt.ui.auth).
app.add_middleware(UITokenAuthMiddleware)


def _store_path() -> Path:
    """Return the active RunStore path from the environment or default."""
    return Path(os.environ.get("DQT_STORE_PATH", str(_DEFAULT_STORE)))


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@app.get("/health", tags=["infra"])
def health() -> dict[str, Any]:
    """Report that the process is up, and which store it is serving.

    The store path is included deliberately. A health check that only says
    "ok" cannot distinguish a server reading the right database from one
    reading an empty file it created itself, and the second failure looks
    exactly like a quiet week of clean data.

    Returns:
        ``status`` and the resolved store path.

    Example::

        GET /health
        → {"status": "ok", "store": "dqt_runs.db"}
    """
    return {"status": "ok", "store": str(_store_path())}


# ---------------------------------------------------------------------------
# JSON health report for external monitors
# ---------------------------------------------------------------------------


def _health_config() -> tuple[float, float | None, str | None]:
    """Read the endpoint's environment configuration.

    ``DQT_HEALTH_MAX_AGE_HOURS`` (positive float hours, default 26) and
    ``DQT_HEALTH_MIN_SCORE`` (float 0..1, unset publishes no floor check).
    A value that does not parse, or sits outside its range, is reported
    rather than guessed at: the endpoint must never answer with a crash.

    Returns:
        ``(max_age_hours, min_score, config_error)``; the error is None when
        both values are valid or absent.

    Example:
        max_age, floor, error = _health_config()
    """
    max_age_raw = os.environ.get("DQT_HEALTH_MAX_AGE_HOURS", "").strip()
    min_score_raw = os.environ.get("DQT_HEALTH_MIN_SCORE", "").strip()
    max_age_hours = _DEFAULT_MAX_AGE_HOURS
    min_score: float | None = None
    if max_age_raw:
        try:
            value = float(max_age_raw)
        except ValueError:
            return (
                max_age_hours,
                min_score,
                (f"DQT_HEALTH_MAX_AGE_HOURS must be a number of hours; got {max_age_raw!r}"),
            )
        if value > 0:
            max_age_hours = value
        else:
            return (
                max_age_hours,
                min_score,
                (f"DQT_HEALTH_MAX_AGE_HOURS must be greater than zero; got {max_age_raw!r}"),
            )
    if min_score_raw:
        try:
            value = float(min_score_raw)
        except ValueError:
            return (
                max_age_hours,
                min_score,
                (f"DQT_HEALTH_MIN_SCORE must be a number between 0 and 1; got {min_score_raw!r}"),
            )
        if 0.0 <= value <= 1.0:
            min_score = value
        else:
            return (
                max_age_hours,
                min_score,
                (f"DQT_HEALTH_MIN_SCORE must be between 0 and 1; got {min_score_raw!r}"),
            )
    return max_age_hours, min_score, None


def _config_error_report(error: str, started: float) -> dict[str, Any]:
    """The report published when the endpoint's own configuration is broken.

    Same envelope as every other report -- the contract asks the schema to
    survive failures -- carrying one Unhealthy ``configuration`` entry.

    Args:
        error: What is wrong with the environment value.
        started: Monotonic instant the request began.

    Returns:
        The configuration-error envelope.

    Example:
        report = _config_error_report("bad value", time.perf_counter())
    """
    duration = format_duration(time.perf_counter() - started)
    return {
        "status": UNHEALTHY,
        "totalDuration": duration,
        "entries": {
            "configuration": {
                "status": UNHEALTHY,
                "duration": duration,
                "description": (f"{error}. Fix the value or unset it to use the default."),
                "data": {},
                "tags": ["ready"],
            }
        },
    }


@app.get("/health/ready", tags=["infra"])
def health_ready() -> JSONResponse:
    """The JSON health report for this store.

    The contract: a JSON envelope of
    ``status``, ``totalDuration`` and ``entries`` with ``HH:MM:SS.fffffff``
    durations; HTTP 200 for Healthy and Degraded, 503 for Unhealthy -- JSON
    on both, because the monitoring agent parses the body even on failure.
    The checks themselves are documented on
    :func:`~dqt.ui.api.get_health_report`.

    Environment: ``DQT_HEALTH_MAX_AGE_HOURS`` (default 26) and
    ``DQT_HEALTH_MIN_SCORE`` (unset publishes no floor check). A broken
    value is published as an Unhealthy ``configuration`` entry, never as a
    crash: an endpoint that answers 500 with a traceback is the one failure
    mode this endpoint must not have.

    Authentication follows the rest of the app: when ``DQT_UI_TOKEN`` is
    set this route demands it like every route but ``/health``. The contract
    says to configure authentication with the monitoring owner separately,
    and the token gate is that configuration.

    Returns:
        The report as JSON, with status 200 or 503.

    Example::

        GET /health/ready
        → 200 {"status": "Healthy", "totalDuration": "00:00:00.0040000", ...}
    """
    started = time.perf_counter()
    max_age_hours, min_score, config_error = _health_config()
    if config_error is not None:
        return JSONResponse(status_code=503, content=_config_error_report(config_error, started))
    report = get_health_report(_store_path(), max_age_hours=max_age_hours, min_score=min_score)
    return JSONResponse(
        status_code=200 if report["status"] != UNHEALTHY else 503,
        content=report,
    )


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


@app.get("/runs", tags=["runs"])
def get_runs(
    connection_id: Annotated[str | None, Query(description="Filter by connection ID")] = None,
    status: Annotated[
        str | None, Query(description="Filter by status: success|failed|partial")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="Max rows returned")] = 50,
) -> list[dict[str, Any]]:
    """List recent pipeline runs, newest first.

    Args:
        connection_id: Only runs against this logical connection.
        status: Only runs with this outcome -- ``success``, ``failed`` or
            ``partial``.
        limit: Maximum runs returned, between 1 and 500. Bounded because an
            unbounded list grows with how long DQT has been in use.

    Returns:
        One dict per run, newest first.

    Example::

        GET /runs?status=success&limit=10
    """
    return list_runs(
        store_path=_store_path(),
        connection_id=connection_id,
        status=status,
        limit=limit,
    )


@app.get("/runs/{run_id}", tags=["runs"])
def get_run(
    run_id: str,
) -> dict[str, Any]:
    """Summarise one run.

    Args:
        run_id: The run to summarise.

    Returns:
        The run's metadata plus aggregated ``metric_count``,
        ``issue_count`` and ``overall_completeness``.

    Raises:
        HTTPException: 404 if no such run. An empty summary would be
            indistinguishable from a run that found nothing, which is the
            more reassuring of the two answers and the wrong one.

    Example::

        GET /runs/run-abc12345
    """
    summary = get_run_summary(store_path=_store_path(), run_id=run_id)
    if "error" in summary:
        raise HTTPException(status_code=404, detail=summary["error"])
    return summary


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------


@app.get("/runs/{run_id}/tables", tags=["schema"])
def get_tables(
    run_id: str,
) -> list[str]:
    """List the tables a run profiled.

    Args:
        run_id: The run to read.

    Returns:
        Qualified table names, sorted and de-duplicated. An unknown run
        yields an empty list rather than an error: "profiled nothing" is a
        true answer about a run that does not exist, and the caller asking
        this question is usually iterating rather than navigating.

    Example::

        GET /runs/run-abc12345/tables
        → ["public.orders", "public.customers"]
    """
    return list_tables_for_run(store_path=_store_path(), run_id=run_id)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@app.get("/runs/{run_id}/metrics", tags=["metrics"])
def get_metrics(
    run_id: str,
    table_name: Annotated[str | None, Query(description="Filter by table name")] = None,
    dimension: Annotated[
        str | None, Query(description="Filter by DQ dimension, e.g. completeness")
    ] = None,
) -> list[dict[str, Any]]:
    """Return the metrics a run recorded.

    Args:
        run_id: The run to read.
        table_name: Only metrics for this table.
        dimension: Only metrics for this dimension, e.g. ``completeness``.

    Returns:
        One dict per metric.

    Example::

        GET /runs/run-abc12345/metrics?dimension=completeness
    """
    return get_run_metrics(
        store_path=_store_path(),
        run_id=run_id,
        table_name=table_name,
        dimension=dimension,
    )


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


@app.get("/runs/{run_id}/issues", tags=["issues"])
def get_issues(
    run_id: str,
    severity: Annotated[
        str | None, Query(description="Filter by severity: info|warning|error|critical")
    ] = None,
    table_name: Annotated[str | None, Query(description="Filter by table name")] = None,
) -> list[dict[str, Any]]:
    """Return the issues a run found.

    Args:
        run_id: The run to read.
        severity: Only issues at this severity -- ``info``, ``warning``,
            ``error`` or ``critical``.
        table_name: Only issues about this table.

    Returns:
        One dict per issue, each carrying counts as evidence rather than the
        offending rows.

    Example::

        GET /runs/run-abc12345/issues?severity=critical
    """
    return get_run_issues(
        store_path=_store_path(),
        run_id=run_id,
        severity=severity,
        table_name=table_name,
    )


# ---------------------------------------------------------------------------
# Screens (VIZ-3)
# ---------------------------------------------------------------------------
#
# Server-rendered HTML, added beside the JSON rather than instead of it. The
# pages are pure functions in dqt.ui.pages; these routes only fetch and hand
# over, so the part that can go wrong here is routing and nothing else.
#
# Read-only, like everything in this module. docs/PLAN-VIZ-UI.md section 7:
# a button that opens a connection to a production database does not belong
# on an HTTP surface with no authentication.


#: How often the screens that stay open refresh themselves, in seconds.
_LIVE_SECONDS = 60


def _screen_language(request: Request) -> Language:
    """The language this request's screens render in.

    ``?lang=fa`` selects Persian; anything else -- missing, blank, or
    unknown -- is English. The language is a query string, not a script and
    not a cookie: every screen stays usable with JavaScript disabled, and a
    link to a screen is a link to that screen in the language it carries
    (`docs/PLAN-VIZ-UI.md` §2.4).

    Args:
        request: The incoming request.

    Returns:
        The language to render in.

    Example:
        language = _screen_language(request)
    """
    return "fa" if request.query_params.get("lang") == "fa" else "en"


def _screen_theme(request: Request) -> str:
    """The theme this request's screens open with: ``?theme=dark|light``.

    Anything else -- missing, blank, unknown -- is no preference, and the
    page opens in whatever the bootstrap resolves (saved preference, then
    the OS). The theme is a query string for the same reason the language
    is: a link to a screen is a link to that screen as it looks, scripts
    off included.

    Args:
        request: The incoming request.

    Returns:
        ``"dark"``, ``"light"``, or ``""`` for no preference.

    Example:
        theme = _screen_theme(request)
    """
    theme = request.query_params.get("theme", "")
    return theme if theme in ("dark", "light") else ""


def _lang_switch(request: Request, language: Language) -> Raw:
    """The frame element toggling this page to the other language.

    The href keeps the path and every other query parameter -- toggling the
    language on a filtered page must not lose the filter -- and the label is
    an endonym: a language switcher names itself in the language it switches
    to, so «فارسی» and «English» carry no translatable content of their own.

    The theme toggle rides in the same bar: it is only *visible* when the
    bootstrap script ran (CSS hides it otherwise), because without JS there
    is nothing to flip the theme and a button that does nothing is a lie.

    Args:
        request: The incoming request.
        language: The language the page is currently in.

    Returns:
        A div holding the switch link and the theme toggle.

    Example:
        switch = _lang_switch(request, "en")
    """
    other: Language = "en" if language == "fa" else "fa"
    params = {**dict(request.query_params), "lang": other}
    label = "English" if language == "fa" else "فارسی"
    link = element(
        "a",
        label,
        attrs={"href": f"{request.url.path}?{urlencode(params)}", "class": "lang-switch"},
    )
    toggle = element(
        "button",
        Raw(
            '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" '
            'fill="none" stroke="currentColor" stroke-width="2">'
            '<circle cx="12" cy="12" r="9"></circle>'
            '<path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" '
            'stroke="none"></path>'
            "</svg>"
        ),
        attrs={
            "type": "button",
            "class": "theme-toggle",
            "aria-label": translate("dark_mode", language),
            "title": translate("dark_mode", language),
        },
    )
    form = element(
        "form",
        element(
            "input",
            attrs={
                "type": "hidden",
                "name": "lang",
                "value": language,
            },
        ),
        element(
            "input",
            attrs={
                "type": "search",
                "name": "q",
                "class": "frame-search",
                "placeholder": translate("search", language),
                "aria-label": translate("search", language),
            },
        ),
        element("button", translate("search", language), attrs={"type": "submit"}),
        attrs={"action": "/ui/search", "method": "get", "class": "search-form"},
    )
    wordmark = element("span", "DQT", attrs={"class": "wordmark"})
    return element("div", wordmark, form, link, toggle, attrs={"class": "lang-bar"})


def _framed(html: str, switch: Raw, theme: str = "", live: bool = False) -> str:
    """Insert the screen frame into a rendered page.

    The switch is frame, not content: the page functions in :mod:`dqt.ui.pages`
    stay pure and never hear about it. :func:`dqt._html.document` emits
    exactly one unescaped ``<body>`` tag per page -- every other occurrence
    inside content is escaped by the builder -- so the insertion point is
    deterministic, and the screen tests pin the result. The ``<html`` tag is
    the same story: it carries the language and direction, nothing else, so
    one unescaped occurrence is the theme's insertion point too.

    Args:
        html: The rendered page.
        switch: The frame element to insert.
        theme: ``"dark"``, ``"light"``, or ``""`` for no preference. A valid
            theme is stamped on the ``<html>`` tag so the page opens in it
            before any script runs; the bootstrap then keeps it.
        live: Mark the body for self-refreshing. The screens a DBA leaves
            open on a second monitor -- the overview, the fleet -- re-fetch
            themselves on a timer; the swap preserves scroll. Without JS the
            pages simply stay as they are: live refresh enhances, it never
            carries function (PLAN-VIZ-UI §2.4).

    Returns:
        The page with the switch at the top of the body.

    Example:
        framed = _framed(page_html, _lang_switch(request, "en"), "dark")
    """
    if theme:
        html = html.replace("<html ", f'<html data-theme="{theme}" ', 1)
    body_tag = f'<body data-live="{_LIVE_SECONDS}">' if live else "<body>"
    return html.replace("<body>", f"{body_tag}{switch}", 1)


@app.get("/ui", tags=["screens"], response_class=HTMLResponse)
def screen_overview(
    request: Request,
    connection: Annotated[str | None, Query(description="Show one connection's runs")] = None,
) -> str:
    """Render the overview screen.

    Args:
        request: The HTTP request; drives the language switch.
        connection: Restrict the run list to one connection, or None for
            all of them -- the per-database view a fleet needs.

    Returns:
        The page HTML.

    Example::

        GET /ui
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    runs = list_runs(store_path=store, connection_id=connection, limit=20)
    latest = runs[0] if runs else None
    if latest is None:
        return _framed(
            overview_page(
                runs=[],
                run=None,
                dimension_scores={},
                issues_by_severity={},
                issues_by_dimension={},
                language=language,
            ),
            switch,
            _screen_theme(request),
            live=True,
        )
    run_id = str(latest["run_id"])
    return _framed(
        overview_page(
            runs=runs,
            run=latest,
            dimension_scores=dict(get_dimension_scores(store, run_id)),
            issues_by_severity=get_issue_counts_by_severity(store, run_id),
            issues_by_dimension=get_issue_counts_by_dimension(store, run_id),
            dimension_trends=get_dimension_score_history(store),
            language=language,
        ),
        switch,
        _screen_theme(request),
        live=True,
    )


@app.get("/ui/runs/{run_id}", tags=["screens"], response_class=HTMLResponse)
def screen_run(request: Request, run_id: str) -> str:
    """Render one run's explorer screen.

    Args:
        request: The HTTP request; drives the language switch.
        run_id: The run to show.

    Returns:
        The page HTML.

    Raises:
        HTTPException: 404 if the run is unknown. An empty run page reads as
            a run that went perfectly, so "nothing here" must not render as
            "nothing wrong".

    Example::

        GET /ui/runs/run-001
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    run = _require_run(store, run_id)
    tables = [
        {"schema_name": None, "table_name": name, "issue_count": 0}
        for name in list_tables_for_run(store_path=store, run_id=run_id)
    ]
    for issue in get_run_issues(store_path=store, run_id=run_id):
        for entry in tables:
            if entry["table_name"] == issue.get("table_name"):
                entry["issue_count"] = int(entry["issue_count"] or 0) + 1
    return _framed(
        run_page(
            run=run,
            tables=tables,
            dimension_scores=dict(get_dimension_scores(store, run_id)),
            issues_by_severity=get_issue_counts_by_severity(store, run_id),
            score_changes=get_score_changes(store, run_id),
            excluded_tables=get_run_excluded_tables(store, run_id),
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/runs/{run_id}/columns", tags=["screens"], response_class=HTMLResponse)
def screen_run_columns(request: Request, run_id: str) -> str:
    """Per-column statistics for one run.

    Args:
        request: The HTTP request; drives the language switch.
        run_id: The run to show.

    Returns:
        The rendered page.

    Raises:
        HTTPException: 404 when the run is unknown. An empty grid would read
            as "this run profiled nothing", which is a different claim.

    Example:
        client.get("/ui/runs/run-001/columns")
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    return _framed(
        columns_page(
            run=_require_run(store, run_id),
            columns=get_column_details(store, run_id),
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/runs/{run_id}/issues", tags=["screens"], response_class=HTMLResponse)
def screen_issues(request: Request, run_id: str) -> str:
    """Render one run's issue list.

    Args:
        request: The HTTP request; drives the language switch.
        run_id: The run to show.

    Returns:
        The page HTML.

    Raises:
        HTTPException: 404 if the run is unknown.

    Example::

        GET /ui/runs/run-001/issues
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    run = _require_run(store, run_id)
    issues = get_run_issues(store_path=store, run_id=run_id)
    return _framed(
        issues_page(
            run=run,
            issues=issues[:ISSUE_PAGE_SIZE],
            total=len(issues),
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/runs/{run_id}/issues/grouped", tags=["screens"], response_class=HTMLResponse)
def screen_issues_grouped(request: Request, run_id: str) -> str:
    """Render the run's issues grouped by scope and severity, worst first.

    The aggregated lens on the issue list: one row per problem shape with
    its count and a sample message, for the DBA triaging a run with
    thousands of issues. The full list stays one click away.

    Args:
        request: The HTTP request; drives the language switch.
        run_id: The run to show.

    Returns:
        The page HTML.

    Raises:
        HTTPException: 404 if the run is unknown.

    Example::

        GET /ui/runs/run-001/issues/grouped
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    run = _require_run(store, run_id)
    groups = get_issue_groups(store, run_id)
    # The groups partition the issue set, so their counts sum to the total:
    # one fewer query than counting the set again.
    total = sum(int(group["issue_count"]) for group in groups)
    return _framed(
        issues_grouped_page(run=run, groups=groups, total=total, language=language),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/compare", tags=["screens"], response_class=HTMLResponse)
def screen_compare(
    request: Request,
    a: Annotated[str, Query(description="The older run (the before)")] = "",
    b: Annotated[str, Query(description="The newer run (the after)")] = "",
) -> str:
    """Render the run comparison: dimension deltas and issue diffs.

    Without both parameters the screen is the picker -- two selects over
    the recent runs, preselected with the two newest. An unknown run id is
    a 404, consistent with every other run-scoped screen.

    Args:
        request: The HTTP request; drives the language switch.
        a: The older run's id, or empty for the picker.
        b: The newer run's id, or empty for the picker.

    Returns:
        The page HTML.

    Raises:
        HTTPException: 404 if either run is unknown.

    Example::

        GET /ui/compare?a=run-old&b=run-new
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    run_a_id = a.strip()
    run_b_id = b.strip()
    if not run_a_id or not run_b_id:
        return _framed(
            compare_form_page(runs=list_runs(store_path=store, limit=50), language=language),
            switch,
            _screen_theme(request),
        )
    run_a = _require_run(store, run_a_id)
    run_b = _require_run(store, run_b_id)
    comparison = get_run_comparison(store, run_a_id, run_b_id)
    return _framed(
        compare_page(run_a=run_a, run_b=run_b, comparison=comparison, language=language),
        switch,
        _screen_theme(request),
    )


def _require_run(store: Path, run_id: str) -> dict[str, Any]:
    """Return a run, or refuse with a 404.

    Args:
        store: Path to the RunStore file.
        run_id: The run to look for.

    Returns:
        The run summary.

    Raises:
        HTTPException: 404 if no such run exists.

    Example::

        run = _require_run(store, "run-001")
    """
    summary = get_run_summary(store_path=store, run_id=run_id)
    if not summary or summary.get("run_id") is None:
        raise HTTPException(status_code=404, detail=f"Unknown run: {run_id}")
    return summary


@app.get("/ui/runs/{run_id}/rules", tags=["screens"], response_class=HTMLResponse)
def screen_rules(request: Request, run_id: str) -> str:
    """Render what each rule did in one run.

    Args:
        request: The HTTP request; drives the language switch.
        run_id: The run to show.

    Returns:
        The page HTML.

    Raises:
        HTTPException: 404 if the run is unknown, consistent with the other
            run-scoped screens.

    Example::

        GET /ui/runs/run-001/rules
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    return _framed(
        rules_page(
            run=_require_run(store, run_id),
            results=get_run_rule_results(store, run_id),
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/rules/{rule_name}", tags=["screens"], response_class=HTMLResponse)
def screen_rule_history(request: Request, rule_name: str) -> str:
    """Render one rule's results across runs.

    Not scoped to a run: history is the question that spans them.

    A rule with no history is a page rather than a 404. "Never ran" is an
    answer, and a different one from "does not exist" -- a 404 would tell a
    DBA their rule name was wrong when the truth may be that the rule has
    never matched anything, which is exactly what this screen exists to
    surface.

    Args:
        request: The HTTP request; drives the language switch.
        rule_name: The rule to follow.

    Returns:
        The page HTML.

    Example::

        GET /ui/rules/not-null-email
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    return _framed(
        rule_history_page(
            rule_name=rule_name,
            history=get_rule_history(_store_path(), rule_name),
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/trends", tags=["screens"], response_class=HTMLResponse)
def screen_trends(request: Request) -> str:
    """Render the trends screen for the most recent successful run.

    Follows each column-level completeness metric of the newest successful run
    back through the store and draws one trend chart per metric, so a DBA sees
    how quality has been moving -- not only where it stands today.  A store with
    no successful run, or a run with no column metrics, renders the trends empty
    state rather than failing.

    Args:
        request: The HTTP request; drives the language switch.

    Returns:
        The page HTML.

    Example::

        GET /ui/trends
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    store = _store_path()
    runs = list_runs(store, status="success", limit=1)
    metric_trends: list[tuple[str, list[dict[str, Any]]]] = []
    if runs:
        metrics = get_run_metrics(store, run_id=runs[0]["run_id"], dimension="completeness")
        for metric in metrics:
            column = metric.get("column_name")
            if not column:
                continue
            trend = get_metric_score_trend(
                store,
                schema_name=metric.get("schema_name"),
                table_name=metric.get("table_name"),
                column_name=column,
                dimension="completeness",
            )
            metric_trends.append((f"{metric.get('table_name')}.{column}", trend))
    return _framed(
        trends_page(metric_trends=metric_trends, language=language),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/fleet", tags=["screens"], response_class=HTMLResponse)
def screen_fleet(request: Request) -> str:
    """Render the fleet view: aggregated health across connections.

    One row per connection -- run counts, failures, and the newest run's
    status -- so a DBA watching many databases sees which ones are healthy
    without opening each one.

    Args:
        request: The HTTP request; drives the language switch.

    Returns:
        The page HTML.

    Example::

        GET /ui/fleet
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    return _framed(
        fleet_page(fleet=get_fleet_summary(_store_path()), language=language),
        switch,
        _screen_theme(request),
        live=True,
    )


@app.get("/ui/search", tags=["screens"], response_class=HTMLResponse)
def screen_search(
    request: Request,
    q: Annotated[str, Query(description="The substring to find")] = "",
) -> str:
    """Render the search screen: tables, rules and runs whose names match.

    An empty query prompts rather than searching everything -- a store with
    thousands of tables would answer "everything", which is the same as
    saying nothing.

    Args:
        request: The HTTP request; drives the language switch.
        q: The substring to find.

    Returns:
        The page HTML.

    Example::

        GET /ui/search?q=customers
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    query = q.strip()
    results = search_entities(_store_path(), query) if query else {}
    return _framed(
        search_page(query=query, results=results, language=language),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/tables/{table_name}", tags=["screens"], response_class=HTMLResponse)
def screen_table(
    request: Request,
    table_name: str,
    schema: Annotated[str | None, Query(description="Narrow to one schema")] = None,
) -> str:
    """Render one table's dossier: runs, latest column stats, latest issues.

    An unknown or never-profiled table is a page that says so, not a 404:
    "DQT has never profiled this" is an answer about the table's history,
    consistent with how the rule history screen treats a rule that never
    matched.

    Args:
        request: The HTTP request; drives the language switch.
        table_name: The table the dossier is about.
        schema: Optional schema qualifier.

    Returns:
        The page HTML.

    Example::

        GET /ui/tables/customers?schema=main
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    schema_name = schema or None
    dossier = get_table_dossier(_store_path(), table_name, schema_name=schema_name)
    return _framed(
        dossier_page(
            table_name=table_name,
            schema_name=schema_name,
            dossier=dossier,
            language=language,
        ),
        switch,
        _screen_theme(request),
    )


@app.get("/ui/wall", tags=["screens"], response_class=HTMLResponse)
def screen_wall(request: Request) -> str:
    """Render the wallboard: every connection's state at a glance, needs first.

    The fleet table is the detail view; this is the screen-on-a-wall view --
    tiles coloured by the newest run's state and freshness, attention-getting
    states first, refreshing itself every 60 seconds. The staleness window
    comes from ``DQT_HEALTH_MAX_AGE_HOURS`` (the same knob the
    ``/health/ready`` endpoint uses); a broken value falls back to the
    default -- a human page must render, and ``/health/ready`` is the
    surface that reports a bad value.

    Args:
        request: The HTTP request; drives the language switch.

    Returns:
        The page HTML.

    Example::

        GET /ui/wall
    """
    language = _screen_language(request)
    switch = _lang_switch(request, language)
    max_age_hours, _, _ = _health_config()
    return _framed(
        wall_page(
            fleet=get_fleet_summary(_store_path()),
            max_age_hours=max_age_hours,
            language=language,
        ),
        switch,
        _screen_theme(request),
    )
