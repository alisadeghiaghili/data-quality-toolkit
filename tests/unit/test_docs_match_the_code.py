"""The documents a newcomer reads first must describe this code (`DOC-05`).

`docs/HONESTY-GATE.md` makes a doc claim answerable to a test. Existing gates
cover the claims that live *inside* the package -- `tests/unit/test_version.py`
holds ``dqt/_version.py`` and ``pyproject.toml`` together,
`tests/unit/test_supported_pythons.py` holds the trove classifiers and the CI
matrix together, `tests/unit/test_documented_surface.py` holds the docstrings
to the exports.

Nothing held the **entry points**: `README.md` and `docs/00-START-HERE.md`.
They are the first thing anyone reads and the last thing anyone updates, and
by `1.1.0` both had drifted -- the README announced `1.0.0`, advertised
Python 3.11 and 3.12 while CI tested 3.14, showed a 90% coverage gate against
a configured 95, and denied a feature the pipeline had gained; START-HERE
still called the project "0.1.0 (pre-alpha, not released)" against six
published tags.

Every one of those was true when written. That is the point: prose does not
fail when the code moves under it, so nothing announces the drift. These
tests make the entry documents fail like anything else.

**The import check is the odd one out and earns its place.** It asserts that
the ``dqt`` under test is the one in this working tree. On 2026-09-06 a stale
editable install pointed the interpreter at an unrelated copy of DQT
elsewhere on disk; the suite stopped collecting with 49 ``NameError``s from a
module this repository does not contain. That failure was loud but said
nothing about its cause, and the far worse version is silent: a copy close
enough to import cleanly would let the whole suite pass while testing code
nobody was editing. A green suite must mean *this* source is green.
"""

from __future__ import annotations

import pathlib
import re
import tomllib

import dqt
from dqt.sql.rules import COUNT_BASED_EXPRESSIONS, TABLE_LEVEL_EXPRESSIONS

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_README = _ROOT / "README.md"
_START_HERE = _ROOT / "docs" / "00-START-HERE.md"
_ECOSYSTEM = _ROOT / "docs" / "dqt_ecosystem.md"


def _pyproject() -> dict[str, object]:
    """Return the parsed ``pyproject.toml``.

    Returns:
        The parsed document.

    Example:
        metadata = _pyproject()
    """
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _classified_pythons() -> set[str]:
    """Return the Python versions the trove classifiers claim.

    Returns:
        Versions such as ``{"3.11", "3.12", "3.14"}``.

    Example:
        assert "3.11" in _classified_pythons()
    """
    metadata = _pyproject()
    classifiers = metadata["project"]["classifiers"]  # type: ignore[index]
    return {
        classifier.rsplit(" :: ", 1)[-1]
        for classifier in classifiers  # type: ignore[union-attr]
        if classifier.startswith("Programming Language :: Python :: 3.")
    }


class TestTheSuiteIsTestingThisCheckout:
    """A green suite must mean *this* source tree is green."""

    def test_the_imported_package_comes_from_this_repository(self) -> None:
        """Otherwise every other assertion here describes someone else's code.

        A stale editable install, a leftover entry on ``sys.path``, a wheel
        installed alongside the checkout -- each silently substitutes a
        different DQT, and the only signal is that failures stop making
        sense.
        """
        imported = pathlib.Path(dqt.__file__).resolve()
        expected = (_ROOT / "src" / "dqt").resolve()

        assert imported.parent == expected, (
            f"`import dqt` resolved to {imported}, not to {expected}. "
            "The suite would be testing a different copy of DQT. "
            'Reinstall from this checkout: pip install -e ".[dev,ui]"'
        )


