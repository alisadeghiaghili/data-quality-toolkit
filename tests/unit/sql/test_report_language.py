"""The HTML report honours its language — the CONVENTIONS claim, proved.

`docs/CONVENTIONS-DQT.md` describes the Reports facet as "bilingual EN/FA".
Before this file existed that was true of the PDF only: `generate_html_report`
had no language parameter at all and every reader-facing string in the HTML
was hardcoded English. This is the code fix the honesty gate asks for — the
claim is kept true by making the artifact bilingual, not by weakening the
document.

Ground truth here is the rendered file, read back from disk: a report is an
artifact a DBA opens in a browser, so the assertions are on the bytes the
browser receives (direction, Persian words, LTR-wrapped identifiers), with
every expected string derived by hand from `dqt.i18n.TRANSLATIONS` — the
closed glossary — and never from a second rendering of the code under test.

Persian fixtures are mandatory, not optional (`AGENTS.md`): the identifier
tests use a ZWNJ-bearing Persian table name, because that is the shape that
breaks a bidirectional algorithm first.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dqt.cli import _build_pipeline_config, main
from dqt.common.models import (
    ConnectionConfig,
    DQIssue,
    DQMetric,
    PipelineResult,
    RunStatus,
    StageError,
)
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.reports import generate_html_report
from dqt.viz import scorecard


def _result(
    *,
    status: RunStatus = "success",
    stage_errors: list[StageError] | None = None,
    table_name: str = "orders",
    column_name: str = "email",
) -> PipelineResult:
    """Build a small run result to render.

    Args:
        status: Run status to record.
        stage_errors: Stage failures to attach, or None for none.
        table_name: Table name the metric and issue carry.
        column_name: Column name the metric and issue carry.

    Returns:
        A PipelineResult ready for :func:`generate_html_report`.

    Example:
        html = generate_html_report(_result(status="failed"), language="fa")
    """
    moment = datetime(2026, 9, 5, 9, 0, tzinfo=UTC)
    return PipelineResult(
        run_id="run-lang-1",
        connection_id="conn-1",
        started_at=moment,
        ended_at=moment,
        status=status,
        metrics=[
            DQMetric(
                run_id="run-lang-1",
                dimension="completeness",
                score=0.5,
                schema_name="main",
                table_name=table_name,
                column_name=column_name,
                value=2.0,
            )
        ],
        issues=[
            DQIssue(
                issue_id="i-1",
                run_id="run-lang-1",
                dimension="completeness",
                severity="error",
                message="Column 'email' has 2 NULL value(s).",
                schema_name="main",
                table_name=table_name,
                column_name=column_name,
            )
        ],
        stage_errors=stage_errors or [],
    )


def _render(result: PipelineResult, tmp_path: Path, **kwargs: object) -> str:
    """Render *result* to a file and return the HTML it wrote.

    Args:
        result: The run to render.
        tmp_path: Directory to write into.
        **kwargs: Forwarded to :func:`generate_html_report` (``language``).

    Returns:
        The report's text, read back from disk as UTF-8.

    Example:
        html = _render(_result(), tmp_path, language="fa")
    """
    written = generate_html_report(result, output_path=tmp_path / "report.html", **kwargs)  # type: ignore[arg-type]
    return written.read_text(encoding="utf-8")


class TestPersianDocumentDirection:
    """The document says rtl, because a browser inferring direction from the
    first characters it sees gets it wrong on a page that mixes Persian prose
    with Latin identifiers — which is every page here."""

    def test_a_fa_report_is_laid_out_right_to_left(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path, language="fa")
        assert '<html lang="fa" dir="rtl">' in html

    def test_an_en_report_is_not(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path)
        assert "dir=" not in html.split("</head>", 1)[0]
        assert '<html lang="en">' in html


class TestPersianReportWords:
    """Every reader-facing heading, status and severity word is Persian in a
    fa report — the expected strings are the glossary's own rows, checked
    against the file the reader opens."""

    def test_headings_are_persian(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path, language="fa")
        assert "گزارش کیفیت دادهٔ DQT" in html  # h1
        assert "خلاصهٔ اجرا" in html  # Run Summary
        assert "حکم قوانین" in html  # Rule Verdicts
        assert "خلاصهٔ جدول‌ها" in html  # Table Summary
        assert "متریک‌های ستون" in html  # Column Metrics

    def test_the_run_status_word_is_translated(self, tmp_path: Path) -> None:
        """A failed run must read as failed in Persian, not in English —
        the badge is where the reader looks first."""
        html = _render(_result(status="failed"), tmp_path, language="fa")
        assert "ناموفق" in html
        assert ">failed<" not in html

    def test_the_severity_word_is_translated(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path, language="fa")
        assert "خطا" in html

    def test_the_empty_issues_sentence_is_translated(self, tmp_path: Path) -> None:
        result = _result()
        result.issues.clear()
        html = _render(result, tmp_path, language="fa")
        assert "هیچ مسئله‌ای تشخیص داده نشد." in html

    def test_chart_titles_are_translated(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path, language="fa")
        assert "مسائل بر حسب بُعد" in html
        assert "کیفیت بر حسب بُعد" in html

    def test_the_document_title_is_translated(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path, language="fa")
        assert "<title>گزارش DQT - run-lang-1</title>" in html


class TestEnglishIsUnchanged:
    """The additive parameter defaults to today's artifact: an en report is
    the report that existed before, byte-for-byte in its strings."""

    def test_english_headings_are_the_english_ones(self, tmp_path: Path) -> None:
        html = _render(_result(), tmp_path)
        assert "DQT Data Quality Report" in html
        assert "Run Summary" in html
        assert "Rule Verdicts" in html
        assert "Table Summary" in html
        assert "Column Metrics" in html
        assert "No issues detected." not in html  # this result carries an issue

    def test_english_status_word_is_untranslated(self, tmp_path: Path) -> None:
        html = _render(_result(status="failed"), tmp_path)
        assert ">failed<" in html

    def test_explicit_en_matches_the_default(self, tmp_path: Path) -> None:
        """The default is not a special path of its own — it is ``en``."""
        first = _render(_result(), tmp_path / "a", language="en")
        second = _render(_result(), tmp_path / "b")
        assert first == second

    def test_an_unrecognised_status_renders_as_itself(self, tmp_path: Path) -> None:
        """The badge's documented fallback: a status outside the closed set
        has no glossary row, so it renders as itself with the error styling
        rather than crashing the render or borrowing a wrong word.

        ``PipelineResult`` is a dataclass — the ``RunStatus`` literal is a
        typing contract, not a runtime guard — so a hand-built result can
        carry one, and the report must survive it.
        """
        result = _result(status="weird")  # type: ignore[arg-type]
        html = _render(result, tmp_path)
        assert ">weird<" in html
        assert 'class="badge err"' in html


class TestIdentifiersStayLeftToRight:
    """Mirror the layout, not the data: a Persian report wraps the database's
    own names so the bidirectional algorithm cannot reorder them. The fixture
    carries a ZWNJ (``سفارش‌ها``) — the shape that breaks first."""

    PERSIAN_TABLE = "سفارش‌ها"

    def test_fa_report_wraps_identifiers(self, tmp_path: Path) -> None:
        html = _render(
            _result(table_name=self.PERSIAN_TABLE, column_name="ایمیل_کاربر"),
            tmp_path,
            language="fa",
        )
        assert '<span dir="ltr">' in html
        # The wrapped form carries the name; the bare form does not.
        assert '<span dir="ltr">سفارش‌ها</span>' in html
        assert f"<td>{self.PERSIAN_TABLE}</td>" not in html

    def test_en_report_leaves_identifiers_bare(self, tmp_path: Path) -> None:
        html = _render(_result(table_name=self.PERSIAN_TABLE), tmp_path)
        assert f"<td>{self.PERSIAN_TABLE}</td>" in html
        assert '<span dir="ltr">' not in html


class TestScorecardSpeaksTheReportLanguage:
    """The scorecard's own words ("not measured", "(approximate)") follow the
    report, because an unmeasured dimension is the common case and an English
    phrase inside a Persian page is exactly the gap the glossary exists to
    prevent."""

    def test_default_english_is_unchanged(self) -> None:
        assert "not measured" in scorecard("timeliness", score=None).text

    def test_fa_unmeasured_is_persian(self) -> None:
        assert "اندازه‌گیری نشده" in scorecard("timeliness", score=None, language="fa").text

    def test_fa_approximate_is_persian(self) -> None:
        text = scorecard("timeliness", score=0.5, approximate=True, language="fa").text
        assert "(تقریبی)" in text


class TestPipelineAndCliCarryTheLanguage:
    """The parameter has to reach the artifact the way a user drives it:
    through the pipeline constructor and through ``dqt profile``."""

    def test_pipeline_report_language_reaches_the_file(
        self, make_sqlite_db, tmp_path: Path
    ) -> None:
        db = make_sqlite_db(
            "lang.db",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT); "
            "INSERT INTO customers VALUES (1, 'a@b.c');",
        )
        pipeline = DQTPipeline(
            connection_config=ConnectionConfig(id="lang", dsn=f"sqlite:///{db}", read_only=True),
            pipeline_config=_build_pipeline_config(
                argparse.Namespace(schema=None, connection_id="lang"), {}
            ),
            store_path=tmp_path / "runs.db",
            report_dir=tmp_path / "reports",
            report_language="fa",
        )
        _result, report_path = pipeline.run()  # type: ignore[misc]
        assert report_path is not None
        assert 'dir="rtl"' in report_path.read_text(encoding="utf-8")

    def test_cli_language_flag_reaches_the_html_report(
        self, make_sqlite_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = make_sqlite_db(
            "lang_cli.db",
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT); "
            "INSERT INTO customers VALUES (1, 'a@b.c');",
        )
        report_dir = tmp_path / "reports"
        argv = [
            "dqt",
            "profile",
            "--dsn",
            f"sqlite:///{db}",
            "--report-dir",
            str(report_dir),
            "--store",
            str(tmp_path / "runs.db"),
            "--language",
            "fa",
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit):
            main()
        reports = list(report_dir.glob("*.html"))
        assert len(reports) == 1
        html = reports[0].read_text(encoding="utf-8")
        assert '<html lang="fa" dir="rtl">' in html
        assert "خلاصهٔ اجرا" in html


class TestStageErrorsSectionSpeaksTheLanguage:
    """A degraded run explains itself in the report's language — the section
    exists so a DBA can act, and an English paragraph in a Persian page is
    not actionable for the reader it is addressed to."""

    def test_fa_stage_errors_are_persian(self, tmp_path: Path) -> None:
        html = _render(
            _result(
                status="partial",
                stage_errors=[
                    StageError(stage="rules", exception_type="RuntimeError", message="boom")
                ],
            ),
            tmp_path,
            language="fa",
        )
        assert "خطاهای مرحله" in html
        assert "این مرحله\u200cها کامل نشدند" in html
        assert ">boom<" in html  # the message is data, not prose
