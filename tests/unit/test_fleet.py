"""Tests for the fleet: several databases, one command, one store.

``dqt fleet`` runs every member config concurrently -- the schedule's job
inside one invocation -- and these tests pin the two properties that make
it safe: every member lands in the shared store, and a member that cannot
run becomes an outcome instead of taking the fleet down with it.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dqt.cli import FleetFailure, FleetSuccess, main, run_fleet
from dqt.common.config_loader import load_fleet_members
from dqt.common.models import PipelineResult
from dqt.common.storage import RunStore


def _member(tmp_path: Path, name: str) -> Path:
    """A working member: a tiny SQLite database plus its config file."""
    db = tmp_path / f"{name}.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT)")
        conn.execute("INSERT INTO customers VALUES (1, 'a@x.com')")
        conn.commit()
    cfg = tmp_path / f"{name}.yaml"
    cfg.write_text(f"id: {name}\ndsn: sqlite:///{db}\nconnection_id: {name}\n", encoding="utf-8")
    return cfg


def _broken_dsn_member(tmp_path: Path) -> Path:
    """A member whose DSN names a directory that does not exist."""
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(
        f"id: bad\ndsn: sqlite:///{tmp_path / 'no_dir' / 'x.db'}\nconnection_id: bad\n",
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
            outcome.report_path is not None and outcome.report_path.exists() for outcome in outcomes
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

    def test_a_member_whose_config_is_broken_becomes_a_failure(self, tmp_path: Path) -> None:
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
        assert outcomes[1].phase == "config"

    def test_a_member_that_raises_takes_itself_down(self, tmp_path: Path) -> None:
        """run() is meant to report rather than raise; the isolation branch
        exists for the day it does not, and is tested by making it."""

        class Exploding:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def run(self) -> None:
                raise RuntimeError("boom")

        monkey = pytest.MonkeyPatch()
        monkey.setattr("dqt.cli.DQTPipeline", Exploding)
        try:
            outcomes = run_fleet(
                [_member(tmp_path, "alpha")],
                store_path=tmp_path / "fleet.db",
                report_dir=None,
                workers=1,
                dispatch=lambda actions, result: None,
            )
        finally:
            monkey.undo()

        assert isinstance(outcomes[0], FleetFailure)
        assert outcomes[0].phase == "run"
        assert "boom" in str(outcomes[0].error)

    def test_the_command_maps_phases_to_exit_codes(self, tmp_path: Path) -> None:
        """Config breaks gate with 3, run breaks with 4, and the worst wins:
        the mapping is the contract CI branches on, so it is tested directly
        with hand-built outcomes rather than by staging three accidents."""
        import argparse

        from dqt.cli import _cmd_fleet

        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - a.yaml\n", encoding="utf-8")
        good = PipelineResult(
            run_id="run-1",
            connection_id="alpha",
            started_at=datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC),
            ended_at=datetime(2026, 7, 1, 10, 5, 0, tzinfo=UTC),
            status="success",
        )
        outcomes = [
            FleetSuccess("alpha", good, None),
            FleetFailure("cfg", ValueError("bad key"), phase="config"),
            FleetFailure("run", RuntimeError("boom"), phase="run"),
        ]
        monkey = pytest.MonkeyPatch()
        monkey.setattr("dqt.cli.run_fleet", lambda *a, **k: outcomes)
        try:
            code = _cmd_fleet(
                argparse.Namespace(
                    config=str(fleet),
                    store=str(tmp_path / "f.db"),
                    report_dir=None,
                    workers=1,
                    fail_on="error",
                )
            )
        finally:
            monkey.undo()

        assert code == 4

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


class TestTheScheduleCommand:
    """``dqt schedule --once``: one iteration, exactly what cron calls."""

    def test_schedule_once_runs_the_fleet(self, tmp_path: Path, monkeypatch) -> None:
        alpha = _member(tmp_path, "alpha")
        beta = _member(tmp_path, "beta")
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text(f"members:\n  - {alpha.name}\n  - {beta.name}\n", encoding="utf-8")
        store = tmp_path / "sched.db"
        monkeypatch.setattr(
            "sys.argv",
            [
                "dqt",
                "schedule",
                "--config",
                str(fleet),
                "--store",
                str(store),
                "--report-dir",
                str(tmp_path / "reports"),
                "--once",
            ],
        )

        with pytest.raises(SystemExit) as exit_info:
            main()

        assert exit_info.value.code == 0
        loaded = RunStore(db_path=store).load_runs(limit=10)
        assert {row["connection_id"] for row in loaded} == {"alpha", "beta"}

    def test_schedule_once_reports_a_broken_member(self, tmp_path: Path, monkeypatch) -> None:
        """A member whose config cannot load fails the iteration with the
        configuration-error code, on the same contract as ``dqt fleet``."""
        bad = tmp_path / "bad.yaml"
        bad.write_text(
            "id: bad\ndsn: sqlite:///x.db\nconnection_id: bad\nbogus: 1\n",
            encoding="utf-8",
        )
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - bad.yaml\n", encoding="utf-8")
        monkeypatch.setattr(
            "sys.argv",
            [
                "dqt",
                "schedule",
                "--config",
                str(fleet),
                "--store",
                str(tmp_path / "sched.db"),
                "--once",
            ],
        )

        with pytest.raises(SystemExit) as exit_info:
            main()

        assert exit_info.value.code == 3

    def test_schedule_stops_gracefully_on_interrupt(self, tmp_path: Path, monkeypatch) -> None:
        """Ctrl-C between iterations stops the loop with the last worst code,
        after one honest iteration has already run."""
        alpha = _member(tmp_path, "alpha")
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text(f"members:\n  - {alpha.name}\n", encoding="utf-8")
        store = tmp_path / "sched.db"

        def interrupt(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr("time.sleep", interrupt)
        monkeypatch.setattr(
            "sys.argv",
            [
                "dqt",
                "schedule",
                "--config",
                str(fleet),
                "--store",
                str(store),
                "--interval",
                "1",
            ],
        )

        with pytest.raises(SystemExit) as exit_info:
            main()

        assert exit_info.value.code == 0
        loaded = RunStore(db_path=store).load_runs(limit=5)
        assert len(loaded) == 1


class TestTheFleetCommand:
    """The command end to end through main(): the parser, the handler and
    the exit-code contract, exercised the way CI exercises them."""

    def test_the_fleet_command_runs_every_member(self, tmp_path: Path) -> None:
        members = (_member(tmp_path, "alpha"), _member(tmp_path, "beta"))
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - alpha.yaml\n  - beta.yaml\n", encoding="utf-8")
        store = tmp_path / "fleet.db"
        monkeypatch_argv = [
            "dqt",
            "fleet",
            "--config",
            str(fleet),
            "--store",
            str(store),
            "--report-dir",
            str(tmp_path / "reports"),
        ]

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("sys.argv", monkeypatch_argv)
            with pytest.raises(SystemExit) as exit_info:
                main()

        assert exit_info.value.code == 0
        loaded = RunStore(db_path=store).load_runs(limit=10)
        assert {row["connection_id"] for row in loaded} == {"alpha", "beta"}
        assert all(p.exists() for p in members)

    def test_the_fleet_command_exits_with_the_worst_member(self, tmp_path: Path) -> None:
        """A member that cannot reach its database gates the whole fleet:
        exit 3, the configuration-error code, on the DQT-06 contract."""
        fleet = tmp_path / "fleet.yaml"
        fleet.write_text("members:\n  - bad.yaml\n", encoding="utf-8")
        _broken_dsn_member(tmp_path)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "sys.argv",
                ["dqt", "fleet", "--config", str(fleet), "--store", str(tmp_path / "f.db")],
            )
            with pytest.raises(SystemExit) as exit_info:
                main()

        assert exit_info.value.code == 3