class TestTheReadmeDescribesThisRelease:
    """The README is the first document, and drifts the most quietly."""

    def test_it_announces_the_current_version(self) -> None:
        """A README naming an older release understates what is installed.

        Someone reading it looks for a feature the changelog promised, does
        not find it described, and concludes their install is wrong.
        """
        readme = _README.read_text(encoding="utf-8")

        assert f"`{dqt.__version__}`" in readme, (
            f"README does not mention version {dqt.__version__}."
        )

    def test_the_python_badge_lists_every_supported_version(self) -> None:
        """A badge is a claim about what will work when they install it.

        Omitting a version that CI proves works costs an adopter who filters
        on it; listing one that CI never runs is the unbacked direction, and
        `tests/unit/test_supported_pythons.py` already guards the classifiers
        against the matrix -- so agreeing with the classifiers is enough
        here.
        """
        readme = _README.read_text(encoding="utf-8")
        badge = re.search(r"badge/python-([^-]+)-blue", readme)

        assert badge is not None, "README has no Python badge to check."
        advertised = set(re.findall(r"3\.\d+", badge.group(1)))

        assert advertised == _classified_pythons(), (
            f"README badge advertises {sorted(advertised)}, "
            f"classifiers claim {sorted(_classified_pythons())}."
        )

    def test_the_coverage_badge_matches_the_enforced_floor(self) -> None:
        """`NEW-W` was two coverage numbers disagreeing; this is a third.

        The badge is the number a reader trusts without opening
        ``pyproject.toml``, which makes it the one most worth holding to the
        gate that actually runs.
        """
        readme = _README.read_text(encoding="utf-8")
        badge = re.search(r"coverage%20gate-(\d+)%25", readme)

        assert badge is not None, "README has no coverage badge to check."
        metadata = _pyproject()
        floor = metadata["tool"]["coverage"]["report"]["fail_under"]  # type: ignore[index]

        assert int(badge.group(1)) == floor, (
            f"README badge says {badge.group(1)}%, pyproject enforces {floor}%."
        )


class TestStartHereDescribesThisRelease:
    """It tells the reader to read it before anything else, so it must be true."""

    def test_it_states_the_current_version(self) -> None:
        """It carried "0.1.0 (pre-alpha, not released)" against six tags.

        Of every document in the set this is the one whose staleness
        propagates furthest, because it is the one that claims precedence.
        """
        start_here = _START_HERE.read_text(encoding="utf-8")

        assert f"**Version:** {dqt.__version__}" in start_here, (
            f"docs/00-START-HERE.md does not state version {dqt.__version__}."
        )

    def test_it_does_not_call_a_released_project_unreleased(self) -> None:
        """Pinned separately from the number, because the phrasing outlives it.

        Updating the digits and leaving "pre-alpha, not released" beside them
        is the natural half-fix, and it keeps the part that actually misleads.
        """
        start_here = _START_HERE.read_text(encoding="utf-8")

        assert "not released" not in start_here
        assert "pre-alpha" not in start_here.lower()


class TestTheNormativeDocumentStatesTheCurrentVersion:
    """`docs/CONVENTIONS-DQT.md` outranks most of the set, so it is read as law.

    Its own header says the code wins where the two disagree, which is the
    right rule and is exactly why a stale version line in that header is
    worse here than elsewhere: a reader who trusts the ranking has no reason
    to check the number against anything.

    The "Statuses verified" date beside it is deliberately **not** asserted
    on. It records when the document's status markers were last checked
    against the tree, and moving it without redoing that check would convert
    an honest record of staleness into a false claim of freshness -- the
    precise failure `docs/HONESTY-GATE.md` exists to prevent.
    """

    def test_it_states_the_current_version(self) -> None:
        """It carried "0.1.0 (pre-alpha)" while the tree was at `1.1.0`."""
        conventions = (_ROOT / "docs" / "CONVENTIONS-DQT.md").read_text(encoding="utf-8")

        assert f"**Version:** {dqt.__version__}" in conventions, (
            f"docs/CONVENTIONS-DQT.md does not state version {dqt.__version__}."
        )

    def test_it_does_not_call_the_sqlite_regex_operator_dead(self) -> None:
        """`DQT-04` shipped it, and the document still said it was dead.

        This one is singled out from the document's status tables because of
        which way it is wrong. A stale "not done" tells a DBA that a working
        capability is unusable, and the cost is silent: they route around it
        and never report a bug, so nothing brings the claim back up for
        review.

        ``dqt.sql.dialects.sqlite`` registers the ``REGEXP`` callback and
        owns the compiled-pattern cache behind it. The scaling caveat is
        real and documented -- a per-row Python callback will not scale, so
        PostgreSQL's native operator is preferred at size -- but "slow" and
        "dead" are different claims and only one of them is true.
        """
        conventions = (_ROOT / "docs" / "CONVENTIONS-DQT.md").read_text(encoding="utf-8")
        stale = [
            line
            for line in conventions.splitlines()
            if re.search(r"regex.{0,40}dead|dead.{0,40}(on )?SQLite", line, re.IGNORECASE)
            # A defect table that records what was broken and that it was
            # fixed is not a false claim, and a test that cannot tell the two
            # apart would forbid the project's own history. Only a line
            # asserting deadness in the present tense is a lie.
            and not re.search(r"\bwas dead\b|fixed and merged", line, re.IGNORECASE)
        ]

        assert stale == [], (
            "docs/CONVENTIONS-DQT.md still calls the SQLite REGEXP operator dead, "
            f"which DQT-04 fixed. Stale lines: {stale}"
        )


