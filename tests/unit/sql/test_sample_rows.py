"""Sample failing rows — the evidence behind a count (Phase 1.6b).

A count says "three emails are NULL"; a DBA's next question is always
"which three?". ``params.sample_rows: true`` opts a rule in: when a
count-based check fails, the engine runs one more bounded statement —
``SELECT * … WHERE <violation> LIMIT 5`` through the dialect's existing
``limited_select_sql``, so LIMIT/TOP is the dialect's, not ours — and
attaches the rows to the issue's evidence under ``sample_rows``.

The contract the tests below hold:

- **Opt-in, per rule.** Without ``sample_rows`` the evidence is exactly
  what it was — no silent growth of every issue in every run.
- **Bounded.** The sample is an arbitrary bounded page (no ordering is
  claimed), capped at five rows: a rule with seven violations samples
  five, and which five is not promised.
- **Matching.** The sample predicate mirrors the aggregate's — RANGE's
  samples exclude NULLs because its count does; a filtered rule's samples
  come from the filtered subset, because its count does. The 1.6c
  expressions mirror through their own extraction shapes: UNIQUE's window
  rank keeps exactly the count's "extra" rows (one arbitrary member of
  each duplicate group stays behind), REFERENCE's condition is the one
  the fragment was built with, and REGEX's is the dialect's own predicate
  asked twice with the same inputs.
- **Refused by name** on the table-level expressions, whose verdicts are
  about a table rather than rows — NEW-Q again — and a non-boolean value
  is refused rather than guessed.
- **Flowing.** Samples ride the evidence into the run store, the JSON
  export, the HTML report's issues section and — since 1.6c — the PDF
  report's sample blocks, without any of them knowing what a sample is.

A failing sample query is not swallowed: it fails the check like any
other query failure, and the retry path reports it — a diagnostic extra
must not become a silent second verdict.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.sql.reports import generate_html_report
from dqt.sql.rules import apply_rules
from dqt.sql.schema_discovery import discover_schema

SEED = """
    CREATE TABLE people (
        id INTEGER PRIMARY KEY,
        email TEXT,
        age INTEGER,
        status TEXT,
        shipped_at TEXT
    );
    INSERT INTO people (id, email, age, status, shipped_at) VALUES
        (1,  NULL,    25,  'paid', '2026-01-01'),
        (2,  'a@x',   30,  'paid', '2026-01-01'),
        (3,  NULL,    NULL, 'paid', '2026-01-02'),
        (4,  'b@x',   200, 'paid', '2026-01-02'),
        (5,  NULL,    -5,  'ship', NULL),
        (6,  NULL,    20,  'ship', NULL),
        (7,  NULL,    21,  'paid', '2026-01-03'),
        (8,  NULL,    22,  'paid', '2026-01-03'),
        (9,  NULL,    23,  'ship', NULL),
        (10, 'c@x',   24,  'paid', '2026-01-04');
"""

#: The seven NULL-email ids, hand-counted from the seed.
NULL_EMAIL_IDS = {1, 3, 5, 6, 7, 8, 9}

#: The 1.6c seed: duplicate emails (a@x twice, c@x three times), a NULL,
#: two unique values, and a reference table holding one NULL — the NULL
#: inside the reference is deliberate: a single NULL in the reference side
#: must not make the membership predicate UNKNOWN (the trap the fragment's
#: LEFT JOIN form exists to avoid).
#:
#: Hand-counted facts the tests below assert:
#: - UNIQUE on email, whole table: COUNT(email)=6 (ids 1,2,3,5,6,7),
#:   COUNT(DISTINCT)=3 (a@x, b@x, c@x) -> 3 extra rows; the sample keeps
#:   exactly 3: one of {1,2} and two of {5,6,7} — which members is
#:   arbitrary (no ordering claimed), how many is not.
#: - UNIQUE on email, filter status='paid': population {1,2,5,6},
#:   distinct {a@x, c@x} -> 2 extra; sample = one of {1,2} + one of {5,6}.
#: - REFERENCE (values a@x/b@x): checked 6, unmatched 3 -> exactly {5,6,7}.
#: - REFERENCE (table ref_emails, one NULL row): same {5,6,7}.
#: - REGEX '^b@' on email: non-matching non-NULL = {1,2,5,6,7} — five,
#:   the bound itself, so the sample is the complete violating set.
SEED_DUP = """
    CREATE TABLE people (
        id INTEGER PRIMARY KEY,
        email TEXT,
        status TEXT
    );
    INSERT INTO people (id, email, status) VALUES
        (1, 'a@x',  'paid'),
        (2, 'a@x',  'paid'),
        (3, 'b@x',  'ship'),
        (4, NULL,   'ship'),
        (5, 'c@x',  'paid'),
        (6, 'c@x',  'paid'),
        (7, 'c@x',  'ship');
    CREATE TABLE ref_emails (email TEXT);
    INSERT INTO ref_emails (email) VALUES ('a@x'), ('b@x'), (NULL);
