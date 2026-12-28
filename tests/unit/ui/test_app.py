"""Grounded unit tests for the read-only HTTP surface, ``dqt.ui.app`` (NEW-D).

`docs/CONVENTIONS-DQT.md` calls this surface read-only. That was an unbacked
claim: nothing tested it. ``test_api_exposes_no_mutating_route`` makes it a
checked property instead, which matters more here than anywhere else in the
codebase -- this is the one component designed to be reachable over a network.

Expectations come from the literal fixture in ``client``: four metrics, three
of them ``completeness`` with scores 1.0, 0.5 and 0.0, and two issues, across
tables ``orders`` and ``customers``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="the ui extra is not installed")

from fastapi.testclient import TestClient  # noqa: E402

import dqt  # noqa: E402
from dqt.common.models import DQIssue, DQMetric, PipelineResult  # noqa: E402
from dqt.common.storage import RunStore  # noqa: E402
from dqt.ui.app import app  # noqa: E402

RUN_ID = "run-001"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Point the app at a store seeded with one hand-known run.

    Args:
        tmp_path: pytest temporary directory.
        monkeypatch: pytest monkeypatch fixture, used to set DQT_STORE_PATH.

    Yields:
        A TestClient bound to the app reading that store.

    Example:
        response = client.get("/health")
    """
    db = tmp_path / "runs.db"
    store = RunStore(db_path=db)
    store.init_schema()

    def metric(dimension: str, score: float, table: str, column: str | None = None) -> DQMetric:
        return DQMetric(
            run_id=RUN_ID,
            dimension=dimension if dimension in {"completeness"} else None,
            metric_name=None if dimension in {"completeness"} else dimension,
            score=score,
            schema_name="main",
            table_name=table,
            column_name=column,
            value=score,
            metadata={},
        )

    def issue(severity: str, table: str, column: str) -> DQIssue:
        return DQIssue(
            issue_id=f"{RUN_ID}:{table}:{column}",
            run_id=RUN_ID,
            dimension="completeness",
            severity=severity,  # type: ignore[arg-type]
            message=f"Column '{column}' contains NULL values.",
            evidence={"null_count": 1, "row_count": 2},
            schema_name="main",
            table_name=table,
            column_name=column,
            rule_name=None,
        )

    store.save_run(
        PipelineResult(
            run_id=RUN_ID,
            connection_id="conn-a",
            started_at=datetime(2026, 9, 4, 10, 0, tzinfo=UTC),
            ended_at=datetime(2026, 9, 4, 10, 1, tzinfo=UTC),
            status="success",
            metrics=[
                metric("completeness", 1.0, "orders", "id"),
                metric("completeness", 0.5, "orders", "email"),
                metric("completeness", 0.0, "customers", "phone"),
                metric("row_count", 1.0, "orders"),
            ],
            issues=[
                issue("warning", "orders", "email"),
                issue("error", "customers", "phone"),
            ],
        )
    )
    monkeypatch.setenv("DQT_STORE_PATH", str(db))
    yield TestClient(app)


def test_health_reports_the_active_store(client: TestClient) -> None:
    """The liveness probe names the store it is actually reading.

    Reporting the resolved path, not just ``ok``, is what makes the probe
    useful: a UI pointed at the wrong store is otherwise indistinguishable
    from one pointed at an empty one.
    """
    body = client.get("/health").json()

    assert body["status"] == "ok"
    assert body["store"].endswith("runs.db")


def test_health_ready_reports_healthy_for_a_fresh_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run inside the window is Healthy with a 200. The window is set wide
    enough that the fixed fixture run is fresh on any real clock."""
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "1000000")

    response = client.get("/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "Healthy"
    assert set(body) == {"status", "totalDuration", "entries"}
    assert body["entries"]["run store"]["status"] == "Healthy"
    assert body["entries"]["latest run"]["status"] == "Healthy"


def test_health_ready_is_503_with_json_when_the_pipeline_is_silent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale pipeline is Unhealthy -- and the body is still parsed JSON:
    the monitoring agent reads the report on failure responses too."""
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "0.000001")

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["status"] == "Unhealthy"
    assert "not running" in body["entries"]["latest run"]["description"]


