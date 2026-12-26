"""Server-side read-only enforcement on SQL Server, proven against a live server.

The probe in :meth:`~dqt.sql.dialects.sqlserver.SqlServerDialect.probe_read_only`
turns the ADVISORY guarantee into a per-connection finding. A finding is only
worth emitting if it is true, so this file proves it in both directions
against a real SQL Server:

- a login created with ``db_datareader`` and ``VIEW DEFINITION`` — the recipe
  ``docs/GETTING-STARTED.md`` §1 teaches — is *verified* by the probe, opening
  it with ``read_only=True`` stays silent, and a write through its connection
  fails at the server (permission denied);
- the admin login the CI DSN uses is *not* verified: the probe names the write
  permissions it holds, and ``get_connection`` warns with them.

Runs in the CI ``test-sqlserver`` job against the SQL Server 2022 container
(DSN-gated); skipped locally without ``DQT_SQLSERVER_TEST_DSN``. The logins
created here are dropped again in the fixture's teardown — a test that leaks
logins is a test that fails the next run, which is its own kind of proof.
"""

from __future__ import annotations

import os
import secrets
import string
import uuid
import warnings
from collections.abc import Iterator
from urllib.parse import quote, urlsplit

import pytest

from dqt.common.models import ConnectionConfig
from dqt.sql._connect import get_connection, get_dialect_for

_DSN_ENV = "DQT_SQLSERVER_TEST_DSN"


def _admin_dsn() -> str:
    """Return the CI admin DSN, or skip.

    Returns:
        The DSN from the environment.

    Example:
        dsn = _admin_dsn()
    """
    dsn = os.environ.get(_DSN_ENV)
    if not dsn:
        pytest.skip(f"{_DSN_ENV} is not set; CI sets it against a service container.")
    return dsn


def _password() -> str:
    """Generate a throwaway password.

    Letters and digits only, so it survives URL quoting and the DSN value
    restrictions (``;``, ``{``, ``}``) without escaping games. It guards a
    login this module drops again; nothing secret ever depends on it.

    Returns:
        A 24-character password.

    Example:
        password = _password()
        assert len(password) == 24
    """
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(24))


def _ro_dsn(username: str, password: str) -> str:
    """Rebuild the CI DSN with different credentials.

    Args:
        username: The login to connect as.
        password: Its password.

    Returns:
        A DSN with the same scheme, host, port, database and query options,
        but the given credentials.

    Example:
        dsn = _ro_dsn("dqt_ro_x", "pw")
        assert "dqt_ro_x" in dsn
    """
    parts = urlsplit(_admin_dsn())
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    database = parts.path.lstrip("/")
    query = f"?{parts.query}" if parts.query else ""
    return (
        f"{parts.scheme}://{quote(username)}:{quote(password, safe='')}@"
        f"{host}{port}/{database}{query}"
    )


@pytest.fixture
def read_only_login() -> Iterator[tuple[str, str]]:
    """Create a dedicated read-only login, yield it, then drop it.

    The recipe is the one ``docs/GETTING-STARTED.md`` §1 teaches:
    ``db_datareader`` (SELECT, nothing else) plus ``VIEW DEFINITION`` (what
    makes schema discovery work at all). No write permission is granted
    anywhere, which is what the probe verifies.

    Yields:
        ``(username, password)`` for a login that exists only for this test.

    Example:
        def test_something(read_only_login):
            username, password = read_only_login
    """
    admin = get_connection(ConnectionConfig(id="mssql-ro-setup", dsn=_admin_dsn(), read_only=False))
    name = f"dqt_ro_{uuid.uuid4().hex[:8]}"
    password = _password()
    try:
        cursor = admin.cursor()
        cursor.execute(f"CREATE LOGIN [{name}] WITH PASSWORD = '{password}'")
        cursor.execute(f"CREATE USER [{name}] FOR LOGIN [{name}]")
        cursor.execute(f"ALTER ROLE [db_datareader] ADD MEMBER [{name}]")
        cursor.execute(f"GRANT VIEW DEFINITION TO [{name}]")
        admin.commit()
    finally:
        admin.close()

    yield name, password

    cleanup = get_connection(
        ConnectionConfig(id="mssql-ro-cleanup", dsn=_admin_dsn(), read_only=False)
    )
    try:
        cursor = cleanup.cursor()
        cursor.execute(f"DROP USER IF EXISTS [{name}]")
        cursor.execute(f"DROP LOGIN IF EXISTS [{name}]")
        cleanup.commit()
    finally:
        cleanup.close()


class TestReadOnlyLoginIsVerified:
    """The probe's good direction: a login that cannot write is verified."""

    def test_the_probe_verifies_the_dedicated_login(self, read_only_login: tuple[str, str]) -> None:
        """Opening with ``read_only=True`` must stay silent — the probe
        verified the login, and a warning on a protected connection is the
        noise this design exists to remove."""
        username, password = read_only_login
        config = ConnectionConfig(id="ro", dsn=_ro_dsn(username, password), read_only=True)

        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            connection = get_connection(config)

        try:
            result = get_dialect_for(config).probe_read_only(connection)
            assert result is not None
            assert result.server_side_enforced is True
        finally:
            connection.close()

    def test_the_server_refuses_a_write_through_it(self, read_only_login: tuple[str, str]) -> None:
        """The whole point of the login: a write that reaches the server
        fails at the server, not at DQT's refusal. Error 229, permission
        denied — the message names the permission and the object."""
        username, password = read_only_login
        admin = get_connection(
            ConnectionConfig(id="mssql-ro-table", dsn=_admin_dsn(), read_only=False)
        )
        table = f"dqt_ro_{uuid.uuid4().hex[:8]}"
        try:
            admin.cursor().execute(f"CREATE TABLE {table} (id INT NOT NULL PRIMARY KEY)")
            admin.commit()

            config = ConnectionConfig(id="ro", dsn=_ro_dsn(username, password), read_only=True)
            connection = get_connection(config)
            try:
                cursor = connection.cursor()
                with pytest.raises(Exception) as excinfo:  # noqa: B017,PT011
                    # pyodbc's error classes are not importable here: the
                    # driver-boundary rule keeps driver imports inside
                    # dialects/. The message, not the class, is the claim.
                    cursor.execute(f"INSERT INTO {table} (id) VALUES (1)")
                assert "permission" in str(excinfo.value).lower()
            finally:
                connection.close()
        finally:
            admin.cursor().execute(f"DROP TABLE {table}")
            admin.commit()
            admin.close()


class TestWritableLoginIsWarnedAt:
    """The probe's other direction: the finding must not flatter a writable login."""

    def test_the_admin_login_gets_the_warning_naming_its_permissions(self) -> None:
        """The CI DSN connects as an admin. If the probe ever reported that
        login as verified, every downstream guarantee would be a lie — this
        test fails loudly in exactly that case."""
        config = ConnectionConfig(id="admin", dsn=_admin_dsn(), read_only=True)
        with pytest.warns(RuntimeWarning, match="write permission"):
            connection = get_connection(config)
        connection.close()
