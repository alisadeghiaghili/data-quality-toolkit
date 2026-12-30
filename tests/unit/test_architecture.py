"""Structural tests for `DQT-08`'s single-authority guarantees.

These check the shape of the source tree, not its runtime behaviour, so they
keep holding when a future change is correct but reintroduces a second
authority.

**`ARC-01` has landed**, and these cases seeded `tools/arch_audit.py` as this
docstring said they would. The import-graph rules now live there and are
exercised by ``tests/unit/test_arch_audit.py``, which hands each one a
synthetic violation to catch before running it over the real tree.

What stays here is what the audit deliberately does not do. Packaging is
checked from ``pyproject.toml`` rather than from the import graph -- which
driver is declared in which extra is a distribution question, not an
architectural one, and an audit that read both would answer neither
clearly.
"""

from __future__ import annotations

import ast
import pathlib
import subprocess
import sys
import tomllib

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SOURCE_ROOT = _REPO_ROOT / "src" / "dqt"

# Every database driver DQT may ever import, by module name.
_DRIVER_MODULES = frozenset({"sqlite3", "psycopg", "psycopg2", "pyodbc", "pymssql"})

# Modules permitted to import a driver, as paths relative to src/dqt.
#
# - sql/dialects/*   : the adapter layer. A dialect owning its own driver is
#                      the whole point of the abstraction; the alternative is
#                      _connect.py branching on database to choose an import,
#                      which is the inline branching this package removes.
# - common/storage.py: RunStore opens DQT's *own* results database, which must
#                      stay writable. The roadmap's DQT-08 body excludes it by
#                      name from the user-database consolidation.
_DRIVER_IMPORT_ALLOWLIST = frozenset(
    {
        "sql/dialects/base.py",
        "sql/dialects/__init__.py",
        "sql/dialects/sqlite.py",
        "sql/dialects/postgresql.py",
        "sql/dialects/sqlserver.py",
        "common/storage.py",
    }
)