class TestTheSqlServerDialectDoesNotUnderstateItsCoverage:
    """The module carrying the caveat must drop it when CI removes the cause.

    ``dqt.sql.dialects.sqlserver`` was written before any SQL Server existed
    to test against, and said so honestly: unexercised, no instance and no
    ``pyodbc`` in CI, ``connect`` and ``fetch_column_metadata`` never run
    against a real server.

    `GATE-02` then added a live SQL Server 2022 service to CI, installed the
    ODBC driver and the ``sqlserver`` extra, and ran both the integration
    suite and the four-hash read-only proof against it. The caveat stayed.

    Understating coverage is the direction that costs most here, because SQL
    Server is the engine where DQT's own guard is the only thing between a
    caller and a write. A DBA who reads "never been run against SQL Server"
    in the module that enforces that guard has every reason not to trust it,
    and no way to discover from the module that the sentence is out of date.
    """

    def test_it_does_not_claim_to_be_unexercised_while_ci_exercises_it(self) -> None:
        """Tied to the workflow, so the claim becomes true again if CI drops it.

        Asserting the absence of the words alone would forbid an honest
        caveat if the live job were ever removed. The condition is what makes
        this a doc-vs-code check rather than a banned-phrase list.
        """
        workflow = (_ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8")
        exercised = "mcr.microsoft.com/mssql/server" in workflow

        if not exercised:
            return

        import dqt.sql.dialects.sqlserver as dialect_module

        docstring = dialect_module.__doc__ or ""
        stale = [
            phrase
            for phrase in (
                "Unexercised against a real server",
                "has never been run against",
                "No SQL Server instance",
            )
            if phrase in docstring
        ]

        assert stale == [], (
            "CI runs a live SQL Server, but dqt.sql.dialects.sqlserver still "
            f"says it is untested. Stale phrases: {stale}"
        )


class TestTheMaturityClaimMatchesTheVersion:
    """``Development Status`` is what PyPI shows before anyone reads a word."""

    def test_a_one_point_x_release_is_not_classified_pre_release(self) -> None:
        """`1.0.0` froze four surfaces under test; "Pre-Alpha" denies that.

        This is the honesty gate pointing the other way from usual -- the
        code is further along than the claim, and understating maturity on
        the page a prospective user lands on is still a false statement about
        the project.
        """
        major = int(dqt.__version__.split(".", 1)[0])
        if major < 1:
            return

        metadata = _pyproject()
        classifiers = metadata["project"]["classifiers"]  # type: ignore[index]
        status = [
            classifier
            for classifier in classifiers  # type: ignore[union-attr]
            if classifier.startswith("Development Status ::")
        ]

        assert status, "No Development Status classifier."
        assert not any(
            phase in status[0] for phase in ("Pre-Alpha", "Alpha", "Beta", "Planning")
        ), f"Version {dqt.__version__} is classified {status[0]!r}."


class TestAgentsMdTeachesTheGateThatActuallyRuns:
    """`AGENTS.md` is the document an agent is told to obey, so its commands run.

    Every other gate in this file holds a *claim*. This one holds an
    *instruction*, which is worse to get wrong: a reader following it changes
    their own behaviour. `AGENTS.md` told contributors to run
    ``pytest --cov=src/dqt --cov-fail-under=80`` while ``pyproject.toml``
    enforced 95 -- and a command-line flag beats a config file silently, so an
    agent that obeyed the document lowered the gate, passed locally, and failed
    CI. That is precisely the two-number failure
    ``tests/unit/test_coverage_gate.py`` was written to prevent, except that
    test only inspects ``ci.yaml`` and could not see the document.

    The same file also carried a note asserting a live SQL-injection vector in
    ``sql/rules.py`` that had been fixed and merged months earlier. A stale
    status claim is a defect under this repo's own honesty gate in *either*
    direction; this one understated a closed security property and told every
    future agent to treat a fixed hole as an open one.
    """

    @staticmethod
    def _shell_commands(document: str) -> list[str]:
        """Return the command lines inside the document's fenced code blocks.

        Args:
            document: Markdown text.

        Returns:
            Non-comment lines from ``` fences, with the fence markers removed.

        Example:
            assert _shell_commands("```bash\\ntrue\\n```") == ["true"]
        """
        commands: list[str] = []
        inside = False
        for line in document.splitlines():
            if line.strip().startswith("```"):
                inside = not inside
                continue
            if inside and line.strip() and not line.strip().startswith("#"):
                commands.append(line)
        return commands

    def test_it_does_not_teach_a_command_that_overrides_the_coverage_floor(
        self,
    ) -> None:
        """The flag is the defect, not the number beside it.

        Passing ``--cov-fail-under`` at all is what breaks: whichever number it
        carries, it beats ``pyproject.toml`` without telling anyone, which is
        how the last one went unnoticed for a release.

        Only fenced commands are inspected. Prose that *explains* why the flag
        is absent has to be able to name it, and a test that could not tell an
        instruction from a warning about it would forbid the explanation along
        with the thing it explains.
        """
        agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        offending = [line for line in self._shell_commands(agents) if "--cov-fail-under" in line]

        assert not offending, (
            "AGENTS.md tells the reader to run a command passing "
            "--cov-fail-under, which overrides pyproject.toml silently. Set "
            f"the floor in pyproject.toml alone. Found: {offending}"
        )

    def test_the_coverage_number_it_does_quote_matches_the_floor(self) -> None:
        """Where the document names the floor in prose, the prose must agree.

        Stripped of the flag, "the floor is 95" is still a claim a reader
        repeats, and repeating a wrong one is how a number survives a fix.
        """
        agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        floor = _pyproject()["tool"]["coverage"]["report"]["fail_under"]  # type: ignore[index]

        quoted = {int(match) for match in re.findall(r"floor is \*\*(\d+)\*\*", agents)}
        assert quoted, "AGENTS.md no longer states the floor; update or drop this test."

        assert quoted == {int(floor)}, (
            f"AGENTS.md states a coverage floor of {sorted(quoted)}; "
            f"pyproject.toml enforces {floor}."
        )

    def test_it_does_not_claim_an_open_sql_injection_vector_that_is_closed(
        self,
    ) -> None:
        """Pinned by phrasing, because the phrasing is what misleads.

        "still interpolates" and "known, tracked gap" are the words that made
        readers believe a fixed hole was open. Asserting on the absence of the
        claim rather than the presence of a correction means the note cannot
        come back in different wording.
        """
        agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")

        for phrase in ("still interpolates rule parameter values", "known, tracked gap"):
            assert phrase not in agents, (
                f"AGENTS.md still tells the reader that sql/rules.py has an "
                f"open injection vector ({phrase!r}). DQT-02 fixed and merged "
                "it; tests/unit/sql/test_sql_injection.py holds the reproduction."
            )

    def test_it_names_every_dialect_the_code_supports(self) -> None:
        """Its scope line is what an agent believes DQT is for.

        It listed SQLite and Postgres while the tree carries a full SQL Server
        dialect and CI runs one against a live container.
        """
        agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")

        assert "SQL Server" in agents, (
            "AGENTS.md's scope line does not mention SQL Server, which the "
            "tree supports and .github/workflows/ci.yaml exercises."
        )


class TestTheEcosystemMatrixDescribesTheShippedDqt:
    """`docs/dqt_ecosystem.md` was last verified 2026-08-17 at `4629925`.

    Three of its claims have been false for months: that DQT is
    "Pre-release" (1.17.0 is tagged and the trove classifier says
    Production/Stable), that it meets "1 of 14" floor requirements
    (`dqt_competitors.md` §1 counted 15 of 15 met on 2026-09-06), and that it
    has no `bridges/` package (`bridges/missingly.py` has shipped and is
    tested). The matrix also rates DQT's stack as SQLite+PostgreSQL while the
    tree carries a SQL Server dialect CI exercises against a live server, and
    it carries Baselinr as "Active (young)" a year after its repository went
    quiet -- `dqt_competitors.md` §2.3 withdrew that status on 2026-12-13.

    The stale direction is the dangerous one, as §3.4 of 00-START-HERE.md
    records: a matrix that rates the old DQT sends roadmap decisions aimed at
    a product that no longer ships.
    """

    def test_it_does_not_carry_the_stale_floor_claims(self) -> None:
        """Each phrase is a claim a roadmap decision could be built on.

        "1 of 14" understates a floor that closed at 15 of 15; "Pre-release"
        denies six published tags; "No bridges/" denies a shipped package.
        The test asserts absence rather than corrected wording, so a claim
        cannot come back in different clothes.
        """
        doc = _ECOSYSTEM.read_text(encoding="utf-8")

        for phrase in ("1 of 14", "Pre-release", "No bridges/"):
            assert phrase not in doc, (
                f"docs/dqt_ecosystem.md still claims {phrase!r}, which the "
                "source tree has not said for months."
            )

    def test_the_dqt_row_names_sql_server(self) -> None:
        """Targeted at the DQT row, because containment proves nothing.

        Competitor rows already name SQL Server (SQL Server DQS, the SSIS
        task), so a whole-document check would pass without DQT's own stack
        cell ever mentioning the engine `src/dqt/sql/dialects/sqlserver.py`
        supports and CI exercises against a live container.
        """
        doc = _ECOSYSTEM.read_text(encoding="utf-8")
        dqt_rows = [line for line in doc.splitlines() if line.startswith("| **DQT")]

        assert dqt_rows, "The matrix has no DQT row to check."
        assert any("SQL Server" in line for line in dqt_rows), (
            "The DQT row does not name SQL Server, which the tree supports "
            "and .github/workflows/ci.yaml exercises."
        )

    def test_it_marks_baselinr_dormant(self) -> None:
        """`dqt_competitors.md` §2.3 withdrew "Active" on 2026-12-13.

        The repository (`baselinrhq/baselinr`) has not been pushed since
        2025-12-28. A matrix carrying it as a live baseline benchmarks
        against a ghost -- the file's own maintenance rule, in the one
        direction it does not name.
        """
        doc = _ECOSYSTEM.read_text(encoding="utf-8")
        baselinr_rows = [
            line for line in doc.splitlines() if line.startswith("|") and "Baselinr" in line
        ]

        assert baselinr_rows, "The matrix has no Baselinr row."
        assert any("Dormant" in line for line in baselinr_rows), (
            "Baselinr is still marked active; dqt_competitors.md §2.3 "
            "recorded it dormant since 2025-12-28 (re-verified 2026-12-13)."
        )


class TestTheStartHereEcosystemListNamesTheLiveSiblings:
    """The sibling list still names `py-distfit-pro`.

    GitHub renamed that repository to `veridist` -- the API for the old name
    resolves to the new one -- and the parity campaign builds DQT's
    distribution-fitting bridge against `veridist`. A list that names a
    repository nobody can find sends readers to a dead end, and hides the
    sibling DQT actually integrates with.
    """

    def test_it_names_veridist_in_the_ecosystem_list(self) -> None:
        """Checked inside the list's own parentheses, not anywhere in the file.

        "veridist" appearing in an unrelated sentence would not put it in
        the ecosystem list, which is the claim under test.
        """
        start_here = _START_HERE.read_text(encoding="utf-8")
        match = re.search(r"Aghili data ecosystem.*?\(([^)]*)\)", start_here, re.DOTALL)

        assert match is not None, "00-START-HERE.md has no Aghili ecosystem list."
        assert "veridist" in match.group(1), (
            "docs/00-START-HERE.md's ecosystem list does not name veridist, "
            "the renamed py-distfit-pro repository DQT bridges to."
        )


class TestTheExpressionCountIsHeld:
    """The closed set's size, said the same way in code and docs.

    The count has gone stale before: the docs claimed fourteen while the
    tree carried sixteen, and sixteen while it carried eighteen (parity
    DQT-03 added ``STRING_LENGTH`` and ``WHITESPACE``; DQT-04 added
    ``AGGREGATE_RANGE`` and ``MONOTONIC``). The code side is computed
    from the engine's own sets, so a doc that disagrees with them fails
    here rather than in a reader's head — and adding a twenty-fourth
    expression without moving the docs fails the same way. Parity DQT-10
    added ``KEY_DIFF``, the twenty-third.
    """

    def test_the_closed_set_holds_twenty_three_expressions(self) -> None:
        # AGGREGATE_RANGE produces a single verdict, not a violation count,
        # so it sits outside both count-based and table-level sets; the
        # union names it explicitly so the closed set has one derivable
        # home. A future twenty-fourth expression fails the count below
        # until the docs and this test move with it.
        closed = COUNT_BASED_EXPRESSIONS | TABLE_LEVEL_EXPRESSIONS | {"AGGREGATE_RANGE"}

        assert len(closed) == 23, (
            f"The engine's closed set holds {len(closed)} expressions; the "
            "docs and this test say twenty-three. Update both together."
        )

    def test_no_entry_document_claims_a_stale_count(self) -> None:
        for relative in (
            "README.md",
            "docs/00-START-HERE.md",
            "docs/CONVENTIONS-DQT-data-model.md",
            "docs/dqt_ecosystem.md",
            "docs/GETTING-STARTED.md",
        ):
            text = (_ROOT / relative).read_text(encoding="utf-8").lower()

            for stale in (
                "fourteen",
                "sixteen",
                "eighteen",
                "nineteen",
                "twenty-one",
                "twenty-two",
            ):
                assert stale not in text, (
                    f"{relative} still claims {stale} expressions; the closed set moved."
                )
            assert "twenty-three" in text, (
                f"{relative} does not state the current expression count."
            )
