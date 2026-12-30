#!/usr/bin/env python3
"""Mechanical repository checks. Run with --require-git in a full Git checkout."""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import re
import subprocess
import sys
import typing
import warnings
from collections import Counter
from importlib import import_module
from pathlib import Path

import yaml
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = REPO_ROOT / "schemas"
SRC_DIR = REPO_ROOT / "src"

# Always inspect this worktree, even when using another worktree's virtualenv.
if __name__ == "__main__":
    sys.path[:0] = [str(REPO_ROOT), str(SRC_DIR)]

from scripts import rebuild_data_manifest as inventory, refresh_handoff_facts as handoff  # noqa: E402

SUBSYSTEM_PACKAGES = {
    "preflight_library",
    "geometry_compiler",
    "buildability",
    "field_extractor",
    "operating_sim",
    "supervisor",
}

ALLOWED_PACKAGE_DEPS: dict[str, set[str]] = {
    "scripts": SUBSYSTEM_PACKAGES | {"schemas", "common_primitives"},
    "schemas": set(),
    "common_primitives": {"schemas"},
    "preflight_library": {"schemas", "common_primitives"},
    "geometry_compiler": {"schemas", "common_primitives"},
    "buildability": {"schemas", "common_primitives"},
    "field_extractor": {"schemas", "common_primitives"},
    "operating_sim": {"schemas", "common_primitives"},
    "supervisor": {
        "schemas",
        "common_primitives",
        "geometry_compiler",
        "buildability",
        "field_extractor",
        "operating_sim",
    },
}

PRIMITIVE_IMPORTS = sys.stdlib_module_names | {"numpy", "shapely", "schemas", "common_primitives"}


def _module_name_for_path(py_file: Path) -> str:
    if not py_file.is_relative_to(SRC_DIR):
        rel = py_file.relative_to(REPO_ROOT).with_suffix("")
    else:
        rel = py_file.relative_to(SRC_DIR).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _extract_all_imports(py_file: Path, current_module: str) -> tuple[list[str], list[str]]:
    """Return imported modules and violations, including function-local imports."""
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    imports: list[str] = []
    violations: list[str] = []

    is_init = py_file.name == "__init__.py"
    if is_init:
        for node in tree.body:
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                continue
            violations.append(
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
            mod = node.module or ""
            if node.level > len(base_pkg):
                violations.append(
                    f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}: relative import escapes top-level package"
                )
            elif node.level > 0:
                prefix = base_pkg[: len(base_pkg) - node.level + 1]
                mod = ".".join(prefix + ([node.module] if node.module else []))
            if mod:
                imports.append(mod)
            for alias in node.names:
                if alias.name != "*":
                    imports.append(f"{mod}.{alias.name}" if mod else alias.name)
    return imports, violations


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


def _has_private_name(parts: list[str]) -> bool:
    return any(part.startswith("_") and not (part.startswith("__") and part.endswith("__")) for part in parts)


