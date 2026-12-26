"""Version-agnostic regex capability on SQL Server (NEW-O, owner directive).

The directive, verbatim: «نباید محدود به ورژن سرور باشی. باید ورژن
آگناستیک باشی» — DQT must not ask a SQL Server what *version* it is, only
what it can *do*. The capability probe answers exactly that: one harmless
SELECT verifies ``REGEXP_LIKE`` in the exact expression shape DQT emits —
a matching pair must answer 1, a non-matching pair must answer 0 — so a
server only earns the native predicate by demonstrating the semantics,
not merely the function name. A wrong argument order, a three-argument
signature, or inverted results all fail the probe loudly instead of
silently answering a different question.

Measured ground truth, recorded 2026-12-15 against the owner's server
(172.16.1.119, SQL Server 2019 Enterprise RTM-CU24) and the CI container
(2022): all four ``REGEXP_*`` names answer error 195, "not a recognized
built-in function name". The absence branch is therefore live-tested on
both; the native branch is proven here by injection — no 2025 instance
exists to test it against, and the file says so rather than pretending.

The fake driver stands in for ``pyodbc`` so every branch is exercised
without a server, keeping the dialect-test sibling's no-pyodbc philosophy.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from dqt.common.models import ConnectionConfig, RuleConfig, RuleScope
from dqt.exceptions import RuleEvaluationError
from dqt.sql.dialects import sqlserver as sqlserver_module
from dqt.sql.dialects.postgresql import PostgresqlDialect
from dqt.sql.dialects.sqlite import SqliteDialect
from dqt.sql.dialects.sqlserver import (
    SqlServerDialect,
    _probe_regexp_like,
    odbc_connection_string,
)
from dqt.sql.rules import _compile_check
from dqt.sql.schema_discovery import DiscoveredColumn, DiscoveredTable

DSN = "mssql://stub-host:1433/stub_db"

#: The exact statement the probe must execute — fixed literals, no user
#: input ever reaches it, and the two assertions pin the semantics the
#: native predicate depends on (match -> truthy, non-match -> falsy).
PROBE_SQL = (
    "SELECT REGEXP_LIKE('a@b.com', '^[^@]+@[^@]+\\.[^@]+$'), "
    "REGEXP_LIKE('xyz', '^[^@]+@[^@]+\\.[^@]+$')"
)

#: The native predicate the probe earns, mirroring the SQLite/PG shape
#: (explicit IS NOT NULL guard + one qmark placeholder for the pattern).
NATIVE_PREDICATE = "[e] IS NOT NULL AND NOT REGEXP_LIKE([e], ?)"


class _FakePyodbcError(Exception):
    """Stand-in for ``pyodbc.Error`` — the probe catches its module's own."""


class _FakeCursor:
    def __init__(self, row: Any = None, error: BaseException | None = None) -> None:
        self._row = row
        self._error = error
        self.executed: list[str] = []

    def execute(self, sql: str, *args: Any) -> None:
        self.executed.append(sql)
        if self._error is not None:
            raise self._error

    def fetchone(self) -> Any:
        return self._row


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def close(self) -> None:
        self.closed = True


class _FakePyodbc:
    """A module-shaped stand-in: ``connect`` and ``Error`` are all the
    probe touches, and every connect is recorded for the cache tests."""

    Error = _FakePyodbcError

    def __init__(
        self,
        row: Any = (1, 0),
        execute_error: BaseException | None = None,
        connect_error: BaseException | None = None,
    ) -> None:
        self._row = row
        self._execute_error = execute_error
        self._connect_error = connect_error
        self.connects = 0
        self.connection_strings: list[str] = []
        self.connections: list[_FakeConnection] = []

    def connect(self, connection_string: str, **kwargs: Any) -> _FakeConnection:
        self.connects += 1
        self.connection_strings.append(connection_string)
        if self._connect_error is not None:
            raise self._connect_error
        connection = _FakeConnection(_FakeCursor(self._row, self._execute_error))
        self.connections.append(connection)
        return connection


@pytest.fixture(autouse=True)
def _clear_capability_cache() -> Any:
    """The cache is module state; every test starts and ends clean."""
    sqlserver_module._REGEXP_LIKE_CACHE.clear()
    yield
    sqlserver_module._REGEXP_LIKE_CACHE.clear()


def _config(dsn: str = DSN) -> ConnectionConfig:
    return ConnectionConfig(id="stub", dsn=dsn)


