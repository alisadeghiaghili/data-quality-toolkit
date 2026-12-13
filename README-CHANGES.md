# DQT Document Review — Deliverables Index

> **Historical record. Not current state.** Produced 15 August 2026, against
> DQT 0.1.0. Nothing below describes the project as it is now — read
> `docs/00-START-HERE.md` §3 for the re-verified state, and `CHANGELOG.md` for
> what has shipped since. `docs/00-START-HERE.md` §1 ranks dated reviews as
> "historical record only"; this file is one. It is kept because it records
> *why* several conventions read as they do, and deleting the reasoning would
> lose more than keeping a stale index costs.
>
> Two entries below are known-stale even as history: the `SKILL-dqt-*.md` rows
> name files that have since been removed (their replacements are
> `docs/guides/GUIDE-dqt-*.md`), and the second action item was fixed by
> `DQT-02`.

Produced 15 August 2026. Persian critical review + corrected English documents.

| File | Replaces | Nature of change |
|---|---|---|
| `DQT-Critical-Review-FA.md` | — (new) | Persian critical review: 2 blockers, 7 major, 8 minor findings, plus external-claim verification. Read this first. |
| `docs/CONVENTIONS-DQT.md` | `CONVENTIONS-DQT.md` | Now canonical. Adds a closed six-dimension vocabulary (§0), a normative safety model (§1: connection roles, plan/apply cleansing, undo statements, rule-file threat model), a supported-dialect matrix (§3), an evidence rule for status claims (§4), verified statuses throughout, and a Withdrawn/Closed register (§6). |
| `docs/CONVENTIONS-DQT-data-model.md` | `CONVENTIONS-DQT-data-model.md` | Adds the aggregation contract (§0) that resolves the double-counting ambiguity; defines `RuleScope` and `SamplingConfig` (previously referenced but never defined); adds `StageError`, `CleansingLog`, `EvidenceConfig`, `CleansingConfig`; run-status semantics; storage schema extended with `connections`, `run_rule_results`, `cleansing_log`, foreign keys, NULL-safe uniqueness indexes, dimension CHECKs, retention. |
| `SKILL-dqt-architect.md` | `SKILLdqtarchitect.md` | No longer restates the conventions (that duplication is what caused the drift). Adds evidence discipline, routing rules vs. the UI skill, non-negotiable safety refusals, and a structured output format. |
| `SKILL-dqt-ui-designer.md` | `SKILLdqtuidesigner.md` | Adds mandatory accessibility (colour is never the sole severity carrier), RTL/bilingual requirements, the aggregation constraint, run-status visibility, and an explicit ban on a cleansing apply action in v0.1. |
| `instruction.md` | `instruction.md` | Reduced to routing and working method; domain rules now live only in the conventions. |
| `docs/dqt_ecosystem.md` | `dqt_ecosystem.md` | Splits `DQT (current)` from `DQT (target)`; replaces the self-certifying "Uses missingly" column with "Extensibility"; adds maintenance status; adds an evidence table for every current rating. |
| `docs/dqt_competitors.md` | `dqt_competitors.md` | Every floor requirement now carries a MET/PARTIAL/NOT MET status (1 of 14 met); competitors carry maintenance status; the MobyDQ "latency" scope trap is called out. |
| `docs/DQT-UI-Ecosystem.md` | `DQT UI Ecosystem.md` | Separates the DataLens research prototype from Yandex DataLens (the BI product), which earlier revisions had conflated into one tool; the BI patterns are reclassified as anti-patterns. |
| `docs/dqt-reference-sources.md` | `dqt-reference-sources.md` | Great Expectations links moved off the unmaintained 0.18 branch; Griffin and Talend reclassified; unverifiable sources marked; a "gaps" section lists design dependencies with no reference. |
| `DQT-Status-Record-Corrected.md` | `DQT_Space_Summary_Complete.md` | Rewritten against read source. Adds a "Retired Claims" section listing five claims from the previous record that do not hold against `main`. |

## The two things to act on first

*Both are closed. Kept as the record of what was wrong at the time.*

1. **§S1–S5 of `CONVENTIONS-DQT.md`** — the cleansing safety model. The previously
   recorded task "wire `cleanse` into `run()`" would make the default profiling
   run mutate production. It is formally withdrawn, and `run()` still cannot
   reach a cleansing call: `tests/unit/test_architecture.py::TestProfilingCannotMutate`
   and `tools/arch_audit.py` both enforce that structurally.
2. **§S6a** — `range` bounds from rule YAML were interpolated into SQL as
   literals. Fixed by `DQT-02` (merged via PR #3, `e72d93d`): every literal is
   now a DBAPI bind parameter. The exploit reproduction and the regression tests
   are in `tests/unit/sql/test_sql_injection.py`.