def check_acyclic_imports() -> list[str]:
    errors: list[str] = []
    py_files = [f for root in (SCHEMAS_DIR, SRC_DIR, REPO_ROOT / "scripts") for f in root.rglob("*.py")]
    known_modules: dict[str, Path] = {}
    for f in py_files:
        known_modules[_module_name_for_path(f)] = f

    graph: dict[str, set[str]] = {m: set() for m in known_modules}

    for mod, f in sorted(known_modules.items()):
        try:
            imported, violations = _extract_all_imports(f, mod)
        except SyntaxError as exc:
            errors.append(str(exc))
            continue
        errors.extend(violations)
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
            if mod.startswith("scripts.") and f"scripts.{imp.split('.')[0]}" in known_modules:
                imp = f"scripts.{imp}"
            parts = imp.split(".")
            target_mod: str | None = None
            for k in range(len(parts), 0, -1):
                cand = ".".join(parts[:k])
                if cand in known_modules:
                    target_mod = cand
                    break

            dst_pkg = parts[0]
            if src_pkg == "common_primitives" and dst_pkg not in PRIMITIVE_IMPORTS:
                errors.append(f"{f.relative_to(REPO_ROOT)}: forbidden common_primitives leaf import `{imp}`")
                continue
            if dst_pkg in ALLOWED_PACKAGE_DEPS and dst_pkg != src_pkg:
                if dst_pkg not in allowed_deps:
                    errors.append(
                        f"{f.relative_to(REPO_ROOT)}: forbidden cross-subsystem import `{src_pkg}` -> `{dst_pkg}` ({imp})"
                    )
            private = _has_private_name(parts[1:])
            if private and (src_pkg != dst_pkg or (src_pkg == "supervisor" and target_mod != mod)):
                errors.append(f"{f.relative_to(REPO_ROOT)}: forbidden private import {imp}")
            if target_mod:
                graph[mod].add(target_mod)

    for scc in _tarjan_sccs(graph):
        if len(scc) > 1 or scc[0] in graph[scc[0]]:
            errors.append(f"Circular import cycle detected ({len(scc)} modules): {' -> '.join(sorted(scc))}")

    return errors


# Each method belongs to one public implementation. Check coverage in both directions.
IMPLEMENTATIONS = {
    "GeometryCompilerProtocol": {
        "decode_board_ir": "geometry_compiler.compiler",
        "compile_board": "geometry_compiler.compiler",
        "compile_board_bytes": "geometry_compiler.compiler",
    },
    "BuildabilityCheckerProtocol": {"check_buildability": "buildability.checker"},
    "FieldExtractorProtocol": {"extract_fields": "field_extractor.extractor"},
    "OperatingSimProtocol": {"simulate_operating_point": "operating_sim.simulator"},
    "ImporterProtocol": {
        "import_easyeda_to_board_ir": "preflight_library.easyeda_importer",
        "import_kicad_pcb_to_board_ir": "preflight_library.kicad_gerber_importer",
        "import_gerber_dir_to_board_ir": "preflight_library.kicad_gerber_importer",
    },
    "PartsCatalogProtocol": {
        "build_verified_parts_library": "preflight_library.parts_pipeline",
        "query_parts": "preflight_library.parts_query",
    },
    "SupervisorProtocol": {
        "simulate_board_bytes": "supervisor.runner",
        "close_shared_pools": "supervisor.runner",
    },
}


def _signature(fn, protocol=False):
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn, include_extras=True)
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()]
    if protocol:
        if not params or params[0].name != "self":
            raise ValueError("missing protocol receiver")
        params = params[1:]
    return sig.replace(parameters=params, return_annotation=hints.get("return", sig.return_annotation))


def check_interface_parity() -> list[str]:
    from schemas import interfaces

    errors = []
    protocols = {
        name: cls
        for name, cls in inspect.getmembers(interfaces, inspect.isclass)
        if typing.Protocol in cls.__bases__
    }
    for name in sorted(protocols.keys() | IMPLEMENTATIONS.keys()):
        if name not in protocols or name not in IMPLEMENTATIONS:
            errors.append(f"Unmatched Protocol {name}")
            continue
        methods = {
            k: v for k, v in vars(protocols[name]).items() if inspect.isfunction(v) and not k.startswith("_")
        }
        mapping = IMPLEMENTATIONS[name]
        for method in sorted(methods.keys() | mapping.keys()):
            label = f"{name}.{method}"
            if method not in mapping or method not in methods:
                errors.append(f"Unmatched method {label}")
                continue
            try:
                expected = _signature(methods[method], protocol=True)
                actual = _signature(getattr(import_module(mapping[method]), method))
            except (ImportError, AttributeError, NameError, TypeError, ValueError) as exc:
                errors.append(f"{label}: {exc}")
                continue
            # Python treats False, 0 and 0.0 as equal even when their defaults differ.
            if (
                expected != actual
                or list(expected.parameters) != list(actual.parameters)
                or any(
                    type(p.default) is not type(actual.parameters[key].default)
                    for key, p in expected.parameters.items()
                )
            ):
                errors.append(f"{label}: expected {expected}, got {actual}")
    return errors


