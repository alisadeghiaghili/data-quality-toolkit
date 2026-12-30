"""
HTML report generator for DQT SQL pipelines.

This module produces a self-contained HTML report from a PipelineResult.
The report is DBA-oriented and shows:
- Run summary (run_id, status, started/ended, duration).
- Per-table completeness scores and row counts.
- Per-column null counts and completeness scores.
- Detected issues grouped by severity.

The output is a single HTML file with inline CSS; no external dependencies.
"""

from __future__ import annotations

import html
import json
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dqt._html import Raw, document, element, table
from dqt._theme import STYLESHEET
from dqt.common.models import ColumnResult, DQMetric, PipelineResult, get_args_of_dq_dimension
from dqt.exceptions import ConfigurationError
from dqt.i18n import Language, is_rtl, ltr_span, translate
from dqt.sql.monitoring import RunDiff
from dqt.viz import Chart, bar_chart, scorecard, severity_indicator

#: The UTC timestamp format the report stamps its run times with
#: (S1192: one definition, not three).
_UTC_STAMP_FORMAT = "%Y-%m-%d %H:%M:%S UTC"

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def generate_html_report(
    result: PipelineResult,
    output_path: Path | str | None = None,
    language: Language = "en",
) -> Path:
    """Generate a self-contained HTML DQ report from a PipelineResult.

    The report includes a run summary, per-table completeness scores, per-column
    null counts, and a grouped issue list.  It is written to *output_path*; if
    not supplied a file named ``dqt_report_<run_id>.html`` is created in the
    current working directory.

    Args:
        result: Completed PipelineResult from ``DQTPipeline.run()``.
        output_path: Optional destination path for the HTML file.
        language: ``"en"`` or ``"fa"``. A ``"fa"`` report is laid out
            right-to-left and every reader-facing word comes from the closed
            glossary in :mod:`dqt.i18n`; database identifiers stay
            left-to-right inside it, because a reordered ``orders.customer_id``
            is a different table. Data is data in both languages.

    Returns:
        The resolved ``Path`` of the written report file.

    Example:
        path = generate_html_report(result, output_path="/tmp/report.html")
        print(f"Report written to {path}")
    """
    if output_path is None:
        output_path = Path.cwd() / f"dqt_report_{result.run_id}.html"
    output_path = Path(output_path)
    # Create the directory rather than raising FileNotFoundError from
    # write_text. RunStore already does this for its own file, and a caller
    # who names a path is asking for the file to be there.
    output_path.parent.mkdir(parents=True, exist_ok=True)

    html_content = _render(result, language)
    output_path.write_text(html_content, encoding="utf-8")
    return output_path


def _json_default(value: Any) -> str:
    """Coerce the values ``json.dumps`` cannot serialize on its own.

    A datetime becomes its ISO-8601 form; everything else — Decimal most
    importantly — becomes ``str()``, which for a Decimal is the exact
    decimal string: the same policy the metric metadata and the issue
    evidence follow. A value this function could not describe honestly does
    not reach a run export: PipelineResult's fields are dataclasses, lists,
    dicts, strings, numbers, booleans, None, datetime and Decimal.

    Args:
        value: The object json.dumps could not serialize.

    Returns:
        The string form.

    Example:
        assert _json_default(Decimal("10.55")) == "10.55"
    """
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def export_run_json(result: PipelineResult) -> str:
    """Serialize a completed run to machine-readable JSON.

    The whole :class:`~dqt.common.models.PipelineResult` — run identity and
    status, timing, stage errors, tables, metrics, issues and the per-rule
    summaries — as one JSON document: for CI to consume, a dashboard to
    load, or a diff to be taken between two runs. Keys are sorted and the
    document indented, so two exports of the same run diff cleanly.

    What is deliberately NOT here: the HTML report's presentation (scores
    decorated as badges) — the export carries the numbers, not their
    rendering. Bounded failing-row samples (parity 1.6b) will arrive as
    evidence entries when they exist; this serializes what the run produced,
    nothing more.

    Args:
        result: The completed run.

    Returns:
        The JSON document text (no trailing newline; a caller writing it to
        a file adds one).

    Example:
        text = export_run_json(result)
        assert json.loads(text)["run_id"] == result.run_id
    """
    return json.dumps(asdict(result), indent=2, sort_keys=True, default=_json_default)


def generate_report(
    result: PipelineResult, output_path: Path | str | None = None
) -> dict[str, str]:
    """Compatibility wrapper used by the pipeline orchestrator.

    Writes the HTML report and returns a small descriptor dictionary so the
    pipeline stage interface remains uniform.

    Args:
        result: Completed PipelineResult.
        output_path: Optional destination path.

    Returns:
        Dict with keys ``status``, ``run_id``, and ``report_path``.

    Example:
        descriptor = generate_report(result)
    """
    path = generate_html_report(result, output_path=output_path)
    return {
        "status": result.status,
        "run_id": result.run_id,
        "report_path": str(path),
    }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ColumnReportRow:
    """One profiled column, as both renderers describe it.

    Named rather than positional on purpose. A shared ``list[object]`` is
    the arrangement where inserting a statistic silently shifts every field
    after it in one renderer and not the other -- and both would still
    typecheck, still run, and quietly mislabel every column in the report.

    Attributes:
        schema_name: Schema the column belongs to.
        table_name: Table the column belongs to.
        column_name: The column.
        db_type: Its database type, or ``"n/a"``.
        semantic_type: What classification recognised it as, or ``"n/a"``.
        null_count: NULL values, or ``"n/a"`` when not measured.
        distinct_count: Distinct values, or ``"n/a"``.
        minimum: Smallest value, or ``"n/a"``.
        maximum: Largest value, or ``"n/a"``.
        mean: Arithmetic mean, or ``"n/a"`` for a type with no mean.
        completeness: Score in ``[0, 1]``.

    Example:
        row = ColumnReportRow(
            schema_name="main",
            table_name="customers",
            column_name="email",
            db_type="TEXT",
            semantic_type="email",
            null_count=1,
            distinct_count=3,
            minimum="a@x.com",
            maximum="z@x.com",
            mean="n/a",
            completeness=0.75,
        )
    """

    schema_name: str
    table_name: str
    column_name: str
    db_type: str
    semantic_type: str
    null_count: object
    distinct_count: object
    minimum: object
    maximum: object
    mean: object
    completeness: float


