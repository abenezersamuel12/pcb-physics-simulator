"""Unit tests for mechanical CI guardrails (scripts/ci_checks.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_SCRIPT = REPO_ROOT / "scripts" / "ci_checks.py"


def _load_ci_module():
    spec = importlib.util.spec_from_file_location("ci_checks_mod", CI_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_current_repo_passes_all_ci_checks() -> None:
    ci = _load_ci_module()
    assert ci.check_acyclic_imports() == []
    assert ci.check_doc_caps() == []
    assert ci.check_ledger() == []
    report, churn_errs = ci.report_git_churn()
    assert churn_errs == []
    assert set(report.keys()) == {"D-01", "D-02", "D-03", "D-04", "D-05", "D-06"}


def test_tarjan_detects_cycle() -> None:
    ci = _load_ci_module()
    sccs = ci._tarjan_sccs({"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": set()})
    cyclic = [c for c in sccs if len(c) > 1]
    assert len(cyclic) == 1
    assert set(cyclic[0]) == {"a", "b", "c"}