WITNESS_LIBS = sys.stdlib_module_names | {
    "pytest",
    "numpy",
    "skrf",
    "shapely",
    "PIL",
    "yaml",
    "pydantic",
    "schemas",
}
WITNESS_API = {
    "supervisor.runner",
    "preflight_library.easyeda_importer",
    "preflight_library.kicad_gerber_importer",
    "preflight_library.parts_query",
    "preflight_library.operating_contract",
    "preflight_library.terminals",
}


def check_witness_imports() -> list[str]:
    errors = []
    for path in sorted((REPO_ROOT / "tests/intent_witnesses").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(), filename=str(path))
        except SyntaxError as exc:
            errors.append(str(exc))
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "HypothesisId":
                errors.append(f"{path.name}:{node.lineno}: forbidden HypothesisId")
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for alias in node.names:
                if isinstance(node, ast.ImportFrom):
                    base = "." * node.level + (node.module or "")
                    full = f"{base}.{alias.name}"
                    allowed = base in WITNESS_API or full in WITNESS_API
                else:
                    base = full = alias.name
                    allowed = base in WITNESS_API
                allowed |= base.split(".")[0] in WITNESS_LIBS
                if (
                    not allowed
                    or "HypothesisId" in full.split(".")
                    or alias.name == "*"
                    or (full.startswith("schemas.") and _has_private_name(full.split(".")[1:]))
                    or (base in WITNESS_API and alias.name.startswith("_"))
                ):
                    errors.append(f"{path.name}:{node.lineno}: forbidden witness import {full}")
    return errors


def check_docs() -> list[str]:
    errors = []
    for name, cap in (("PRODUCT.md", 8192), ("HANDOFF.md", 16384)):
        path = REPO_ROOT / name
        if not path.is_file():
            errors.append(f"Missing required doc: {name}")
            continue
        size = path.stat().st_size
        if size > cap:
            errors.append(f"{name}: {size} bytes exceeds cap {cap}")
        elif name == "HANDOFF.md" and size > 8192:
            warnings.warn(f"HANDOFF.md: {size} bytes exceeds 8192-byte soft limit")
    if not (REPO_ROOT / "PROGRESS.md").is_file():
        errors.append("Missing required doc: PROGRESS.md")
    path = REPO_ROOT / "HANDOFF.md"
    if path.is_file():
        latest = max(handoff.decision_numbers(REPO_ROOT), default=0)
        for ref in handoff.ADR_RANGE.finditer(path.read_text()):
            if int(ref[2]) != latest:
                errors.append(f"HANDOFF.md: stale {ref[0]}, latest is ADR-{latest:03}")
    return errors


def _schema_models() -> set[str]:
    names = set()
    for path in (REPO_ROOT / "schemas").glob("*.py"):
        if path.stem.startswith("_"):
            continue
        module = import_module(f"schemas.{path.stem}")
        if Path(module.__file__).resolve() != path.resolve():
            raise ValueError(f"Schema imported from outside checkout: {module.__file__}")
        for name, cls in inspect.getmembers(module, inspect.isclass):
            if cls.__module__ == module.__name__ and not name.startswith("_") and issubclass(cls, BaseModel):
                names.add(name)
    return names


def _repo_path(value) -> Path | None:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        return None
    path = (REPO_ROOT / value).resolve()
    return path if path.is_relative_to(REPO_ROOT.resolve()) else None