"""


def _rule(
    expression: str,
    params: dict[str, Any],
    *,
    table: str = "people",
    column: str | None = None,
    dimension: str = "completeness",
    severity: str = "error",
    filter_spec: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> RuleConfig:
    """Build one rule.

    Args:
        expression: The rule expression.
        params: Expression parameters.
        table: Target table pattern.
        column: Target column pattern.
        dimension: A closed-set dimension.
        severity: The rule's severity.
        filter_spec: The row filter, as a dict, or None.
        thresholds: The threshold ladder, as a dict, or None.

    Returns:
        The rule.

    Example:
        rule = _rule("NOT NULL", {"sample_rows": True}, column="email")
    """
    kwargs: dict[str, Any] = {
        "name": f"{expression.lower().replace(' ', '_')}_{column or table}",
        "dimension": dimension,
        "severity": severity,
        "scope": RuleScope(table_pattern=table, column_pattern=column),
        "expression": expression,
        "params": params,
    }
    if filter_spec is not None:
        kwargs["filter"] = filter_spec
    if thresholds is not None:
        kwargs["thresholds"] = thresholds
    return RuleConfig(**kwargs)


def _run(
    make_sqlite_db: Callable[[str, str], Path],
    name: str,
    rules: list[RuleConfig],
    seed: str = SEED,
) -> tuple[list[Any], list[Any]]:
    """Evaluate rules against the seeded database.

    Args:
        make_sqlite_db: Factory fixture building a SQLite file.
        name: Distinct database filename.
        rules: The rules to evaluate.
        seed: The DDL/DML the database is seeded with.

    Returns:
        The issues and the per-rule summaries.

    Example:
        issues, runs = _run(make_sqlite_db, "t.db", [rule])
    """
    db_file = make_sqlite_db(name, seed)
    config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
    return apply_rules("run-1", config, rules, discover_schema(config))


def _sample_ids(issues: list[Any]) -> set[int]:
    """The ids of the sampled rows, from the first issue's evidence.

    Args:
        issues: Issues from a failing check.

    Returns:
        The ``id`` values present in ``sample_rows``.

    Example:
        assert _sample_ids(issues) <= NULL_EMAIL_IDS
    """
    rows = issues[0].evidence["sample_rows"]
    return {row["id"] for row in rows}


class TestSamplesOnTheCountBasedExpressions:
    """The three v1 expressions, sampled exactly as counted."""

    def test_a_failing_not_null_samples_its_rows(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "s_nn.db",
            [_rule("NOT NULL", {"sample_rows": True}, column="email")],
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == 5  # the bound, not the 7 real violations
        assert _sample_ids(issues) <= NULL_EMAIL_IDS
        for row in samples:
            assert row["email"] is None

    def test_a_passing_rule_samples_nothing(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        issues, _ = _run(
            make_sqlite_db,
            "s_pass.db",
            [_rule("NOT NULL", {"sample_rows": True}, column="status")],
        )
        assert issues == []

    def test_opt_in_leaves_the_evidence_untouched(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """No ``sample_rows`` key: the evidence is exactly what 1.9 produced —
        the bound on evidence growth is a decision the rule author makes."""
        issues, _ = _run(
            make_sqlite_db,
            "s_optout.db",
            [_rule("NOT NULL", {}, column="email")],
        )
        assert len(issues) == 1
        assert "sample_rows" not in issues[0].evidence

    def test_range_samples_exclude_nulls_because_the_count_does(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Rows 4 (200) and 5 (-5) are out of [0, 130]; row 3's NULL age is
        not a violation and must not be sampled."""
        issues, _ = _run(
            make_sqlite_db,
            "s_range.db",
            [
                _rule(
                    "RANGE",
                    {"min": 0, "max": 130, "sample_rows": True},
                    column="age",
                    dimension="validity",
                )
            ],
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert {row["id"] for row in samples} == {4, 5}

    def test_conditional_not_null_samples_its_breaches(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Rows 5, 6, 9: status 'ship' with no shipped_at."""
        issues, _ = _run(
            make_sqlite_db,
            "s_cond.db",
            [
                _rule(
                    "CONDITIONAL_NOT_NULL",
                    {
                        "when_column": "status",
                        "when_equals": "ship",
                        "then_column": "shipped_at",
                        "sample_rows": True,
                    },
                    dimension="consistency",
                )
            ],
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert {row["id"] for row in samples} == {5, 6, 9}
        for row in samples:
            assert row["status"] == "ship"
            assert row["shipped_at"] is None

    def test_a_filtered_rule_samples_from_its_subset(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """status 'paid' NULL-email rows are 1, 3, 7, 8 (row 3 has a NULL
        email and status 'paid') — the sample comes from the subset the
        count came from, not the whole table."""
        issues, _ = _run(
            make_sqlite_db,
            "s_filtered.db",
            [
                _rule(
                    "NOT NULL",
                    {"sample_rows": True},
                    column="email",
                    filter_spec={"column": "status", "op": "equals", "value": "paid"},
                )
            ],
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == 4  # fewer violations than the bound
        assert {row["id"] for row in samples} == {1, 3, 7, 8}
        for row in samples:
            assert row["status"] == "paid"


class TestSamplesOnTheExtractionShapes:
    """The 1.6c expressions — each sample mirrors its own count's shape.

    The hand-counted facts live in ``SEED_DUP``'s comment; the tests assert
    the properties that survive the contract's "no ordering claimed": how
    many rows, from which groups, and never a row the count never saw.
    """

    def test_unique_samples_exactly_the_extra_rows(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Three extra rows counted, three sampled: one of {1,2}, two of
        {5,6,7} — which member of a group is arbitrary, how many is not."""
        issues, _ = _run(
            make_sqlite_db,
            "s_uniq.db",
            [_rule("UNIQUE", {"sample_rows": True}, column="email", dimension="uniqueness")],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        ids = {row["id"] for row in samples}
        # The mirror contract, stated as the report states it: the sample's
        # size is the count's own number.
        assert len(samples) == issues[0].evidence["duplicate_extra_rows"] == 3
        assert len(ids & {1, 2}) == 1  # the a@x group keeps one member
        assert len(ids & {5, 6, 7}) == 2  # the c@x group keeps two
        assert ids <= {1, 2, 5, 6, 7}  # row 4's NULL email is never counted

    def test_unique_filtered_samples_from_its_subset(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """status='paid' narrows the population to {1,2,5,6}: two extra
        rows, one per duplicate group — row 7 (ship) is not in the count's
        population, so it is not in the sample's either."""
        issues, _ = _run(
            make_sqlite_db,
            "s_uniq_filtered.db",
            [
                _rule(
                    "UNIQUE",
                    {"sample_rows": True},
                    column="email",
                    dimension="uniqueness",
                    filter_spec={"column": "status", "op": "equals", "value": "paid"},
                )
            ],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        ids = {row["id"] for row in samples}
        assert len(samples) == issues[0].evidence["duplicate_extra_rows"] == 2
        assert len(ids & {1, 2}) == 1
        assert len(ids & {5, 6}) == 1
        assert 7 not in ids

    def test_a_threshold_suppressed_rule_carries_no_sample(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Three duplicates below fail_at=10: no issue, and a sample runs
        only when the decode produced an issue — suppression suppresses
        both."""
        issues, _ = _run(
            make_sqlite_db,
            "s_uniq_thresh.db",
            [
                _rule(
                    "UNIQUE",
                    {"sample_rows": True},
                    column="email",
                    dimension="uniqueness",
                    thresholds={"fail_at": 10},
                )
            ],
            seed=SEED_DUP,
        )
        assert issues == []

    def test_reference_list_samples_the_unmatched_rows(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """Values a@x/b@x: the three c@x rows are the whole violating set —
        fewer violations than the bound, so the sample is the set."""
        issues, _ = _run(
            make_sqlite_db,
            "s_ref_list.db",
            [
                _rule(
                    "REFERENCE",
                    {"values": ["a@x", "b@x"], "sample_rows": True},
                    column="email",
                    dimension="validity",
                )
            ],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == issues[0].evidence["unmatched_count"] == 3
        assert {row["id"] for row in samples} == {5, 6, 7}
        for row in samples:
            assert row["email"] == "c@x"

    def test_reference_table_ignores_a_null_in_the_reference(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """The reference table carries one NULL row. A single NULL there
        must not make the membership predicate UNKNOWN — the LEFT JOIN form
        the fragment builds is exactly the shape that avoids it, and the
        sample inherits the shape by construction."""
        issues, _ = _run(
            make_sqlite_db,
            "s_ref_table.db",
            [
                _rule(
                    "REFERENCE",
                    {
                        "reference_table": "ref_emails",
                        "reference_column": "email",
                        "sample_rows": True,
                    },
                    column="email",
                    dimension="validity",
                )
            ],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == issues[0].evidence["unmatched_count"] == 3
        assert {row["id"] for row in samples} == {5, 6, 7}

    def test_regex_samples_the_dialects_own_predicate(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """'^b@' matches exactly one email; the five non-matching non-NULL
        rows are the bound itself, so the sample is the complete set — the
        predicate is the dialect's, asked twice with the same inputs."""
        issues, _ = _run(
            make_sqlite_db,
            "s_regex.db",
            [
                _rule(
                    "REGEX",
                    {"pattern": "^b@", "sample_rows": True},
                    column="email",
                    dimension="validity",
                )
            ],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == issues[0].evidence["non_matching_count"] == 5
        assert {row["id"] for row in samples} == {1, 2, 5, 6, 7}

    def test_regex_filtered_samples_from_its_subset(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """status='paid': four non-matching rows, all sampled — the filter
        binds come from the derived table's FROM, ahead of the pattern's."""
        issues, _ = _run(
            make_sqlite_db,
            "s_regex_filtered.db",
            [
                _rule(
                    "REGEX",
                    {"pattern": "^b@", "sample_rows": True},
                    column="email",
                    dimension="validity",
                    filter_spec={"column": "status", "op": "equals", "value": "paid"},
                )
            ],
            seed=SEED_DUP,
        )
        assert len(issues) == 1
        samples = issues[0].evidence["sample_rows"]
        assert len(samples) == issues[0].evidence["non_matching_count"] == 4
        assert {row["id"] for row in samples} == {1, 2, 5, 6}


class TestTheRefusals:
    """Table-level verdicts have no failing-row set to sample — refused by name."""

    @pytest.mark.parametrize(
        ("expression", "params", "dimension", "column"),
        [
            ("UNIQUE_TOGETHER", {"columns": ["id", "status"]}, "uniqueness", None),
            (
                "FOREIGN_KEY",
                {
                    "columns": ["id"],
                    "references_table": "ref_emails",
                    "references_columns": ["email"],
                },
                "validity",
                None,
            ),
            (
                "FRESHNESS",
                {"column": "shipped_at", "max_age": 1, "unit": "day"},
                "timeliness",
                None,
            ),
            ("ROW_COUNT", {"min": 1}, "completeness", None),
            ("SCHEMA_MATCH", {"reference_table": "ref_emails"}, "consistency", None),
            ("ROW_COUNT_MATCH", {"reference_table": "ref_emails"}, "consistency", None),
            (
                "AGGREGATE_MATCH",
                {"column": "id", "aggregate": "COUNT", "reference_table": "ref_emails"},
                "consistency",
                None,
            ),
            ("BOGUS", {}, "completeness", "email"),
        ],
    )
    def test_unsampleable_expressions_are_refused_by_name(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        expression: str,
        params: dict[str, Any],
        dimension: str,
        column: str | None,
    ) -> None:
        issues, runs = _run(
            make_sqlite_db,
            f"s_refuse_{expression.replace(' ', '_')}.db",
            [
                _rule(
                    expression,
                    {**params, "sample_rows": True},
                    column=column,
                    dimension=dimension,
                )
            ],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert "sample" in issues[0].message.lower()
        assert runs[0].targets_error == 1

    def test_a_non_boolean_flag_is_refused(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        """``sample_rows: 1`` or ``"yes"`` is a guess; the rule file says
        true or it says nothing."""
        issues, runs = _run(
            make_sqlite_db,
            "s_nonbool.db",
            [_rule("NOT NULL", {"sample_rows": 1}, column="email")],
        )
        assert len(issues) == 1
        assert issues[0].severity == "error"
        assert runs[0].targets_error == 1


class TestSamplesFlow:
    """The evidence carries them into the store, the export and the report."""

    def test_the_json_export_carries_the_samples(
        self, make_sqlite_db: Callable[[str, str], Path]
    ) -> None:
        from dqt.sql.reports import export_run_json

        db_file = make_sqlite_db("s_export.db", SEED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        issues, rule_runs = apply_rules(
            "run-1",
            config,
            [_rule("NOT NULL", {"sample_rows": True}, column="email")],
            discover_schema(config),
        )
        from dqt.common.models import PipelineResult

        result = PipelineResult(
            run_id="run-1",
            connection_id="s",
            started_at=None,
            ended_at=None,
            status="success",
            issues=issues,
            rules_run=rule_runs,
        )
        payload = json.loads(export_run_json(result))
        exported = payload["issues"][0]["evidence"]["sample_rows"]
        assert len(exported) == 5
        assert {row["id"] for row in exported} <= NULL_EMAIL_IDS

    def test_the_pdf_report_renders_the_samples(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        """The decision is testable without glyph archaeology: an embedded
        Unicode font writes text as glyph indices inside compressed streams,
        so the sections helper carries the assertion (the blocks, their
        names, their columns) and the generated file carries the size
        delta — a run with samples is strictly more than the same run
        without."""
        from dqt.common.models import PipelineResult
        from dqt.sql.reports import _pdf_sample_sections, generate_pdf_report

        db_file = make_sqlite_db("s_pdf.db", SEED_DUP)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        tables = discover_schema(config)
        issues, rule_runs = apply_rules(
            "run-1",
            config,
            [_rule("UNIQUE", {"sample_rows": True}, column="email", dimension="uniqueness")],
            tables,
        )
        result = PipelineResult(
            run_id="run-1",
            connection_id="s",
            started_at=None,
            ended_at=None,
            status="success",
            issues=issues,
            rules_run=rule_runs,
        )
        sections = _pdf_sample_sections(result)
        assert len(sections) == 1
        heading, columns, rows = sections[0]
        assert heading == "Sample rows — unique_email (people.email)"
        assert set(columns) == {"id", "email", "status"}
        assert len(rows) == 3

        bare_issues, bare_runs = apply_rules(
            "run-2",
            config,
            [_rule("UNIQUE", {}, column="email", dimension="uniqueness")],
            tables,
        )
        bare = PipelineResult(
            run_id="run-2",
            connection_id="s",
            started_at=None,
            ended_at=None,
            status="success",
            issues=bare_issues,
            rules_run=bare_runs,
        )
        path = generate_pdf_report(result, output_path=tmp_path / "with.pdf")
        bare_path = generate_pdf_report(bare, output_path=tmp_path / "without.pdf")
        assert path.read_bytes().startswith(b"%PDF")
        assert path.stat().st_size > bare_path.stat().st_size

    def test_the_html_report_renders_the_samples(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        from dqt.common.models import PipelineResult

        db_file = make_sqlite_db("s_html.db", SEED)
        config = ConnectionConfig(id="s", dsn=f"sqlite:///{db_file}")
        issues, rule_runs = apply_rules(
            "run-1",
            config,
            [_rule("NOT NULL", {"sample_rows": True}, column="email")],
            discover_schema(config),
        )
        result = PipelineResult(
            run_id="run-1",
            connection_id="s",
            started_at=None,
            ended_at=None,
            status="success",
            issues=issues,
            rules_run=rule_runs,
        )
        path = generate_html_report(result, output_path=tmp_path / "report.html")
        html_text = path.read_text(encoding="utf-8")
        assert "Sample rows" in html_text
        # The sample block names the rule and carries the sample columns.
        assert "not_null_email" in html_text
        assert "shipped_at" in html_text


class TestCheckCliEndToEnd:
    """``dqt check`` carries the samples into the export; exit codes unchanged."""

    def test_json_out_carries_the_samples(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "emails_present",
                            "dimension": "completeness",
                            "severity": "error",
                            "scope": {"table_pattern": "people", "column_pattern": "email"},
                            "expression": "NOT NULL",
                            "params": {"sample_rows": True},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        database = make_sqlite_db("s_cli.db", SEED)
        out_path = tmp_path / "export.json"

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
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original

        assert raised.value.code == 1  # seven real violations, error gate
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        samples = payload["issues"][0]["evidence"]["sample_rows"]
        assert len(samples) == 5

    def test_a_unique_sample_survives_the_json_export(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
    ) -> None:
        """The 1.6c shapes flow through the export like any other evidence."""
        from dqt import cli

        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps(
                {
                    "rules": [
                        {
                            "name": "unique_emails",
                            "dimension": "uniqueness",
                            "severity": "error",
                            "scope": {"table_pattern": "people", "column_pattern": "email"},
                            "expression": "UNIQUE",
                            "params": {"sample_rows": True},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        database = make_sqlite_db("s_cli_uniq.db", SEED_DUP)
        out_path = tmp_path / "export.json"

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
        ]
        try:
            with pytest.raises(SystemExit) as raised:
                cli.main()
        finally:
            sys.argv = original

        assert raised.value.code == 1  # three extra duplicate rows, error gate
        payload = json.loads(out_path.read_text(encoding="utf-8"))
        samples = payload["issues"][0]["evidence"]["sample_rows"]
        assert len(samples) == 3
        assert all(row["email"] in ("a@x", "c@x") for row in samples)