class TestProbeMechanics:
    """``_probe_regexp_like`` answers one question, and nothing else."""

    def test_a_server_answering_correctly_earns_the_capability(self) -> None:
        fake = _FakePyodbc(row=(1, 0))
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is True
        assert fake.connects == 1
        cursor = fake.connections[0]._cursor
        assert cursor.executed == [PROBE_SQL]
        assert fake.connections[0].closed is True

    def test_bool_shaped_answers_also_earn_it(self) -> None:
        """pyodbc maps T-SQL ``bit`` to Python bool — accept both shapes."""
        fake = _FakePyodbc(row=(True, False))
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is True

    def test_a_server_without_the_function_is_absent_not_an_error(self) -> None:
        """The 2019/2022 case, measured live: error 195 on the probe
        statement is an answer (absent), not a failure."""
        fake = _FakePyodbc(execute_error=_FakePyodbcError("195: not recognized"))
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is False
        assert sqlserver_module._REGEXP_LIKE_CACHE[DSN] is False

    def test_wrong_semantics_are_refused_loudly_not_cached(self) -> None:
        """Inverted answers (a swapped argument order would do exactly
        this) must not earn the native predicate and must not be cached —
        a plausible-but-different capability is worse than none."""
        fake = _FakePyodbc(row=(0, 1))
        config = _config()
        with pytest.raises(RuleEvaluationError, match="REGEXP_LIKE"):
            _probe_regexp_like(config, pyodbc_module=fake)
        assert DSN not in sqlserver_module._REGEXP_LIKE_CACHE

    def test_a_partial_answer_is_refused_loudly(self) -> None:
        """One assertion true, the other false: still a semantics surprise."""
        fake = _FakePyodbc(row=(1, 1))
        config = _config()
        with pytest.raises(RuleEvaluationError, match="REGEXP_LIKE"):
            _probe_regexp_like(config, pyodbc_module=fake)

    def test_connectivity_failure_is_not_a_capability_answer(self) -> None:
        """A probe that cannot reach the server says so — it must not
        cache "absent" for a network problem."""
        fake = _FakePyodbc(connect_error=_FakePyodbcError("login failed"))
        config = _config()
        with pytest.raises(RuleEvaluationError, match="probe"):
            _probe_regexp_like(config, pyodbc_module=fake)
        assert DSN not in sqlserver_module._REGEXP_LIKE_CACHE

    def test_the_answer_is_cached_per_dsn(self) -> None:
        """One probe per DSN per process — N regex rules cost one
        metadata connection, not N."""
        fake = _FakePyodbc(row=(1, 0))
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is True
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is True
        assert fake.connects == 1

    def test_a_different_dsn_probes_again(self) -> None:
        fake = _FakePyodbc(row=(1, 0))
        assert _probe_regexp_like(_config(), pyodbc_module=fake) is True
        assert _probe_regexp_like(_config("mssql://other-host/db"), pyodbc_module=fake) is True
        assert fake.connects == 2

    def test_no_driver_installed_means_no_probe_and_no_crash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without pyodbc the answer is "cannot verify" -> absent, the
        standard named refusal — exactly the behaviour before probing
        existed. ``None`` in sys.modules makes ``import pyodbc`` raise
        ImportError, the documented way to simulate a missing module."""
        monkeypatch.setitem(sys.modules, "pyodbc", None)
        assert _probe_regexp_like(_config()) is False
        assert DSN not in sqlserver_module._REGEXP_LIKE_CACHE

    def test_the_imported_driver_path_probes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The production import path itself: ``import pyodbc`` succeeds
        (sys.modules carries a stand-in, so no real driver is required)
        and the probe runs against what it imported."""
        fake = _FakePyodbc(row=(1, 0))
        monkeypatch.setitem(sys.modules, "pyodbc", fake)
        assert _probe_regexp_like(_config()) is True
        assert fake.connects == 1

    def test_the_probe_carries_the_dsn_options_and_never_user_input(self) -> None:
        """The connection string is the DQT translation of the DSN (so
        ``driver=``/``trust_server_certificate=`` apply to the probe
        too), and the statement holds fixed literals only."""
        dsn = "mssql://stub-host:1433/stub_db?driver=ODBC+Driver+17+for+SQL+Server&trust_server_certificate=yes"
        fake = _FakePyodbc(row=(1, 0))
        _probe_regexp_like(_config(dsn), pyodbc_module=fake)
        assert fake.connection_strings == [odbc_connection_string(dsn)]
        assert "stub_db" in fake.connection_strings[0]


