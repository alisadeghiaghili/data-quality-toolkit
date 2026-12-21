"""The suggest-rules follow-ups: YAML output and store-based suggestion.

The live profile path is pinned by ``test_suggest_rules.py``; this file adds
the two recorded follow-ups and nothing else:

1. **YAML output.** The suggested file is a draft *rule file*, and rule
   files in this ecosystem are YAML — a DBA reviews and edits it as YAML.
   ``render_rules`` therefore speaks both formats, and the CLI picks YAML
   when the output path says ``.yaml``/``.yml`` (or ``--format yaml``).
   Persian values must survive the round trip unescaped (``allow_unicode``)
   and rule order must survive (``sort_keys=False``) — a reordered rule
   file is a different review.

2. **Store-based suggestion.** ``suggest_rules_from_store`` derives from
   the most recent run's *stored* column statistics through the same pure
   derivation the live path uses. The store holds measurements, not
   values, so no REFERENCE suggestion is possible there — that boundary is
   asserted, not assumed, because a suggestion that silently omitted the
   enum class would be the plausible-but-wrong this module must not emit.

Every expectation below is derived by hand from the seed data, the same
way ``test_suggest_rules.py`` derives its own — never from a second run of
the code under test.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from dqt.cli import main
from dqt.common.config_loader import load_rules
from dqt.common.models import ConnectionConfig, DQPipelineConfig
from dqt.common.storage import RunStore
from dqt.sql.pipeline import DQTPipeline
from dqt.sql.schema_discovery import discover_schema
from dqt.suggest import render_rules, suggest_rules, suggest_rules_from_store

# ---------------------------------------------------------------------------
# Hand-derived ground truth for the seed below.
#
# Seed: orders(id INTEGER PRIMARY KEY, customer_email TEXT, amount REAL),
# three rows: (1,'x@y.com',10.0) (2,'x@y.com',20.0) (3,'z@w.com',30.0).
#
# Per column, by the same derivation the live path uses:
#   amount:          null_count=0 -> NOT NULL
#                    distinct=3 == row_count=3 -> UNIQUE
#                    mean=20.0, min=10.0, max=30.0 -> RANGE(10.0, 30.0)
#   customer_email:  null_count=0 -> NOT NULL
#                    distinct=2 != 3 -> no UNIQUE
#                    mean absent (text) -> no RANGE
#                    low-cardinality string -> an ENUM CANDIDATE live
#                    (REFERENCE) but never from the store (no values there)
#   id:              null_count=0 -> NOT NULL
#                    distinct=3 == row_count=3 -> UNIQUE
#                    mean=2.0, min=1, max=3 -> RANGE(1.0, 3.0)
#                    (an integer key is numeric to the derivation too —
#                    the first draft of this list missed it, and the live
#                    path suggests the same rule on the same data, which
#                    is the consistency the store mode exists to keep)
#
# Emission order in store mode follows load_metrics' ordering
# (schema, table, column): amount, customer_email, id; within a column the
# derivation emits NOT NULL, UNIQUE, RANGE.
# ---------------------------------------------------------------------------

_SEED = """
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_email TEXT,
    amount REAL
);
INSERT INTO orders VALUES (1, 'x@y.com', 10.0);
INSERT INTO orders VALUES (2, 'x@y.com', 20.0);
INSERT INTO orders VALUES (3, 'z@w.com', 30.0);
"""

_SEEDED_RULE_NAMES = [
    "orders_amount_not_null",
    "orders_amount_unique",
    "orders_amount_range",
    "orders_customer_email_not_null",
    "orders_id_not_null",
    "orders_id_unique",
    "orders_id_range",
]


def _seeded_store(
    make_sqlite_db: Callable[[str, str], Path], tmp_path: Path, *, db_name: str = "suggest_seed.db"
) -> tuple[Path, RunStore]:
    """Run the pipeline once over the seed and return (db path, store)."""
    db = make_sqlite_db(db_name, _SEED)
    store_path = tmp_path / "runs.db"
    pipeline = DQTPipeline(
        connection_config=ConnectionConfig(id="seed", dsn=f"sqlite:///{db}", read_only=True),
        pipeline_config=DQPipelineConfig(connection_id="seed"),
        store_path=store_path,
        report_dir=tmp_path / "reports",
    )
    pipeline.run()
    return db, RunStore(store_path)


class TestRenderRules:
    """One payload, two formats — same rules, same order, same meaning."""

    _RULES = [
        {
            "name": "orders_email_not_null",
            "dimension": "completeness",
            "severity": "warning",
            "scope": {"table_pattern": "orders", "column_pattern": "email"},
            "expression": "NOT NULL",
            "params": {},
        }
    ]

    def test_json_is_the_existing_payload_shape(self) -> None:
        payload = render_rules(self._RULES, "json")
        assert json.loads(payload) == {"rules": self._RULES}
        assert payload.endswith("\n")

    def test_yaml_carries_the_same_rules(self) -> None:
        payload = render_rules(self._RULES, "yaml")
        assert yaml.safe_load(payload) == {"rules": self._RULES}

    def test_yaml_preserves_rule_order(self) -> None:
        """A reordered rule file is a different review."""
        second = dict(self._RULES[0], name="orders_amount_range", expression="RANGE")
        payload = render_rules([self._RULES[0], second], "yaml")
        names = [rule["name"] for rule in yaml.safe_load(payload)["rules"]]
        assert names == ["orders_email_not_null", "orders_amount_range"]

    def test_persian_values_survive_unescaped(self) -> None:
        """Persian enum values are data; ``\\uXXXX`` escaping would be a
        readability regression in the one file a DBA is meant to read."""
        rules = [
            dict(
                self._RULES[0],
                name="customers_status_reference",
                expression="REFERENCE",
                params={"values": ["فعال", "غیرفعال"]},
            )
        ]
        payload = render_rules(rules, "yaml")
        assert "فعال" in payload
        assert "\\u" not in payload

    def test_an_unknown_format_is_refused(self) -> None:
        with pytest.raises(ValueError, match="format"):
            render_rules(self._RULES, "xml")  # type: ignore[arg-type]


class TestSuggestRulesFromStore:
    """The store holds measurements, not values — suggestions respect it."""

    def test_the_stored_statistics_yield_the_hand_derived_rules(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        suggestions = suggest_rules_from_store(store)
        assert [rule["name"] for rule in suggestions] == _SEEDED_RULE_NAMES
        by_name = {rule["name"]: rule for rule in suggestions}
        assert by_name["orders_amount_range"]["params"] == {"min": 10.0, "max": 30.0}
        assert by_name["orders_amount_range"]["expression"] == "RANGE"
        assert by_name["orders_amount_range"]["dimension"] == "validity"
        assert by_name["orders_id_range"]["params"] == {"min": 1.0, "max": 3.0}
        assert by_name["orders_customer_email_not_null"]["expression"] == "NOT NULL"
        assert by_name["orders_id_unique"]["expression"] == "UNIQUE"
        for rule in suggestions:
            assert rule["severity"] == "warning"  # proposals, never verdicts

    def test_no_reference_rule_is_ever_suggested_from_the_store(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        """customer_email is a live enum candidate (2 distinct of 3 rows);
        the store has no values, so the class is absent — asserted, not
        assumed."""
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        suggestions = suggest_rules_from_store(store)
        assert all(rule["expression"] != "REFERENCE" for rule in suggestions)
        # The live path, same seed, DOES propose it — the boundary is a
        # property of the store, not of the data.
        db, _ = _seeded_store(make_sqlite_db, tmp_path / "live", db_name="suggest_seed_live.db")
        live_config = ConnectionConfig(id="live", dsn=f"sqlite:///{db}", read_only=True)
        live = suggest_rules(live_config, discover_schema(live_config))
        assert any(rule["expression"] == "REFERENCE" for rule in live)

    def test_an_empty_store_is_refused_with_a_clear_message(self, tmp_path: Path) -> None:
        store = RunStore(tmp_path / "empty.db")
        store.init_schema()
        with pytest.raises(ValueError, match="no runs"):
            suggest_rules_from_store(store)

    def test_metrics_without_column_statistics_contribute_nothing(self, tmp_path: Path) -> None:
        """The isinstance guard: a column-scoped metric whose metadata
        carries no integer row/null counts (a hand-built or future metric
        shape) is skipped, not guessed at."""
        from datetime import UTC, datetime

        from dqt.common.models import DQMetric, PipelineResult

        store = RunStore(tmp_path / "odd.db")
        store.init_schema()
        store.save_run(
            PipelineResult(
                run_id="odd-run",
                connection_id="odd",
                started_at=datetime(2026, 12, 21, tzinfo=UTC),
                ended_at=datetime(2026, 12, 21, tzinfo=UTC),
                status="success",
                metrics=[
                    DQMetric(
                        run_id="odd-run",
                        dimension="completeness",
                        score=1.0,
                        table_name="orders",
                        column_name="email",
                        value=0.0,
                        metadata={"row_count": "not-an-int", "null_count": None},
                    )
                ],
                issues=[],
                stage_errors=[],
            )
        )
        assert suggest_rules_from_store(store) == []

    def test_a_yaml_round_trip_through_load_rules_is_a_valid_rule_file(
        self, make_sqlite_db: Callable[[str, str], Path], tmp_path: Path
    ) -> None:
        """The point of YAML: the suggestion is a reviewable rule file, and
        a rule file must load. Same round trip the JSON path pins."""
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        payload = render_rules(suggest_rules_from_store(store), "yaml")
        out = tmp_path / "suggested.yaml"
        out.write_text(payload, encoding="utf-8")
        configs = load_rules(out)
        assert len(configs) == len(_SEEDED_RULE_NAMES)


class TestSuggestCliFollowups:
    """The flags a DBA actually types."""

    def test_from_store_writes_the_suggestions(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seeded_store(make_sqlite_db, tmp_path)
        out = tmp_path / "suggested.json"
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "runs.db"),
            "--output",
            str(out),
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert [rule["name"] for rule in json.loads(out.read_text())["rules"]] == _SEEDED_RULE_NAMES

    def test_a_yaml_output_extension_selects_yaml(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        out = tmp_path / "suggested.yaml"
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "runs.db"),
            "--output",
            str(out),
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert [
            rule["name"] for rule in yaml.safe_load(out.read_text(encoding="utf-8"))["rules"]
        ] == _SEEDED_RULE_NAMES

    def test_explicit_format_wins_over_the_extension(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        out = tmp_path / "suggested.yaml"
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "runs.db"),
            "--output",
            str(out),
            "--format",
            "json",
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        assert isinstance(json.loads(out.read_text()), dict)

    def test_both_sources_or_neither_is_a_configuration_error(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db = make_sqlite_db("suggest_seed.db", _SEED)
        for argv in (
            ["dqt", "suggest-rules"],  # neither
            ["dqt", "suggest-rules", "--dsn", f"sqlite:///{db}", "--from-store"],  # both
        ):
            monkeypatch.setattr("sys.argv", argv)
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 3, argv  # NEW-V contract: config, not data

    def test_schema_filter_is_live_only(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, store = _seeded_store(make_sqlite_db, tmp_path)
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "runs.db"),
            "--schema",
            "main",
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 3

    def test_a_missing_store_file_is_a_configuration_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "nope.db"),
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 3

    def test_a_store_without_runs_exits_three_not_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """NEW-V: "the chosen source has nothing to suggest" is a
        configuration state, not a data verdict."""
        store = RunStore(tmp_path / "empty.db")
        store.init_schema()
        argv = [
            "dqt",
            "suggest-rules",
            "--from-store",
            "--store",
            str(tmp_path / "empty.db"),
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 3

    def test_the_schema_filter_works_in_live_mode(
        self,
        make_sqlite_db: Callable[[str, str], Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db = make_sqlite_db("suggest_live.db", _SEED)
        out = tmp_path / "live.json"
        argv = [
            "dqt",
            "suggest-rules",
            "--dsn",
            f"sqlite:///{db}",
            "--schema",
            "main",
            "--output",
            str(out),
        ]
        monkeypatch.setattr("sys.argv", argv)
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        rules = json.loads(out.read_text())["rules"]
        # The seed's tables are all in one schema; the filter keeps them.
        assert rules
        assert all(rule["scope"]["table_pattern"].startswith("orders") for rule in rules)
