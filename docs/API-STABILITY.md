# API stability

What DQT promises not to break, and how something leaves the promise once it
is in it.

This exists because `1.0.0` means, for a library, exactly one thing: a
commitment not to break the public API. That commitment is only meaningful if
the surface was **decided** rather than inherited — otherwise whatever happens
to be importable on release day becomes the promise, including the accidents.

`tests/unit/test_public_api_surface.py` enforces everything on this page. A
document nobody checks is a wish.

---

## 1. What is public

**Everything exported from `dqt` itself.** Import it from there:

```python
from dqt import DQTPipeline, ConnectionConfig, ExitCode, decide_exit_code
```

That surface covers configuring a run, running it, reading the result,
catching what it raises, and gating CI on the outcome. It is asserted by
**equality**, not containment: a name added by accident fails the suite as
loudly as one removed on purpose, because additions to a frozen API are cheap
to make and expensive to undo.

**Plus these submodules, each declaring its own `__all__`:**

| Module | Why it is not at the top level |
|---|---|
| `dqt.sql.cleansing` | Cleansing writes. `Q1` requires reaching it to be a deliberate act rather than an import that happens to be at hand. |
| `dqt.bridges` | Optional by design; DQT is fully usable without any sibling analyser. |
| `dqt.common.storage` | `RunStore` is for tools built on DQT, not for a first run. |
| `dqt.exceptions`, `dqt.exit_codes` | Re-exported at the top level; the modules are the canonical home. |
| `dqt.alerts` | Outbound notifications. Like cleansing, reaching it is a deliberate act: `dispatch(result, actions)` is called by the CLI after a run or explicitly by a caller, and the config key that feeds it (`actions`) is frozen with the rest of the config surface. |
| `dqt.suggest` | Candidate rule generation from a profile (added 2026-12-13, parity Phase 1.4). Not at the top level because its output is a proposal for human review, never a verdict: `suggest_rules(config, tables)` returns rule dicts at `severity: warning` that the CLI writes as a file. Nothing in it is applied. |
| `dqt.contracts` | ODCS v3 contract conversion (added 2026-12-30, parity DQT-07). Not at the top level because it is a boundary translator: it reads and writes the Open Data Contract Standard, a format DQT consumes and produces, not a surface of a run. |
| `dqt.mcp_server` | The read-only MCP server (added 2026-12-30, parity DQT-15). Not at the top level because it is a server entry point, not a surface of a run: `dqt mcp --store PATH` runs it, and `handle_request` / `serve` / `TOOLS` are its importable surface. Read-only by import graph -- none of its names can reach cleansing. |

## 2. What is not public

- **Anything not listed in a module's `__all__`.** A module without one
  re-exports everything it imported, which is how `dqt.sql.cleansing` came to
  advertise `quote_identifier`, `discover_schema` and `get_connection` —
  none of them cleansing's to promise. Every module in the promise now
  declares its surface, so what is public is a decision rather than a
  consequence of an import.
- **Anything under a leading underscore.** `dqt.sql._connect` and
  `dqt.sql._identifiers` hold real machinery that DQT uses internally. The
  underscore is the only signal a Python caller gets, so it carries the whole
  message.
