"""Mechanical checks against the live checkout and small corrupted fixtures."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

from preflight_library import parts_pipeline
from scripts import ci_checks as ci, rebuild_data_manifest as inventory, refresh_handoff_facts as handoff


ROOT = Path(__file__).resolve().parents[2]


def put(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(ci, "SRC_DIR", tmp_path / "src")
    monkeypatch.setattr(ci, "SCHEMAS_DIR", tmp_path / "schemas")
    monkeypatch.setenv("ADA_VALIDATE_LEDGER", str(tmp_path / "absent.py"))
    return tmp_path


def test_current_repo_passes_all_ci_checks():
    assert ci.check_acyclic_imports() == []
    assert ci.check_docs() == []
    assert ci.check_ledger() == []
    assert ci.check_hook() == []
    assert ci.check_data_manifest() == []
    assert ci.check_witness_imports() == []
    assert ci.check_interface_parity() == []
    assert len(ci.IMPLEMENTATIONS) == 7
    assert sum(map(len, ci.IMPLEMENTATIONS.values())) == 13
    report, errors = ci.report_git_churn()
    assert not errors
    if report:
        assert set(report) == {f"D-{i:02}" for i in range(7)}


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


@pytest.fixture
def checkout(repo, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "core.hooksPath", ".disabled")
    return repo


def test_churn_uses_review_boundary_and_counts_one_per_commit(checkout):
    def commit(msg):
        git(checkout, "add", ".")
        git(checkout, "commit", "-qm", msg)

    path = put(checkout / "src/field/a", "old")
    put(checkout / "src/field/b")
    commit("hotfix: before review")
    dec = {"id": "D-04", "owned_paths": ["src/field/"], "max_patch_churn": 2}
    ledger = put(checkout / "architecture/assumptions.yaml", yaml.safe_dump({"decisions": [dec]}))
    commit("ledger review")
    path.write_text("second")
    commit("feat(b4): fix bug")
    path.write_text("third")
    commit("feat: prefix debugging fixture patches")
    put(checkout / "src/elsewhere/x")
    commit("FIX: unrelated")
    report, errors = ci.report_git_churn(require_git=True)
    assert not errors
    row = report["D-04"]
    assert (row["git_total_commits"], row["git_fix_commits"], row["current_patch_churn"]) == (3, 2, 1)
    assert row["unique_file_retouch_ratio"] == 0.5
    path.write_text("fourth")
    commit("feat: adjust results\n\nFIXED the issue")
    assert "max_patch_churn" in ci.report_git_churn()[1][0]
    ledger.write_text(ledger.read_text() + "# reviewed\n")
    commit("review")
    report, errors = ci.report_git_churn()
    assert not errors and report["D-04"]["current_patch_churn"] == 0
    assert report["D-04"]["git_fix_commits"] == 3


def test_no_git_does_not_fabricate_churn(repo):
    assert ci.report_git_churn() == ({}, [])
    assert ci.report_git_churn(require_git=True)[1]
    assert not ci.hooks_path_configured()


@pytest.mark.parametrize("name", ["src/new.py", "schemas/new.py"])
def test_hook_main_policy_and_execution(checkout, name):
    assert ci.check_hook()
    hook = put(checkout / ".githooks/pre-commit", (ROOT / ".githooks/pre-commit").read_text())
    assert ci.check_hook()
    hook.chmod(0o755)
    assert not ci.check_hook() and not ci.hooks_path_configured()
    git(checkout, "config", "core.hooksPath", ".githooks")
    assert ci.hooks_path_configured()
    for cmd in ("python", "ruff"):
        put(checkout / ".venv/bin" / cmd, '#!/bin/sh\necho "$@"\n').chmod(0o755)
    put(checkout / name)
    git(checkout, "add", name)

    def run(override="0"):
        return subprocess.run(
            [hook],
            cwd=checkout,
            text=True,
            capture_output=True,
            env=dict(os.environ, ALLOW_DIRECT_MAIN=override),
        )

    result = run()
    assert result.returncode and "--no-ff" in result.stderr
    assert run("1").stdout.splitlines() == ["scripts/ci_checks.py --require-git", "check --no-cache ."]
    merge = put(checkout / ".git/MERGE_HEAD")
    assert run().returncode == 0
    merge.unlink()
    git(checkout, "switch", "-qc", "feature")
    assert run().returncode == 0
    put(checkout / ".venv/bin/python", "#!/bin/sh\nexit 9\n")
    assert run().returncode == 9


def test_linked_worktree_hook_uses_main_venv(checkout):
    hook = put(checkout / ".githooks/pre-commit", (ROOT / ".githooks/pre-commit").read_text())
    hook.chmod(0o755)
    git(checkout, "add", ".githooks")
    git(checkout, "commit", "-qm", "install hook")
    for cmd in ("python", "ruff"):
        put(checkout / ".venv/bin" / cmd, '#!/bin/sh\necho "$0 $@"\n').chmod(0o755)
    linked = checkout / "linked worktree"
    git(checkout, "worktree", "add", "-qb", "feature", str(linked))
    assert not (linked / ".venv").exists()
    output = subprocess.check_output([linked / ".githooks/pre-commit"], cwd=linked, text=True)
    assert output.splitlines() == [
        f"{checkout.resolve()}/.venv/bin/python scripts/ci_checks.py --require-git",
        f"{checkout.resolve()}/.venv/bin/ruff check --no-cache .",
    ]


@pytest.mark.parametrize(
    ("source", "statement"),
    [
        ("scripts/tool.py", "from schemas.board_ir import _helper as public"),
        ("scripts/tool.py", "import preflight_library._module as public"),
        ("src/geometry_compiler/a.py", "from common_primitives import _math"),
        ("src/supervisor/a.py", "from .worker_pool import _helper"),
        ("src/supervisor/a.py", "from supervisor import _worker"),
    ],
)
def test_forbidden_private_imports(repo, source, statement):
    put(repo / "src/supervisor/worker_pool.py")
    put(repo / source, f"def f():\n    {statement}\n")
    assert any("private import" in error for error in ci.check_acyclic_imports())


def test_graph_scans_scripts_and_relative_edges(repo):
    a = put(repo / "scripts/a.py", "from scripts.b import __version__")
    b = put(repo / "scripts/b.py", "import a")
    put(repo / "src/geometry_compiler/a.py", "from .b import _local")
    assert any("Circular import" in e for e in ci.check_acyclic_imports())
    b.write_text("from scripts import b")
    assert any("Circular import" in e for e in ci.check_acyclic_imports())
    b.write_text("")
    assert not ci.check_acyclic_imports()
    a.write_text("from .. import escaped")
    assert "escapes" in ci.check_acyclic_imports()[0]
    a.write_text("import src.supervisor.runner")
    assert "src." in ci.check_acyclic_imports()[0]
    a.write_text("")
    put(repo / "schemas/__init__.py", "import scripts.b")
    errors = ci.check_acyclic_imports()
    assert any("passive" in e for e in errors) and any("cross-subsystem" in e for e in errors)


@pytest.mark.parametrize("change", ["name", "default", "kind", "annotation", "return"])
def test_protocol_drift(monkeypatch, change):
    from geometry_compiler import compiler

    fn = compiler.compile_board
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if change in ("name", "default", "kind"):
        fields = {"name": "sides", "default": 13, "kind": inspect.Parameter.POSITIONAL_OR_KEYWORD}
        params[1] = params[1].replace(**{change: fields[change]})
        monkeypatch.setattr(fn, "__signature__", sig.replace(parameters=params), raising=False)
    else:
        monkeypatch.setitem(fn.__annotations__, "board" if change == "annotation" else "return", int)
    errors = ci.check_interface_parity()
    assert len(errors) == 1 and "GeometryCompilerProtocol.compile_board" in errors[0]


@pytest.mark.parametrize(
    "statement",
    [
        "from supervisor.worker_pool import shared_pool",
        "from supervisor import worker_pool as w",
        "import supervisor.multiphysics",
        "import supervisor.sealing",
        "from preflight_library.preflight_audit import audit",
        "from field_extractor import extractor",
        "import geometry_compiler.compiler",
        "import buildability",
        "import operating_sim",
        "import requests",
        "from schemas.errors import HypothesisId as Id",
        "from schemas.errors import _private as public",
        "from schemas import _private",
        "import schemas._internal",
        "import schemas.errors as e\n    value = e.HypothesisId",
        "from schemas.errors import *",
        "from . import helper",
    ],
)
def test_witness_rejects_internal_imports(repo, statement):
    path = put(repo / "tests/intent_witnesses/nested/test_case.py", f"def witness():\n    {statement}\n")
    assert ci.check_witness_imports()
    path.write_text(
        "import math, pytest, numpy\nfrom supervisor import runner\nfrom schemas.errors import Verdict, __doc__"
    )
    assert not ci.check_witness_imports()


@pytest.fixture
def ledger(repo):
    # Retain real modules so import and path resolution exercise the same definitions.
    (repo / "schemas").mkdir()
    for module in (ROOT / "schemas").glob("*.py"):
        (repo / "schemas" / module.name).symlink_to(module)
    path = repo / "architecture/assumptions.yaml"
    data = yaml.safe_load((ROOT / "architecture/assumptions.yaml").read_text())
    for hyp in data["hypotheses"]:
        put(repo / hyp["what_if_false_probe"])
    for dec in data["decisions"]:
        for name in dec["owned_paths"]:
            if name != "schemas/":
                (repo / name).mkdir(parents=True, exist_ok=True)
    put(path, yaml.safe_dump(data))
    assert ci.check_ledger() == []
    return path, data


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        ("hypotheses", "what_if_false_probe", "tests/absent.py", "what_if_false_probe"),
        ("hypotheses", "boundary_type", "PreFlightBoardToken", "boundary_type"),
        ("hypotheses", "boundary_type", "HypothesisId", "boundary_type"),
        ("hypotheses", "basis", "", "basis"),
        ("hypotheses", "tier", "outlier", "tier"),
        ("hypotheses", "status", "RETIRED", "status"),
        ("hypotheses", "status", "SUPERSEDED_BY(v2)", "superseded"),
        ("hypotheses", "reality_checks", [{"upstream_metric": "fiction"}], "causal independence"),
        ("decisions", "owned_paths", ["missing/"], "owned_paths"),
        ("decisions", "summary", "", "summary"),
        ("decisions", "requires_assumptions", ["H-99@v1"], "unknown hypothesis"),
        ("decisions", "feeds_into", ["D-99"], "unknown feeds_into"),
        ("decisions", "current_patch_churn", 0, "current_patch_churn"),
        ("decisions", "max_patch_churn", 0, "max_patch_churn"),
    ],
)
def test_embedded_ledger_rules(ledger, section, field, value, message):
    path, data = ledger
    data[section][0][field] = value
    path.write_text(yaml.safe_dump(data))
    assert any(message in e for e in ci.check_ledger())


def test_contract_schema_and_all_viewpoints(ledger):
    _, data = ledger
    contract = data["decisions"][1]["contract_guarantee"]
    for field in list(contract):
        value = contract.pop(field)
        assert any(field in e for e in ci._validate_ledger(data))
        contract[field] = value
    contract["schema"] = "schemas/board_ir.v1 + schemas/missing.v1"
    assert any("schemas/missing" in e for e in ci._validate_ledger(data))


def test_ledger_caps_duplicates_and_cycle_variants(ledger):
    _, data = ledger
    for invalid in (None, {}, {"hypotheses": [], "decisions": [1]}):
        assert ci._validate_ledger(invalid)
    guard = data["decisions"][5]["feeds_into"][0]
    for limit, fallback in [(0, "exit"), (-1, "exit"), (True, "exit"), (1, ""), (1, None)]:
        guard.update(max_iterations=limit, fallback_exit=fallback)
        assert any("Cyclic" in e for e in ci._validate_ledger(data))
    guard.update(max_iterations=1, fallback_exit="exit")
    assert not ci._validate_ledger(data)
    data["decisions"][4]["feeds_into"].append("D-04")
    assert any("Cyclic" in e for e in ci._validate_ledger(data))
    data["hypotheses"] *= 2
    data["decisions"] *= 2
    errors = ci._validate_ledger(data)
    for message in ("exceed 20", "exceed 7", "Duplicate hypothesis", "Duplicate decision"):
        assert any(message in e for e in errors)


def test_external_ledger_adds_checks_instead_of_replacing_embedded(ledger, monkeypatch):
    path, data = ledger
    validator = put(path.parent / "validator.py", "raise SystemExit('external failure')")
    monkeypatch.setenv("ADA_VALIDATE_LEDGER", str(validator))
    data["decisions"][0]["current_patch_churn"] = 0
    path.write_text(yaml.safe_dump(data))
    errors = ci.check_ledger()
    assert any("external failure" in e for e in errors)
    assert any("current_patch_churn" in e for e in errors)


def test_docs_and_idempotent_handoff_refresh(repo):
    put(repo / "PROGRESS.md", "x\n" * 10000)
    product = put(repo / "PRODUCT.md", "x" * 8192)
    put(repo / "decisions/ADR-001.md")
    put(repo / "decisions/ADR-010.md", "x\n" * 3000)
    path = put(repo / "HANDOFF.md", "# Status\n\n## History\nADR-001..009\nkeep this")
    assert "ADR-010" in ci.check_docs()[0]
    put(repo / "src/one.py", "a\nb\n")
    put(
        repo / "pcb-data/manifest.json",
        '{"total_files": 2, "total_bytes": 400, "staging_total_files": 3, "staging_total_bytes": 50, '
        '"combined_total_files": 5, "combined_total_bytes": 450}',
    )
    put(
        repo / "pcb-data/parts_library/catalog_manifest.json",
        '{"total_parts": 5, "verified_parts": 2, "inconclusive_parts": 2, "failed_parts": 1}',
    )
    handoff.refresh(repo, repo / "pcb-data", True)
    once = path.read_text()
    handoff.refresh(repo, repo / "pcb-data", True)
    assert once == path.read_text() and once.endswith("keep this")
    assert "2 physical Python lines" in once and "5 parts" in once
    assert "2 active curated files (400 bytes)" in once and "3 staging archive files (50 bytes)" in once
    assert "5 files (450 bytes)" in once
    assert not ci.check_docs()
    path.write_text("x" * 16384)
    with pytest.warns(UserWarning, match="soft limit"):
        assert not ci.check_docs()
    product.write_text("é" * 4097)
    path.write_text("x" * 16385)
    assert len(ci.check_docs()) == 2


def test_live_parts_sources_only_use_curated_directories():
    sources, curated = parts_pipeline._manifest_sources(ROOT / "pcb-data/manifest.json")
    assert curated
    assert {Path(name).parent.as_posix() for name in sources} == {
        "raw_models",
        "raw_models/datasheets_mb4",
        "raw_models/ibis_oem_11",
        "raw_models/ibis_oem_extra",
        "raw_models/oem_fetched_pdfs",
        "raw_models/spice_behavioral_74",
        "raw_models/touchstone_murata_24",
        "raw_models/ulgp_assets",
        "raw_models/ulgp_assets/pdfs",
        "raw_models/ulgp_components_2069",
    }
    excluded = (
        "raw_models/ibis_touchstone_corpus_409/",
        "raw_models/ulgp_assets/models/",
        "raw_models/ulgp_assets/superseded_duplicates/",
    )
    assert not any(name.startswith(excluded) for name in sources)
    assert [name for name in sources if name.startswith("raw_models/ulgp_components_2069/")] == [
        "raw_models/ulgp_components_2069/ulgp_sqlite_export.json"
    ]


@pytest.fixture
def raw(repo):
    data = repo / "external"
    path = put(data / "boards/sample", "abc")
    put(data / "raw_models/ulgp_components_2069/ulgp_sqlite_export.json", "{}")
    put(data / "raw_models/ulgp_components_2069/m.json", "{}")
    for ignored in (".DS_Store", "__pycache__/a", "abc.pyc"):
        put(data / "boards" / ignored)
    put(data / "README.md")
    put(data / "parts_library/a")
    put(data / "elsewhere/ignored")
    catalog = data / "parts_library"
    put(catalog / "bundles/a.json", "{}")
    put(
        catalog / "catalog_manifest.json",
        json.dumps(
            {
                "entries": [
                    {"bundle_relpath": "bundles/a.json", "bundle_sha256": hashlib.sha256(b"{}").hexdigest()}
                ],
                "total_parts": 1,
            }
        ),
    )
    put(catalog / "quarantine_manifest.json", '{"entries": []}')
    put(
        data / "manifest.json",
        json.dumps(
            {
                "entries": [
                    {
                        "relpath": "boards/sample",
                        "bucket": "historical",
                        "source_origin": "/Users/private/data",
                        "rights_tag": "restricted",
                        "notes": "historical note",
                        "aliases": ["C123", "MP1", "/Users/private/file"],
                        "mpn": "MP1",
                        "manufacturer": "Example",
                    }
                ]
            }
        ),
    )
    out = repo / "pcb-data/manifest.json"
    result = inventory.rebuild(data, out)
    return data, path, out, result


def test_rebuild_exact_coverage_provenance_and_repeatability(raw):
    data, path, out, manifest = raw
    assert manifest["status"] == "verified_milestone3"
    assert manifest["total_files"] == 2 and manifest["total_bytes"] == 5
    assert manifest["summary_by_bucket"] == {
        "historical": {"files": 1, "bytes": 3},
        "raw_models_ulgp_2069": {"files": 1, "bytes": 2},
    }
    assert manifest["staging_total_files"] == 1 and manifest["staging_total_bytes"] == 2
    assert manifest["staging_summary_by_bucket"] == {"raw_models_ulgp_2069": {"files": 1, "bytes": 2}}
    assert manifest["combined_total_files"] == 3 and manifest["combined_total_bytes"] == 7
    assert manifest["staging_entries"][0]["relpath"] == "raw_models/ulgp_components_2069/m.json"
    first, second = manifest["entries"]
    assert (
        first["relpath"] == "boards/sample"
        and first["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert first["aliases"] == ["C123", "MP1"]
    assert first["manufacturer"] == "Example" and first["mpn"] == "MP1"
    assert first["rights_tag"] == "restricted" and first["notes"] == "historical note"
    assert "/Users/" not in out.read_text()
    assert second["provenance_tier"] == "explicit_hold"
    assert second["relpath"] == "raw_models/ulgp_components_2069/ulgp_sqlite_export.json"
    original = out.read_bytes()
    inventory.rebuild(data, out)
    assert out.read_bytes() == original
    assert not ci.check_data_manifest()
    assert not ci.check_data_manifest(data, verify_sha256=True)


@pytest.mark.parametrize("name", ["README.md", "manifest.json", "parts_library/a"])
def test_nested_raw_files_are_required(raw, name):
    data, _, out, _ = raw
    relpath = f"hardware_benchmarks/{name}"
    put(data / relpath, "benchmark")
    assert ci.check_data_manifest(data) == [f"Unmanifested raw file: {relpath}"]
    manifest = inventory.rebuild(data, out)
    assert relpath in {e["relpath"] for e in manifest["entries"]}
    assert not ci.check_data_manifest(data, verify_sha256=True)


def test_archive_prefixes_and_staging_provenance(raw):
    data, _, out, manifest = raw
    archives = [
        "raw_models/ibis_touchstone_corpus_409/vendor/model.ibs",
        "raw_models/ulgp_assets/models/part.lib",
        "raw_models/ulgp_assets/superseded_duplicates/old.s2p",
        "raw_models/ulgp_components_2069/m.json",
    ]
    for name in archives:
        put(data / name, "{}")
    put(data / "raw_models/ulgp_assets/models_extra/active.lib")
    manifest["staging_entries"][0]["notes"] = "staged for review"
    (data / "manifest.json").write_text(json.dumps(manifest))
    rebuilt = inventory.rebuild(data, out)
    assert [e["relpath"] for e in rebuilt["staging_entries"]] == archives
    assert rebuilt["staging_entries"][-1]["notes"] == "staged for review"
    assert rebuilt["entries"][1]["relpath"] == "raw_models/ulgp_assets/models_extra/active.lib"
    assert not ci.check_data_manifest(data, verify_sha256=True)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("schema_version", "unknown"),
        ("total_files", 1),
        ("total_bytes", 3),
        ("summary_by_bucket", {}),
        ("summary_by_bucket", {"extra": {}}),
        ("staging_total_files", True),
        ("staging_total_bytes", 3),
        ("staging_summary_by_bucket", {}),
        ("combined_total_files", 2),
        ("combined_total_bytes", 5),
        ("staging_entries", [None]),
        ("sha256", "x" * 64),
        ("sha256", "a" * 63),
        ("sha256", 10**63),
        ("bytes", -1),
        ("relpath", "../sample"),
        ("relpath", "/etc/sample"),
        ("notes", "copied /Users/person/foo"),
        ("source_origin", "/tmp/file"),
    ],
)
def test_manifest_metadata_corruption(raw, field, bad):
    _, _, out, manifest = raw
    target = manifest if field in manifest else manifest["entries"][0]
    target[field] = bad
    out.write_text(json.dumps(manifest))
    assert ci.check_data_manifest()


def test_manifest_duplicates_invalid_json_and_missing_data(raw):
    _, _, out, manifest = raw
    assert ci.check_data_manifest(verify_sha256=True)
    manifest["entries"][1]["relpath"] = manifest["entries"][0]["relpath"]
    out.write_text(json.dumps(manifest))
    assert "Duplicate relpath" in ci.check_data_manifest()[0]
    out.write_text(
        '{"entries": [], "total_files": 0, "total_bytes": 0, "summary_by_bucket": {}, "extra": NaN}'
    )
    assert "invalid JSON" in ci.check_data_manifest()[0]
    out.write_text("{")
    assert ci.check_data_manifest()


@pytest.mark.parametrize("source", ["entries", "staging_entries"])
def test_duplicate_staging_paths(raw, source):
    _, _, out, manifest = raw
    manifest["staging_entries"].append(manifest[source][0])
    out.write_text(json.dumps(manifest))
    assert any("Duplicate relpath" in e for e in ci.check_data_manifest())


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("sha256", "z" * 64, "invalid sha256"),
        ("source_origin", "/tmp/input", "absolute path"),
        ("notes", "copied /Users/user/input", "absolute path"),
        ("relpath", "boards/m.json", "wrong partition"),
    ],
)
def test_staging_metadata_corruption(raw, field, value, message):
    _, _, out, manifest = raw
    manifest["staging_entries"][0][field] = value
    out.write_text(json.dumps(manifest))
    assert any(message in e for e in ci.check_data_manifest())


def test_reject_mispartitioned_files_even_with_correct_totals(raw):
    _, _, out, manifest = raw
    # Same bucket, size and digest. Only their paths determine which one is active.
    active, staging = manifest["entries"], manifest["staging_entries"]
    active[1], staging[0] = staging[0], active[1]
    out.write_text(json.dumps(manifest))
    errors = ci.check_data_manifest()
    assert len(errors) == 2 and all("wrong partition" in e for e in errors)


@pytest.mark.parametrize("partition", ["entries", "staging_entries"])
def test_manifest_disk_and_hash_checks(raw, partition):
    data, _, _, manifest = raw
    path = data / manifest[partition][0]["relpath"]
    path.write_bytes(b"x" * path.stat().st_size)
    assert not ci.check_data_manifest(data)
    assert "sha256 mismatch" in ci.check_data_manifest(data, verify_sha256=True)[0]
    path.write_text("more")
    assert "size mismatch" in ci.check_data_manifest(data)[0]
    path.unlink()
    put(data / "redteam_fixtures/new")
    messages = ci.check_data_manifest(data)
    assert any("Missing raw" in e for e in messages)
    assert any("Unmanifested" in e for e in messages)


def test_generated_parts_checks(raw):
    data, _, _, _ = raw
    folder = data / "parts_library"
    bundle = put(folder / "bundles/a.json", "[]")
    assert "bundle_sha256" in ci.check_data_manifest(data, True)[0]
    bundle.unlink()
    assert "bundle count" in ci.check_data_manifest(data)[0]
    put(folder / "quarantine_manifest.json", '{"entries": [{"source_path": "/Users/alice/file"}]}')
    assert "absolute path" in ci.check_data_manifest(data)[0]


def test_bundle_hash_case_and_symlinks(raw):
    data, _, _, _ = raw
    folder = data / "parts_library"
    catalog = folder / "catalog_manifest.json"
    record = json.loads(catalog.read_text())
    entry = record["entries"][0]
    entry["bundle_sha256"] = entry["bundle_sha256"].upper()
    catalog.write_text(json.dumps(record))
    assert not ci.check_data_manifest(data, verify_sha256=True)
    bundle = folder / entry["bundle_relpath"]
    target = bundle.rename(folder / "outside.json")
    bundle.symlink_to(target)
    assert any("Symlink" in e for e in ci.check_data_manifest(data))
    bundle.unlink()
    target.rename(bundle)
    (bundle.parent / "other").symlink_to(data, target_is_directory=True)
    assert any("Symlink" in e for e in ci.check_data_manifest(data, verify_sha256=True))