def _column_report_row(column: ColumnResult, metric: DQMetric | None) -> ColumnReportRow:
    """Build one column's report row, applying the ``n/a`` defaults once.

    Split out of :func:`column_rows` so the iteration stays an iteration and
    the per-column defaults live in one place — the row builder's conditionals
    belong to the row builder, not to the loop that finds the columns.

    Args:
        column: The profiled column this row describes.
        metric: Its completeness metric, or None when none was produced.

    Returns:
        The report row, undecorated.

    Example:
        row = _column_report_row(column, metric)
    """
    null_count = int(metric.value) if metric and metric.value is not None else "n/a"
    statistics = metric.metadata if metric and metric.metadata else {}
    return ColumnReportRow(
        schema_name=column.schema_name,
        table_name=column.table_name,
        column_name=column.column_name,
        db_type=column.db_type or "n/a",
        semantic_type=column.semantic_type or "n/a",
        null_count=null_count,
        distinct_count=_statistic(statistics, "distinct_count"),
        minimum=_statistic(statistics, "min_value"),
        maximum=_statistic(statistics, "max_value"),
        mean=_statistic(statistics, "mean_value"),
        completeness=(metric.score if metric and metric.score is not None else 1.0),
    )


def column_rows(result: PipelineResult) -> list[ColumnReportRow]:
    """Return one row per profiled column, as plain values.

    Shared by both renderers so that *what* a report describes is decided
    once. Values are undecorated -- a score is a float, not a badge -- and
    each renderer applies its own presentation.

    When `F1` added the mean and the distinct count, a second
    hand-maintained column list is exactly where they would have gone
    missing.

    Args:
        result: The completed run.

    Returns:
        One :class:`ColumnReportRow` per column, tables in name order.

    Example:
        rows = column_rows(result)
    """
    rows: list[ColumnReportRow] = []
    for _key, table_result in sorted(result.tables.items()):
        for column in table_result.columns:
            metric = _metric_lookup(
                result.metrics,
                "completeness",
                schema=column.schema_name,
                table=column.table_name,
                column=column.column_name,
            )
            rows.append(_column_report_row(column, metric))
    return rows


#: Cached across calls so the woff2 is decoded once per process rather than
#: once per report.
_CONVERTED_FONT: Path | None = None


def _import_pdf_backend() -> Any:
    """Import the PDF library, or explain which extra provides it.

    Follows the pattern the SQL Server dialect uses for ``pyodbc``: a bare
    ``ModuleNotFoundError`` tells a DBA nothing about what to install.

    Returns:
        The ``fpdf`` module.

    Raises:
        ConfigurationError: If the extra is not installed.

    Example:
        fpdf = _import_pdf_backend()
    """
    try:
        import fpdf
    except ImportError as error:
        raise ConfigurationError(
            "Writing a PDF needs the 'pdf' extra, which is not installed. "
            "Install it with: pip install 'dqt[pdf]'"
        ) from error
    return fpdf


def _pdf_font_path() -> Path:
    """Return a TrueType copy of the report font, converting once per process.

    The package ships Vazirmatn as ``woff2`` because that is what the HTML
    report embeds. No PDF library accepts a web font, so it is converted
    here -- by ``fonttools``, which the PDF backend already depends on, so
    the conversion costs no extra dependency and no second font asset ships.
    Reusing the same font is what keeps the two reports from disagreeing
    about which typeface they are.

    Written to a temporary directory rather than beside the packaged font.
    The first version wrote into the installed package, which works in a
    development checkout and fails wherever ``site-packages`` is read-only
    -- a container image, a system install, a locked-down server. It also
    left an untracked file in the source tree.

    Returns:
        Path to a ``.ttf``, created on first use and reused thereafter.

    Raises:
        ConfigurationError: If the conversion fails.

    Example:
        path = _pdf_font_path()
    """
    global _CONVERTED_FONT
    if _CONVERTED_FONT is not None and _CONVERTED_FONT.exists():
        return _CONVERTED_FONT

    source = Path(__file__).resolve().parents[1] / "fonts" / "Vazirmatn-Regular.woff2"
    target = Path(tempfile.gettempdir()) / "dqt-Vazirmatn-Regular.ttf"

    if not target.exists():
        try:
            from fontTools.ttLib import TTFont

            font = TTFont(str(source))
            # Clearing the flavor turns a web font back into a plain
            # TrueType one; the glyph data itself is untouched.
            font.flavor = None
            font.save(str(target))
        except Exception as error:  # noqa: BLE001 - the cause is what matters
            raise ConfigurationError(
                f"Could not prepare the report font for PDF output: {error}"
            ) from error

    _CONVERTED_FONT = target
    return target


def _pdf_sample_sections(
    result: PipelineResult,
) -> list[tuple[str, list[str], list[dict[str, Any]]]]:
    """The sample blocks a PDF report renders, decided once.

    Which issues carry samples (the ones whose rule opted in and failed),
    what each block is called (the rule, or the table when the rule is
    unnamed, plus the issue's location), and which columns the block shows
    (the sample rows' own keys — the evidence decides, the renderer does
    not). Extracted from :func:`generate_pdf_report` so the decision is
    testable without reading glyph ids back out of a compressed PDF stream:
    an embedded Unicode font writes text as glyph indices, and a test that
    greps the bytes would be testing the font, not the feature.

    Args:
        result: The completed run.

    Returns:
        One ``(heading, columns, rows)`` triple per issue carrying
        ``sample_rows``; empty for a run whose rules never opted in.

    Example:
        sections = _pdf_sample_sections(result)
        assert all(heading.startswith("Sample rows") for heading, _, _ in sections)
    """
    sections: list[tuple[str, list[str], list[dict[str, Any]]]] = []
    for issue in result.issues:
        evidence = issue.evidence if isinstance(issue.evidence, dict) else {}
        samples = evidence.get("sample_rows")
        if not isinstance(samples, list) or not samples:
            continue
        columns = [str(name) for name in samples[0]]
        label = issue.rule_name or issue.table_name or "issue"
        where = f" ({issue.table_name}.{issue.column_name})" if issue.table_name else ""
        sections.append((f"Sample rows — {label}{where}", columns, list(samples)))
    return sections