def test_health_ready_publishes_a_configuration_entry_when_env_is_broken(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value that does not parse is reported, not crashed on."""
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "abc")

    response = client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "Unhealthy"
    entry = body["entries"]["configuration"]
    assert entry["status"] == "Unhealthy"
    assert "DQT_HEALTH_MAX_AGE_HOURS" in entry["description"]


def test_health_ready_rejects_a_non_positive_window(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "-5")

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert "greater than zero" in response.json()["entries"]["configuration"]["description"]


def test_health_ready_rejects_a_non_numeric_score_floor(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_HEALTH_MIN_SCORE", "abc")

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert "between 0 and 1" in response.json()["entries"]["configuration"]["description"]


def test_health_ready_validates_the_score_floor_range(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_HEALTH_MIN_SCORE", "1.5")

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert "between 0 and 1" in response.json()["entries"]["configuration"]["description"]


def test_health_ready_adds_the_score_floor_entry_when_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "1000000")
    monkeypatch.setenv("DQT_HEALTH_MIN_SCORE", "0.5")

    response = client.get("/health/ready")
    body = response.json()

    assert "score floor" in body["entries"]
    # The fixture run stores column-level metrics, no run-level rollups: the
    # floor check reports what it found -- nothing to judge.
    assert body["entries"]["score floor"]["status"] == "Unhealthy"
    assert response.status_code == 503


def test_health_ready_follows_the_token_gate(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With DQT_UI_TOKEN set, the readiness route demands it like every route
    but /health -- the contract says to configure authentication with the
    monitoring owner separately, and the token gate is that configuration."""
    monkeypatch.setenv("DQT_UI_TOKEN", "wall-probe-token")
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "1000000")

    anonymous = client.get("/health/ready")
    assert anonymous.status_code == 401

    authorized = client.get("/health/ready", headers={"Authorization": "Bearer wall-probe-token"})
    assert authorized.status_code == 200


def test_the_overview_renders_in_persian_when_asked(client: TestClient) -> None:
    """?lang=fa drives the whole page: RTL layout and translated words.

    The language is a query string, not a script -- the screen is usable
    with JavaScript disabled (PLAN-VIZ-UI §2.4)."""
    html = client.get("/ui?lang=fa").text

    assert 'dir="rtl"' in html
    assert "نمای کلی" in html


def test_an_unknown_language_falls_back_to_english(client: TestClient) -> None:
    """An unrecognized ?lang= is ignored, not guessed at."""
    html = client.get("/ui?lang=de").text

    assert 'dir="rtl"' not in html
    assert "Overview" in html


@pytest.mark.parametrize(
    "path",
    [
        "/ui",
        "/ui/trends",
        "/ui/fleet",
        "/ui/wall",
        "/ui/runs/run-001",
        "/ui/runs/run-001/columns",
        "/ui/runs/run-001/issues",
        "/ui/runs/run-001/rules",
        "/ui/rules/no-such-rule",
    ],
)
def test_every_screen_carries_a_language_switch(client: TestClient, path: str) -> None:
    """The switch is on every screen, and points at the same screen in the
    other language -- discoverability is the point of the feature."""
    html = client.get(path).text

    assert "lang-switch" in html
    assert "lang=fa" in html


def test_the_language_switch_keeps_other_query_params(client: TestClient) -> None:
    """Toggling language on a filtered page must not lose the filter: the
    href carries the path, the other lang, and every other param."""
    html = client.get("/ui/runs/run-001/issues?severity=error&lang=en").text

    assert "lang=fa" in html
    assert "severity=error" in html


def test_the_language_switch_sits_above_the_content(client: TestClient) -> None:
    """The switch is frame, not content: it renders at the top of the body,
    before whatever the page function produced."""
    html = client.get("/ui/wall").text

    assert html.index("lang-bar") < html.index('class="wall"')


