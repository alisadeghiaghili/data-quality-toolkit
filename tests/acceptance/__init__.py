"""The complete-feature acceptance facet: cross-cutting end-to-end proofs.

Unit tests prove pieces; integration tests prove engines. This package
proves the whole tool the way an operator meets it — one real CLI run
against a hand-seeded world, every verdict checked against arithmetic
derived before any code ran, plus the API facets (RunStore strictness,
semantic validation, cleansing round-trip, drift) on the same world.

The suite is collected by CI's integration job (SQLite profile, no
coverage gate — it proves behaviour, it does not add new source lines).
"""
