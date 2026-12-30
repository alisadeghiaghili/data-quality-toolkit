"""Rendering external analyses into the HTML report, B3.

This also closes `NEW-E` in ``docs/BACKLOG.md``: ``external_analyses`` existed
as a field that nothing read. A field nothing reads is a promise nothing
keeps, and it had been carrying that status since the data model was written.

The panel is conditional by design. DQT must be fully usable without any
sibling analyser, so a report for a run that never called a bridge must not
mention one -- an empty "Missing Data" heading would suggest the analysis ran
and found nothing, which is a different claim from its not having run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from dqt.bridges import ColumnMissingness, MissingnessReport
from dqt.bridges.missingly import attach_missingly_result
from dqt.bridges.veridist import attach_veridist_result
from dqt.common.models import PipelineResult
from dqt.sql.reports import generate_html_report


def _render(result: PipelineResult, tmp_path: Path) -> str:
    """Render *result* to HTML and return the file's contents.

    Args:
        result: Pipeline result to render.
        tmp_path: pytest temporary directory.

    Returns:
        The rendered HTML as text.

    Example:
        html = _render(_result(), tmp_path)
    """
    return generate_html_report(result, tmp_path / "report.html").read_text(encoding="utf-8")


def _result() -> PipelineResult:
    """Build an otherwise-empty successful run.

    Returns:
        A PipelineResult with no metrics, issues, or external analyses.

    Example:
        html = _render(_result(), tmp_path)
    """
    return PipelineResult(
        run_id="run-001",
        connection_id="conn-a",
        started_at=datetime(2026, 9, 4, 10, 0, tzinfo=UTC),
        ended_at=datetime(2026, 9, 4, 10, 1, tzinfo=UTC),
        status="success",
    )


def test_no_panel_when_no_bridge_ran(tmp_path: Path) -> None:
    """A report without external analyses says nothing about them.

    Silence and "we looked and found nothing" are different claims, and only
    one of them is true here.
    """
    html = _render(_result(), tmp_path)

    assert "Missing Data" not in html
    assert "missingly" not in html


def test_panel_appears_and_attributes_the_analyser(tmp_path: Path) -> None:
    """When a bridge ran, its findings render and are credited to it.

    Attribution is not decoration. A completeness figure DQT computed and one
    a sibling package computed carry different warranties, and a reader who
    cannot tell them apart will attribute both to DQT.

    Ground truth: 2 missing of 8 sampled rows renders as 25%.
    """
    result = _result()
    attach_missingly_result(
        result,
        MissingnessReport(
            analyzer="missingly",
            schema_name="main",
            table_name="customers",
            sampled_rows=8,
            columns=(ColumnMissingness(column_name="email", missing_count=2, missing_ratio=0.25),),
        ),
    )

    html = _render(result, tmp_path)

    assert "Missing Data" in html
    assert "missingly" in html
    assert "main.customers" in html
    assert "email" in html
    assert "25" in html


def test_panel_states_that_the_figures_come_from_a_sample(tmp_path: Path) -> None:
    """The sampled row count is shown, because it bounds every claim above it.

    A 25% missing rate measured on 8 sampled rows of a 40-million-row table is
    an estimate. Rendering the ratio without the sample size would present an
    estimate as a census.
    """
    result = _result()
    attach_missingly_result(
        result,
        MissingnessReport(
            analyzer="missingly",
            schema_name=None,
            table_name="orders",
            sampled_rows=1000,
            columns=(ColumnMissingness(column_name="ref", missing_count=10, missing_ratio=0.01),),
        ),
    )

    html = _render(result, tmp_path)

    assert "1000" in html or "1,000" in html


def test_panel_renders_the_analyser_notes(tmp_path: Path) -> None:
    """The analyser's own caveats reach the page, escaped like the rest.

    A missingness report can carry free-text notes (a small sample, a skipped
    diagnostic); they are part of what the analyser said, so the panel shows
    them — escaped, because they originated outside DQT like every other
    value in this section.
    """
    result = _result()
    attach_missingly_result(
        result,
        MissingnessReport(
            analyzer="missingly",
            schema_name=None,
            table_name="t",
            sampled_rows=5,
            columns=(ColumnMissingness(column_name="a", missing_count=1, missing_ratio=0.2),),
            notes=("sample too small for a stable estimate",),
        ),
    )

    html = _render(result, tmp_path)

    assert "sample too small for a stable estimate" in html


def test_panel_escapes_values_from_the_analyser(tmp_path: Path) -> None:
    """External data is escaped before it reaches the page.

    Everything in this panel originates outside DQT -- column names come from
    the user's database and the payload passes through a third-party package.
    The report is an HTML file a DBA opens in a browser, so an unescaped
    column name is a script-injection vector reaching a human.
    """
    result = _result()
    attach_missingly_result(
        result,
        MissingnessReport(
            analyzer="missingly",
            schema_name=None,
            table_name="t",
            sampled_rows=1,
            columns=(
                ColumnMissingness(
                    column_name="<script>alert(1)</script>",
                    missing_count=1,
                    missing_ratio=1.0,
                ),
            ),
        ),
    )

    html = _render(result, tmp_path)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def _veridist_analysis(**overrides: object) -> dict[str, object]:
    """Build a veridist fit payload, with any field overridden.

    Args:
        **overrides: Fields to replace in the base payload.

    Returns:
        A plain dict shaped like ``run_veridist``'s output.

    Example:
        analysis = _veridist_analysis(fit_succeeded=False)
    """
    analysis: dict[str, object] = {
        "analyzer": "veridist",
        "schema_name": "main",
        "table_name": "orders",
        "column_name": "amount",
        "status_column": None,
        "family": "lognormal",
        "sampled_rows": 100,
        "null_count": 5,
        "event_count": 90,
        "censored_count": 5,
        "fit_succeeded": True,
        "converged": True,
        "parameters": {"mu_log": 1.5, "sigma_log": 0.4},
        "log_likelihood": -12.5,
        "notes": [],
    }
    analysis.update(overrides)
    return analysis


def _render_lang(result: PipelineResult, tmp_path: Path, language: str) -> str:
    """Render *result* in *language* and return the HTML text.

    Args:
        result: Pipeline result to render.
        tmp_path: pytest temporary directory.
        language: ``"en"`` or ``"fa"``.

    Returns:
        The rendered HTML as text.

    Example:
        html = _render_lang(result, tmp_path, "fa")
    """
    path = generate_html_report(result, tmp_path / f"report_{language}.html", language=language)
    return path.read_text(encoding="utf-8")


def test_veridist_block_renders_the_fit_in_english(tmp_path: Path) -> None:
    """A veridist result renders under its own heading, not "Missing Data"."""
    result = _result()
    attach_veridist_result(result, _veridist_analysis())

    html = _render_lang(result, tmp_path, "en")

    assert "Distribution fit" in html
    assert "veridist" in html
    assert "main.orders.amount" in html
    assert "lognormal" in html
    # The fitted parameters reach the page.
    assert "mu_log=1.5" in html
    # A distribution fit is not a missingness panel.
    assert "Missing Data" not in html


def test_veridist_block_renders_in_persian_right_to_left(tmp_path: Path) -> None:
    """The Persian report is RTL and its veridist labels are Persian."""
    result = _result()
    attach_veridist_result(result, _veridist_analysis())

    html = _render_lang(result, tmp_path, "fa")

    assert '<html lang="fa" dir="rtl">' in html
    assert "برازش توزیع" in html
    assert "رویدادها" in html  # Events
    assert "سانسور‌شده" in html  # Censored
    # Data stays data: the column key and family survive the RTL layout.
    assert "main.orders.amount" in html
    assert "lognormal" in html


def test_veridist_fit_failure_reaches_the_page(tmp_path: Path) -> None:
    """A fit that did not succeed is reported, with its code, not dropped."""
    result = _result()
    attach_veridist_result(
        result,
        _veridist_analysis(
            fit_succeeded=False,
            converged=False,
            parameters={},
            log_likelihood=None,
            notes=["veridist fit did not succeed: INVALID_SUPPORT"],
        ),
    )

    html = _render_lang(result, tmp_path, "en")

    assert "INVALID_SUPPORT" in html


def test_veridist_block_escapes_payload_values(tmp_path: Path) -> None:
    """External payload values are escaped like the missingness panel's."""
    result = _result()
    attach_veridist_result(
        result,
        _veridist_analysis(
            table_name="<script>alert(1)</script>",
            column_name="x",
        ),
    )

    html = _render_lang(result, tmp_path, "en")

    assert "<script>alert(1)</script>" not in html


def test_veridist_block_degrades_on_malformed_payloads(tmp_path: Path) -> None:
    """``external_analyses`` is a public field; a hand-built one must not crash.

    A payload missing ``converged`` renders its cell as ``n/a`` rather than
    guessing, and a non-dict entry is skipped -- the report still renders the
    well-formed fits beside them. Degrading gracefully is the honest response
    to a field DQT does not control the shape of.
    """
    result = _result()
    result.external_analyses["veridist"] = {
        "main.t.partial": {"family": "lognormal", "column_name": "c"},
        "main.t.junk": "not-a-dict",
    }

    html = _render_lang(result, tmp_path, "en")

    assert "lognormal" in html
    assert "n/a" in html  # the missing converged cell, and the absent counts