def test_the_theme_query_parameter_opens_the_screen_dark(client: TestClient) -> None:
    """?theme=dark is shareable without scripts -- the same philosophy as
    ?lang: a link to a screen is a link to that screen as it looks."""
    html = client.get("/ui?theme=dark").text

    assert '<html data-theme="dark"' in html


def test_an_unknown_theme_is_ignored(client: TestClient) -> None:
    html = client.get("/ui?theme=banana").text

    assert "<html " in html
    assert "<html data-theme" not in html


def test_the_overview_and_fleet_refresh_themselves(client: TestClient) -> None:
    """The two screens a DBA leaves open on a second monitor re-fetch
    themselves; the script swaps the body and keeps the scroll position."""
    assert 'data-live="60"' in client.get("/ui").text
    assert 'data-live="60"' in client.get("/ui/fleet").text


def test_other_screens_do_not_refresh_themselves(client: TestClient) -> None:
    """Refresh is for the screens meant to stay open; reading a run is a
    deliberate act and should not change under the reader. (The script
    mentions data-live on every page -- it is the script that reads the
    attribute -- so the assertion is on the body tag, not the string.)"""
    assert "<body data-live" not in client.get("/ui/trends").text


def test_every_screen_carries_a_theme_toggle_and_bootstrap(client: TestClient) -> None:
    """The toggle exists only when JS does: hidden by default, shown by the
    html.js class the pre-paint bootstrap adds. The bootstrap reads the URL,
    then localStorage, then the OS preference -- in that order."""
    html = client.get("/ui").text

    assert "theme-toggle" in html
    assert "prefers-color-scheme" in html
    assert "html.js .theme-toggle" in html


def test_an_empty_store_renders_the_overview_empty_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh install has no runs: the overview says so instead of
    crashing -- and it still carries its frame, because the empty branch is
    a branch like any other."""
    db = tmp_path / "empty.db"
    RunStore(db_path=db).init_schema()
    monkeypatch.setenv("DQT_STORE_PATH", str(db))

    html = TestClient(app).get("/ui").text

    assert "No runs recorded" in html
    assert "lang-switch" in html


def test_the_grouped_issues_route_renders(client: TestClient) -> None:
    """The fixture run carries two issues on two tables: two groups, and a
    link back to the full list."""
    html = client.get("/ui/runs/run-001/issues/grouped").text

    assert "Grouped issues" in html
    assert 'href="/ui/runs/run-001/issues"' in html


def test_the_compare_screen_prompts_without_params(client: TestClient) -> None:
    """The fixture has one run: the form asks for two instead of comparing
    nothing."""
    html = client.get("/ui/compare").text

    assert "At least two runs" in html


def test_the_compare_screen_renders_a_comparison(client: TestClient) -> None:
    """Comparing the fixture run with itself: zero deltas, nothing new,
    nothing resolved -- the honest result of comparing a run to itself."""
    html = client.get("/ui/compare?a=run-001&b=run-001").text

    assert "Compare runs" in html
    assert "No new issues" in html


def test_the_overview_filters_to_one_connection(client: TestClient, tmp_path: Path) -> None:
    """?connection= shows that connection's runs -- the per-database view a
    fleet of databases needs, seeded here as a second connection."""
    RunStore(db_path=tmp_path / "runs.db").save_run(
        PipelineResult(
            run_id="run-002",
            connection_id="conn-b",
            started_at=datetime(2026, 9, 5, 10, 0, tzinfo=UTC),
            ended_at=datetime(2026, 9, 5, 10, 1, tzinfo=UTC),
            status="success",
        )
    )

    html = client.get("/ui?connection=conn-b").text

    assert "run-002" in html
    assert "run-001" not in html


def test_the_search_screen_prompts_without_a_query(client: TestClient) -> None:
    html = client.get("/ui/search").text

    assert "Type a table, rule or run name." in html


def test_the_search_screen_finds_a_seeded_table(client: TestClient) -> None:
    html = client.get("/ui/search?q=orders").text

    assert "/ui/tables/orders" in html


def test_the_dossier_screen_renders_for_a_seeded_table(client: TestClient) -> None:
    html = client.get("/ui/tables/orders").text

    assert "orders" in html
    assert "run-001" in html


def test_the_dossier_screen_says_so_for_an_unknown_table(client: TestClient) -> None:
    html = client.get("/ui/tables/ghosts").text

    assert "has not been profiled" in html


def test_every_screen_carries_a_search_form(client: TestClient) -> None:
    html = client.get("/ui").text

    assert 'action="/ui/search"' in html
    assert 'name="q"' in html


def test_the_run_page_links_tables_to_their_dossiers(client: TestClient) -> None:
    html = client.get("/ui/runs/run-001").text

    assert "/ui/tables/orders" in html


def test_runs_endpoint_returns_the_seeded_run(client: TestClient) -> None:
    """One run was seeded, so the collection has exactly one member."""
    response = client.get("/runs")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["run_id"] == RUN_ID
    assert body[0]["connection_id"] == "conn-a"


def test_the_fleet_screen_lists_each_connection(client: TestClient) -> None:
    """The fleet view aggregates per connection; the fixture seeded conn-a."""
    html = client.get("/ui/fleet").text

    assert "conn-a" in html
    assert "Fleet" in html


def test_the_wall_screen_lists_connections(client: TestClient) -> None:
    """The wallboard renders one tile per connection; the fixture seeded
    conn-a (with a run old enough to be stale under the default window --
    the tile is red and says so, which is the wall doing its job)."""
    html = client.get("/ui/wall").text

    assert "conn-a" in html
    assert 'class="tile err"' in html
    assert 'http-equiv="refresh"' in html


def test_the_wall_screen_renders_with_a_broken_env(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The human page falls back to the default window when the environment
    is broken -- it must render; /health/ready is the surface that reports
    a bad value."""
    monkeypatch.setenv("DQT_HEALTH_MAX_AGE_HOURS", "abc")

    response = client.get("/ui/wall")

    assert response.status_code == 200
    assert "conn-a" in response.text


