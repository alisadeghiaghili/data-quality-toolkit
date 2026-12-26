"""The benchmark evidence write proves its path stays home — S8707.

The write target is a constant derived from ``__file__``, but the rule's
concern is real: a path assembled near CLI-controlled code must be proven
to stay where it belongs *before* anything is written, so a moved checkout
or a swapped ``results`` entry cannot turn ``--write`` into an arbitrary
write. This file pins that proof.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BENCH_DIR = _REPO_ROOT / "benchmarks"


def _load_benchmark() -> object:
    """Import ``benchmarks/benchmark.py`` the way a script consumer would.

    The module resolves ``budgets`` and ``dqt`` through ``sys.path``, so the
    benchmark directory goes on the path before the load, exactly as running
    the script does.
    """
    sys.path.insert(0, str(_BENCH_DIR))
    spec = importlib.util.spec_from_file_location(
        "benchmark_under_test", _BENCH_DIR / "benchmark.py"
    )
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RuntimeError("cannot load benchmark.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["benchmark_under_test"] = module
    spec.loader.exec_module(module)
    return module


class TestResultsFileValidation:
    def test_the_real_evidence_path_passes_validation(self) -> None:
        benchmark = _load_benchmark()
        validated = benchmark._validated_results_file()  # type: ignore[attr-defined]
        expected = (_BENCH_DIR / "results" / "latest.json").resolve()
        assert validated == expected

    def test_a_path_outside_the_benchmark_dir_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        benchmark = _load_benchmark()
        monkeypatch.setattr(benchmark, "RESULTS_FILE", tmp_path / "elsewhere" / "latest.json")  # type: ignore[attr-defined]
        with pytest.raises(RuntimeError, match="outside"):
            benchmark._validated_results_file()  # type: ignore[attr-defined]