def _validate_ledger(data: dict) -> list[str]:
    """Enforce the ADA invariants locally, including when no skill is installed."""
    errors = []
    if not isinstance(data, dict):
        return ["Ledger must be a mapping"]
    for key in ("hypotheses", "decisions"):
        if (
            not isinstance(data.get(key), list)
            or not data[key]
            or not all(isinstance(x, dict) for x in data[key])
        ):
            errors.append(f"{key} must be a non-empty list of mappings")
    if errors:
        return errors

    models = _schema_models()
    hypotheses = {}
    active = macro = 0
    for h in data["hypotheses"]:
        ref = f"{h.get('id')}@{h.get('version')}"
        if ref in hypotheses:
            errors.append(f"Duplicate hypothesis {ref}")
        required = (
            "id",
            "version",
            "tier",
            "simplification",
            "basis",
            "boundary_type",
            "reality_checks",
            "what_if_false_probe",
            "status",
        )
        for field in required:
            if not h.get(field):
                errors.append(f"{ref}: missing {field}")
        tier = str(h.get("tier"))
        if tier != "macro" and not re.fullmatch("subsystem:.+", tier):
            errors.append(f"{ref}: invalid tier {tier}")
        status = str(h.get("status"))
        hypotheses[ref] = status
        if status == "ACTIVE":
            active += 1
            macro += tier == "macro"
        elif status == "CONTESTED":
            warnings.warn(f"{ref} is CONTESTED")
        elif not re.fullmatch(r"SUPERSEDED_BY\(v\d+\)", status):
            errors.append(f"{ref}: invalid status {status}")
        checks = h.get("reality_checks")
        if not isinstance(checks, list) or not any(
            isinstance(c, dict) and (c.get("independent_canary") or c.get("violation_event")) for c in checks
        ):
            errors.append(
                f"{ref}: reality_checks lack causal independence (independent_canary or violation_event)"
            )
        if str(h.get("boundary_type")) not in models:
            errors.append(f"{ref}: unresolved boundary_type {h.get('boundary_type')}")
        probe = _repo_path(h.get("what_if_false_probe"))
        if not probe or not probe.is_file():
            errors.append(f"{ref}: missing what_if_false_probe {h.get('what_if_false_probe')}")
    if active > 20:
        errors.append(f"Active hypotheses ({active}) exceed 20")
    if macro > 7:
        errors.append(f"Active macro hypotheses ({macro}) exceed 7")

    decisions = data["decisions"]
    ids = {str(d.get("id")) for d in decisions}
    if len(ids) != len(decisions):
        errors.append("Duplicate decision id")
    # Removing every guarded edge must leave a DAG. This also catches shared
    # subcycles that an ordinary DFS back-edge guard check could miss.
    unguarded = {key: set() for key in ids}
    for d in decisions:
        key = str(d.get("id"))
        for field in ("id", "summary", "requires_assumptions", "owned_paths", "max_patch_churn"):
            if not d.get(field):
                errors.append(f"{key}: missing {field}")
        if type(d.get("max_patch_churn")) is not int or d["max_patch_churn"] <= 0:
            errors.append(f"{key}: max_patch_churn must be a positive integer")
        if "current_patch_churn" in d:
            errors.append(f"{key}: current_patch_churn must come from Git")
        refs = d.get("requires_assumptions")
        if not isinstance(refs, list):
            errors.append(f"{key}: requires_assumptions must be a list")
        else:
            for ref in refs:
                if str(ref) not in hypotheses:
                    errors.append(f"{key}: unknown hypothesis {ref}")
                elif hypotheses[ref].startswith("SUPERSEDED_BY"):
                    errors.append(f"{key}: superseded hypothesis {ref}")
        paths = d.get("owned_paths")
        if not isinstance(paths, list):
            errors.append(f"{key}: owned_paths must be a list")
        else:
            for owned in paths:
                path = _repo_path(owned)
                if not path or not path.exists():
                    errors.append(f"{key}: unresolved owned_paths entry {owned}")
        contract = d.get("contract_guarantee")
        if not isinstance(contract, dict):
            errors.append(f"{key}: missing contract_guarantee mapping")
        else:
            for field in ("schema", "quality_floor", "p99_latency_ms", "max_cost_usd"):
                if contract.get(field) in (None, ""):
                    errors.append(f"{key}: missing contract_guarantee.{field}")
            for spec in str(contract.get("schema")).split("+"):
                match = re.fullmatch(r"schemas/([a-zA-Z]\w*)\.(?:py|v\d+)", spec.strip())
                if not match or not (REPO_ROOT / "schemas" / f"{match[1]}.py").is_file():
                    errors.append(f"{key}: unresolved schema {spec.strip()}")
        edges = d.get("feeds_into", [])
        if not isinstance(edges, list):
            errors.append(f"{key}: feeds_into must be a list")
            continue
        for edge in edges:
            meta = edge if isinstance(edge, dict) else {}
            target = meta.get("target") if isinstance(edge, dict) else edge
            if not isinstance(target, str) or target not in ids:
                errors.append(f"{key}: unknown feeds_into target {target}")
                continue
            limit = meta.get("max_iterations")
            fallback = meta.get("fallback_exit")
            if not (type(limit) is int and limit > 0 and isinstance(fallback, str) and fallback.strip()):
                unguarded[key].add(target)
    for component in _tarjan_sccs(unguarded):
        if len(component) > 1 or component[0] in unguarded[component[0]]:
            errors.append(f"Cyclic contract {component} lacks max_iterations > 0 and fallback_exit")
    return errors


