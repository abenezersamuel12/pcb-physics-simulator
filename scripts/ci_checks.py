#!/usr/bin/env python3
"""Mechanical CI guardrails for blank-slate-pcb-simulator (ADR-008, AGENTS.md §5).

Checks:
  1. Strictly acyclic import graph across schemas/ and src/ (including function-local imports)
     + zero imports/re-exports inside __init__.py
     + strict bounded-subsystem isolation (B1-B5 never import siblings; schemas never imports src)
  2. Hard documentation caps (PRODUCT.md, HANDOFF.md, PROGRESS.md, decisions/ADR-*.md)
  3. Automated Git-derived churn report per Decision owned_paths
  4. Assumption ledger validation (architecture/assumptions.yaml)
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = REPO_ROOT / "schemas"
SRC_DIR = REPO_ROOT / "src"

SUBSYSTEM_PACKAGES = {
    "preflight_library",
    "geometry_compiler",
    "buildability",
    "field_extractor",
    "operating_sim",
    "supervisor",
}

ALLOWED_PACKAGE_DEPS: dict[str, set[str]] = {
    "schemas": set(),
    "preflight_library": {"schemas"},
    "geometry_compiler": {"schemas"},
    "buildability": {"schemas"},
    "field_extractor": {"schemas"},
    "operating_sim": {"schemas"},
    "supervisor": {
        "schemas",
        "geometry_compiler",
        "buildability",
        "field_extractor",
        "operating_sim",
    },
}

DOC_CAPS: list[tuple[str, int, int]] = [
    ("PRODUCT.md", 4096, 60),
    ("HANDOFF.md", 4096, 60),
    ("PROGRESS.md", 8192, 100),
]
ADR_MAX_BYTES = 3072
ADR_MAX_LINES = 40


def _module_name_for_path(py_file: Path) -> str:
    if py_file.is_relative_to(SCHEMAS_DIR):
        rel = py_file.relative_to(REPO_ROOT).with_suffix("")
    else:
        rel = py_file.relative_to(SRC_DIR).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_all_imports(py_file: Path, current_module: str) -> tuple[list[str], list[str]]:
    """Return (imported_modules, init_violations) scanning EVERY AST node including functions."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    imports: list[str] = []
    init_violations: list[str] = []

    is_init = py_file.name == "__init__.py"
    if is_init:
        for node in tree.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                continue
            init_violations.append(
                f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: __init__.py must be passive/empty (found {type(node).__name__})"
            )

    pkg_parts = current_module.split(".")
    is_pkg = is_init
    base_pkg = pkg_parts if is_pkg else pkg_parts[:-1]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                prefix = base_pkg[: len(base_pkg) - up] if up <= len(base_pkg) else []
                mod = ".".join(prefix + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod:
                imports.append(mod)
            for alias in node.names:
                if alias.name != "*" and mod:
                    imports.append(f"{mod}.{alias.name}")
    return imports, init_violations


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph.get(v, set())):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for node in sorted(graph.keys()):
        if node not in indices:
            strongconnect(node)
    return sccs


def check_acyclic_imports() -> list[str]:
    errors: list[str] = []
    py_files = sorted(SCHEMAS_DIR.rglob("*.py")) + sorted(SRC_DIR.rglob("*.py"))
    known_modules: dict[str, Path] = {}
    for f in py_files:
        known_modules[_module_name_for_path(f)] = f

    graph: dict[str, set[str]] = {m: set() for m in known_modules}

    for mod, f in sorted(known_modules.items()):
        imported, init_errs = _extract_all_imports(f, mod)
        errors.extend(init_errs)
        src_pkg = mod.split(".")[0]
        allowed_deps = ALLOWED_PACKAGE_DEPS.get(src_pkg, set())

        for imp in imported:
            # Normalize `src.<pkg>...` attempts as forbidden alias
            if imp == "src" or imp.startswith("src."):
                errors.append(
                    f"{f.relative_to(REPO_ROOT)}: forbidden `src.` import prefix ({imp!r}); import bounded packages directly"
                )
                continue

            # Resolve longest matching internal module
            parts = imp.split(".")
            target_mod: str | None = None
            for k in range(len(parts), 0, -1):
                cand = ".".join(parts[:k])
                if cand in known_modules:
                    target_mod = cand
                    break

            dst_pkg = parts[0]
            if dst_pkg in ALLOWED_PACKAGE_DEPS and dst_pkg != src_pkg:
                if dst_pkg not in allowed_deps:
                    errors.append(
                        f"{f.relative_to(REPO_ROOT)}: forbidden cross-subsystem import `{src_pkg}` -> `{dst_pkg}` ({imp})"
                    )
            if target_mod and target_mod != mod:
                graph[mod].add(target_mod)

    for scc in _tarjan_sccs(graph):
        if len(scc) > 1:
            errors.append(f"Circular import cycle detected ({len(scc)} modules): {' -> '.join(sorted(scc))}")

    return errors