- **The CLI's internal helpers.** `dqt profile`'s flags and
  [exit codes](../README.md#exit-codes) are a contract; the functions behind
  them are not.
- **The storage schema.** `dqt_runs.db` is a local artifact whose shape may
  change in a minor release — but since parity DQT-13 (2026-12-30) it
  migrates rather than being recreated: `RunStore.init_schema` carries a
  version-3-or-newer store forward through the ordered, purely additive
  chain (`_MIGRATION_DDL`, one transaction), preserving every row, and
  refuses only a store *newer* than the running DQT writes or one below the
  v3 baseline, with `StorageError` naming the file and the fix. Querying it
  directly is supported for reading. The schema itself is still not a
  promise: the chain promises history survives a schema change, not that
  the shape is stable.

## 3. What the version number means

`MAJOR.MINOR.PATCH`, and the numbers are claims like any other
(`HONESTY-GATE.md`).

| Change | Version |
|---|---|
| Removing or renaming a public name; changing a signature incompatibly; changing an exit code's meaning | **major** |
| Adding a public name; adding an optional parameter; deprecating something | **minor** |
| Fixing behaviour that was already documented and wrong | **patch** |

A fix that changes what a correct caller observes is not a patch, whatever
its size. If a rule that silently passed starts failing, runs that used to
exit `0` now exit `1` — that is a behaviour change reaching a CI gate, and it
gets a minor at least.

## 4. How something leaves the surface

Removal takes a full minor cycle, and the caller finds out from their own
test suite rather than from a changelog they had no reason to open:

1. **Deprecate.** The name keeps working and emits a `DeprecationWarning`
   naming its replacement and pointing here. Recorded in `CHANGELOG.md` under
   *Deprecated*.
2. **Wait at least one minor release.** Long enough for a caller who upgrades
   normally to see the warning before the removal.
3. **Remove**, in a major release, listed under *Removed*.

A deprecation that never warns is a note; a removal without one is a break.

The replacement has to exist and be at least as capable **before** step 1.
"Use something else" is not a migration path.

## 5. Current deprecations

| Name | Since | Replacement | Why |
|---|---|---|---|
| `dqt.sql.cleansing.apply_cleansing` | 0.1.0 | `cleanse_plan()` / `cleanse_apply()` / `revert()` | It writes its log to memory and returns it, so a caller who drops the return value loses the before-values permanently and the change cannot be undone — the defect `DQT-05` exists to fix. The replacement persists the log against a `plan_id` and can undo automatically. |

## 6. The surfaces beyond the import list

`docs/PROPOSAL-v1.0-roadmap.md` §1 is explicit that a compatibility promise
covers more than what a Python caller imports. Each of these is frozen, and
each is held by a named test.

### The CLI

`dqt profile`'s **flags** and **exit codes** are a contract, because a CI
pipeline is scripted against them and a changed exit code changes whether a
build goes red. Every flag also carries help text, and a flag with a closed
set of values names them — `--fail-on` decides whether CI fails, and guessing
at its values is guessing at a gate.

Held by `tests/unit/test_documented_surface.py` and
`tests/unit/test_exit_codes.py`.

### The config file

The keys DQT accepts in `connection.yaml`, `pipeline.yaml` and a rules file
are frozen by name, **and unknown keys are refused**.

That refusal is the part worth explaining. pydantic ignores extras by
default, so `exclude_tabels` used to parse cleanly and DQT would profile
every table the author meant to skip. `read_only` is the reassuring case
rather than the representative one — its default is already `true`, so
misspelling it fails safe. Every other key failed in the direction of doing
*more* than was asked.

Defaults are frozen with the keys, because a default is what a config that
omits a key *means*. Flipping `read_only`'s would turn every config that
omits it into one that permits writes — a break no signature records and no
import error announces.

Held by `tests/unit/test_config_schema_frozen.py`.

### The UI: the JSON is frozen, the HTML is not

A deliberate split.

**The six JSON endpoints are inside the promise.** `/health`, `/runs`,
`/runs/{id}`, `/runs/{id}/tables`, `/runs/{id}/metrics`, `/runs/{id}/issues`
return documented shapes that someone will script against, and a script
cannot tell the difference between a renamed key and a bug.

**The HTML screens are outside it.** `/ui`, `/ui/runs/{id}`,
`/ui/runs/{id}/issues`, `/ui/runs/{id}/rules` and `/ui/rules/{name}` render a
presentation. Freezing their markup would mean a clearer table or a better
chart is a breaking change, which would stop the screens improving for no
one's benefit — nobody parses them, and anyone tempted to should use the JSON
that exists for exactly that.

The URLs themselves are stable; what they render is not.

> `docs/PROPOSAL-v1.0-roadmap.md` §4 recommended deferring a dashboard past
> 1.0 and keeping only the read-only surface and the HTML report. The owner
> asked for the screens on 2026-09-05 and they were built (`VIZ-1`…`VIZ-6`).
> That recommendation is superseded by an owner decision, recorded here
> rather than left as a contradiction between two documents.

## 7. What was deliberately not frozen, and now is

Both blockers this section used to list are closed.

- ~~**The facet modules are decided.**~~ `sql/knowledge.py` and `viz.py` are
  built and tested. `docs/CONVENTIONS-DQT.md` §2 carries no row reading "not
  started".
- ~~**The performance work has shaped the interfaces.**~~ The
  approximate-distinct option, grouped rules and paged cleansing reads have
  all landed, and each changed a signature — which is why freezing before
  them would have meant deprecating a just-frozen API.
