"""The JSON run export and the per-rule HTML section (Phase 1.6a).

Two artifacts, one source: :func:`~dqt.sql.reports.export_run_json` gives
CI and dashboards the whole ``PipelineResult`` as one machine-readable
document (sorted keys, indented, datetimes as ISO-8601, Decimals as exact
strings — the policies the rest of the package already follows), and the
report grows a **Rule Verdicts** section: one row per rule with its
targets, verdict word, and the threshold tiers its issues reached.

The HTML side is explicitly outside the API freeze, so the section may
evolve per release — but it must not hide a rule: a zero-target rule (a
disabled one, or one whose scope matched nothing) still gets its row,
because a rule that silently vanished is the NEW-Q pattern wearing a
different hat. That is tested, not asserted.

The failing-row samples of 1.6b are not here: they are engine work (a
bounded row extraction per expression) and will arrive as evidence entries
when they exist.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from dqt.common.models import (
    DQIssue,
    DQMetric,
    PipelineResult,
    RuleRunResult,
)
from dqt.sql.reports import export_run_json, generate_html_report

MOMENT = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def _result(
    *,
    rules: list[RuleRunResult] | None = None,
    issues: list[DQIssue] | None = None,
) -> PipelineResult:
    """Build a small run result to export and render.

    Args:
        rules: Per-rule summaries to attach.
        issues: Issues to attach.

    Returns:
        The result, with one metric carrying a Decimal and a datetime in
        its metadata so the serialization policies are exercised.

    Example:
        result = _result(rules=[RuleRunResult(...)])
    """
    return PipelineResult(
        run_id="run-export-1",
        connection_id="c",
        started_at=MOMENT,
        ended_at=MOMENT,
        status="success",
        metrics=[
            DQMetric(
                run_id="run-export-1",
                dimension="completeness",
                schema_name="main",
                table_name="orders",
                column_name="amount",
                score=1.0,
                metadata={"exact": Decimal("10.55"), "when": MOMENT},
            )
        ],
        issues=issues or [],
        rules_run=rules or [],
    )


def _issue(tier: str) -> DQIssue:
    """An issue carrying a threshold tier in its evidence.

    Args:
        tier: The ``threshold_tier`` value ("warn" or "fail").

    Returns:
        The issue.

    Example:
        issue = _issue("warn")
    """
    return DQIssue(
        issue_id="iss-1",
        run_id="run-export-1",
        dimension="completeness",
        severity="warning",
        message="Column 'email' has 3 NULL value(s).",
        evidence={"null_count": 3, "threshold_tier": tier},
        schema_name="main",
        table_name="orders",
        column_name="email",
        rule_name="not_null_email",
    )


class TestJsonExport:
    """The document is valid, complete, and diffable."""

    def test_the_export_carries_the_run_identity_and_shapes(self) -> None:
        payload = json.loads(export_run_json(_result()))
        assert payload["run_id"] == "run-export-1"
        assert payload["status"] == "success"
        assert payload["rules_run"] == []
        assert payload["issues"] == []
        assert payload["metrics"][0]["metadata"]["exact"] == "10.55"

    def test_datetimes_serialize_as_iso_and_decimals_as_exact_strings(self) -> None:
        """The two policies the package already follows, in the export:
        ISO-8601 for moments, the exact decimal string for Decimals — never
        a float approximation of money."""
        payload = json.loads(export_run_json(_result()))
        metadata = payload["metrics"][0]["metadata"]
        assert metadata["when"] == "2026-12-14T12:00:00+00:00"
        assert metadata["exact"] == "10.55"

    def test_rule_summaries_and_threshold_tiers_survive(self) -> None:
        result = _result(
            rules=[
                RuleRunResult(
                    run_id="run-export-1",
                    rule_name="not_null_email",
                    targets_checked=1,
                    targets_failed=1,
                    targets_error=0,
                )
            ],
            issues=[_issue("warn")],
        )
        payload = json.loads(export_run_json(result))
        assert payload["rules_run"][0]["rule_name"] == "not_null_email"
        assert payload["rules_run"][0]["targets_failed"] == 1
        assert payload["issues"][0]["evidence"]["threshold_tier"] == "warn"

    def test_the_export_is_deterministic_and_sorted(self) -> None:
        """Two exports of the same run are the same bytes, and the document
        equals its own re-dump with sorted keys — the diffability promise
        in one line."""
        first = export_run_json(_result())
        second = export_run_json(_result())
        assert first == second
        assert first == json.dumps(json.loads(first), indent=2, sort_keys=True)


class TestHtmlRuleSection:
    """The report says what every rule did — including the ones that did nothing."""

    def test_rules_get_verdict_rows_with_their_tiers(self, tmp_path: Path) -> None:
        result = _result(
            rules=[
                RuleRunResult(
                    run_id="run-export-1",
                    rule_name="not_null_email",
                    targets_checked=1,
                    targets_failed=1,
                    targets_error=0,
                )
            ],
            issues=[_issue("warn")],
        )
        path = generate_html_report(result, output_path=tmp_path / "report.html")
        html_text = path.read_text(encoding="utf-8")
        assert "Rule Verdicts" in html_text
        assert "not_null_email" in html_text
        assert "fail" in html_text
        assert "warn" in html_text

    def test_a_run_without_rules_says_so(self, tmp_path: Path) -> None:
        path = generate_html_report(_result(), output_path=tmp_path / "report.html")
        html_text = path.read_text(encoding="utf-8")
        assert "No rules were evaluated in this run." in html_text

    def test_a_zero_target_rule_still_gets_its_row(self, tmp_path: Path) -> None:
        """A disabled rule (or one whose scope matched nothing) must not
        vanish from the report — NEW-Q, wearing a different hat."""
        result = _result(
            rules=[
                RuleRunResult(
                    run_id="run-export-1",
                    rule_name="disabled_rule",
                    targets_checked=0,
                    targets_failed=0,
                    targets_error=0,
                )
            ],
        )
        path = generate_html_report(result, output_path=tmp_path / "report.html")
        html_text = path.read_text(encoding="utf-8")
        assert "disabled_rule" in html_text


class TestCliJsonOut:
    """``dqt check --json-out`` writes the export; the exit codes are the
    same contract they always were."""

    SEED = """
        CREATE TABLE orders (id INTEGER PRIMARY KEY, email TEXT);
        INSERT INTO orders (id, email) VALUES (1, NULL), (2, NULL), (3, 'ok@x');
    """

    def _rules_file(self, tmp_path: Path, thresholds: dict[str, object] | None) -> Path:
        rule: dict[str, object] = {
            "name": "not_null_email",
            "dimension": "completeness",
            "severity": "error",
            "scope": {"table_pattern": "orders", "column_pattern": "email"},
            "expression": "NOT NULL",
            "params": {},
        }
        if thresholds is not None:
            rule["thresholds"] = thresholds
        path = tmp_path / "rules.json"
        path.write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
        return path

    def _run(
        self,
        database: Path,
        rules_file: Path,
        out_path: Path,
        *extra: str,
    ) -> int:
        from dqt import cli

        original = sys.argv
        sys.argv = [
            "dqt",
            "check",
            "--dsn",
            f"sqlite:///{database}",
            "--rules",
            str(rules_file),
            "--json-out",
            str(out_path),
            *extra,
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original
        return int(raised.value.code)

    def test_a_failing_run_writes_the_export_and_exits_one(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        database = make_sqlite_db("export_fail.db", self.SEED)
        rules_file = self._rules_file(tmp_path, None)
        out_path = tmp_path / "export.json"

        code = self._run(database, rules_file, out_path)

        assert code == 1
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        assert payload["run_id"].startswith("check-")
        assert payload["issues"]
        assert payload["rules_run"][0]["rule_name"] == "not_null_email"

    def test_a_warn_tier_run_writes_the_export_and_still_passes_the_error_gate(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        """The 1.5a ladder and the 1.6a export together: a warn-tier finding
        exits 0 under --fail-on error, and the export still records it."""
        database = make_sqlite_db("export_warn.db", self.SEED)
        rules_file = self._rules_file(tmp_path, {"warn_at": 1, "fail_at": 10})
        out_path = tmp_path / "export.json"

        code = self._run(database, rules_file, out_path)

        assert code == 0
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        assert payload["issues"][0]["evidence"]["threshold_tier"] == "warn"