def test_run_detail_averages_only_completeness(client: TestClient) -> None:
    """The summary endpoint reports the hand-derived completeness mean.

    Ground truth: completeness scores 1.0, 0.5 and 0.0 average to 0.5. The
    ``row_count`` metric scores 1.0 and must be excluded; including it would
    give 0.625, so the fixture discriminates between the two implementations.
    """
    body = client.get(f"/runs/{RUN_ID}").json()

    assert body["overall_completeness"] == 0.5
    assert body["metric_count"] == 4
    assert body["issue_count"] == 2


def test_unknown_run_is_404_not_a_200_carrying_an_error(client: TestClient) -> None:
    """A missing run is an HTTP error, not a 200 with an error field.

    The data-access layer returns ``{"error": ...}``; the HTTP layer must
    translate that into a status code. A 200 body containing an error is the
    kind of thing a UI silently renders as an empty dashboard.
    """
    response = client.get("/runs/does-not-exist")

    assert response.status_code == 404


def test_tables_endpoint_is_sorted_and_deduplicated(client: TestClient) -> None:
    """Ground truth: ``orders`` appears in three metrics, ``customers`` in one."""
    assert client.get(f"/runs/{RUN_ID}/tables").json() == ["customers", "orders"]


def test_metrics_and_issues_endpoints_filter(client: TestClient) -> None:
    """Query parameters select the hand-known subsets rather than being ignored."""
    assert len(client.get(f"/runs/{RUN_ID}/metrics").json()) == 4
    assert len(client.get(f"/runs/{RUN_ID}/metrics?dimension=completeness").json()) == 3
    assert len(client.get(f"/runs/{RUN_ID}/metrics?table_name=orders").json()) == 3

    assert len(client.get(f"/runs/{RUN_ID}/issues").json()) == 2
    errors = client.get(f"/runs/{RUN_ID}/issues?severity=error").json()
    assert [i["table_name"] for i in errors] == ["customers"]