def check_ledger() -> list[str]:
    ledger = REPO_ROOT / "architecture/assumptions.yaml"
    try:
        errors = _validate_ledger(yaml.safe_load(ledger.read_text()))
    except (OSError, ValueError, ImportError, yaml.YAMLError) as exc:
        return [f"Ledger validation failed: {exc}"]
    default = Path.home() / ".agents/skills/assumption-driven-architecture/scripts/validate_ledger.py"
    external = Path(os.environ.get("ADA_VALIDATE_LEDGER") or default)
    if external.is_file():
        result = subprocess.run([sys.executable, str(external), str(ledger)], capture_output=True, text=True)
        if result.returncode:
            errors.append(f"validate_ledger.py failed: {result.stdout}{result.stderr}")
    return errors


REMEDIATION = re.compile(r"\b(fix|fixes|fixed|bug|hotfix|patch|revert)\b", re.IGNORECASE)


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), *args], stderr=subprocess.PIPE, text=True, errors="surrogateescape"
    )


def report_git_churn(require_git=False) -> tuple[dict, list[str]]:
    """Count each owned commit once. Retouch = paths touched twice or more / distinct paths."""
    report = {}
    errors = []
    if not (REPO_ROOT / ".git").exists():
        return {}, ["Git checkout required"] if require_git else []
    try:
        if _git("rev-parse", "--is-shallow-repository").strip() == "true":
            return {}, ["Full Git history required"] if require_git else []
        ledger = "architecture/assumptions.yaml"
        review = _git("log", "-1", "--format=%H", "--", ledger).strip()
        if not review:
            return {}, ["Git has no committed ledger review"]
        after_review = set(_git("rev-list", f"{review}..HEAD").splitlines())
        decisions = yaml.safe_load((REPO_ROOT / ledger).read_text())["decisions"]
        for dec in decisions:
            key, owned, limit = dec["id"], dec["owned_paths"], dec["max_patch_churn"]
            # NUL delimiters keep multiline commit messages and unusual filenames intact.
            fields = _git("log", "-z", "--format=%H%x00%B", "--", *owned).split("\0")
            commits = dict(zip(fields[::2], fields[1::2]))
            fixes = {sha for sha, msg in commits.items() if REMEDIATION.search(msg)}
            count = len(fixes & after_review)
            files = Counter(
                filter(None, _git("log", "-z", "--format=", "--name-only", "--", *owned).split("\0"))
            )
            repeated = sum(n > 1 for n in files.values())
            report[key] = {
                "owned_paths": owned,
                "ledger_review": review,
                "git_total_commits": len(commits),
                "git_fix_commits": len(fixes),
                "unique_files": len(files),
                "retouched_files": repeated,
                "unique_file_retouch_ratio": repeated / len(files) if files else 0.0,
                "current_patch_churn": count,
                "max_patch_churn": limit,
                "within_budget": count < limit,
            }
            if count >= limit:
                errors.append(
                    f"{key}: {count} remediation commits since {review} >= max_patch_churn ({limit})"
                )
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, yaml.YAMLError) as exc:
        errors.append(f"Git churn failed: {exc}")
    return report, errors