def check_doc_caps() -> list[str]:
    errors: list[str] = []
    for rel_path, max_bytes, max_lines in DOC_CAPS:
        p = REPO_ROOT / rel_path
        if not p.exists():
            errors.append(f"Missing required doc: {rel_path}")
            continue
        raw = p.read_bytes()
        lines = raw.decode("utf-8").splitlines()
        if len(raw) > max_bytes:
            errors.append(f"{rel_path}: {len(raw)} bytes exceeds cap {max_bytes} bytes")
        if len(lines) > max_lines:
            errors.append(f"{rel_path}: {len(lines)} lines exceeds cap {max_lines} lines")

    for adr in sorted((REPO_ROOT / "decisions").glob("ADR-*.md")):
        raw = adr.read_bytes()
        lines = raw.decode("utf-8").splitlines()
        rel = adr.relative_to(REPO_ROOT)
        if len(raw) > ADR_MAX_BYTES:
            errors.append(f"{rel}: {len(raw)} bytes exceeds cap {ADR_MAX_BYTES} bytes")
        if len(lines) > ADR_MAX_LINES:
            errors.append(f"{rel}: {len(lines)} lines exceeds cap {ADR_MAX_LINES} lines")
    return errors


def report_git_churn() -> tuple[dict[str, dict[str, object]], list[str]]:
    ledger_path = REPO_ROOT / "architecture" / "assumptions.yaml"
    data = yaml.safe_load(ledger_path.read_text(encoding="utf-8"))
    report: dict[str, dict[str, object]] = {}
    errors: list[str] = []
    git_available = (REPO_ROOT / ".git").exists()

    for dec in data.get("decisions", []):
        did = str(dec["id"])
        owned = [str(p) for p in dec.get("owned_paths", [])]
        max_churn = int(dec.get("max_patch_churn", 5))
        total_commits = 0
        fix_commits = 0
        if git_available and owned:
            cmd = ["git", "-C", str(REPO_ROOT), "log", "--format=%H %s", "--", *owned]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode == 0:
                lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
                total_commits = len(lines)
                for ln in lines:
                    msg = ln.split(" ", 1)[1].lower() if " " in ln else ""
                    if msg.startswith(("fix:", "fix(", "hotfix:", "patch:")):
                        fix_commits += 1
        report[did] = {
            "owned_paths": owned,
            "git_total_commits": total_commits,
            "git_fix_commits": fix_commits,
            "max_patch_churn": max_churn,
            "within_budget": fix_commits < max_churn,
        }
        if fix_commits >= max_churn:
            errors.append(
                f"Decision {did} Git fix-commit churn ({fix_commits}) >= max_patch_churn ({max_churn})"
            )
    return report, errors


def check_ledger() -> list[str]:
    ledger_path = REPO_ROOT / "architecture" / "assumptions.yaml"
    default_script = Path.home() / ".agents/skills/assumption-driven-architecture/scripts/validate_ledger.py"
    skill_script = Path(os.environ.get("ADA_VALIDATE_LEDGER") or default_script)
    if skill_script.is_file():
        res = subprocess.run(
            [sys.executable, str(skill_script), str(ledger_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return [f"validate_ledger.py failed:\n{res.stdout}\n{res.stderr}"]
        return []
    # Offline container fallback: check core structural invariants directly
    data = yaml.safe_load(ledger_path.read_text(encoding="utf-8"))
    hyps = data.get("hypotheses", [])
    decs = data.get("decisions", [])
    active = [h for h in hyps if h.get("status") == "ACTIVE"]
    macro = [h for h in active if h.get("tier") == "macro"]
    errs: list[str] = []
    if len(active) > 20:
        errs.append(f"Active hypotheses {len(active)} > 20")
    if len(macro) > 7:
        errs.append(f"Active macro hypotheses {len(macro)} > 7")
    if not decs:
        errs.append("No decisions in ledger")
    return errs


def main() -> int:
    import_errors = check_acyclic_imports()
    doc_errors = check_doc_caps()
    churn_report, churn_errors = report_git_churn()
    ledger_errors = check_ledger()

    summary = {
        "acyclic_imports_ok": len(import_errors) == 0,
        "doc_caps_ok": len(doc_errors) == 0,
        "ledger_ok": len(ledger_errors) == 0,
        "git_churn_ok": len(churn_errors) == 0,
        "git_churn": churn_report,
        "errors": import_errors + doc_errors + churn_errors + ledger_errors,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