def _imported_modules(path: pathlib.Path) -> set[str]:
    """Return the top-level module names *path* imports, at any nesting depth."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    return imported


def _source_files() -> list[pathlib.Path]:
    return sorted(_SOURCE_ROOT.rglob("*.py"))


class TestDriverBoundary:
    def test_only_the_dialects_package_imports_a_database_driver(self):
        offenders = {}
        for path in _source_files():
            relative = path.relative_to(_SOURCE_ROOT).as_posix()
            if relative in _DRIVER_IMPORT_ALLOWLIST:
                continue
            drivers = _imported_modules(path) & _DRIVER_MODULES
            if drivers:
                offenders[relative] = sorted(drivers)
        assert offenders == {}, (
            "only dqt.sql.dialects (and common/storage.py, DQT's own results "
            f"database) may import a driver; found {offenders}"
        )

    def test_the_allowlist_names_only_files_that_exist(self):
        # A stale allowlist entry would silently excuse a file that no longer
        # exists while a renamed one slipped through.
        missing = [name for name in _DRIVER_IMPORT_ALLOWLIST if not (_SOURCE_ROOT / name).exists()]
        assert missing == []

    def test_no_dialect_imports_its_optional_driver_at_module_scope(self):
        """Importing dqt must not require psycopg or pyodbc to be installed.

        Only the top level of each dialect module is inspected: a driver
        import nested inside a function body is exactly the intended shape.
        """
        for name in ("postgresql.py", "sqlserver.py"):
            path = _SOURCE_ROOT / "sql" / "dialects" / name
            tree = ast.parse(path.read_text(encoding="utf-8"))
            top_level: set[str] = set()
            for node in tree.body:
                if isinstance(node, ast.Import):
                    top_level.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top_level.add(node.module.split(".")[0])
            assert not (top_level & _DRIVER_MODULES), (
                f"{name} imports a driver at module scope; import it inside connect() instead"
            )


class TestDialectDispatchIsNotDuplicated:
    def test_no_module_outside_dialects_branches_on_a_dialect_name(self):
        """Only the dialects package may compare against a dialect name.

        This is the check that stops the old shape growing back: before
        `DQT-08`, ``rules.py`` tested ``dialect in ("postgresql", "postgres")``
        and ``schema_discovery.py`` tested DSN prefixes, so adding a third
        database meant editing every such site.

        Detection is over the AST, not the source text, and that distinction
        is the point. A textual scan cannot tell a comparison from a docstring
        that merely names a dialect, so it would forbid documenting which
        databases a function supports -- which is not an architectural
        property and would push the codebase toward vaguer docs to satisfy a
        test. Comparisons are what couple a module to a dialect; prose does
        not.
        """
        names = {"sqlite", "postgresql", "postgres", "sqlserver", "mssql"}
        offenders = []
        for path in _source_files():
            relative = path.relative_to(_SOURCE_ROOT).as_posix()
            if relative.startswith("sql/dialects/"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                literals: list[str] = []
                if isinstance(node, ast.Compare):
                    for operand in node.comparators:
                        if isinstance(operand, ast.Constant) and operand.value in names:
                            literals.append(operand.value)
                        elif isinstance(operand, ast.Tuple | ast.List | ast.Set):
                            literals += [
                                e.value
                                for e in operand.elts
                                if isinstance(e, ast.Constant) and e.value in names
                            ]
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    # dsn.startswith("postgresql://") and friends.
                    and node.func.attr in {"startswith", "endswith"}
                ):
                    literals += [
                        a.value.split(":")[0]
                        for a in node.args
                        if isinstance(a, ast.Constant)
                        and isinstance(a.value, str)
                        and a.value.split(":")[0] in names
                    ]
                if literals:
                    offenders.append(f"{relative}:{node.lineno}: {sorted(set(literals))}")
        assert offenders == [], f"dialect-name branching outside dqt.sql.dialects: {offenders}"


class TestPackagingDeclaresOneDriverPerDatabase:
    def test_exactly_one_postgres_driver_in_the_postgres_extra(self):
        pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        extras = pyproject["project"]["optional-dependencies"]["postgres"]
        drivers = [name for name in extras if name.startswith(("psycopg[", "psycopg2", "psycopg>"))]
        assert len(drivers) == 1, (
            f"exactly one PostgreSQL driver must be declared (DQT-08), found {drivers}"
        )
        assert drivers[0].startswith("psycopg["), "psycopg (v3) is the chosen driver, not psycopg2"

    def test_sqlserver_driver_is_an_optional_extra(self):
        pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        extras = pyproject["project"]["optional-dependencies"]
        assert "sqlserver" in extras
        assert any(name.startswith("pyodbc") for name in extras["sqlserver"])

    def test_no_driver_is_a_required_dependency(self):
        pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        required = pyproject["project"]["dependencies"]
        assert not [name for name in required if name.startswith(("psycopg", "pyodbc", "pymssql"))]


class TestTheVizFacetIsPure:
    """`dqt.viz` takes numbers and returns strings, and must keep doing so.

    ``AGENTS.md`` "Architecture rules": dependencies point inward and I/O stays at the edges.
    The chart primitives are the innermost thing in the UI stack -- if they
    stay pure, every consumer can be tested without a database, a browser, or
    a rendering engine, which is the property `VIZ-1` was built for.

    Read as source text rather than by importing, deliberately: an import
    that has already happened elsewhere in the session would not show up.
    """

    def _source(self) -> str:
        """Return ``dqt/viz.py``'s text.

        Returns:
            The module source.

        Example:
            assert "import sqlite3" not in self._source()
        """
        return (pathlib.Path(__file__).resolve().parents[2] / "src" / "dqt" / "viz.py").read_text(
            encoding="utf-8"
        )

    def test_it_reaches_no_database_and_no_dialect(self):
        """A chart function that queried anything would be untestable offline."""
        source = self._source()

        for forbidden in ("sqlite3", "psycopg", "pyodbc", "dqt.sql", "dqt.common"):
            assert forbidden not in source, f"viz.py must not reference {forbidden!r}"

    def test_it_performs_no_io(self):
        """No files, no network, no clock.

        A timestamp would also break determinism, which is what makes the
        geometry assertions in ``test_viz.py`` possible at all.
        """
        source = self._source()

        for forbidden in ("open(", "requests", "urllib", "datetime", "random"):
            assert forbidden not in source, f"viz.py must not use {forbidden!r}"

    def test_it_adds_no_third_party_dependency(self):
        """The whole point of hand-written SVG over a plotting library."""
        source = self._source()

        for forbidden in ("matplotlib", "plotly", "seaborn", "altair", "pygal"):
            assert forbidden not in source


class TestProfilingCannotMutate:
    """Q1, settled 2026-08-26: `run()` must be structurally incapable of writing.

    Not "defaults to off", not "guarded by a flag" -- incapable. A read-only
    guard is a single point of failure, and `ENGINEERING-STANDARDS.md` §1.4's
    reasoning is that a profiling run pointed at production should not have a
    write path in its call graph at all, so that no future edit, config toggle
    or default change can open one.
    """

    def test_the_pipeline_module_does_not_import_a_cleansing_entry_point(self):
        """`pipeline.py` cannot reach plan or apply, by import.

        Import is the cheapest place to enforce this and the hardest to
        subvert by accident: a later contributor adding a cleansing call to
        `run()` has to add an import first, and this fails on the import.
        """
        source = (_SOURCE_ROOT / "sql" / "pipeline.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("cleansing"):
                imported += [alias.name for alias in node.names]

        forbidden = {"cleanse_plan", "cleanse_apply", "apply_cleansing", "revert", "cleanse"}
        assert not (set(imported) & forbidden), (
            f"pipeline.py imports a cleansing entry point: {sorted(set(imported) & forbidden)}. "
            "Q1 requires run()'s call graph to contain no path that mutates."
        )

    def test_the_pipeline_has_no_cleanse_stage(self):
        """`DQTPipeline` exposes no cleansing method at all.

        A `cleanse()` method that happens to be a no-op today is still a
        method a caller can find, and still a place a future edit can fill in.
        """
        from dqt.sql.pipeline import DQTPipeline

        assert not hasattr(DQTPipeline, "cleanse")


class TestMcpServerIsStructurallyReadOnly:
    """The MCP server exposes DQT's results but cannot change them (parity DQT-15).

    "Read-only" here is a property of the import graph, not a guard that can
    be toggled off: ``mcp_server.py`` reaches only the run store and the rule
    suggester, and neither can reach cleansing, so an MCP client looking at
    DQT's results through this server has no path -- by import, not by policy
    -- to mutating the database. The first test is the cheap direct check; the
    second is the transitive one that makes "structurally unreachable" true.
    """

    def test_mcp_server_does_not_import_a_cleansing_entry_point(self):
        """The server module names no cleansing function, directly."""
        source = (_SOURCE_ROOT / "mcp_server.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("cleansing"):
                imported += [alias.name for alias in node.names]

        forbidden = {"cleanse_plan", "cleanse_apply", "apply_cleansing", "revert", "cleanse"}
        assert not (set(imported) & forbidden), (
            f"mcp_server.py imports a cleansing entry point: {sorted(set(imported) & forbidden)}. "
            "The MCP server is read-only by import graph; a cleansing import would "
            "give an MCP client a path to mutate the database."
        )

    def test_importing_mcp_server_never_loads_cleansing(self):
        """The transitive proof: a fresh interpreter imports the server, and
        ``dqt.sql.cleansing`` is not in ``sys.modules`` afterwards.

        A subprocess keeps the check honest -- the test runner's own
        ``sys.modules`` may already hold cleansing from other tests, so this
        asks a interpreter that has imported nothing but DQT's MCP server and
        everything it pulls in. If any module in the server's import graph
        ever reaches cleansing, it appears here and this fails.
        """
        code = "import sys; import dqt.mcp_server; print('dqt.sql.cleansing' in sys.modules)"
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "False", (
            "importing dqt.mcp_server loaded dqt.sql.cleansing; the read-only "
            "server must not reach a mutating module by import graph"
        )


class TestQuotingComesFromTheLiveDialect:
    """A quoting fallback defaults to SQLite, and that default is a bug on other engines.

    ``dqt.sql._identifiers`` resolves a dialect *by name* and defaults that
    name to ``"sqlite"``. It exists for callers that only have a name string.
    A caller that already holds a :class:`~dqt.sql.dialects.base.Dialect` --
    which is every caller downstream of
    :func:`dqt.sql._connect.get_connection` -- must quote through the object
    it has, not through a name that happens to default.

    The failure this prevents is silent, not loud. On SQL Server the fallback
    emits ``"users"`` where the dialect emits ``[users]``, and double quotes
    degrade to a string literal when ``QUOTED_IDENTIFIER`` is off. On
    PostgreSQL the fallback *drops* a ``main`` schema qualifier that the
    SQLite dialect suppresses but a real ``main`` schema does not have, so a
    schema-qualified ``UPDATE`` lands on whatever ``search_path`` resolves.
    Neither raises. Both were real defects in ``cleansing.py`` and
    ``knowledge.py`` until this test existed.
    """

    #: Modules that may resolve a dialect by name. Everything else holds a
    #: dialect object and must use it.
    _NAME_RESOLUTION_ALLOWED = frozenset({"sql/_identifiers.py"})

    def _importers_of_identifiers(self) -> dict[str, list[str]]:
        offenders: dict[str, list[str]] = {}
        for path in _source_files():
            relative = path.relative_to(_SOURCE_ROOT).as_posix()
            if relative in self._NAME_RESOLUTION_ALLOWED:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "dqt.sql._identifiers":
                    offenders.setdefault(relative, []).extend(a.name for a in node.names)
        return offenders

    def test_no_module_quotes_through_the_name_only_fallback(self):
        """Holding a dialect and quoting by name is the defect, not a style choice.

        The allowlist is empty by construction: `_identifiers.py` is the only
        module that resolves a name, and nothing else should import it. A
        future module that genuinely only has a name string gets added here
        explicitly, which is the point -- the choice becomes visible.
        """
        offenders = self._importers_of_identifiers()
        assert not offenders, (
            f"These modules resolve a dialect by name instead of using the "
            f"dialect they hold: {offenders}. The fallback defaults to SQLite, "
            "which silently changes quoting on SQL Server and drops a real "
            "schema qualifier on PostgreSQL. Quote through `dialect`."
        )

    def test_the_fallback_still_defaults_to_sqlite_so_the_test_above_matters(self):
        """The guard is only meaningful while the default is wrong for others.

        If the default ever became "no default", this case fails and the
        allowlist above can be revisited -- rather than the guard silently
        protecting nothing.
        """
        import inspect

        from dqt.sql import _identifiers

        signature = inspect.signature(_identifiers.quote_identifier)
        assert signature.parameters["dialect"].default == "sqlite", (
            "quote_identifier no longer defaults to SQLite. The fallback is "
            "now safe to call without a dialect, so TestQuotingComesFromTheLiveDialect "
            "should be retired rather than kept as a guard against nothing."
        )

    def test_a_held_dialect_quotes_differently_from_the_fallback(self):
        """The premise of the guard, asserted rather than assumed.

        If these two ever agreed on every dialect, the rule above would be
        ceremony. They do not, and this is the evidence.
        """
        from dqt.sql._identifiers import qualified_identifier
        from dqt.sql.dialects import get_dialect_by_name

        sqlserver = get_dialect_by_name("sqlserver")
        assert qualified_identifier("dbo", "orders") == '"dbo"."orders"'
        assert sqlserver.qualified_identifier("dbo", "orders") == "[dbo].[orders]"

        postgresql = get_dialect_by_name("postgresql")
        assert qualified_identifier("main", "orders") == '"orders"'
        assert postgresql.qualified_identifier("main", "orders") == '"main"."orders"'
