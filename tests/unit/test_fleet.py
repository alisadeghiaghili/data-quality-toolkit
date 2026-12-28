"""Tests for the fleet: several databases, one command, one store.

``dqt fleet`` runs every member config concurrently -- the schedule's job
inside one invocation -- and these tests pin the two properties that make
it safe: every member lands in the shared store, and a member that cannot
run becomes an outcome instead of taking the fleet down with it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dqt.cli import FleetFailure, FleetSuccess, run_fleet
from dqt.common.config_loader import load_fleet_members
from dqt.common.storage import RunStore


def _member(tmp_path: Path, name: str) -> Path:
    """A working member: a tiny SQLite database plus its config file."""
    db = tmp_path / f"{name}.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)")
        conn.execute("INSERT INTO customers VALUES (1, 'a@x.com')")
        conn.commit()
    cfg = tmp_path / f"{name}.yaml"
    cfg.write_text(
        f"id: {name}\ndsn: sqlite:///{db}\nconnection_id: {name}\n", encoding="utf-8"
    )
    return cfg


def _broken_dsn_member(tmp_path: Path) -> Path:
    """A member whose DSN names a directory that does not exist."""
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(
        f"id: bad\ndsn: sqlite:///{tmp_path / 'no_dir' / 'x.db'}\n"
        "connection_id: bad\n",
        encoding="utf-8",
    )
    return cfg


class TestLoadFleetMembers:
    """A fleet file is a list, nothing more -- and it refuses to guess."""

    def test_a_fleet_file_lists_its_members(self, tmp_path: Path) -> None:
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - a.yaml\n  - b.yaml\n", encoding="utf-8")

        assert load_fleet_members(fleet) == [tmp_path / "a.yaml", tmp_path / "b.yaml"]

    def test_an_empty_member_list_is_refused(self, tmp_path: Path) -> None:
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members: []\n", encoding="utf-8")

        with pytest.raises(ValueError, match="non-empty"):
            load_fleet_members(fleet)

    def test_an_unknown_top_level_key_is_refused(self, tmp_path: Path) -> None:
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members: [a.yaml]\nextra: 1\n", encoding="utf-8")

        with pytest.raises(ValueError, match="members"):
            load_fleet_members(fleet)

    def test_members_must_be_a_list(self, tmp_path: Path) -> None:
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members: a.yaml\n", encoding="utf-8")

        with pytest.raises(ValueError, match="non-empty list"):
            load_fleet_members(fleet)

    def test_an_empty_member_path_is_refused(self, tmp_path: Path) -> None:
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - '   '\n", encoding="utf-8")

        with pytest.raises(ValueError, match="non-empty"):
            load_fleet_members(fleet)

    def test_a_missing_fleet_file_is_an_error(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_fleet_members(tmp_path / "nope.yaml")


class TestRunFleet:
    """One command, many databases, one store -- and no member takes the
    others down with it."""

    def test_every_member_lands_in_the_shared_store(self, tmp_path: Path) -> None:
        members = [_member(tmp_path, "alpha"), _member(tmp_path, "beta")]
        store = tmp_path / "fleet.db"

        outcomes = run_fleet(
            members,
            store_path=store,
            report_dir=tmp_path / "reports",
            workers=2,
            dispatch=lambda actions, result: None,
        )

        assert all(isinstance(outcome, FleetSuccess) for outcome in outcomes)
        loaded = RunStore(db_path=store).load_runs(limit=10)
        assert {row["connection_id"] for row in loaded} == {"alpha", "beta"}
        assert all(
            outcome.report_path is not None and outcome.report_path.exists()
            for outcome in outcomes
        )

    def test_a_broken_dsn_is_a_failed_result_not_a_crash(self, tmp_path: Path) -> None:
        """A database that cannot be reached fails its own run; the fleet
        keeps going and the store keeps the healthy member."""
        store = tmp_path / "fleet.db"

        outcomes = run_fleet(
            [_member(tmp_path, "alpha"), _broken_dsn_member(tmp_path)],
            store_path=store,
            report_dir=None,
            workers=2,
            dispatch=lambda actions, result: None,
        )

        assert isinstance(outcomes[0], FleetSuccess)
        assert isinstance(outcomes[1], FleetSuccess)
        assert outcomes[1].result is not None
        assert outcomes[1].result.status == "failed"
        loaded = RunStore(db_path=store).load_runs(limit=10)
        assert "alpha" in {row["connection_id"] for row in loaded}

    def test_a_member_whose_config_is_broken_becomes_a_failure(
        self, tmp_path: Path
    ) -> None:
        bad_cfg = tmp_path / "bad.yaml"
        bad_cfg.write_text(
            "id: bad\ndsn: sqlite:///x.db\nconnection_id: bad\nbogus: 1\n",
            encoding="utf-8",
        )

        outcomes = run_fleet(
            [_member(tmp_path, "alpha"), bad_cfg],
            store_path=tmp_path / "fleet.db",
            report_dir=None,
            workers=2,
            dispatch=lambda actions, result: None,
        )

        assert isinstance(outcomes[0], FleetSuccess)
        assert isinstance(outcomes[1], FleetFailure)

    def test_dispatch_hears_every_member(self, tmp_path: Path) -> None:
        """Alerting is per member: each run's actions fire for its own run."""
        heard: list[str] = []

        run_fleet(
            [_member(tmp_path, "alpha"), _member(tmp_path, "beta")],
            store_path=tmp_path / "fleet.db",
            report_dir=None,
            workers=2,
            dispatch=lambda actions, result: heard.append(result.connection_id),
        )

        assert sorted(heard) == ["alpha", "beta"]