def test_api_exposes_no_mutating_route(client: TestClient) -> None:
    """The surface is read-only, and this is what makes that a fact.

    ``docs/CONVENTIONS-DQT.md`` describes this API as read-only. Until now
    nothing enforced it, so the next endpoint added could have quietly made
    the description false. DQT connects to production databases; a write
    route reachable over HTTP is the highest-consequence mistake available in
    this package.
    """
    mutating = {"POST", "PUT", "PATCH", "DELETE"}
    offenders = [
        (route.path, sorted(route.methods & mutating))
        for route in app.routes
        if getattr(route, "methods", None) and route.methods & mutating
    ]

    assert offenders == []


def test_app_version_matches_the_package_version() -> None:
    """The advertised API version must be the package version.

    A hardcoded version drifts the moment the package is bumped, and an API
    that misreports its own version is a claim that contradicts the code --
    exactly what ``docs/HONESTY-GATE.md`` exists to prevent. The value is
    served in the OpenAPI document, so consumers pin against it.
    """
    assert app.version == dqt.__version__


# ---------------------------------------------------------------------------
# The HTML screens (VIZ-3)
# ---------------------------------------------------------------------------
#
# The pages themselves are pure and tested in test_pages.py without a server.
# What is left for a live app is the part only routing can get wrong: that a
# URL exists, that it serves HTML rather than JSON, and that a run which does
# not exist says so instead of rendering an empty page that looks like a
# healthy one.


class TestTheScreensAreServed:
    """Routing only. The rendering is asserted in test_pages.py."""

    def test_the_overview_is_served_as_html(self, client: TestClient) -> None:
        """The entry point a DBA actually opens."""
        response = client.get("/ui")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "<!DOCTYPE html>" in response.text

    def test_a_run_has_its_own_page(self, client: TestClient) -> None:
        """Overview to run is the first step of the drill-down path."""
        response = client.get(f"/ui/runs/{RUN_ID}")

        assert response.status_code == 200
        assert RUN_ID in response.text

    def test_a_run_s_issues_have_their_own_page(self, client: TestClient) -> None:
        """Run to issues is the second step, and the last one that exists."""
        response = client.get(f"/ui/runs/{RUN_ID}/issues")

        assert response.status_code == 200
        assert "Issues" in response.text

    def test_an_unknown_run_is_a_404_rather_than_an_empty_page(self, client: TestClient) -> None:
        """An empty run page reads as a run that went perfectly.

        Which is the same defect as a failed run rendering green, reached by
        a different route: the page has to distinguish "nothing wrong" from
        "nothing here".
        """
        assert client.get("/ui/runs/no-such-run").status_code == 404

    def test_the_json_api_still_answers(self, client: TestClient) -> None:
        """The screens are added beside the JSON, not instead of it.

        Anything already reading /runs keeps working; `VIZ-3` only adds a
        second way to look at the same store.
        """
        response = client.get("/runs")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")


class TestTheRulesScreensAreServed:
    """Routing for `VIZ-6`. The rendering is asserted in test_rules_page.py."""

    def test_a_run_s_rules_have_a_page(self, client: TestClient) -> None:
        """Reached from the run, which is where a DBA is when they ask."""
        response = client.get(f"/ui/runs/{RUN_ID}/rules")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")

    def test_a_rule_has_a_history_page(self, client: TestClient) -> None:
        """Not scoped to a run: history is the question that spans them."""
        response = client.get("/ui/rules/not-null-email")

        assert response.status_code == 200
        assert "not-null-email" in response.text

    def test_an_unknown_run_s_rules_are_a_404(self, client: TestClient) -> None:
        """Consistent with the other run-scoped screens."""
        assert client.get("/ui/runs/no-such-run/rules").status_code == 404

    def test_a_rule_that_never_ran_is_a_page_rather_than_a_404(self, client: TestClient) -> None:
        """ "Never ran" is an answer, and a different one from "does not exist".

        A 404 would tell a DBA their rule name was wrong, when the truth may
        be that the rule has never matched a run -- which is exactly the
        condition this screen was built to surface.
        """
        response = client.get("/ui/rules/never-ran")

        assert response.status_code == 200
        assert "never-ran" in response.text
