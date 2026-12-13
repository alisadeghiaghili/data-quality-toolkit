"""Unit tests for the read-only enforcement probe (SQL Server).

SQL Server has no driver-level read-only mode: the ODBC access-mode hint is
one the driver may ignore, so ``read_only=True`` on that dialect is
``ReadOnlyEnforcement.ADVISORY`` and the guarantee rests on the login's
privileges. These tests hold the probe that turns that blanket statement
into a per-connection finding:

- the probe asks the server what the current login may actually write
  (``fn_my_permissions`` at the database scope), and
- ``get_connection`` reports the finding instead of warning blindly, and
  stays silent when the probe verifies the login truly cannot write.

The SQL Server probe is tested here against a fake connection, because the
probe is a metadata query and needs no driver; the live-server half (a
dedicated read-only login whose writes the server refuses) is held by
``tests/integration/test_mssql_readonly_login.py``, which runs in the CI
SQL Server job.
"""

from __future__ import annotations

import warnings
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig
from dqt.sql._connect import get_connection
from dqt.sql.dialects import POSTGRESQL, SQLITE, get_dialect_by_name
from dqt.sql.dialects.base import ReadOnlyEnforcement, ReadOnlyProbeResult


class _FakeCursor:
    """A DBAPI cursor that records the SQL it was given.

    Attributes:
        sql: The last statement passed to :meth:`execute`.
    """

    def __init__(self, rows: list[tuple[str]]) -> None:
        self.rows = rows
        self.sql = ""

    def execute(self, statement: str, params: Any = None) -> None:
        self.sql = statement

    def fetchall(self) -> list[tuple[str]]:
        return self.rows


class _FakeConnection:
    """A DBAPI connection backed by a :class:`_FakeCursor`.

    Attributes:
        cursor_obj: The cursor handed out by :meth:`cursor`.
    """

    def __init__(self, rows: list[tuple[str]]) -> None:
        self.cursor_obj = _FakeCursor(rows)

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj


class TestSqlServerProbe:
    """The probe's SQL and its interpretation of the answer."""

    def test_it_reports_write_permissions_when_the_login_holds_them(self) -> None:
        """A writable login is reported as not server-side-enforced, naming
        the permissions found — the warning the DBA acts on."""
        dialect = get_dialect_by_name("sqlserver")
        connection = _FakeConnection([("INSERT",), ("UPDATE",), ("DELETE",)])

        result = dialect.probe_read_only(connection)

        assert result is not None
        assert result.server_side_enforced is False
        assert "INSERT" in result.details
        assert "UPDATE" in result.details
        assert "DELETE" in result.details

    def test_it_reports_enforcement_when_the_login_holds_no_write_permissions(
        self,
    ) -> None:
        """A SELECT-only login is verified, and the finding says so — plus
        what the probe does not cover, so the claim stays scoped."""
        dialect = get_dialect_by_name("sqlserver")
        connection = _FakeConnection([])

        result = dialect.probe_read_only(connection)

        assert result is not None
        assert result.server_side_enforced is True
        assert "object-level" in result.details.lower()

    def test_it_queries_database_level_effective_permissions(self) -> None:
        """The probe asks the server, at the database scope, which write
        permissions the login actually holds — not a version guess."""
        dialect = get_dialect_by_name("sqlserver")
        connection = _FakeConnection([])

        dialect.probe_read_only(connection)

        assert "fn_my_permissions" in connection.cursor_obj.sql
        assert "DATABASE" in connection.cursor_obj.sql
        assert "INSERT" in connection.cursor_obj.sql


class TestDriverEnforcedDialectsNeedNoProbe:
    """SQLite and PostgreSQL enforce at the driver; there is nothing to ask."""

    def test_sqlite_returns_none(self) -> None:
        assert SQLITE.probe_read_only(_FakeConnection([])) is None

    def test_postgresql_returns_none(self) -> None:
        assert POSTGRESQL.probe_read_only(_FakeConnection([])) is None


class TestAdvisoryWarningCarriesTheFinding:
    """get_connection's ADVISORY warning is assembled from the probe."""

    @staticmethod
    def _config() -> ConnectionConfig:
        return ConnectionConfig(id="t", dsn="mssql://user:pw@host/db", read_only=True)

    @staticmethod
    def _patch_dialect(monkeypatch: pytest.MonkeyPatch, probe: Any, raises: bool = False) -> None:
        class _FakeDialect:
            name = "sqlserver"
            read_only_enforcement = ReadOnlyEnforcement.ADVISORY

            def connect(self, connection_config: ConnectionConfig) -> Any:
                return _FakeConnection([])

            def probe_read_only(self, connection: Any) -> Any:
                if raises:
                    raise RuntimeError("probe exploded")
                return probe

        import dqt.sql._connect as connect_module

        monkeypatch.setattr(connect_module, "get_dialect", lambda dsn: _FakeDialect())

    def test_the_warning_names_the_permissions_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A writable login gets the advisory warning plus the finding."""
        self._patch_dialect(monkeypatch, ReadOnlyProbeResult(False, "holds: INSERT, UPDATE"))
        with pytest.warns(RuntimeWarning, match="INSERT, UPDATE"):
            get_connection(self._config())

    def test_no_warning_when_the_probe_verifies_enforcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verified read-only login is not warned at — the guarantee is
        real on that connection, and a false warning is noise a DBA learns
        to ignore."""
        self._patch_dialect(monkeypatch, ReadOnlyProbeResult(True, "no write permissions"))
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            get_connection(self._config())

    def test_a_failed_probe_falls_back_to_the_plain_advisory_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The probe must never break opening a connection: if it raises,
        the original advisory warning still fires."""
        self._patch_dialect(monkeypatch, None, raises=True)
        with pytest.warns(RuntimeWarning, match="advisory"):
            get_connection(self._config())