def hooks_path_configured() -> bool:
    if not (REPO_ROOT / ".git").exists():
        return False
    try:
        configured = _git("config", "--get", "core.hooksPath").strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    return (REPO_ROOT / configured).resolve() == (REPO_ROOT / ".githooks").resolve()


def check_hook() -> list[str]:
    path = REPO_ROOT / ".githooks/pre-commit"
    if not path.is_file() or not os.access(path, os.X_OK):
        return [".githooks/pre-commit must exist and be executable"]
    return []


def _read_manifest(path: Path) -> dict:
    def check_strings(value):
        if isinstance(value, dict):
            for k, v in value.items():
                check_strings(k)
                check_strings(v)
        elif isinstance(value, list):
            for v in value:
                check_strings(v)
        elif isinstance(value, str) and inventory.LOCAL_PATH.search(value):
            raise ValueError(f"{path.name}: absolute path in manifest")

    def invalid_number(token):
        raise ValueError(f"{path.name}: invalid JSON number {token}")

    data = json.loads(path.read_text(), parse_constant=invalid_number)
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("entries"), list)
        or not all(isinstance(row, dict) for row in data["entries"])
    ):
        raise ValueError(f"{path.name}: expected list of entries")
    check_strings(data)
    return data


def _check_parts(folder: Path, verify_sha256: bool) -> list[str]:
    errors = []
    catalog = _read_manifest(folder / "catalog_manifest.json")
    _read_manifest(folder / "quarantine_manifest.json")
    entries = catalog["entries"]
    bundles = folder / "bundles"
    if bundles.is_symlink():
        return ["Symlink at bundles root"]
    paths = {}
    for p in bundles.rglob("*"):
        if p.is_symlink():
            errors.append(f"Symlink in bundles: {p.relative_to(folder)}")
        elif p.parent == bundles and p.suffix == ".json" and p.is_file():
            paths[f"bundles/{p.name}"] = p
    by_name = {e.get("bundle_relpath"): e for e in entries}
    if (
        catalog.get("total_parts") != len(entries)
        or len(entries) != len(paths)
        or paths.keys() != by_name.keys()
    ):
        errors.append("catalog_manifest.json: bundle count or paths differ from bundles/*.json")
    if verify_sha256:
        for name in sorted(paths.keys() & by_name.keys()):
            if inventory.file_sha256(paths[name]) != str(by_name[name].get("bundle_sha256", "")).lower():
                errors.append(f"{name}: bundle_sha256 mismatch")
    return errors


