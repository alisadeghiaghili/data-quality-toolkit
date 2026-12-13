"""
dqt.sql._connect
================

The single place a **user database** connection is ever opened (`DQT-08`).

Before this module there were two independent connection paths:
``rules._get_connection`` and ``schema_discovery.connect_sql``. They used
different PostgreSQL drivers (``psycopg2`` and ``psycopg``), and only the
first honoured ``ConnectionConfig.read_only`` at all — ``connect_sql``
contained no reference to the flag, so schema discovery and profiling opened
writable connections no matter what the configuration said. Nothing exploited
that (both paths only ever issued ``SELECT``), but it meant `DQT-03`'s
read-only enforcement was a property of one helper rather than of the
codebase.

Not in scope, deliberately. :meth:`dqt.common.storage.RunStore._connect`
opens DQT's **own** results database, which must stay writable. The roadmap's
`DQT-08` body excludes it by name and so does this module.

Compatibility with the still-open two-connection question. The owner has an
open proposal to give DQT two separately-credentialed connections, one
read-only and one writable. Consolidating on a single
:func:`get_connection` today is not a vote against that: if it is adopted,
this module gains a sibling ``get_write_connection`` beside the existing
function. One function per role, in one module, is the shape either
resolution wants.
"""

from __future__ import annotations

import warnings
from typing import Any

from dqt.common.models import ConnectionConfig
from dqt.sql.dialects import Dialect, ReadOnlyEnforcement, get_dialect


def get_connection(connection_config: ConnectionConfig) -> Any:
    """Open a connection to the user database described by *connection_config*.

    The dialect is resolved from the DSN and asked to open the connection, so
    the read-only incantation is whichever one that database actually
    supports rather than a branch written here.

    Where a dialect cannot enforce read-only at the driver or server — today
    only SQL Server, whose
    :attr:`~dqt.sql.dialects.base.ReadOnlyEnforcement.ADVISORY` value says so
    — the connection is additionally *probed*: the dialect asks the server
    what the login may actually write (:meth:`Dialect.probe_read_only`), and
    the finding is reported with the :class:`RuntimeWarning`. When the probe
    verifies the login holds no write permission, no warning is emitted: on
    that connection the guarantee is real. Opening an advisory connection
    silently would let a caller believe it had a guarantee DQT cannot give on
    that database; warning blindly would hide the connections that *are*
    protected.

    The probe costs one metadata query per connection open on an ADVISORY
    dialect with ``read_only=True`` — no table is touched, no write attempted.
    A failing probe never breaks the connection: it falls back to the plain
    advisory warning.

    Args:
        connection_config: Validated connection configuration. Its
            ``read_only`` flag defaults to ``True``.

    Returns:
        An open DBAPI 2.0 connection. The caller owns it and must close it.

    Raises:
        ValueError: If the DSN names no supported dialect.
        ImportError: If the resolved dialect's driver is not installed.

    Example:
        from dqt.common.models import ConnectionConfig

        config = ConnectionConfig(id="t", dsn="sqlite:///:memory:")
        connection = get_connection(config)
        connection.close()
    """
    dialect = get_dialect(connection_config.dsn)
    connection = dialect.connect(connection_config)
    if (
        connection_config.read_only
        and dialect.read_only_enforcement is ReadOnlyEnforcement.ADVISORY
    ):
        _warn_advisory_read_only(connection_config, dialect, connection)
    return connection


def _warn_advisory_read_only(
    connection_config: ConnectionConfig, dialect: Dialect, connection: Any
) -> None:
    """Warn about an advisory read-only connection, enriched by the probe.

    The warning says what DQT cannot guarantee; the probe says what *this
    login* can. A verified read-only login is not warned at — a warning that
    fires on protected connections is noise a DBA learns to ignore, and the
    day it matters it gets missed.

    Args:
        connection_config: The configuration whose connection was just opened.
        dialect: The dialect that opened it (``ADVISORY``; the caller gates).
        connection: The open connection to probe.

    Returns:
        None.

    Example:
        _warn_advisory_read_only(config, SQLSERVER, connection)  # doctest: +SKIP
    """
    base_message = (
        f"Connection {connection_config.id!r} asks for read_only=True, but the "
        f"{dialect.name!r} dialect cannot enforce it: read-only is advisory there, "
        "not enforced by the driver or the server. DQT still refuses to build "
        "mutating SQL against this connection, but the database will not stop a "
        "write that reaches it."
    )
    try:
        probe = dialect.probe_read_only(connection)
    except Exception:  # noqa: BLE001 - a probe must never break opening a connection
        probe = None
    if probe is not None and probe.server_side_enforced:
        return
    finding = (
        probe.details
        if probe is not None
        else "the probe could not run; the login's write privileges are unknown"
    )
    warnings.warn(f"{base_message} Probe finding: {finding}", RuntimeWarning, stacklevel=3)


def get_dialect_for(connection_config: ConnectionConfig) -> Dialect:
    """Resolve the dialect for a connection configuration.

    A one-line convenience over :func:`~dqt.sql.dialects.get_dialect`, so a
    caller that holds a :class:`~dqt.common.models.ConnectionConfig` does not
    have to reach into its ``dsn`` attribute to find out which database it is
    talking to.

    Args:
        connection_config: Validated connection configuration.

    Returns:
        The shared dialect instance for that configuration's DSN.

    Raises:
        ValueError: If the DSN names no supported dialect.

    Example:
        from dqt.common.models import ConnectionConfig

        config = ConnectionConfig(id="t", dsn="sqlite:///:memory:")
        assert get_dialect_for(config).name == "sqlite"
    """
    return get_dialect(connection_config.dsn)


__all__ = ["ReadOnlyEnforcement", "get_connection", "get_dialect_for"]
