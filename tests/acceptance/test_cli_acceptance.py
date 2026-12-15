"""The complete-feature acceptance suite — the CLI facet.

Every expectation here traces to ``demo_assets.MANIFEST``, whose
derivations are written out by hand in ``demo_assets``' comments — the
suite compares the live run against arithmetic done before any code ran,
never against the code's own output. The scratch verification this was
ported from passed 39/39 CLI checks on 2026-12-15; the numbers are the
same ones.
"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest

pytest.importorskip("fastapi", reason="the ui extra is not installed")

from fastapi.testclient import TestClient  # noqa: E402

from dqt.ui.app import app  # noqa: E402
from tests.acceptance.demo_assets import MANIFEST

_manifest = MANIFEST
_fail_rules: list[str] = list(_manifest["fail"])  # type: ignore[arg-type]
_pass_rules: list[str] = list(_manifest["pass"])  # type: ignore[arg-type]


def _issues_by_rule(export: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for issue in export.get("issues") or []:
        grouped.setdefault(str(issue.get("rule_name")), []).append(issue)
    return grouped


def _summaries_by_rule(export: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(s.get("rule_name")): s for s in export.get("rules_run") or []}


class TestProfileRun:
    """One real ``dqt profile`` — the session fixture every test reads."""

    def test_it_exits_one_when_findings_carry_error_severity(
        self, cli_profile: dict[str, Any]
    ) -> None:
        assert cli_profile["proc"].returncode == 1

    def test_it_writes_an_html_report(self, cli_profile: dict[str, Any]) -> None:
        report = cli_profile["report"]
        assert isinstance(report, pathlib.Path) and report.exists()
        assert report.stat().st_size > 1000

    def test_the_export_carries_the_run_contract(self, cli_profile: dict[str, Any]) -> None:
        export = cli_profile["export"]
        for key in (
            "run_id",
            "dqt_version",
            "connection_id",
            "started_at",
            "ended_at",
            "status",
            "issues",
            "metrics",
            "rules_run",
        ):
            assert key in export, f"export lacks {key!r}"

    def test_the_run_status_is_success(self, cli_profile: dict[str, Any]) -> None:
        assert cli_profile["export"].get("status") == "success"


class TestManifestVerdicts:
    """The 22-rule demo, rule by rule, against the hand-derived manifest."""

    @pytest.mark.parametrize("rule_name", _fail_rules)
    def test_a_failing_rule_fires(self, cli_profile: dict[str, Any], rule_name: str) -> None:
        issues = _issues_by_rule(cli_profile["export"]).get(rule_name, [])
        assert issues, f"{rule_name} should have produced an issue"

    @pytest.mark.parametrize("rule_name", _pass_rules)
    def test_a_passing_rule_is_clean(self, cli_profile: dict[str, Any], rule_name: str) -> None:
        export = cli_profile["export"]
        assert not _issues_by_rule(export).get(rule_name), f"{rule_name} should be clean"
        summary = _summaries_by_rule(export).get(rule_name, {})
        assert int(summary.get("targets_checked", 0)) >= 1
        assert int(summary.get("targets_failed", 0)) == 0

    def test_a_disabled_rule_is_skipped_visibly(self, cli_profile: dict[str, Any]) -> None:
        summary = _summaries_by_rule(cli_profile["export"]).get("retired_rule")
        assert summary is not None, "a disabled rule still names itself in the summary"
        assert int(summary.get("targets_checked", -1)) == 0


class TestEvidenceSpotChecks:
    """The derivations' sharpest edges, pinned individually."""

    def test_the_date_gap_missing_days_are_the_hand_derived_ones(
        self, cli_profile: dict[str, Any]
    ) -> None:
        issues = _issues_by_rule(cli_profile["export"])["daily_coverage"]
        evidence = issues[0]["evidence"]
        expected = _manifest["evidence"]["daily_coverage"]  # type: ignore[index]
        assert evidence["missing_business_days"] == expected["missing_business_days"]
        assert evidence["missing_preview"] == expected["missing_preview"]

    def test_the_threshold_ladder_reports_the_warn_tier(self, cli_profile: dict[str, Any]) -> None:
        issue = _issues_by_rule(cli_profile["export"])["email_null_ladder"][0]
        assert issue["severity"] == "warning"
        assert issue["evidence"]["threshold_tier"] == "warn"

    def test_sample_rows_carry_the_failing_row(self, cli_profile: dict[str, Any]) -> None:
        issue = _issues_by_rule(cli_profile["export"])["email_regex"][0]
        assert "sample_rows" in issue["evidence"]

    def test_an_empty_table_is_a_finding_not_a_crash(self, cli_profile: dict[str, Any]) -> None:
        issue = _issues_by_rule(cli_profile["export"])["coverage_empty_events"][0]
        assert "no date values" in issue["message"]

    def test_a_junk_value_is_named_in_an_error_issue(self, cli_profile: dict[str, Any]) -> None:
        issue = _issues_by_rule(cli_profile["export"])["freshness_junk_events"][0]
        assert issue["severity"] == "error"
        assert "not-a-date" in issue["message"]