def _check_raw_entries(manifest: dict, errors: list[str]) -> dict[str, dict]:
    """Reconcile both partitions even in a checkout without any raw data."""
    # An unversioned manifest makes the parts pipeline discover loose models recursively.
    if manifest.get("schema_version") != "pcb-data-manifest.v1":
        errors.append("manifest.json: expected schema_version pcb-data-manifest.v1")
    by_name = {}
    expected = {"combined_total_files": 0, "combined_total_bytes": 0}
    for prefix in ("", "staging_"):
        key = prefix + "entries"
        entries = manifest.get(key)
        if not isinstance(entries, list) or not all(isinstance(row, dict) for row in entries):
            raise ValueError(f"manifest.json: expected list of {key}")
        sizes, counts = Counter(), Counter()
        last_name = ""
        for index, entry in enumerate(entries):
            name = entry.get("relpath")
            if (
                not isinstance(name, str)
                or len(Path(name).parts) < 2
                or Path(name).parts[0] not in inventory.RAW_ROOTS
                or Path(name).as_posix() != name
                or ".." in Path(name).parts
                or "\\" in name
            ):
                errors.append(f"Invalid relpath at {key}[{index}]: {name}")
                continue
            if name in by_name:
                errors.append(f"Duplicate relpath: {name}")
            if name < last_name:
                errors.append(f"{key}: unsorted relpath: {name}")
            last_name = name
            if inventory.is_staging(name) != (key == "staging_entries"):
                errors.append(f"{name}: wrong partition in {key}")
            by_name[name] = entry
            for field in ("provenance_tier", "rights_tag", "source_kind", "source_origin", "notes"):
                if not isinstance(entry.get(field), str):
                    errors.append(f"{name}: invalid {field}")
            digest = entry.get("sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
                errors.append(f"{name}: invalid sha256")
            bucket, size = entry.get("bucket"), entry.get("bytes")
            if not isinstance(bucket, str) or not bucket or type(size) is not int or size < 0:
                errors.append(f"{name}: invalid bucket or bytes")
                continue
            sizes[bucket] += size
            counts[bucket] += 1
        summary = {b: {"bytes": sizes[b], "files": n} for b, n in counts.items()}
        expected[prefix + "total_files"] = len(entries)
        expected[prefix + "total_bytes"] = sum(sizes.values())
        expected[prefix + "summary_by_bucket"] = summary
        expected["combined_total_files"] += len(entries)
        expected["combined_total_bytes"] += sum(sizes.values())
    for key, value in expected.items():
        if json.dumps(manifest.get(key), sort_keys=True) != json.dumps(value, sort_keys=True):
            errors.append(f"manifest.json: inconsistent {key}")
    return by_name


def check_data_manifest(data_dir=None, verify_sha256=False) -> list[str]:
    """Compare the checkout's manifest to optional external raw files, never to their stale inventory."""
    errors = []
    folder = Path(data_dir) if data_dir is not None else REPO_ROOT / "pcb-data"
    try:
        manifest = _read_manifest(REPO_ROOT / "pcb-data/manifest.json")
        by_name = _check_raw_entries(manifest, errors)

        if not any((folder / name).is_dir() for name in inventory.RAW_ROOTS):
            if verify_sha256 or data_dir is not None:
                errors.append(f"No raw inputs available in {folder}")
            return errors
        files = {p.relative_to(folder).as_posix(): p for p in inventory.raw_files(folder)}
        for name in sorted(files.keys() - by_name.keys()):
            errors.append(f"Unmanifested raw file: {name}")
        for name in sorted(by_name.keys() - files.keys()):
            errors.append(f"Missing raw file: {name}")
        for name in sorted(files.keys() & by_name.keys()):
            path, entry = files[name], by_name[name]
            if path.stat().st_size != entry.get("bytes"):
                errors.append(f"{name}: size mismatch")
            if verify_sha256 and inventory.file_sha256(path) != str(entry.get("sha256")).lower():
                errors.append(f"{name}: sha256 mismatch")
        errors.extend(_check_parts(folder / "parts_library", verify_sha256))
    except (OSError, ValueError, TypeError) as exc:
        errors.append(f"Data manifest: {exc}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, help="External pcb-data directory containing raw files")
    parser.add_argument("--verify-sha256", action="store_true")
    parser.add_argument("--require-git", action="store_true")
    args = parser.parse_args()
    checks = {
        "acyclic_imports": check_acyclic_imports(),
        "interface_parity": check_interface_parity(),
        "witness_imports": check_witness_imports(),
        "ledger": check_ledger(),
        "docs": check_docs(),
        "hook": check_hook(),
        "data_manifest": check_data_manifest(args.data_dir, args.verify_sha256),
    }
    churn, checks["git_churn"] = report_git_churn(args.require_git)
    errors = [err for group in checks.values() for err in group]
    folder = args.data_dir or REPO_ROOT / "pcb-data"
    summary = {
        **{f"{name}_ok": not problems for name, problems in checks.items()},
        "git_churn": churn,
        "git_history_checked": bool(churn),
        "hooks_path_configured": hooks_path_configured(),
        "raw_files_present": any((folder / name).is_dir() for name in inventory.RAW_ROOTS),
        "verify_sha256": args.verify_sha256,
        "errors": errors,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