def generate_pdf_report(
    result: PipelineResult,
    output_path: Path | str | None = None,
    language: Language = "en",
) -> Path:
    """Write a printable PDF of a completed run.

    A companion to :func:`generate_html_report` rather than a copy of it:
    the HTML report is the interactive artifact, this is the one that goes
    in an email to somebody who will never run DQT. Both describe the same
    columns, because :func:`column_rows` decides that once.

    Text shaping is enabled, which is what makes Persian render as joined
    letters in the right order rather than as disconnected forms.

    Args:
        result: Completed PipelineResult from ``DQTPipeline.run()``.
        output_path: Destination file, or a directory to name a file in.
            Defaults to ``dqt_report_<run_id>.pdf`` in the working
            directory.
        language: ``"en"`` or ``"fa"``. Only affects the headings; the data
            is the data.

    Returns:
        The resolved path of the written file.

    Raises:
        ConfigurationError: If the ``pdf`` extra is not installed.

    Example:
        path = generate_pdf_report(result, "report.pdf")
    """
    fpdf = _import_pdf_backend()

    destination = Path(output_path) if output_path else Path.cwd()
    if destination.is_dir():
        destination = destination / f"dqt_report_{result.run_id}.pdf"

    document = fpdf.FPDF(orientation="L", unit="mm", format="A4")
    document.set_auto_page_break(auto=True, margin=12)
    document.add_font("vazirmatn", "", str(_pdf_font_path()))
    document.set_font("vazirmatn", size=9)
    # HarfBuzz shaping. Without it Persian renders as isolated letter forms
    # in visual order, which is legible to nobody.
    document.set_text_shaping(True)
    document.add_page()

    title = translate("report_title", language)
    document.set_font_size(16)
    document.cell(text=title, new_x="LMARGIN", new_y="NEXT")
    document.set_font_size(9)
    document.cell(
        text=(
            f"Run {result.run_id}  |  status: {result.status}  |  "
            f"{len(result.tables)} table(s), {len(result.issues)} issue(s)"
        ),
        new_x="LMARGIN",
        new_y="NEXT",
    )
    document.ln(4)

    _pdf_table(
        document,
        ["Schema", "Table", "Column", "Type", "Semantic", "Nulls", "Distinct", "Score"],
        [
            [
                row.schema_name,
                row.table_name,
                row.column_name,
                row.db_type,
                row.semantic_type,
                row.null_count,
                row.distinct_count,
                f"{row.completeness:.2f}",
            ]
            for row in column_rows(result)
        ],
    )

    if result.issues:
        document.ln(4)
        document.set_font_size(12)
        document.cell(text="Issues", new_x="LMARGIN", new_y="NEXT")
        document.set_font_size(9)
        _pdf_table(
            document,
            ["Severity", "Table", "Column", "Dimension", "Message"],
            [
                [
                    issue.severity,
                    issue.table_name or "",
                    issue.column_name or "",
                    issue.dimension or "",
                    issue.message,
                ]
                for issue in result.issues
            ],
            widths=(22, 34, 30, 38, 150),
        )

    # Sample failing rows (Phase 1.6c): the evidence's sample_rows, rendered
    # under the issues table — the PDF companion to the HTML report's sample
    # blocks. Which issues carry samples, and what each block says, is
    # decided in _pdf_sample_sections so the decision is testable without
    # reading glyph ids back out of a compressed stream.
    for label, columns, rows in _pdf_sample_sections(result):
        document.ln(3)
        document.set_font_size(10)
        document.cell(text=label, new_x="LMARGIN", new_y="NEXT")
        document.set_font_size(9)
        _pdf_table(
            document,
            ["#"] + columns,
            [[index + 1] + [row.get(name) for name in columns] for index, row in enumerate(rows)],
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    document.output(str(destination))
    return destination


def _pdf_table(
    document: Any,
    headers: list[str],
    rows: list[list[object]],
    widths: tuple[float, ...] | None = None,
) -> None:
    """Draw one table into a PDF document.

    Cells are truncated rather than wrapped. A profile report is a wide,
    scannable grid; a wrapped message turns every row into three and makes
    the page unreadable, and the HTML report remains the place to read a
    long message in full.

    Args:
        document: The open ``FPDF`` document.
        headers: Column headings.
        rows: Rows of values.
        widths: Column widths in millimetres, or None to divide evenly.

    Returns:
        None.

    Example:
        _pdf_table(document, ["A"], [["1"]])
    """
    available = document.w - 2 * document.l_margin
    if widths is None:
        widths = tuple(available / len(headers) for _ in headers)

    document.set_font_size(8)
    for header, width in zip(headers, widths, strict=True):
        document.cell(width, 6, header, border=1)
    document.ln()

    for row in rows:
        for value, width in zip(row, widths, strict=True):
            text = "" if value is None else str(value)
            # Roughly two characters per millimetre at this size. Measuring
            # each string would be exact and would cost a text-shaping pass
            # per cell, which is the wrong trade for a printable summary.
            limit = max(3, int(width / 1.7))
            if len(text) > limit:
                text = text[: limit - 1] + "\u2026"
            document.cell(width, 5, text, border=1)
        document.ln()


def _score_badge(score: float) -> Raw:
    """Render a score as a bar and a percentage.

    Drawn by :func:`dqt.viz.scorecard` rather than by hand, so the report and
    the pages that come later cannot drift apart. The text equivalent rides
    beside the bar, which is where the accessibility requirement is actually
    met.

    Args:
        score: A value in ``[0, 1]``.

    Returns:
        The badge markup.

    Example:
        assert "50%" in _score_badge(0.5)
    """
    card = scorecard("score", score=score)
    return Raw(
        card.svg + element("span", card.text.removeprefix("score: "), attrs={"class": "badge"})
    )


#: How each run status is rendered: CSS class, and the word the reader sees.
#:
#: The word matters more than the colour. A report that renders a failed run
#: as a healthy one is worse than no report, and the three statuses have to
#: stay three -- "something went wrong" and "everything went wrong" lead to
#: different decisions.
_STATUS_CLASSES: dict[str, str] = {"success": "ok", "partial": "warn", "failed": "err"}


def _ident(value: object, language: Language) -> object:
    """Keep a database identifier in reading order inside an RTL report.

    ``orders.customer_id`` reordered by a bidirectional algorithm is not a
    translation of anything -- it is a different table name, and printing one
    is worse than printing it in the wrong language. In an ``en`` report the
    value passes through untouched; in a ``fa`` report it is wrapped so the
    browser keeps it left-to-right beside the Persian prose.

    Args:
        value: The identifier, or None/"" when the field is empty.
        language: The report's language.

    Returns:
        The wrapped markup for RTL reports, the value itself otherwise.

    Example:
        assert _ident("orders", "en") == "orders"
    """
    if value is None or value == "" or not is_rtl(language):
        return value
    return Raw(ltr_span(value))


def _status_badge(status: str, language: Language = "en") -> Raw:
    """Render a run's status as a labelled badge.

    Args:
        status: One of ``"success"``, ``"partial"`` or ``"failed"``. An
            unrecognised value is rendered as an error rather than silently
            styled as healthy.
        language: The report's language. The status word follows it; an
            unrecognised status has no glossary row and renders as itself.

    Returns:
        An HTML span carrying the status word as text, so the meaning does
        not depend on the colour. Returned as :class:`Raw` like every other
        badge here -- escaped, the markup would render as literal text and
        the CSS class would never reach the page.

    Example:
        assert "failed" in str(_status_badge("failed"))
    """
    try:
        word = translate(status, language)
    except KeyError:
        word = status
    return Raw(
        f'<span class="badge {_STATUS_CLASSES.get(status, "err")}">{html.escape(word)}</span>'
    )


def _statistic(metadata: dict[str, Any], key: str) -> object:
    """Render one column statistic, or ``n/a`` when it was not produced.

    A missing statistic is not a zero. A text column has no mean and a
    declined distinct count has no value, and rendering either as ``0``
    would state a number the profiler deliberately did not compute --
    indistinguishable, to a reader, from a column that genuinely averages
    zero or holds no distinct values.

    ``n/a`` is reused rather than invented here: the null-count cell already
    uses it for the same "not known" meaning.

    Args:
        metadata: The completeness metric's metadata mapping.
        key: Which statistic to read.

    Returns:
        The value, or the string ``"n/a"``.

    Example:
        assert _statistic({}, "mean_value") == "n/a"
    """
    value = metadata.get(key)
    return "n/a" if value is None else value


def _severity_badge(severity: str, language: Language = "en") -> Raw:
    """Render a severity as a shape and its word.

    Colour alone is unreadable to roughly 8% of men, and DBAs are exactly the
    audience that stares at these tables all day, so the mark and the label
    both carry the meaning. Unknown severities fall back to a plain label
    rather than raising: a report is rendered after the run, and refusing to
    draw one because a severity was unfamiliar would lose the whole page.

    Args:
        severity: The issue's severity.
        language: The report's language. The word follows it; the plain-label
            fallback for an unknown severity renders as itself, because a
            severity the indicator does not know is not a word the glossary
            has a row for either.

    Returns:
        The badge markup.

    Example:
        assert "error" in _severity_badge("error")
    """
    try:
        indicator = severity_indicator(severity)
    except ValueError:
        return element("span", severity, attrs={"class": "badge"})
    return Raw(
        indicator.svg + element("span", translate(severity, language), attrs={"class": "badge"})
    )


def _duration(started: datetime | None, ended: datetime | None) -> str:
    if started is None or ended is None:
        return "n/a"
    delta = ended - started
    secs = delta.total_seconds()
    if secs < 60:
        return f"{secs:.1f}s"
    return f"{int(secs // 60)}m {int(secs % 60)}s"


def _metric_lookup(
    metrics: list[DQMetric],
    dimension: str,
    schema: str | None = None,
    table: str | None = None,
    column: str | None = None,
) -> DQMetric | None:
    for m in metrics:
        if m.dimension != dimension:
            continue
        if schema is not None and m.schema_name != schema:
            continue
        if table is not None and m.table_name != table:
            continue
        if column is not None and m.column_name != column:
            continue
        return m
    return None


def _external_table_rows(tables: dict[str, Any]) -> str:
    """Build the ``<tr>`` rows for one analyser's tables.

    Split out of :func:`_external_section` so the section renderer stays a
    renderer and the row-building loops live in one place — the nesting here
    belongs to the rows, not to the section assembly (S3776).

    Args:
        tables: One analyser's table payloads, keyed by qualified name.

    Returns:
        The concatenated ``<tr>`` markup, empty when there is nothing to show.

    Example:
        rows = _external_table_rows(tables)
    """
    rows = ""
    for qualified_name, payload in sorted(tables.items()):
        sampled = payload.get("sampled_rows", "n/a")
        for column in payload.get("columns", []):
            ratio = column.get("missing_ratio")
            pct = f"{ratio * 100:.0f}%" if isinstance(ratio, int | float) else "n/a"
            rows += (
                "<tr>"
                f"<td>{html.escape(str(qualified_name))}</td>"
                f"<td>{html.escape(str(column.get('column_name', '')))}</td>"
                f"<td>{html.escape(str(column.get('missing_count', 'n/a')))}</td>"
                f"<td>{html.escape(pct)}</td>"
                f"<td>{html.escape(str(sampled))}</td>"
                "</tr>"
            )
        for note in payload.get("notes", []):
            rows += f'<tr><td colspan="5">{html.escape(str(note))}</td></tr>'
    return rows


def _is_veridist_payloads(payloads: dict[str, Any]) -> bool:
    """Report whether one analyser's payloads are veridist distribution fits.

    The two bridge payloads have different shapes -- a missingness report
    carries per-column ``columns``, a veridist result carries a ``family`` --
    and the section renders them differently. Detected by shape rather than by
    analyser name, so a future analyser reusing either shape renders correctly
    without this module learning its name.

    Args:
        payloads: One analyser's payloads, keyed by qualified name.

    Returns:
        True when any payload looks like a veridist fit.

    Example:
        assert _is_veridist_payloads({"main.t.c": {"family": "lognormal"}})
    """
    return any(isinstance(p, dict) and "family" in p for p in payloads.values())


def _veridist_block(analyzer: str, payloads: dict[str, Any], language: Language) -> str:
    """Render one veridist analyser's distribution fits as an HTML block.

    One row per fitted column: the family, the event and censoring counts,
    whether the fit converged, the fitted parameters, and the sample bounds.
    A fit that did not succeed carries its code in ``notes``, rendered as a
    spanning row rather than dropped -- a reader is owed the failure too.

    Args:
        analyzer: The analyser name (``"veridist"``), shown as the heading.
        payloads: Its per-column fit results, keyed by qualified column.
        language: The report's language; headings follow it, data stays data.

    Returns:
        An HTML block, or the empty string when there is nothing to show.

    Example:
        block = _veridist_block("veridist", payloads, "en")
    """
    rows = ""
    for qualified_name, payload in sorted(payloads.items()):
        if not isinstance(payload, dict):
            continue
        parameters = payload.get("parameters") or {}
        parameters_text = (
            ", ".join(f"{k}={v:.4g}" for k, v in parameters.items()) if parameters else "n/a"
        )
        converged = payload.get("converged")
        if converged is None:
            converged_text = "n/a"
        else:
            converged_text = translate("verdict_pass" if converged else "verdict_fail", language)
        rows += (
            "<tr>"
            f"<td>{html.escape(str(qualified_name))}</td>"
            f"<td>{html.escape(str(payload.get('family', 'n/a')))}</td>"
            f"<td>{html.escape(str(payload.get('event_count', 'n/a')))}</td>"
            f"<td>{html.escape(str(payload.get('censored_count', 'n/a')))}</td>"
            f"<td>{html.escape(converged_text)}</td>"
            f"<td>{html.escape(parameters_text)}</td>"
            f"<td>{html.escape(str(payload.get('sampled_rows', 'n/a')))}</td>"
            f"<td>{html.escape(str(payload.get('null_count', 'n/a')))}</td>"
            "</tr>"
        )
        for note in payload.get("notes", []):
            rows += f'<tr><td colspan="8">{html.escape(str(note))}</td></tr>'
    header = (
        f"<tr><th>{translate('column', language)}</th>"
        f"<th>{translate('distribution_family', language)}</th>"
        f"<th>{translate('event_count', language)}</th>"
        f"<th>{translate('censored_count', language)}</th>"
        f"<th>{translate('converged', language)}</th>"
        f"<th>{translate('fitted_parameters', language)}</th>"
        f"<th>{translate('rows_sampled', language)}</th>"
        f"<th>{translate('null_rows', language)}</th></tr>"
    )
    return (
        f"<h2>{html.escape(translate('distribution_fit', language))}</h2>"
        f"<h3>{html.escape(analyzer)}</h3>"
        f'<p class="meta">{html.escape(translate("external_analyser_note", language))}</p>'
        f"<table>{header}{rows}</table>"
    )


def _external_section(result: PipelineResult, language: Language = "en") -> str:
    """Render findings contributed by sibling analysers, or nothing.

    ``PipelineResult.external_analyses`` is written only by
    :mod:`dqt.bridges`; DQT core never populates it. When no bridge ran the
    section is omitted entirely rather than rendered empty, because an empty
    "Missing Data" heading would read as "we looked and found nothing", which
    is a different claim from not having looked.

    Every value here originates outside DQT -- column names come from the
    user's database and the payload has passed through a third-party package
    -- and the output is a file a DBA opens in a browser, so all of it is
    escaped.

    Args:
        result: Pipeline result whose external analyses to render.
        language: The report's language; headings and the analyser note
            follow it, identifiers stay data.

    Returns:
        An HTML section, or an empty string when there are none.

    Example:
        section = _external_section(result)
    """
    if not result.external_analyses:
        return ""

    blocks: list[str] = []
    for analyzer, payloads in sorted(result.external_analyses.items()):
        if _is_veridist_payloads(payloads):
            block = _veridist_block(analyzer, payloads, language)
        else:
            rows = _external_table_rows(payloads)
            if not rows:
                continue
            header = (
                f"<tr><th>{translate('table', language)}</th>"
                f"<th>{translate('column', language)}</th>"
                f"<th>{translate('missing_label', language)}</th>"
                f"<th>{translate('missing_percent', language)}</th>"
                f"<th>{translate('rows_sampled', language)}</th></tr>"
            )
            block = (
                f"<h2>{html.escape(translate('missing_data', language))}</h2>"
                f"<h3>{html.escape(analyzer)}</h3>"
                f'<p class="meta">{html.escape(translate("external_analyser_note", language))}</p>'
                f"<table>{header}{rows}</table>"
            )
        if block:
            blocks.append(block)
    return "".join(blocks)


def _stage_error_section(result: PipelineResult, language: Language = "en") -> str:
    """Render the stages that failed, or nothing at all.

    ``NEW-B`` gave a run the ability to report failure; this is where it
    reaches a person. A ``partial`` status with no explanation tells a DBA
    that something is wrong and nothing about what, and ``StageError.message``
    is written to be actionable, so dropping it wastes the part of a failure
    designed to be read.

    Returns nothing when there is nothing to say. An empty panel implies
    something is missing or broken -- the same rule the missingness panel
    follows.

    Args:
        result: The completed run.
        language: The report's language; the heading, the note and the column
            names follow it. Stage names and messages are data and stay as
            they were recorded.

    Returns:
        An HTML section, or the empty string when no stage failed.

    Example:
        assert _stage_error_section(clean_result) == ""
    """
    if not result.stage_errors:
        return ""

    rows = "".join(
        f"<tr><td>{html.escape(error.stage)}</td>"
        f"<td>{html.escape(error.exception_type)}</td>"
        f"<td>{html.escape(error.message)}</td></tr>"
        for error in result.stage_errors
    )
    return (
        f"<h2>{html.escape(translate('stage_errors', language))}</h2>"
        f"<p>{html.escape(translate('stage_errors_note', language))}</p>"
        f"<table><tr><th>{translate('stage_label', language)}</th>"
        f"<th>{translate('stage_error_kind', language)}</th>"
        f"<th>{translate('message', language)}</th></tr>"
        f"{rows}</table>"
    )


def _excluded_section(result: PipelineResult, language: Language = "en") -> str:
    """Render the tables the filters dropped, or nothing when none were.

    A run that excludes tables should say so.  Without this section a DBA who
    set ``exclude_tables: [tmp_*]`` cannot tell from the report whether the
    pattern caught anything or silently matched nothing -- the dropped tables
    simply never appear.  The reason beside each table makes the filter
    auditable instead of assumed.

    Returns nothing when nothing was excluded, the same rule the stage-error
    panel follows: an empty section implies something is missing.

    Args:
        result: The completed run.
        language: The report's language; the heading and column names follow
            it.  Table names and reasons are data and stay as recorded.

    Returns:
        An HTML section, or the empty string when no table was excluded.

    Example:
        assert _excluded_section(clean_result) == ""
    """
    if not result.excluded_tables:
        return ""

    rows = "".join(
        f"<tr><td>{html.escape(t.schema_name)}</td>"
        f"<td>{html.escape(t.table_name)}</td>"
        f"<td>{html.escape(t.reason)}</td></tr>"
        for t in result.excluded_tables
    )
    return (
        f"<h2>{html.escape(translate('excluded_tables', language))}</h2>"
        f"<table><tr><th>{translate('schema', language)}</th>"
        f"<th>{translate('table', language)}</th>"
        f"<th>{translate('reason', language)}</th></tr>"
        f"{rows}</table>"
    )


def _chart_block(chart: Chart) -> Raw:
    """Place a chart and its text equivalent on the page together.

    :class:`~dqt.viz.Chart` returns them as one value so the pair cannot be
    split; this is the other half of that -- putting the equivalent into the
    document rather than keeping it.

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


def _dimension_scores(result: PipelineResult) -> dict[str, float | None]:
    """Average each dimension's metrics, or report that none exist.

    Derived from ``PipelineResult.metrics`` -- the flat canonical list --
    rather than from the nested per-table views, which are navigation and
    would double-count.

    Every dimension in the vocabulary gets an entry, including the ones
    nothing measured. A report that lists only what it measured lets a reader
    assume the rest was fine, and DQT measures completeness today and little
    else.

    Args:
        result: The completed run.

    Returns:
        A score in ``[0, 1]`` per dimension, or None where nothing measured
        it.

    Example:
        scores = _dimension_scores(result)
    """
    scores: dict[str, float | None] = {}
    for dimension in sorted(get_args_of_dq_dimension()):
        measured = [
            metric.score
            for metric in result.metrics
            if metric.dimension == dimension and metric.score is not None
        ]
        scores[dimension] = sum(measured) / len(measured) if measured else None
    return scores


def _dimension_section(result: PipelineResult, language: Language = "en") -> Raw:
    """Render one scorecard per dimension.

    Args:
        result: The completed run.
        language: The report's language; the heading and each scorecard's
            label and fixed phrases follow it.

    Returns:
        The section markup.

    Example:
        section = _dimension_section(result)
    """
    cards = [
        _chart_block(scorecard(translate(dimension, language), score=score, language=language))
        for dimension, score in _dimension_scores(result).items()
    ]
    return element(
        "section",
        element("h2", translate("quality_by_dimension", language)),
        element("div", *cards, attrs={"class": "dqt-cards"}),
    )


def _issue_chart_section(result: PipelineResult, language: Language = "en") -> Raw:
    """Chart how many issues each dimension produced.

    Answers "where do I look first", which is the question an overview exists
    for. Counted from the canonical issue list.

    Args:
        result: The completed run.
        language: The report's language; the heading, the chart title and the
            dimension labels follow it.

    Returns:
        The section markup.

    Example:
        section = _issue_chart_section(result)
    """
    counts = Counter(issue.dimension for issue in result.issues)
    chart = bar_chart(
        # Keyed on the rendered string, because an issue may carry no
        # dimension -- a drift finding about a raw measurement does not --
        # and sorting None against str raises rather than ordering.
        [
            (
                translate(dimension, language) if dimension else translate("unspecified", language),
                float(count),
            )
            for dimension, count in sorted(counts.items(), key=lambda item: str(item[0] or ""))
        ],
        title=translate("issues_by_dimension", language),
    )
    return element(
        "section",
        element("h2", translate("issues_by_dimension", language)),
        _chart_block(chart),
    )


def _rule_section(result: PipelineResult, language: Language = "en") -> Raw:
    """Render the per-rule verdicts section.

    One row per rule evaluated: targets checked, failed, errored, the
    rule's verdict word, and the threshold tiers its issues reached (added
    2026-12-14, parity Phase 1.6a). HTML is explicitly outside the API
    freeze, so this section is free to evolve per release; what it must not
    do is hide a rule — a zero-target rule (a disabled one, or one whose
    scope matched nothing) still gets its row, because a rule that silently
    vanished is the NEW-Q pattern wearing a different hat.

    Args:
        result: The completed run.
        language: The report's language; the heading, column names and the
            three verdict words follow it. Rule names are identifiers and
            stay left-to-right in an RTL report.

    Returns:
        The section markup; a paragraph instead of a table when the run
        evaluated no rules.

    Example:
        section = _rule_section(result)
    """
    if not result.rules_run:
        return element(
            "section",
            element("h2", translate("rule_verdicts", language)),
            element("p", translate("no_rules", language)),
        )

    tiers_by_rule: dict[str, list[str]] = {}
    for issue in result.issues:
        if not issue.rule_name:
            continue
        tier = issue.evidence.get("threshold_tier")
        if tier:
            tiers = tiers_by_rule.setdefault(issue.rule_name, [])
            tier_text = str(tier)
            if tier_text not in tiers:
                tiers.append(tier_text)

    verdict_words = {"pass": "verdict_pass", "fail": "verdict_fail", "error": "error"}
    rows: list[list[object]] = []
    for run in result.rules_run:
        if run.targets_error:
            verdict = "error"
        elif run.targets_failed:
            verdict = "fail"
        else:
            verdict = "pass"
        tier_text = ", ".join(tiers_by_rule.get(run.rule_name, [])) or "-"
        rows.append(
            [
                _ident(run.rule_name, language),
                run.targets_checked,
                run.targets_failed,
                run.targets_error,
                translate(verdict_words[verdict], language),
                tier_text,
            ]
        )

    return element(
        "section",
        element("h2", translate("rule_verdicts", language)),
        table(
            [
                translate("rule", language),
                translate("targets_label", language),
                translate("failed_label", language),
                translate("errors_label", language),
                translate("verdict", language),
                translate("threshold_tiers", language),
            ],
            rows,
        ),
    )


def _table_summary_rows(result: PipelineResult, language: Language) -> list[list[object]]:
    """Build the Table Summary rows: one per table, with its load and score.

    Split out of :func:`_render` so the assembly function reads as assembly
    and the per-table aggregation — the row-count lookup, the completeness
    average, the issue count — lives in one place (S3776).

    Args:
        result: The completed run.
        language: The report's language; identifiers are wrapped for RTL.

    Returns:
        One row per table — schema, table, row count, average completeness,
        issue count — in table-name order.

    Example:
        rows = _table_summary_rows(result, "en")
    """
    table_rows: list[list[object]] = []
    for _key, table_result in sorted(result.tables.items()):
        schema = table_result.schema_name
        name = table_result.table_name
        row_count_metric = _metric_lookup(result.metrics, "row_count", schema=schema, table=name)
        row_count = (
            int(row_count_metric.value)
            if row_count_metric and row_count_metric.value is not None
            else "n/a"
        )
        column_scores = [
            metric.score
            for metric in result.metrics
            if metric.dimension == "completeness"
            and metric.schema_name == schema
            and metric.table_name == name
            and metric.column_name is not None
            and metric.score is not None
        ]
        average = sum(column_scores) / len(column_scores) if column_scores else 1.0
        issue_count = sum(
            1 for issue in result.issues if issue.schema_name == schema and issue.table_name == name
        )
        table_rows.append(
            [
                _ident(schema, language),
                _ident(name, language),
                row_count,
                _score_badge(average),
                issue_count,
            ]
        )
    return table_rows


def _sample_row_blocks(result: PipelineResult, language: Language) -> list[object]:
    """Build the sample-rows sections for issues that opted into carrying them.

    Split out of :func:`_render` so the assembly function reads as assembly
    and the per-issue sample extraction lives in one place (S3776). Only
    rules that opted in carry samples, so a run without them renders exactly
    the issues table it always did.

    Args:
        result: The completed run.
        language: The report's language.

    Returns:
        One section per issue with ``sample_rows`` evidence, in issue order;
        empty when no rule opted in.

    Example:
        blocks = _sample_row_blocks(result, "en")
    """
    sample_blocks: list[object] = []
    for issue in result.issues:
        evidence = issue.evidence if isinstance(issue.evidence, dict) else {}
        samples = evidence.get("sample_rows")
        if not isinstance(samples, list) or not samples:
            continue
        columns = list(samples[0].keys())
        label = issue.rule_name or issue.table_name or "issue"
        where = f" ({issue.table_name}.{issue.column_name})" if issue.table_name else ""
        suffix = f"{label}{where}"
        sample_blocks.append(
            element(
                "section",
                element(
                    "h3",
                    translate("sample_rows_label", language),
                    " — ",
                    _ident(suffix, language),
                ),
                table(
                    ["#"] + columns,
                    [
                        [index + 1] + [row.get(column) for column in columns]
                        for index, row in enumerate(samples)
                    ],
                ),
            )
        )
    return sample_blocks


def _render(result: PipelineResult, language: Language = "en") -> str:
    """Assemble the whole report.

    Every fragment is built through :mod:`dqt._html`, which escapes content
    unless it is declared markup -- so a table named ``<b>`` stays a table
    name without anyone remembering to say so.

    Args:
        result: The completed run.
        language: The report's language. Every reader-facing word is asked of
            the closed glossary; identifiers are wrapped so an RTL page keeps
            them in reading order; data is data.

    Returns:
        The document text.

    Example:
        html = _render(result)
    """
    started_str = result.started_at.strftime(_UTC_STAMP_FORMAT) if result.started_at else "n/a"
    ended_str = result.ended_at.strftime(_UTC_STAMP_FORMAT) if result.ended_at else "n/a"

    summary = table(
        [translate("field", language), translate("value", language)],
        [
            [translate("run_id", language), _ident(result.run_id, language)],
            [translate("status", language), _status_badge(result.status, language)],
            [translate("started_label", language), started_str],
            [translate("ended_label", language), ended_str],
            [translate("duration", language), _duration(result.started_at, result.ended_at)],
            [translate("tables_scanned", language), len(result.tables)],
            [translate("total_issues", language), len(result.issues)],
            [translate("total_metrics", language), len(result.metrics)],
        ],
    )

    table_rows = _table_summary_rows(result, language)

    # Built from the shared rows, decorated here. The renderer owns the
    # badge; what a report describes is decided once, in column_rows.
    rendered_column_rows: list[list[object]] = [
        [
            _ident(row.schema_name, language),
            _ident(row.table_name, language),
            _ident(row.column_name, language),
            _ident(row.db_type, language),
            _ident(row.semantic_type, language),
            row.null_count,
            row.distinct_count,
            row.minimum,
            row.maximum,
            row.mean,
            _score_badge(row.completeness),
        ]
        for row in column_rows(result)
    ]

    issue_rows: list[list[object]] = [
        [
            _severity_badge(issue.severity, language),
            _ident(issue.schema_name or "", language),
            _ident(issue.table_name or "", language),
            _ident(issue.column_name or "", language),
            issue.message,
        ]
        for issue in result.issues
    ]

    # Sample failing rows (Phase 1.6b): the evidence's sample_rows, rendered
    # under the issues table. Only rules that opted in carry them, so a run
    # without samples renders exactly the issues table it always did.
    sample_blocks = _sample_row_blocks(result, language)

    issue_children: list[object] = [element("h2", translate("issues", language))]
    if issue_rows:
        issue_children.append(
            table(
                [
                    translate("severity", language),
                    translate("schema", language),
                    translate("table", language),
                    translate("column", language),
                    translate("message", language),
                ],
                issue_rows,
            )
        )
    else:
        issue_children.append(element("p", translate("no_issues_detected", language)))
    issue_children.extend(sample_blocks)
    issue_section = element("section", *issue_children)

    generated_at = datetime.now(UTC).strftime(_UTC_STAMP_FORMAT)
    body = element(
        "div",
        element("h1", translate("report_h1", language)),
        element(
            "p",
            translate("generated", language),
            f" {generated_at} | {translate('run', language)}: ",
            _ident(result.run_id, language),
            attrs={"class": "meta"},
        ),
        element("h2", translate("run_summary", language)),
        summary,
        Raw(_excluded_section(result, language)),
        Raw(_stage_error_section(result, language)),
        _rule_section(result, language),
        _dimension_section(result, language),
        _issue_chart_section(result, language),
        element("h2", translate("table_summary", language)),
        table(
            [
                translate("schema", language),
                translate("table", language),
                translate("rows_label", language),
                translate("avg_completeness", language),
                translate("issues", language),
            ],
            table_rows,
        ),
        element("h2", translate("column_metrics", language)),
        table(
            [
                translate("schema", language),
                translate("table", language),
                translate("column", language),
                translate("type_label", language),
                translate("semantic_label", language),
                translate("null_count", language),
                translate("distinct_label", language),
                translate("min_label", language),
                translate("max_label", language),
                translate("mean_label", language),
                translate("completeness", language),
            ],
            rendered_column_rows,
        ),
        issue_section,
        Raw(_external_section(result, language)),
    )

    return document(
        title=f"{translate('document_title', language)} - {result.run_id}",
        body=body,
        css=STYLESHEET,
        language=language,
    )


def _delta_text(value: float | int | None) -> str:
    """Render a measured delta as a signed number, or an em dash when absent.

    Args:
        value: The delta, or ``None`` when one run did not measure the
            quantity.

    Returns:
        A signed number (three decimals for scores, plain for counts), or
        ``"—"`` for absent. Absent is never printed as zero: a declined
        distinct count and a zero distinct count are different facts.

    Example:
        assert _delta_text(-0.5) == "-0.500"
        assert _delta_text(None) == "—"
    """
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:+.3f}"
    return f"{value:+d}"


def _movement(base: object, target: object, language: Language) -> object:
    """Render one min/max movement as ``base -> target``, or the value alone.

    A min/max delta is not always a number -- text and dates order but do not
    subtract -- so the renderer shows the two stored values with an arrow
    between them, and collapses to the single value when they did not move.

    Args:
        base: The base run's stored value.
        target: The target run's stored value.
        language: The report's language; identifiers stay in reading order.

    Returns:
        The movement, as text. The arrow is the typographic one, because a
        plain ``->`` would be escaped to ``-&gt;`` inside a table cell and
        read as markup debris rather than movement.

    Example:
        assert _movement(1, 5, "en") == "1 → 5"
    """
    if base == target:
        return _ident(base, language)
    return f"{_ident(base, language)} → {_ident(target, language)}"


def render_diff_html(diff: RunDiff, language: Language = "en") -> str:
    """Render a run-to-run diff as a self-contained bilingual HTML page.

    The diff report is the run report's sibling: same document discipline --
    inlined stylesheet, every reader-facing word from :mod:`dqt.i18n`,
    identifiers wrapped for RTL -- but the content is what changed between
    two stored runs rather than what one run found.

    Args:
        diff: The :class:`~dqt.sql.monitoring.RunDiff` to render.
        language: ``"en"`` or ``"fa"``. A ``"fa"`` page is laid out
            right-to-left; data (ids, table names, messages) is data in both.

    Returns:
        A complete HTML document.

    Example:
        page = render_diff_html(compare_runs(store, "run-1", "run-2"), "en")
    """

    def named_list(keys: list[str]) -> Raw:
        return Raw("<ul>" + "".join(f"<li>{_ident(key, language)}</li>" for key in keys) + "</ul>")

    schema_children: list[object] = []
    for heading, keys in (
        (translate("tables_added", language), diff.tables_added),
        (translate("tables_removed", language), diff.tables_removed),
        (translate("columns_added", language), diff.columns_added),
        (translate("columns_removed", language), diff.columns_removed),
    ):
        if keys:
            schema_children.append(element("h3", heading))
            schema_children.append(named_list(keys))
    if not schema_children and not diff.row_count_deltas and not diff.column_deltas:
        schema_children.append(element("p", translate("no_changes", language)))

    column_rows = [
        [
            _ident(delta.schema_name, language),
            _ident(delta.table_name, language),
            _ident(delta.column_name, language),
            _delta_text(delta.score_delta),
            _delta_text(delta.null_count_delta),
            _delta_text(delta.distinct_count_delta),
            _movement(delta.min_value_base, delta.min_value_target, language),
            _movement(delta.max_value_base, delta.max_value_target, language),
        ]
        for delta in diff.column_deltas
    ]

    def issue_table(rows: list[dict[str, Any]], empty_key: str) -> object:
        if not rows:
            return element("p", translate(empty_key, language))
        return table(
            [
                translate("severity", language),
                translate("table", language),
                translate("column", language),
                translate("rule", language),
                translate("message", language),
            ],
            [
                [
                    _severity_badge(str(row["severity"]), language),
                    _ident(row["table_name"] or "", language),
                    _ident(row["column_name"] or "", language),
                    _ident(row["rule_name"] or "", language),
                    row["message"],
                ]
                for row in rows
            ],
        )

    body = element(
        "div",
        element("h1", translate("compare_runs", language)),
        element(
            "p",
            translate("base_run", language),
            ": ",
            _ident(diff.base_run_id, language),
            "  |  ",
            translate("target_run", language),
            ": ",
            _ident(diff.target_run_id, language),
            attrs={"class": "meta"},
        ),
        element("h2", translate("comparison_summary", language)),
        table(
            [translate("field", language), translate("value", language)],
            [
                [translate("tables_added", language), len(diff.tables_added)],
                [translate("tables_removed", language), len(diff.tables_removed)],
                [translate("columns_added", language), len(diff.columns_added)],
                [translate("columns_removed", language), len(diff.columns_removed)],
                [translate("column_changes", language), len(diff.column_deltas)],
                [translate("new_issues", language), len(diff.new_issues)],
                [translate("resolved_issues", language), len(diff.resolved_issues)],
            ],
        ),
        element("h2", translate("schema_changes", language)),
        *schema_children,
        element("h2", translate("row_count_changes", language)),
        table(
            [translate("table", language), translate("delta", language)],
            [
                [_ident(key, language), _delta_text(value)]
                for key, value in diff.row_count_deltas.items()
            ],
        ),
        element("h2", translate("column_changes", language)),
        table(
            [
                translate("schema", language),
                translate("table", language),
                translate("column", language),
                translate("score", language),
                translate("null_count", language),
                translate("distinct_label", language),
                translate("min_label", language),
                translate("max_label", language),
            ],
            column_rows,
        ),
        element("h2", translate("new_issues", language)),
        issue_table(diff.new_issues, "no_new_issues"),
        element("h2", translate("resolved_issues", language)),
        issue_table(diff.resolved_issues, "no_resolved_issues"),
    )

    title = f"{translate('document_title', language)} - {diff.base_run_id} -> {diff.target_run_id}"
    return document(
        title=title,
        body=body,
        css=STYLESHEET,
        language=language,
    )