class TestExitCodeContracts:
    """The three codes an operator's CI gate actually branches on."""

    def test_check_with_failing_rules_exits_one(
        self,
        run_cli: Any,
        assets_dir: pathlib.Path,
        demo_db: pathlib.Path,
    ) -> None:
        proc = run_cli(
            "check",
            "--dsn",
            f"sqlite:///{demo_db}",
            "--rules",
            str(assets_dir / "demo-rules.yaml"),
        )
        assert proc.returncode == 1

    def test_check_with_clean_rules_exits_zero(
        self,
        run_cli: Any,
        assets_dir: pathlib.Path,
        demo_db: pathlib.Path,
    ) -> None:
        proc = run_cli(
            "check",
            "--dsn",
            f"sqlite:///{demo_db}",
            "--rules",
            str(assets_dir / "clean-rules.yaml"),
        )
        assert proc.returncode == 0

    def test_check_with_an_out_of_set_dimension_exits_three(
        self,
        run_cli: Any,
        assets_dir: pathlib.Path,
        demo_db: pathlib.Path,
    ) -> None:
        """NEW-Q's contract: a configuration problem never exits as a data
        verdict — it exits 3, naming the file and the offending value."""
        proc = run_cli(
            "check",
            "--dsn",
            f"sqlite:///{demo_db}",
            "--rules",
            str(assets_dir / "bad-dimension.yaml"),
        )
        assert proc.returncode == 3
        assert "accuracy" in proc.stderr + proc.stdout


class TestSuggestRules:
    def test_it_produces_candidates_from_the_profile_statistics(
        self, run_cli: Any, demo_db: pathlib.Path
    ) -> None:
        proc = run_cli("suggest-rules", "--dsn", f"sqlite:///{demo_db}")
        assert proc.returncode == 0
        assert proc.stdout.strip(), "suggestions should not be empty on a seeded database"


class TestDashboardEndpoints:
    """The six JSON endpoints and the screens, over HTTP, on the run the
    profile fixture produced — the dashboard reads the very store that run
    persisted."""

    @pytest.fixture
    def client(self, cli_profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> TestClient:
        monkeypatch.setenv("DQT_STORE_PATH", str(cli_profile["store"]))
        return TestClient(app)

    def test_health_answers(self, client: TestClient) -> None:
        assert client.get("/health").status_code == 200

    def test_runs_lists_the_profiled_run(
        self, client: TestClient, cli_profile: dict[str, Any]
    ) -> None:
        run_id = cli_profile["export"]["run_id"]
        body = client.get("/runs").text
        assert str(run_id) in body

    def test_the_run_detail_endpoints_answer(
        self, client: TestClient, cli_profile: dict[str, Any]
    ) -> None:
        run_id = str(cli_profile["export"]["run_id"])
        for path in (
            f"/runs/{run_id}",
            f"/runs/{run_id}/tables",
            f"/runs/{run_id}/metrics",
            f"/runs/{run_id}/issues",
        ):
            assert client.get(path).status_code == 200, path

    def test_the_overview_screen_renders(self, client: TestClient) -> None:
        response = client.get("/ui")
        assert response.status_code == 200
        assert "DQT" in response.text