class TestSqlServerPredicateBranches:
    """The predicate method routes on the probe — nothing else changes."""

    def test_a_probed_capable_server_gets_the_native_predicate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sqlserver_module, "_probe_regexp_like", lambda config: True)
        predicate = SqlServerDialect().regex_not_matching_predicate("[e]", "^a", _config())
        assert predicate == NATIVE_PREDICATE

    def test_a_probed_absent_server_gets_the_standard_refusal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sqlserver_module, "_probe_regexp_like", lambda config: False)
        dialect = SqlServerDialect()
        config = _config()
        with pytest.raises(RuleEvaluationError, match="no regular-expression"):
            dialect.regex_not_matching_predicate("[e]", "^a", config)

    def test_without_a_dsn_the_refusal_stands_and_no_probe_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Backward compatibility, hard requirement: every existing
        caller (test_exception_hierarchy included) invokes the two-arg
        form and must keep getting the named refusal — with no probe
        attempted, because a DSN-less call cannot answer one."""

        def _never(_config: ConnectionConfig) -> bool:
            raise AssertionError("the probe must not run without a DSN")

        monkeypatch.setattr(sqlserver_module, "_probe_regexp_like", _never)
        dialect = SqlServerDialect()
        with pytest.raises(RuleEvaluationError, match="no regular-expression"):
            dialect.regex_not_matching_predicate("[e]", "^a")

    def test_a_loud_probe_refusal_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _mismatch(_config: ConnectionConfig) -> bool:
            raise RuleEvaluationError("the server answered the REGEXP_LIKE probe unexpectedly")

        monkeypatch.setattr(sqlserver_module, "_probe_regexp_like", _mismatch)
        dialect = SqlServerDialect()
        config = _config()
        with pytest.raises(RuleEvaluationError, match="REGEXP_LIKE"):
            dialect.regex_not_matching_predicate("[e]", "^a", config)


class TestProtocolSymmetry:
    """The other two engines accept the DSN and ignore it — the engine
    passes it through without branching on dialect name."""

    def test_sqlite_ignores_the_connection_config(self) -> None:
        with_config = SqliteDialect().regex_not_matching_predicate('"e"', "^a", _config())
        without = SqliteDialect().regex_not_matching_predicate('"e"', "^a")
        assert with_config == without == '"e" IS NOT NULL AND "e" NOT REGEXP ?'

    def test_postgresql_ignores_the_connection_config(self) -> None:
        with_config = PostgresqlDialect().regex_not_matching_predicate('"e"', "^a", _config())
        without = PostgresqlDialect().regex_not_matching_predicate('"e"', "^a")
        assert with_config == without == '"e" IS NOT NULL AND NOT ("e" ~ %s)'


def _regex_rule() -> RuleConfig:
    return RuleConfig(
        name="email-shape",
        dimension="validity",
        severity="error",
        scope=RuleScope(table_pattern="users", column_pattern="email"),
        expression="regex",
        params={"pattern": "^[^@]+@[^@]+$"},
    )


def _table() -> DiscoveredTable:
    return DiscoveredTable(
        schema_name=None,
        table_name="users",
        columns=[
            DiscoveredColumn(
                schema_name=None,
                table_name="users",
                column_name="id",
                data_type="INTEGER",
                nullable=False,
            ),
            DiscoveredColumn(
                schema_name=None,
                table_name="users",
                column_name="email",
                data_type="VARCHAR(255)",
                nullable=True,
            ),
        ],
    )


class TestEngineThreading:
    """The compiled-check path carries the DSN to the dialect, so the
    probe fires for real runs and the native fragment lands in the
    shared aggregate statement."""

    def test_a_capable_server_compiles_the_native_fragment(
        self,
    ) -> None:
        sqlserver_module._REGEXP_LIKE_CACHE[DSN] = True
        check = _compile_check(
            "run-1",
            _regex_rule(),
            0,
            _table(),
            "email",
            SqlServerDialect(),
            [_table()],
            _config(),
        )
        joined = " ".join(check.expressions)
        assert "REGEXP_LIKE([email], ?)" in joined
        assert "IS NOT NULL" in joined
        assert check.binds == ("^[^@]+@[^@]+$",)

    def test_an_absent_server_still_gets_the_named_refusal_at_compile(self) -> None:
        sqlserver_module._REGEXP_LIKE_CACHE[DSN] = False
        rule = _regex_rule()
        table = _table()
        dialect = SqlServerDialect()
        config = _config()
        with pytest.raises(RuleEvaluationError, match="no regular-expression"):
            _compile_check(
                "run-1",
                rule,
                0,
                table,
                "email",
                dialect,
                [table],
                config,
            )

    def test_the_sample_path_gets_the_same_predicate(self) -> None:
        """The sample read asks the dialect the same question with the
        same arguments — one probe, one predicate, both sides."""
        sqlserver_module._REGEXP_LIKE_CACHE[DSN] = True
        rule = _regex_rule()
        rule = rule.model_copy(update={"params": {**rule.params, "sample_rows": True}})
        check = _compile_check(
            "run-1",
            rule,
            0,
            _table(),
            "email",
            SqlServerDialect(),
            [_table()],
            _config(),
        )
        assert check.sample_statement is not None
        assert "REGEXP_LIKE([email], ?)" in check.sample_statement

    def test_sqlite_compilation_is_untouched_by_the_threading(self) -> None:
        """The regression guard for the threading itself: a SQLite
        compile with a config present produces the identical fragment
        the config-less compile always produced."""
        with_config = _compile_check(
            "run-1",
            _regex_rule(),
            0,
            _table(),
            "email",
            SqliteDialect(),
            [_table()],
            _config(),
        )
        without = _compile_check(
            "run-1",
            _regex_rule(),
            0,
            _table(),
            "email",
            SqliteDialect(),
            [_table()],
        )
        assert with_config.expressions == without.expressions
        assert "NOT REGEXP ?" in with_config.expressions[1]
