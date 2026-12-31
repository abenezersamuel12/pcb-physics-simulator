"""Offline controls plus live, hash-checked source qualifications."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import numpy as np
import pytest

from schemas.errors import AssumptionViolation, InfraViolation, ProvenanceTier, Verdict
from preflight_library import ibis_qualifier as ibis
from preflight_library import datasheet_b2 as b2
from preflight_library import spice_qualifier as spice
from preflight_library import parts_pipeline as pipeline
from preflight_library.datasheet_b2 import extract_datasheet, score_page
from preflight_library.spice_qualifier import qualify_spice
from preflight_library.touchstone_qualifier import qualify_touchstone, bilinear_error
from preflight_library.parts_pipeline import build_verified_parts_library
from preflight_library.parts_query import (
    _read_bundle,
    catalog_stats,
    get_part_bundle,
    load_catalog,
    query_parts,
)
from preflight_library.parts_query_cli import main

DATA = Path(os.environ.get("PCB_DATA_DIR", Path(sys.prefix).parent / "pcb-data"))
RAW = DATA / "raw_models"
MANIFEST = Path(__file__).resolve().parents[2] / "pcb-data/manifest.json"
if not MANIFEST.is_file():
    MANIFEST = DATA / "manifest.json"
PINNED_SPICE = bool(
    shutil.which("ngspice")
    and re.search(rb"ngspice-44\.2\s", subprocess.check_output(["ngspice", "--version"]))
)
live_spice = pytest.mark.skipif(not PINNED_SPICE, reason="requires ngspice 44.2")


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    if not RAW.exists():
        pytest.skip("Raw library not mounted")
    out = tmp_path_factory.mktemp("catalog")
    metadata = pipeline.load_parts_metadata(DATA)
    for control in ("libv2_diode_tl431bqdbztg4_sot_23", "datasheet_1N4148W_SOD123_Diodes_clean"):
        assert metadata[control]["preserve_as_negative_control"] is True
        assert "terminal_roles" not in metadata[control]
    # Linked worktrees share raw files but seal their own version of the inventory.
    inputs = DATA
    if MANIFEST != DATA / "manifest.json":
        inputs = tmp_path_factory.mktemp("catalog_inputs")
        (inputs / "manifest.json").symlink_to(MANIFEST)
        for folder in ("raw_models", "boards"):
            (inputs / folder).symlink_to((DATA / folder).resolve(), target_is_directory=True)
    manifest = build_verified_parts_library(inputs, out_dir=out, parts_metadata=metadata)
    assert manifest == load_catalog(out)
    assert manifest.total_parts == manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts
    assert len({e.part_id for e in manifest.entries}) == manifest.total_parts
    assert [e.part_id for e in manifest.entries] == sorted(e.part_id for e in manifest.entries)
    return out


@pytest.fixture(scope="module")
def bundles(catalog):
    return [_read_bundle(catalog, e) for e in load_catalog(catalog).entries]


@pytest.mark.parametrize(
    "bad",
    [
        "$CDNENCSTART",
        "* $CDNENCSTART",
        '.model malicious any(input_file="/etc/hosts")',
        '.model malicious any(StAtE_FiLe = "fixture")',
        '.model malicious any\n+ table_file\n+ = "fixture"',
        '.model malicious any(custom_file="fixture")',
        '.model malicious any(file="fixture")',
        '.model malicious any(infile="fixture")',
        '.model malicious any(OUTFILE="fixture")',
        '.model malicious any(pwl_file="fixture")',
        'V1 a 0 PWL FILE "fixture"',
        'V1 a 0 pwl\n+ file "fixture"',
        ".model a d_source",
        ".model a D_STATE()",
        ".model a filesource",
        " .CoNtrol\nquit\n.endc",
        "shell echo ignored",
        "System('ignored')",
        '.include "../outside.lib"',
        ".inc /tmp/outside.cir",
        ".lib external.lib TT",
    ],
)
def test_quarantine_before_launch(tmp_path, monkeypatch, bad):
    p = tmp_path / "bad.cir"
    p.write_text(".include child.lib\n.model ok D\n")
    (tmp_path / "child.lib").write_text(bad)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("quarantine must precede execution"))
    s = qualify_spice(p)
    assert s.verdict == Verdict.FAILED and s.qualification_status == "quarantined"
    assert not s.security_scan_passed and s.security_flags


def test_unsupported_and_missing_tool_are_held(tmp_path, monkeypatch):
    p = tmp_path / "unknown.cir"
    p.write_text(".subckt unknown a b c d\n.ends\n")
    s = qualify_spice(p)
    assert s.verdict == Verdict.INCONCLUSIVE and s.qualification_status == "syntax_only_held"
    monkeypatch.setattr(shutil, "which", lambda _: None)
    p.write_text(".model ok D\n")
    assert qualify_spice(p).verdict == Verdict.INCONCLUSIVE
    assert extract_datasheet(p).verdict == Verdict.INCONCLUSIVE


@live_spice
def test_transitive_closure_and_wrong_polarity(tmp_path):
    p = tmp_path / "root.cir"
    p.write_text(".include inner.lib\n.subckt dut a b\nX1 a b helper\n.ends\n")
    (tmp_path / "inner.lib").write_text(".include model.lib\n.subckt helper a b\nD1 a b dx\n.ends\n")
    (tmp_path / "model.lib").write_text(".model dx D\n")
    good = qualify_spice(p, category="diode", entry_symbol="dut")
    assert good.transitive_closure_files == ["root.cir", "inner.lib", "model.lib"]
    assert good.transitive_closure_sha256 == {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in good.transitive_closure_files
    }
    assert good.verdict == Verdict.VERIFIED
    p.write_text(p.read_text().replace("X1 a b", "X1 b a"))
    assert qualify_spice(p, category="diode", entry_symbol="dut").verdict == Verdict.FAILED


def test_live_spice(bundles):
    specs = [s for b in bundles for s in b.spice_models]
    assert len(specs) >= 75
    for model in specs:
        closure = model.transitive_closure_sha256
        source = DATA / model.model_provenance.source_path
        assert closure[source.name] == model.model_provenance.sha256
        assert set(closure) == set(model.transitive_closure_files)
        for name, digest in closure.items():
            assert hashlib.sha256((source.parent / name).read_bytes()).hexdigest() == digest
    if not PINNED_SPICE:
        assert all(s.verdict == Verdict.INCONCLUSIVE for s in specs)
        return
    version = re.search(r"ngspice-[\w.+-]+", subprocess.check_output(["ngspice", "--version"], text=True))[0]
    assert {s.ngspice_version for s in specs} == {version}
    verified = [s for s in specs if s.verdict == Verdict.VERIFIED]
    assert {s.behavioral_fixture for s in verified} == {
        "mosfet",
        "zener_tvs",
        "diode",
        "bjt",
        "opamp",
        "shunt_ref",
        "ldo_reg",
        "cm_choke",
    }
    held = [s for s in specs if s.verdict != Verdict.VERIFIED]
    assert Counter((s.behavioral_fixture, s.verdict) for s in held) == {
        ("shunt_ref", Verdict.FAILED): 1,
    }
    (reversed_ref,) = [s for s in held if s.behavioral_fixture == "shunt_ref"]
    assert reversed_ref.subckt_terminals == ["1", "2", "3"]
    assert abs(reversed_ref.behavioral_measurements["iref0_a"]) >= 50e-6
    assert len(verified) >= 74 and len(verified) + len(held) == len(specs)
    assert all(
        s.security_scan_passed and s.qualification_status == "pass_behavioral" and s.behavioral_measurements
        for s in verified
    )
    floors = {
        "opamp": 8,
        "shunt_ref": 2,
        "ldo_reg": 2,
        "mosfet": 6,
        "diode": 27,
        "bjt": 8,
        "cm_choke": 1,
        "zener_tvs": 21,
    }
    assert Counter(s.behavioral_fixture for s in specs) >= Counter(floors)
    for s in verified:
        if s.behavioral_fixture in {"ldo_reg", "shunt_ref"}:
            target = 2 * 2.495 if s.behavioral_fixture == "shunt_ref" else 5.0
            assert s.behavioral_measurements["vout_v"] == pytest.approx(target, rel=0.02)


def test_clamp_axis_and_load_line():
    table = np.array([[-1.0, 0.02], [0.0, 0.0], [1.0, 0.0]])
    assert ibis._clamp(table, 3.3, True)
    assert not ibis._clamp(table * [1, -1], 3.3, True)
    assert not ibis._clamp(np.zeros((3, 2)), 3.3, True)
    curve = np.array([[0.0, 0.0], [3.0, 0.1]])
    assert ibis._load_line(curve, 3) == pytest.approx(30)
    assert ibis._load_line(curve * [1, -1], 3, True) == pytest.approx(30)
    assert ibis._load_line(curve * 0, 3) is None


def test_transient_disagrees_with_static():
    tables = {
        "pulldown": np.array([[-1.0, -0.02], [4.0, 0.08]]),
        "pullup": np.array([[-1.0, 0.02], [4.0, -0.08]]),
    }
    blocks = ibis._sections(
        "[Ramp]\ndV/dt_r 1/1n\ndV/dt_f 1/1n\n[Rising Waveform]\nR_fixture=50\nV_fixture=0\n0 0\n1n 1.5"
    )
    assert ibis._timing(blocks, 3, tables)
    blocks[-1][2][-1][1] = "2.9"
    assert not ibis._timing(blocks, 3, tables)


def test_live_ibis(bundles):
    groups = {b.mpn: b.ibis_endpoints for b in bundles if b.ibis_endpoints}
    assert len(groups) >= 15
    eps = [e for g in groups.values() for e in g]
    assert len(eps) == len(
        {(e.ibis_provenance.sha256, e.component_name, e.pin_name, e.model_name) for e in eps}
    )
    assert {k for k, g in groups.items() if any(e.direction == "series" for e in g)} == {"FSUSB74UMX"}
    # Only the sibling DRC section declares [Series Pin Mapping].
    mux_source = groups["TS3USB221RSER"][0].ibis_provenance
    drc = ibis.qualify_ibis(DATA / mux_source.source_path, mux_source, mpn="TS3USB221DRCR")
    assert {e.component_name for e in drc} == {"TS3USB221_DRC"}
    assert len([e for e in drc if e.direction == "series" and e.load_line_r_on_ohm]) == 8
    assert all(len({e.component_name for e in group}) == 1 for group in groups.values())
    for mpn, component in {
        "SN74AXC1T45DCKR": "SN74AXC1T45DCK",
        "SN74LVC1T45DCKR": "SN74LVC1T45_DCK",
        "ADS1256IDBR": "ADS1256",
        "ADS1115IDGSR": "ADS1X15IDGS",
        "TS3USB221RSER": "TS3USB221_RSE",
        "SN74LVC14ADR": "LVC14A_D",
        "SN74LVC2G125DCUR": "LVC2G125_DCU",
        "SN74LVC1G14DCKR": "LVC1G14_DCK",
    }.items():
        assert groups[mpn][0].component_name == component
    for mpn in ("ADS1256IDBR", "ADS1115IDGSR"):
        passive = [e for e in groups[mpn] if e.direction == "terminator"]
        assert passive and all(e.load_line_r_on_ohm is None for e in passive)
        if ibis.find_ibischk():
            assert all(e.verdict == Verdict.VERIFIED for e in groups[mpn])
            assert next(b for b in bundles if b.mpn == mpn).overall_verdict == Verdict.VERIFIED
    for mpn in ("SN74AXC1T45DCKR", "SN74LVC1T45DCKR"):
        assert len({e.model_name for e in groups[mpn] if e.direction == "io"}) >= 3
    leakage = [e for e in groups["SN74AXC1T45DCKR"] if e.model_name in {"io_0p7", "io_1p8"}]
    assert len(leakage) == 4
    assert all(e.power_clamp_vcc_minus_vpin_verified and e.load_line_r_on_ohm for e in leakage)
    if ibis.find_ibischk():
        failed_ibis = {"74HCT1G08", "74LVC2G126"}
        for name in ("FSUSB74UMX", "TS3USB221RSER", "SN74AXC1T45DCKR", "MAX232ESE+T", "SN74LVC2T45"):
            assert all(e.verdict == Verdict.VERIFIED for e in groups[name])
        for name in failed_ibis:
            assert all(e.ibischk_errors >= 1 and e.verdict == Verdict.FAILED for e in groups[name])
        assert all(e.load_line_r_on_ohm for e in eps if e.direction == "series")
        assert all(
            e.ibischk_executed and e.ibischk_version.startswith("IBISCHK7 V")
            for e in eps
        )
        assert all(
            e.ibischk_errors == 0
            for mpn, grp in groups.items()
            if mpn not in failed_ibis
            for e in grp
        )
        if groups["ADS1115IDGSR"][0].ibischk_version == "IBISCHK7 V7.2.1":
            assert groups["ADS1115IDGSR"][0].ibischk_warnings == 8
        assert any(
            e.power_clamp_vcc_minus_vpin_verified and e.load_line_r_on_ohm and e.verdict == Verdict.VERIFIED
            for e in eps
        )
    else:
        assert all(
            not e.ibischk_executed and e.verdict in {Verdict.INCONCLUSIVE, Verdict.FAILED} for e in eps
        )


def test_no_ibischk(monkeypatch):
    p = RAW / "ibis_oem_11/ads1256.ibs"
    if not p.exists():
        pytest.skip("Raw library not mounted")
    monkeypatch.setattr(ibis, "find_ibischk", lambda: None)
    assert all(not e.ibischk_executed and e.verdict == Verdict.INCONCLUSIVE for e in ibis.qualify_ibis(p))


def test_real_murata(bundles, catalog):
    nets = [s for b in bundles for s in b.touchstones]
    assert len(nets) >= 23 and all(n.verdict == Verdict.VERIFIED for n in nets)
    quarantine = json.loads((catalog / "quarantine_manifest.json").read_bytes())["entries"]
    (entry,) = [e for e in quarantine if e["source_path"].endswith("DLW21SN900SQ2.s4p")]
    assert entry["modality"] == "touchstone" and entry["mpn"] == "DLW21SN900SQ2L"
    bad = qualify_touchstone(DATA / entry["source_path"])
    assert bad.verdict == Verdict.FAILED and not bad.kurokawa_passive
    assert bad.touchstone_provenance.sha256 == entry["sha256"] and "passive" in entry["reason"]
    assert all(n.touchstone_provenance.sha256 != entry["sha256"] for n in nets)
    # Quarantined Touchstone never enters the catalog; if the alias resolves via an OEM datasheet,
    # it must carry zero Touchstone attachments.
    try:
        alias_bundle = get_part_bundle(catalog, entry["part_id"])
    except KeyError:
        alias_bundle = None
    if alias_bundle is not None:
        assert not alias_bundle.touchstones and alias_bundle.datasheets
    assert bad.port_count == 4 and bad.touchstone_provenance.source_path.endswith("DLW21SN900SQ2.s4p")
    assert bad.kurokawa_max_sv == pytest.approx(1.004015, abs=1e-6)
    assert all(
        n.freq_max_hz > n.freq_min_hz
        and len(n.port_z0_ohm) == n.port_count
        and n.bilinear_s_to_y_max_err <= 1e-12
        for n in [*nets, bad]
    )


def test_comment_only_sanitation_and_singular_limit(tmp_path):
    p = tmp_path / "cap.s2p"
    p.write_bytes(b"! vendor \xff\n# MHz S RI R 50\n1 0 0 1 0 1 0 0 0\n")
    n = qualify_touchstone(p)
    assert not n.utf8_comment_hygiene_ok and n.freq_min_hz == 1e6
    assert n.verdict == Verdict.VERIFIED
    assert n.bilinear_s_to_y_max_err == bilinear_error([[0, 1], [1, 0]], [50, 50]) <= 1e-12
    p.write_bytes(p.read_bytes() + b"\xff")
    with pytest.raises(UnicodeDecodeError):
        qualify_touchstone(p)


@pytest.mark.parametrize("error, verdict", [(1e-12, Verdict.VERIFIED), (2e-12, Verdict.FAILED)])
def test_touchstone_round_trip_threshold(tmp_path, monkeypatch, error, verdict):
    path = tmp_path / "matched.s1p"
    path.write_text("# MHz S RI R 50\n1 0 0\n")
    monkeypatch.setattr("preflight_library.touchstone_qualifier.bilinear_error", lambda s, z0: error)
    assert qualify_touchstone(path).verdict == verdict


def test_unrepresentable_touchstone_fails_with_finite_error(tmp_path):
    # Near-short differential mode loses the common mode in double precision Y.
    a = -0.5 + 2.0**-40
    path = tmp_path / "near_short.s2p"
    path.write_text(f"# MHz S RI R 50\n1 {a} 0 {-a} 0 {-a} 0 {a} 0\n")
    with pytest.raises(AssumptionViolation, match="round-trip"):
        bilinear_error([[a, -a], [-a, a]], [50, 50])
    spec = qualify_touchstone(path)
    assert spec.kurokawa_passive and spec.reciprocity_max_err == 0
    assert spec.verdict == Verdict.FAILED
    error = json.loads(spec.model_dump_json())["bilinear_s_to_y_max_err"]
    assert np.isfinite(error) and error > 1e-12


def test_live_routing_and_package_columns(bundles):
    sheets = [b for b in bundles if any("visual_metadata_sha256" in note for note in b.notes)]
    assert len(sheets) >= 21
    reports = [json.loads(n) for b in sheets for n in b.notes if "visual_metadata_sha256" in n]
    sidecar = RAW / "datasheets_mb4/visual_metadata.json"
    digest = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    assert len({r["source"]["source_path"] for r in reports if r["visual_metadata_sha256"] == digest}) == 21
    mb4_sheets = [b for b in sheets if any(digest in n for n in b.notes)]
    sim8070 = next(b for b in mb4_sheets if b.mpn == "SIM8070")
    assert sim8070.overall_verdict == Verdict.VERIFIED and sim8070.manufacturer == "GCT"
    a7683e = next(b for b in mb4_sheets if b.mpn == "A7683E")
    assert a7683e.overall_verdict == Verdict.VERIFIED and a7683e.datasheets[0].package_name == "LGA"
    assert a7683e.datasheets[0].pin_count == 85
    tlv = next(b for b in mb4_sheets if b.mpn == "TLV757P")
    by_pkg = {s.package_name: s for b in mb4_sheets if b.mpn == tlv.mpn for s in b.datasheets}
    assert by_pkg["DRV"].pin_count == 6 and by_pkg["DBV"].pin_count == 5
    assert by_pkg["DBV"].r_theta_jc_bot_k_per_w is None
    assert by_pkg["DRV"].r_theta_jc_bot_k_per_w == 34.7
    assert by_pkg["DYD"].r_theta_jb_k_per_w == 45.8
    assert by_pkg["DYD"].tj_max_k == 423.15
    assert any("Multiple packages" in s for s in tlv.notes)
    assert tlv.manufacturer == "Texas Instruments"
    assert by_pkg["DRV"].pages_routed == [4, 5, 35]
    mismatch = next(b for b in mb4_sheets if b.part_id.endswith("Diodes_clean"))
    assert mismatch.overall_verdict == mismatch.datasheets[0].verdict == Verdict.FAILED
    assert (mismatch.mpn, mismatch.manufacturer, mismatch.package_name) == (
        "1N4148",
        "Vishay Semiconductors",
        "DO-35",
    )
    assert any("mismatch" in note and "Vishay" in note for note in mismatch.notes)
    guide = next(b for b in mb4_sheets if b.part_id.endswith("Migration"))
    assert guide.overall_verdict == Verdict.INCONCLUSIVE and not guide.datasheets
    assert "Migration Guide (Not a Standalone Part Datasheet)" in guide.notes


def test_package_families_require_a_pin_count():
    assert b2._packages(["QFN-24 MSOP-10 DFN-10 SOT-23-5 SOIC-8 BGA-64 LGA-48 VFQFPN32"]) == {
        "QFN24": 24,
        "MSOP10": 10,
        "DFN10": 10,
        "SOT-23-5": 5,
        "SOIC8": 8,
        "BGA64": 64,
        "LGA48": 48,
        "VFQFPN32": 32,
    }
    assert b2._packages(["SOT-23 DFN1410 X2-DFN1410-6"]) == {"X2-DFN1410-6": 6}
    assert b2._packages(["MSOP and DFN10 available, 10-Lead"]) == {"DFN10": 10}


@pytest.mark.parametrize(
    "prose",
    [
        "SIM card connector, miniature 6 pin",
        "The module has 41 pins.",
        "The module provides 85 pins, including 50 LGA pins",
        "Pin Assignments\n1 6 Vcc\nSOT26",
    ],
)
def test_prose_requires_package_evidence(tmp_path, prose):
    p = tmp_path / "unnamed.pdf"
    p.write_bytes(b"fixture")
    text = f"cover\f{prose}\nCurrent rating: 0.5 A\findex".encode()
    sheet = b2._legacy_text_fixture(p, text)
    assert sheet.verdict == Verdict.INCONCLUSIVE and not sheet.packages and not sheet.specs
    seen = []

    def vision(path, num, package):
        seen.append((path, num, package))
        return {"package_name": "Custom", "pin_count": 12, "height_nm": 800000}

    sheet = b2._legacy_text_fixture(p, text, vision_extractor=vision)
    assert seen == [(p, 2, "")]
    assert sheet.verdict == Verdict.VERIFIED and sheet.packages == {"Custom": 12}
    assert sheet.specs[0].height_nm == 800000 and sheet.specs[0].max_current_a == 0.5


def test_vision_only_sees_routed_pages_and_allowed_fields(tmp_path):
    p = tmp_path / "fake.pdf"
    p.write_bytes(b"fixture")
    pages = ["cover", "RθJA 999", "Thermal Metric\nRθJB 16\nRθJC(bot) 9", "ESR 3 mΩ\nRDS(on) 20 mΩ"] + [
        ""
    ] * 6
    seen = []

    def vision(path, num, pkg):
        seen.append((num, pkg))
        return {"r_theta_ja_k_per_w": 999, "height_nm": 900000}

    sheet = b2._legacy_text_fixture(
        p, "\f".join(pages).encode(), package_name="QFN", pin_count=10, vision_extractor=vision
    )
    assert score_page("RθJA 999") == 0
    assert seen == [(3, "QFN"), (4, "QFN")]
    spec = sheet.specs[0]
    assert spec.height_nm == 900000 and spec.esr_ohm == 0.003 and spec.rds_on_ohm == 0.02
    assert spec.r_theta_jb_k_per_w == 16 and spec.r_theta_jc_bot_k_per_w == 9
    assert "r_theta_ja" not in spec.model_dump_json()


def test_catalog_queries(catalog, bundles):
    assert catalog_stats(catalog)["total_parts"] == len(bundles)
    assert len(query_parts(catalog, provenance="vendor_verified", has_touchstone=True)) >= 23
    assert not query_parts(catalog, mpn="dlw21", has_touchstone=True)
    assert not query_parts(catalog, category="cm_choke", verdict="failed")
    verdict = "verified" if PINNED_SPICE else "inconclusive"
    (choke,) = query_parts(catalog, mpn="dlw21", category="cm_choke", verdict=verdict)
    assert choke.has_behavioral_spice == PINNED_SPICE
    assert get_part_bundle(catalog, choke.part_id).mpn == "DLW21SN900SQ2L"
    assert (
        get_part_bundle(catalog, "MAX232ESE+T").ibis_endpoints[0].ibis_provenance.source_kind
        == "unofficial_community"
    )
    for b in bundles:
        for source in (
            [s.touchstone_provenance for s in b.touchstones]
            + [s.model_provenance for s in b.spice_models]
            + [s.ibis_provenance for s in b.ibis_endpoints[:1]]
            + [s.pdf_provenance for s in b.datasheets[:1]]
        ):
            assert hashlib.sha256((DATA / source.source_path).read_bytes()).hexdigest() == source.sha256


def test_cli_build_repeat_search_get_and_drift(tmp_path, capsys):
    root = tmp_path / "raw_models/touchstone_murata_24"
    root.mkdir(parents=True)
    (root / "sample.s2p").write_text("# MHz S RI R 50\n1 0 0 0.5 0 0.5 0 0 0\n")
    catalog = tmp_path / "out"

    def cli(*cmd):
        assert main([*cmd, "--catalog", str(catalog), "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    one = cli("build", str(tmp_path))
    assert one == cli("build", str(tmp_path))
    (entry,) = cli("search", "sample", "--has-touchstone")
    assert cli("list", "--mpn", "sample") == [entry]
    assert cli("list", "--has-spice", "--has-ibis") == []
    assert cli("get", entry["part_id"])["mpn"] == "sample"
    assert cli("stats")["verified_parts"] == 1
    repo_root = Path(__file__).resolve().parents[2]
    output = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "preflight_library.parts_query_cli",
            "--json",
            "--catalog",
            str(catalog),
            "stats",
        ],
        env={**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{repo_root / 'src'}"},
        cwd=tmp_path,
    )
    assert json.loads(output)["total_parts"] == 1
    (catalog / entry["bundle_relpath"]).write_bytes(b"{}")
    with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
        get_part_bundle(catalog, entry["part_id"])


def test_reject_mismatched_index(tmp_path):
    root = tmp_path / "raw_models/spice_behavioral_74"
    root.mkdir(parents=True)
    (root / "stale.lib").write_text(".model D0 D")
    (root / "spice_source_index.json").write_text(
        json.dumps([{"filename": "stale.lib", "ulgp_row": {"closure_sha256": "0" * 64}}])
    )
    with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
        build_verified_parts_library(tmp_path)
    assert not (tmp_path / "parts_library/catalog_manifest.json").exists()


def test_ibischk_error_overrides_electrical(tmp_path, monkeypatch):
    path = tmp_path / "input.ibs"
    path.write_text("""[IBIS Ver] 4.2
[Component] DUT
[Pin] signal_name model_name
1 IN RX
[Model] RX
Model_type Input
C_comp 2pF
[Voltage Range] 3.3
[POWER Clamp]
-1 0.01
0 0
1 0
[End]""")
    monkeypatch.setattr(ibis, "find_ibischk", lambda: "ibischk7")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 1, b"IBISCHK7 V7.2.1\nErrors  : 2\nWarnings: 4\nFile Failed\n"
        ),
    )
    (endpoint,) = ibis.qualify_ibis(path)
    assert endpoint.vi_vt_consistency_passed and endpoint.verdict == Verdict.FAILED
    assert (endpoint.ibischk_errors, endpoint.ibischk_warnings) == (2, 4)


def test_timeout_never_promoted(tmp_path, monkeypatch):
    p = tmp_path / "example.lib"
    p.write_text(".model Example D")

    def timeout(argv, **kwargs):
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, b"** ngspice-44.2 : fixture\n", b"")
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(shutil, "which", lambda _: "ngspice")
    monkeypatch.setattr(subprocess, "run", timeout)
    s = qualify_spice(p)
    assert s.ngspice_version == "ngspice-44.2"
    assert s.verdict == Verdict.INCONCLUSIVE and not s.behavioral_measurements


def test_non_executable_spice_comments(tmp_path):
    p = tmp_path / "ok.lib"
    p.write_text("* automotive power system\n* shell fixture\n.model ok D $ system input_file=comment\n")
    deck, _, flags = spice._closure(p, p.read_bytes())
    assert not flags and deck == ".model ok D"
    assert qualify_spice(p).security_scan_passed


@pytest.mark.parametrize("dash", ["–", "-", "--", "—", "N/A"])
def test_package_columns_footnotes_and_missing_values(dash):
    page = f"THERMAL METRIC (1)\nDBV | DRV\n5 PINS | 6 PINS\nRθJC(bot)(1)  {dash}  34.7\nRθJB 11 22\nABC DEF"
    assert b2._columns(page) == {"DBV": 5, "DRV": 6}
    assert dict(b2._fields(page, "DBV")) == {"r_theta_jb_k_per_w": 11}
    assert dict(b2._fields(page, "DRV")) == {"r_theta_jb_k_per_w": 22, "r_theta_jc_bot_k_per_w": 34.7}
    assert not dict(b2._fields(page, "ABC"))


def test_header_does_not_wrap_or_reuse_previous_table():
    assert b2._columns("THERMAL METRIC\n6 PINS\nRθJB 47\nDBV") == {}
    no_counts = "THERMAL METRIC\nDBV | DRV\nRθJC(bot)(1) – 34.7"
    assert dict(b2._fields(no_counts, "DRV")) == {"r_theta_jc_bot_k_per_w": 34.7}
    assert not dict(b2._fields(no_counts, "DBV"))
    page = "DBV DRV\nTHERMAL METRIC\n5 PINS 6 PINS\nRθJB 10 20\nTHERMAL METRIC\nDRV DBV\n6 PINS 5 PINS\nRθJC(bot) 30 40"
    assert dict(b2._fields(page, "DBV")) == {"r_theta_jb_k_per_w": 10, "r_theta_jc_bot_k_per_w": 40}


@pytest.mark.parametrize("prefix,ohms", [("m", 0.01), ("", 10), ("k", 10000), ("M", 10000000)])
def test_case_sensitive_resistance(prefix, ohms):
    values = dict(b2._fields(f"ESR: 10 {prefix}Ω\nRDS(on) 10 {prefix}ohms", "QFN"))
    assert values == {"esr_ohm": ohms, "rds_on_ohm": ohms}


def test_invalid_pdf_bytes_invalid_ratings_and_vision(tmp_path):
    p = tmp_path / "test.pdf"
    p.write_bytes(b"fixture")
    output = b"\xff\nVmax 0 V\nImax 0 A\nESR: 0 ohm\nRDS(on) 0 ohm\nR_theta_JB 0"

    def vision(*_):
        return dict(
            nominal_capacitance_f=0,
            nominal_inductance_h=-1,
            max_current_a=0,
            tj_max_k=0,
            r_theta_jc_bot_k_per_w=0,
            max_voltage_v=float("inf"),
        )

    (spec,) = b2._legacy_text_fixture(
        p, output, package_name="QFN", pin_count=16, vision_extractor=vision
    ).specs
    assert spec.esr_ohm == 0 and spec.verdict == Verdict.VERIFIED
    assert all(getattr(spec, key) is None for key in (*vision(), "rds_on_ohm", "r_theta_jb_k_per_w"))


def test_missing_visual_metadata_and_datasheet_filter(tmp_path, monkeypatch, capsys):
    root = tmp_path / "raw_models"
    root.mkdir()
    for name in ("bad", "empty", "valid"):
        (root / f"{name}.pdf").write_bytes(name.encode())
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected reader"))
    out = tmp_path / "out"
    build_verified_parts_library(
        tmp_path, out_dir=out, parts_metadata={"datasheet_valid": {"target_package": "QFN", "tj_max_k": 400}}
    )
    assert {e.mpn: e.overall_verdict for e in query_parts(out, has_datasheet=False)} == {
        "bad": Verdict.INCONCLUSIVE,
        "empty": Verdict.INCONCLUSIVE,
    }
    assert main(["list", "--catalog", str(out), "--has-datasheet", "--json"]) == 0
    assert [e["mpn"] for e in json.loads(capsys.readouterr().out)] == ["valid"]


@pytest.mark.parametrize(
    "suffix,volts", [("3V3", 3.3), ("3_3", 3.3), ("33", 3.3), ("5", 5), ("05", 5), ("1V8", 1.8)]
)
def test_regulator_requires_declared_target(suffix, volts):
    assert spice._fixture("LDO" + suffix, "X", 3, "ldo_reg", "") is None
    _, _, accept = spice._fixture(
        "LDO" + suffix, "X", 3, "ldo_reg", "", expected_voltage_v=volts, vin_v=volts + 3
    )
    assert accept({"vout_v": volts, "vout_high_v": volts})
    assert not accept({"vout_v": volts, "vout_high_v": volts + 0.5})
    assert spice._fixture("ADJ", "X", 3, "ldo_reg", "") is None


@live_spice
def test_live_regulator_target_and_pmos(tmp_path):
    p = tmp_path / "fixture.lib"
    p.write_text(".subckt LDO3V3 in gnd out\nVout out gnd 3.3\n.ends\n")
    held = qualify_spice(p, category="ldo_reg", expected_voltage_v=None)
    assert held.qualification_status == "syntax_only_held" and held.verdict == Verdict.INCONCLUSIVE
    assert qualify_spice(p, category="ldo_reg", expected_voltage_v=3.3, vin_v=8).verdict == Verdict.VERIFIED
    assert qualify_spice(p, category="ldo_reg", expected_voltage_v=5, vin_v=8).verdict == Verdict.FAILED
    p.write_text(".subckt dut d g s\nM1 d g s s p W=1m L=1u\n.model p PMOS(VTO=-1 KP=1m)\n.ends\n")
    result = qualify_spice(p)
    assert result.verdict == Verdict.VERIFIED
    assert result.behavioral_measurements["on_v"] < 0
    mixed = p.read_text() + ".model n NMOS\n"
    deck, _, _ = spice._fixture("dut", "X", 3, "mosfet", mixed)
    # An unused global model cannot override the selected wrapper.
    assert "Vg g 0 -10" in deck


@pytest.mark.parametrize("text,value", [("50OHM", 50), ("50ohms", 50), ("3.3volts", 3.3), ("1.1pF", 1.1e-12)])
def test_ibis_units(text, value):
    assert ibis._number(text) == pytest.approx(value, rel=1e-10, abs=0)


@pytest.mark.parametrize(
    "supply", ["[Voltage Range]\n3.3volts NA NA", "[Pullup Reference]\n3.3V", "[Pullup Reference] 3.3"]
)
def test_ibis_headers_version_and_inverted_clamp(tmp_path, monkeypatch, supply):
    p = tmp_path / "rx.ibs"
    base = f"""[IBIS Ver]
4.2
[Component] part
[Pin] signal_name model_name
1 in RX
[Model] RX
Model_type Input
C_comp 1pF
{supply}
[POWER Clamp]
-1 0.02
0 0
1 0
[End]"""
    monkeypatch.setattr(ibis, "find_ibischk", lambda: "ibischk7")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, b"IBISCHK7 V7.3.0\nErrors: 0\nWarnings: 1\nFile Passed\n"
        ),
    )
    p.write_text(base)
    (e,) = ibis.qualify_ibis(p)
    assert e.verdict == Verdict.VERIFIED and e.ibis_version == "4.2" and e.vcc_v == 3.3
    assert e.ibischk_version == "IBISCHK7 V7.3.0"
    p.write_text(base.replace("-1 0.02", "-1 -0.02"))
    (wrong,) = ibis.qualify_ibis(p)
    assert wrong.verdict == Verdict.FAILED and not wrong.power_clamp_vcc_minus_vpin_verified


def test_ibis_ramp_and_waveform_verdicts(tmp_path, monkeypatch):
    p = tmp_path / "driver.ibs"
    base = """[IBIS Ver] 5.1
[Component] part
[Pin] signal_name model_name
1 out TX
[Model] TX
Model_type Output
C_comp 1pF
[Voltage Range] 3V
[Pulldown]
-1 -.02
4 .08
[Pullup]
-1 .02
4 -.08
[Ramp]
dV/dt_r = 1/1n NA NA
dV/dt_f=1/2n
[Rising Waveform]
R_fixture = 50OHM
V_fixture = 0volts
0 0
1n 1.5
[Falling Waveform]
R_fixture = 50ohms
V_fixture = 0V
0 1.5
1n 0
[End]"""
    monkeypatch.setattr(
        ibis,
        "_check",
        lambda *a: dict(
            ibischk_executed=True, ibischk_version="IBISCHK7 V7.1", ibischk_errors=0, ibischk_warnings=0
        ),
    )
    for text, expected in (
        (base, Verdict.VERIFIED),
        (base.replace("1/1n", "NA"), Verdict.INCONCLUSIVE),
        (base.replace("1n 1.5", "1n 2.9"), Verdict.FAILED),
        (base.replace("0 1.5", "0 2.9"), Verdict.FAILED),
    ):
        p.write_text(text)
        (e,) = ibis.qualify_ibis(p)
        assert e.verdict == expected


def test_one_three_port_manifest_and_rebuild(tmp_path):
    root = tmp_path / "raw_models/touchstone_murata_24"
    root.mkdir(parents=True)
    one = root / "single.s1p"
    one.write_text("# MHz S RI R 50\n1 0.1 0\n")
    three = root / "triple.s3p"
    three.write_text("# MHz S RI R 50\n1 0 0 0 0 0 0\n 0 0 0 0 0 0\n 0 0 0 0 0 0\n")
    item = dict(
        relpath=one.relative_to(tmp_path).as_posix(),
        source_origin="example vendor",
        source_kind="official_oem",
        rights_tag="oem_terms_restricted",
        sha256=hashlib.sha256(one.read_bytes()).hexdigest(),
    )
    (tmp_path / "manifest.json").write_text(json.dumps({"entries": [item]}))
    out = tmp_path / "out"
    build_verified_parts_library(tmp_path, out_dir=out)
    s = get_part_bundle(out, "single").touchstones[0]
    assert s.port_count == 1
    source = s.touchstone_provenance
    assert (source.source_kind, source.rights_tag, source.source_name) == (
        "official_oem",
        "oem_terms_restricted",
        "example vendor",
    )
    assert get_part_bundle(out, "triple").touchstones[0].port_count == 3
    three.unlink()
    keep = out / "bundles/keep.txt"
    keep.write_text("unrelated")
    new = build_verified_parts_library(tmp_path, out_dir=out)
    assert list((out / "bundles").glob("*.json")) == [out / new.entries[0].bundle_relpath]
    assert keep.read_text() == "unrelated"
    one.write_text(one.read_text() + "! changed\n")
    with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
        build_verified_parts_library(tmp_path, out_dir=out)
    assert load_catalog(out) == new


@pytest.mark.parametrize("stage", ["write", "replace"])
def test_write_cleanup_on_error(tmp_path, monkeypatch, stage):
    target = tmp_path / "out.json"
    target.write_bytes(b"old")

    def fail(*args):
        raise OSError("forced failure")

    if stage == "replace":
        monkeypatch.setattr(Path, "replace", fail)
    else:
        original = pipeline.NamedTemporaryFile

        def broken(**kwargs):
            f = original(**kwargs)
            f.write = fail
            return f

        monkeypatch.setattr(pipeline, "NamedTemporaryFile", broken)
    with pytest.raises(OSError, match="forced failure"):
        pipeline._write(
            target,
            pipeline.PartCatalogManifest(
                total_parts=0, verified_parts=0, failed_parts=0, inconclusive_parts=0
            ),
        )
    assert list(tmp_path.iterdir()) == [target] and target.read_bytes() == b"old"


@pytest.mark.parametrize("checker", [False, True])
@pytest.mark.parametrize(
    "label,rows,expected",
    [
        ("POWER", "-1 151n\n-0.5 153.4n\n0 44n\n1 0", Verdict.INCONCLUSIVE),
        ("POWER", "-1 0\n0 0\n1 20m", Verdict.FAILED),
        ("POWER", "-1 10u\n0 0\n1 1.01m", Verdict.FAILED),
        ("POWER", "-1 0\n0 0\n1 1m", Verdict.INCONCLUSIVE),
        ("POWER", "-1 -10u\n0 0\n1 0", Verdict.INCONCLUSIVE),
        ("POWER", "-1 -11u\n0 0\n1 0", Verdict.FAILED),
        ("GND", "-1 11u\n0 0\n1 0", Verdict.FAILED),
        ("GND", "-1 10u\n0 0\n1 0", Verdict.INCONCLUSIVE),
        ("POWER", "-1 20m\n0 0\n1 0", Verdict.VERIFIED),
        ("GND", "-1 -20m\n0 0\n1 0", Verdict.VERIFIED),
    ],
)
def test_clamp_thresholds_and_checker_availability(tmp_path, monkeypatch, checker, label, rows, expected):
    path = tmp_path / "clamp.ibs"
    path.write_text(f"""[IBIS Ver] 4.2
[Component] Part
[Pin] signal_name model_name
1 in RX
[Model] RX
Model_type=Input
C_comp=1pF
[Voltage Range] 3.3
[{label} Clamp]
{rows}
[End]""")
    if checker:
        monkeypatch.setattr(
            ibis,
            "_check",
            lambda *_: dict(
                ibischk_executed=True, ibischk_version="IBISCHK7 V7.2.1", ibischk_errors=0, ibischk_warnings=0
            ),
        )
    else:
        monkeypatch.setattr(ibis, "find_ibischk", lambda: None)
        if expected == Verdict.VERIFIED:
            expected = Verdict.INCONCLUSIVE
    (endpoint,) = ibis.qualify_ibis(path)
    assert endpoint.direction == "input" and endpoint.c_comp_f == 1e-12
    assert endpoint.ibischk_executed == checker and endpoint.verdict == expected
    if expected == Verdict.FAILED:
        assert not endpoint.vi_vt_consistency_passed


def test_spice_crlf_continuation_and_profile(tmp_path):
    path = tmp_path / "windows.cir"
    text = ".subckt LDO12V vin\r\n+ gnd out\r\n.param profile=1 ; system input_file=ignored\r\n.ends\r\n"
    path.write_bytes(text.encode())
    assert spice._entry(text, None) == ("LDO12V", "X", ["vin", "gnd", "out"])
    deck, _, flags = spice._closure(path, path.read_bytes())
    assert not flags and deck == ".subckt LDO12V vin\n+ gnd out\n.param profile=1\n.ends"


@pytest.mark.parametrize("symbol", ["RθJB", "RΘJC(bot)", "R_theta_JB"])
def test_thermal_data_is_not_a_header(symbol):
    page = f"THERMAL METRIC\n{symbol} ABC 34.7\n6 PINS"
    assert b2._columns(page) == {}
    assert b2._columns("DBV\n" + page) == {"DBV": None}


@pytest.mark.parametrize(
    "name,volts",
    [("LDO12V", 12), ("LDO5V", 5), ("LM7805", 5), ("TLV75733", 3.3), ("LDO12", 1.2), ("LDO3.3V", 3.3)],
)
def test_ldo_ignores_lookalike_voltage_codes(name, volts):
    assert spice._fixture(name, "X", 3, "ldo_reg", "") is None
    _, _, accept = spice._fixture(name, "X", 3, "ldo_reg", "", expected_voltage_v=volts, vin_v=volts + 3)
    assert accept({"vout_v": volts, "vout_high_v": volts})
    assert not accept({"vout_v": volts / 10, "vout_high_v": volts / 10})


def test_stale_cleanup_preserves_case_variant(tmp_path):
    root = tmp_path / "raw_models/touchstone_murata_24"
    root.mkdir(parents=True)
    (root / "Sample.s1p").write_text("# MHz S RI R 50\n1 0.1 0\n")
    out = tmp_path / "out"
    manifest = build_verified_parts_library(tmp_path, out_dir=out)
    # Emulate a directory listing with different capitalization even on Linux.
    listed = tmp_path / "listing"
    listed.mkdir()
    bundle = out / manifest.entries[0].bundle_relpath
    alias = listed / (bundle.stem.swapcase() + ".json")
    alias.write_bytes(bundle.read_bytes())
    stale = listed / "old.json"
    stale.write_text("{}")
    pipeline._prune_stale(listed, manifest.entries)
    assert alias.read_bytes() == bundle.read_bytes() and not stale.exists()


@pytest.mark.parametrize(
    "name,pins",
    [
        ("TL431", "a b c"),
        ("LM7805", "a b c"),
        ("SMAJ5A", "a b"),
        ("LDO12V", "a b c"),
        ("arbitrary", "a b c"),
    ],
)
def test_subcircuit_names_cannot_select_a_fixture(tmp_path, name, pins):
    p = tmp_path / "test.lib"
    p.write_text(
        f".subckt {name} {pins}\nR1 a b 1k\n.ends\n.subckt other d g s\nM1 d g s s nch\n.model nch NMOS\n.ends\n"
    )
    result = qualify_spice(p, category="")
    assert result.security_scan_passed and result.behavioral_fixture == "unknown"
    assert result.qualification_status == "syntax_only_held" and result.verdict == Verdict.INCONCLUSIVE
    assert not result.behavioral_measurements


_BUFFER = ".subckt TL072 plus minus p n out\nEamp out 0 plus minus 1e5\n.ends\n"


@live_spice
@pytest.mark.parametrize(
    "kwargs,vpos,vneg", [({"supply_rails_v": (5, 0)}, 5, 0), ({"supply_rails_v": (15.0, -15.0)}, 15, -15)]
)
def test_buffer_rails_in_executed_deck(tmp_path, monkeypatch, kwargs, vpos, vneg):
    monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path))
    p = tmp_path / "buffer.lib"
    p.write_text(_BUFFER)
    result = qualify_spice(p, category="opamp", **kwargs)
    deck = (tmp_path / result.model_provenance.sha256 / "bench.cir").read_text()
    assert f"Vp p 0 {vpos}\nVn n 0 {vneg}\n" in deck
    assert result.verdict == Verdict.VERIFIED


@live_spice
def test_index_requires_and_forwards_fixture_metadata(tmp_path, monkeypatch):
    root = tmp_path / "raw_models" / "new" / "arbitrary"
    root.mkdir(parents=True)
    monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path / "audit"))
    (root / "one.lib").write_text(_BUFFER)
    (root / "two.cir").write_text(".subckt LM7805 in gnd out\nVout out gnd 3.3\n.ends\n")
    (root / "three.lib").write_text(".subckt smf30a a b\nR1 a b 1k\n.ends\n")
    rows = [
        {"filename": "one.lib", "bench_kind": "opamp_sub5_buffer"},
        {"filename": "two.cir", "category": "ldo_reg", "manufacturer": "Independent"},
        {"filename": "three.lib", "entry_symbol": "smf30a", "bench_kind": "sub2_op"},
    ]
    index = root / "spice_source_index.json"
    index.write_text(json.dumps(rows))
    out = tmp_path / "out"
    first = build_verified_parts_library(tmp_path, out_dir=out)
    assert first.inconclusive_parts == 3
    assert get_part_bundle(out, "spice_three").category == "unknown"
    assert not list((tmp_path / "audit").rglob("bench.cir"))
    rows[0]["supply_rails_v"] = [12.0, -9.0]
    rows[1]["expected_voltage_v"] = 3.3
    rows[1]["vin_v"] = 8
    index.write_text(json.dumps(rows))
    second = build_verified_parts_library(tmp_path, out_dir=out)
    assert second.verified_parts == 2 and second.inconclusive_parts == 1
    buffer = get_part_bundle(out, "spice_one")
    assert (
        buffer.manufacturer == "unknown" and get_part_bundle(out, "spice_two").manufacturer == "Independent"
    )
    src = buffer.spice_models[0].model_provenance
    assert src.source_path == "raw_models/new/arbitrary/one.lib"
    assert "Vp p 0 12\nVn n 0 -9\n" in (tmp_path / "audit" / src.sha256 / "bench.cir").read_text()


def test_tvs_symmetry_is_explicit():
    values = {"reverse_v": -12, "knee_v": -11, "positive_v": 12}
    for name in ("deviceCA", "device"):
        _, _, check = spice._fixture(name, "X", 2, "zener_tvs", "")
        assert not check(values.copy())
        _, _, check = spice._fixture(name, "X", 2, "zener_tvs", "", bidirectional=True)
        observed = values.copy()
        assert check(observed)
        assert observed["pos_breakdown_v"] == 12 and observed["neg_breakdown_v"] == -12
        assert observed["bidirectional"] == 1.0 and "vf_v" not in observed
        assert not check({**values, "positive_v": 0.7})
        assert not check({**values, "positive_v": 6})


def test_conflicting_vision_pin_counts_are_held(tmp_path):
    path = tmp_path / "device.pdf"
    path.write_bytes(b"fixture")
    text = b"Package outline\fBody height: 1 mm\f\f\f\f\f\f"
    sheet = b2._legacy_text_fixture(
        path, text, vision_extractor=lambda _, n, p: {"package_name": "Custom", "pin_count": n + 5}
    )
    assert sheet.pages_routed == [1, 2] and sheet.verdict == Verdict.INCONCLUSIVE
    assert not sheet.packages and "Custom: conflicting pin count" in sheet.hazards


def test_channel_polarity_comes_from_model_parameters():
    deck, _, _ = spice._fixture("pchan", "VDMOS", 0, "mosfet", ".model pchan VDMOS")
    assert "Vg g 0 10" in deck
    deck, _, _ = spice._fixture("device", "VDMOS", 0, "mosfet", ".model device VDMOS(\n+ pchan)")
    assert "Vg g 0 -10" in deck


def test_no_corpus_literals_in_library():
    forbidden = re.compile(
        r"SIM card connector|1\s+6\s+Vcc|The module has|module provides|smf30a|TL431|LM7805|78L05|SMAJ|SMBJ|SMCJ|MMSZ",
        re.I,
    )
    for path in Path(pipeline.__file__).parent.rglob("*.py"):
        assert not forbidden.search(path.read_text()), path


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("category", [None, False, 0, [], "unknown", " "]),
        ("bidirectional", [None, 0, 1, "true"]),
        ("require_explicit_rails", [None, 0, 1, "false"]),
        ("expected_voltage_v", [True, "3.3", 0, -1, float("inf"), float("nan")]),
        (
            "supply_rails_v",
            [
                "50",
                {},
                (),
                (1,),
                [5, 0, -5],
                (True, 0),
                (5, False),
                ("5", 0),
                (0, 0),
                (0, 5),
                (float("inf"), 0),
                (5, float("-inf")),
                (5, float("nan")),
            ],
        ),
    ],
)
def test_invalid_spice_inputs_before_io_and_in_index(tmp_path, field, invalid):
    root = tmp_path / "raw_models"
    root.mkdir()
    for value in invalid:
        args = {"category": "diode", field: value}
        with pytest.raises(ValueError, match=field):
            qualify_spice(tmp_path / "missing.lib", **args)
        if field == "require_explicit_rails" or value is None:
            continue
        (root / "device.lib").write_text(".model device D\n")
        (root / "spice_source_index.json").write_text(
            json.dumps([dict(filename="device.lib", bench_kind="diode_model_op", **args)])
        )
        with pytest.raises(ValueError, match=field):
            build_verified_parts_library(tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"vision_extractor": False},
        {"vision_extractor": "vision"},
        {"package_name": 0},
        {"package_name": ""},
        {"package_name": " \t"},
        *[{"package_name": "QFN", "pin_count": v} for v in (False, True, 0, -5, 5.0, "5")],
        {"pin_count": 8},
    ],
)
def test_invalid_datasheet_arguments_before_io(tmp_path, kwargs):
    with pytest.raises(ValueError, match="vision_extractor|package_name|pin_count"):
        extract_datasheet(tmp_path / "missing.pdf", **kwargs)


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {"package_name": False},
        {"package_name": " "},
        {"pin_count": True},
        {"pin_count": -5},
        {"pin_count": 0},
        {"pin_count": 4.0},
    ],
)
def test_invalid_vision_output(tmp_path, known, response):
    p = tmp_path / "input.pdf"
    p.write_bytes(b"fixture")
    args = dict(package_name="QFN", pin_count=8) if known else {}
    with pytest.raises(ValueError, match="mapping|package_name|pin_count"):
        b2._legacy_text_fixture(p, b"Body height: 1 mm", vision_extractor=lambda *_: response, **args)


def test_vdmos_pchan_scoped_to_selected_model_and_wrapper():
    text = (
        ".model nch VDMOS\n.model pch VDMOS(\n+ pchan)\n"
        ".subckt one d g s\nM1 d g s\n+ nch\n.ends\n"
        ".subckt two d g s\nM2 d g s pch\n.ends\n"
        ".subckt other d g s\n.model nch VDMOS(pchan)\nM3 d g s nch\n.ends\n"
    ).replace("\n", "\r\n")
    for name, kind, sign in [
        ("nch", "VDMOS", 1),
        ("pch", "VDMOS", -1),
        ("one", "X", 1),
        ("two", "X", -1),
        ("other", "X", -1),
    ]:
        deck, _, _ = spice._fixture(name, kind, 3, "mosfet", text)
        assert f"Vg g 0 {10 * sign}\n" in deck


def test_so_lead_count_has_one_spelling():
    assert b2._packages(["8-pin SO-8"]) == {"SO-8": 8}


@pytest.mark.parametrize(
    "row",
    [
        {"filename": "a.pdf", "package_name": ""},
        {"filename": "a.pdf", "package_name": False},
        {"filename": "a.pdf", "package_name": 0},
        {"filename": "a.pdf", "package": False},
        {"filename": "a.pdf", "package_name": "QFN", "pin_count": False},
        {"filename": "a.pdf", "pin_count": 8},
    ],
)
def test_invalid_datasheet_index_metadata_fails_loud(tmp_path, row):
    root = tmp_path / "raw_models"
    root.mkdir()
    (root / "a.pdf").write_bytes(b"fixture")
    (root / "datasheet_source_index.json").write_text(json.dumps([row]))
    with pytest.raises(ValueError, match="package_name|pin_count"):
        build_verified_parts_library(tmp_path)


@live_spice
def test_metadata_drives_behavioral_checks_and_bad_controls(tmp_path, monkeypatch):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path / "receipts"))
    (raw / "gain.lib").write_text(_BUFFER)
    (raw / "reg.lib").write_text(".subckt reg in g out\nV1 out g 3.3\n.ends\n")
    (raw / "mos.lib").write_text(".model sw PMOS(VTO=-1 KP=1)\n")
    (raw / "clamp.lib").write_text(".model clamp D(BV=110 IBV=1m)\n")
    (raw / "ref.lib").write_text(".subckt ref k a r\nVb b a 2.5\nG1 k a r b 1\n.ends\n")
    metadata = {
        "spice_gain": dict(category="opamp", supply_rails_v=[5, 0]),
        "raw_models/reg.lib": dict(category="ldo_reg", expected_voltage_v=3.3, vin_v=6),
        "spice_mos": dict(category="mosfet", mosfet_channel="pmos"),
        "clamp.lib": dict(category="zener_tvs", breakdown_sweep_v=150),
        "spice_ref": dict(category="shunt_ref", expected_voltage_v=2.5),
    }
    (raw / "parts_metadata.json").write_text(json.dumps(metadata))
    out = tmp_path / "out"
    assert build_verified_parts_library(tmp_path, out_dir=out).verified_parts == 5

    def readings(name):
        s = get_part_bundle(out, "spice_" + name).spice_models[0]
        assert s.qualification_status == "pass_behavioral" and s.ngspice_version == "ngspice-44.2"
        return s.behavioral_measurements

    assert readings("gain")["inverting0_v"] == pytest.approx(3.5, abs=0.01)
    assert {"step_v", "recovery_v"} <= readings("reg").keys()
    assert readings("mos")["threshold_v"] < 0 and readings("mos")["gate_v"] < 0
    assert readings("clamp")["reverse_v"] < -100
    assert readings("ref")["vout_high_v"] == pytest.approx(5, rel=0.01)
    # A buffer with no feedback response fails the inverting fixture.
    (raw / "gain.lib").write_text(_BUFFER.replace("plus minus 1e5", "plus 0 1"))
    metadata["spice_mos"]["mosfet_channel"] = "nmos"
    metadata["clamp.lib"]["breakdown_sweep_v"] = 25
    metadata["spice_ref"]["expected_voltage_v"] = 3.3
    del metadata["raw_models/reg.lib"]["vin_v"]
    result = build_verified_parts_library(tmp_path, out_dir=out, parts_metadata=metadata)
    assert (result.failed_parts, result.inconclusive_parts, result.verified_parts) == (4, 1, 0)


@pytest.mark.parametrize(
    "bad",
    [
        {"r_theta_ja_k_per_w": 23},
        {"sha256": "fake"},
        {"mosfet_channel": "p"},
        {"vin_v": True},
        {"supply_rails_v": [0, 0]},
        {"tj_max_k": float("nan")},
        {"breakdown_sweep_v": -1},
        {"expected_pin_count": False},
    ],
)
def test_metadata_rejects_invalid_inputs(tmp_path, bad):
    with pytest.raises(ValueError):
        pipeline.load_parts_metadata(tmp_path, {"part": bad})


def test_manual_ratings_require_package_and_exclude_board_thermal(tmp_path):
    pdf = tmp_path / "thermal.pdf"
    pdf.write_bytes(b"fixture")
    with pytest.raises(ValueError, match="one resolved package"):
        extract_datasheet(pdf, thermal_ratings={"tj_max_k": 400})
    with pytest.raises(ValueError, match="Invalid thermal rating"):
        extract_datasheet(pdf, target_package="QFN", thermal_ratings={"r_theta_ja_k_per_w": 25})
    sheet = extract_datasheet(pdf, target_package="QFN", thermal_ratings={"r_theta_jb_k_per_w": 25})
    (spec,) = sheet.specs
    assert spec.r_theta_jb_k_per_w == 25 and spec.extraction_method == "manual_verified"
    assert spec.pin_count is None and not spec.pages_routed


def test_series_switch_isolation_and_reversed_conduction():
    def evaluate(on, off):
        return ibis._electrical(
            ibis._sections(f"""[Model] pass
Model_type Series_switch
C_comp 0
[Voltage Range] 3
[On]
[Series MOSFET]
Vds = 0.5
0 {on}
3 {on}
[Off]
[R Series] {off}
""")
        )

    failed, data = evaluate(".1", "10M")
    assert not failed and data["vi_vt_consistency_passed"] and data["load_line_r_on_ohm"] == pytest.approx(5)
    for on, off in (("-.1", "10M"), (".1", "1")):
        failed, data = evaluate(on, off)
        assert failed and not data["vi_vt_consistency_passed"]


def test_wrong_spice_version_is_held(tmp_path, monkeypatch):
    p = tmp_path / "device.lib"
    p.write_text(".model test D")
    monkeypatch.setattr(shutil, "which", lambda _: "ngspice")

    def run(argv, **kwargs):
        assert "--version" in argv
        return subprocess.CompletedProcess(argv, 0, b"ngspice-47", b"")

    monkeypatch.setattr(subprocess, "run", run)
    assert qualify_spice(p).verdict == Verdict.INCONCLUSIVE


def test_differential_terminator_and_switch_mapping(tmp_path, monkeypatch):
    path = tmp_path / "switch.ibs"
    text = """[IBIS Ver] 5.1
[Component] example
[Pin] signal_name model_name
1 p termination
2 n termination
[Diff Pin] inv_pin vdiff tdelay_typ
1 2 0.1 0
[Series Switch Groups]
On 1 /
Off 1 /
[Series Pin Mapping] pin_2 model_name function_table_group
1 2 sw 1
[Model] termination
Model_type Terminator
[Voltage Range] 3.3
[Rgnd] 50
[Model] sw
Model_type Series_switch
[Voltage Range] 3.3
[On]
[R Series] 5
[Off]
[R Series] 1M
[End]"""
    monkeypatch.setattr(
        ibis,
        "_check",
        lambda *_: dict(
            ibischk_executed=True, ibischk_version="IBISCHK7 V7.2.1", ibischk_errors=0, ibischk_warnings=1
        ),
    )
    path.write_text(text)
    a, b, s = ibis.qualify_ibis(path)
    assert all(e.verdict == Verdict.VERIFIED for e in (a, b, s))
    assert a.load_line_r_on_ohm is b.load_line_r_on_ohm is None
    assert s.pin_name == "1->2" and s.load_line_r_on_ohm == 5
    path.write_text(text.replace("1 2 sw 1", "1 2 sw 3").replace("1 2 0.1", "1 4 0.1"))
    a, b, s = ibis.qualify_ibis(path)
    assert a.verdict == s.verdict == Verdict.INCONCLUSIVE


def test_metadata_duplicate_or_unknown_key(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    (raw / "parts_metadata.json").write_text('{"item":{},"item":{}}')
    with pytest.raises(ValueError, match="Duplicate metadata"):
        pipeline.load_parts_metadata(tmp_path)
    with pytest.raises(ValueError, match="Unknown metadata"):
        build_verified_parts_library(tmp_path, parts_metadata={"typo": {}})


def test_live_high_voltage_and_pmos_measurements(bundles):
    if not PINNED_SPICE:
        pytest.skip("requires ngspice 44.2")
    devices = {b.mpn: b.spice_models[0] for b in bundles if b.spice_models}
    for name, lower, upper in (("SMBJ33A", 33, 45), ("SMBJ100CA", 100, 140)):
        spec = devices[name]
        assert spec.verdict == Verdict.VERIFIED
        m = spec.behavioral_measurements
        assert lower < -m["knee_v"] <= -m["reverse_v"] < upper
    for name in ("SMBJ100CA", "SMAJ6.5CA", "SMAJ30CA"):
        m = devices[name].behavioral_measurements
        assert m["pos_breakdown_v"] > 3 and m["neg_breakdown_v"] == pytest.approx(
            -m["pos_breakdown_v"], rel=0.02
        )
        assert m["bidirectional"] == 1.0 and "vf_v" not in m
    assert 0.05 < devices["SMBJ33A"].behavioral_measurements["vf_v"] < 1.8
    part = devices["AOD4185"]
    assert part.verdict == Verdict.VERIFIED
    m = part.behavioral_measurements
    assert m["gate_v"] < m["threshold_v"] < 0 and m["on_v"] < 0
    assert abs(m["off_a"]) < 1e-5 and 0 < m["rds_on_ohm"] < 20


@pytest.mark.parametrize("word", ["Thermal", "Maximum"])
def test_known_package_catalog_rejects_prose_targets(tmp_path, word):
    path = tmp_path / "packages.pdf"
    path.write_bytes(b"fixture")
    text = b"Thermal Metric  DYD DBV DRV\n5 PINS 5 PINS 6 PINS\nR_theta_JB 12 15 16\nMaximum height 1 mm"
    control = b2._legacy_text_fixture(path, text, target_package="drv", expected_pin_count=6)
    assert control.verdict == Verdict.VERIFIED and control.packages == {"DRV": 6}
    sheet = b2._legacy_text_fixture(path, text, target_package=word, expected_pin_count=6)
    assert sheet.verdict == Verdict.INCONCLUSIVE
    assert not sheet.specs and word not in sheet.packages
    assert sheet.hazards == ["Target package absent from datasheet packages"]


@live_spice
@pytest.mark.parametrize("ibv_ma, expected", [(5, Verdict.VERIFIED), (1, Verdict.FAILED)])
def test_tvs_200v_sweep_headroom(tmp_path, ibv_ma, expected):
    path = tmp_path / "clamp.lib"
    path.write_text(f".model device D(BV=200 IBV={ibv_ma}m)\n")
    spec = qualify_spice(path, category="zener_tvs", breakdown_sweep_v=200)
    # Both 5 mA crossings must be measured, even when the clamp exceeds the limit.
    clamp = -spec.behavioral_measurements["reverse_v"]
    assert clamp == pytest.approx(200) if ibv_ma == 5 else clamp > 200
    assert spec.verdict == expected


def test_visual_metadata_pins_pdf_and_sidecar_before_publication(tmp_path, monkeypatch):
    root = tmp_path / "raw_models/datasheets_mb4"
    root.mkdir(parents=True)
    pdf = root / "fixture.pdf"
    pdf.write_bytes(b"source bytes")
    package = dict(
        package_name="QFN",
        pin_count=16,
        body_length_nm=4000000,
        body_width_nm=3000000,
        height_nm=850000,
        r_theta_jc_bot_k_per_w=1.5,
        r_theta_jc_top_k_per_w=4.7,
        r_theta_jb_k_per_w=3.1,
        psi_jb_k_per_w=2.3,
        psi_jt_k_per_w=1.2,
        tj_max_k=423.15,
        operating_temp_min_k=233.15,
        operating_temp_max_k=398.15,
        max_voltage_v=12.0,
        max_current_a=2.0,
        rds_on_ohm=0.1,
        page_citations={"mechanical": [8, 4], "thermal": [4, 3]},
    )
    record = dict(
        mpn="Example",
        manufacturer="Example OEM",
        is_part_datasheet=True,
        filename_matches_content=True,
        total_pages=8,
        sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
        packages=[{**package, "r_theta_ja_k_per_w": 999, "verdict": "FAILED"}],
    )
    sidecar = root / "visual_metadata.json"
    metadata = dict(schema_version="visual_datasheet_metadata.v1", records={pdf.name: record})
    sidecar.write_text(json.dumps(metadata))
    manifest = dict(
        schema_version="pcb-data-manifest.v1",
        entries=[
            dict(
                relpath=p.relative_to(tmp_path).as_posix(), sha256=hashlib.sha256(p.read_bytes()).hexdigest()
            )
            for p in (sidecar, pdf)
        ],
    )
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    staging = root.parent / "staging"
    staging.mkdir()
    (staging / "dummy.s2p").write_bytes(b"")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    out = tmp_path / "out"
    before = build_verified_parts_library(tmp_path, out_dir=out)
    assert before.total_parts == before.verified_parts == 1
    bundle = get_part_bundle(out, "Example")
    assert bundle.manufacturer == "Example OEM" and bundle.package_name == "QFN"
    (spec,) = bundle.datasheets
    assert spec.extraction_method == "method_b2_hybrid_vision" and spec.pages_routed == [3, 4, 8]
    assert spec.model_dump(include=set(package)) == package
    assert "r_theta_ja" not in bundle.model_dump_json().lower()
    assert spec.pdf_provenance.sha256 == record["sha256"]
    for path in (out / "catalog_manifest.json", out / before.entries[0].bundle_relpath):
        assert path.stat().st_mode & 0o777 == 0o644

    pdf.write_bytes(b"replacement bytes")
    with pytest.raises(AssumptionViolation, match="H-02.*fixture.pdf"):
        build_verified_parts_library(tmp_path, out_dir=out)
    pdf.write_bytes(b"source bytes")
    record["sha256"] = "0" * 64
    sidecar.write_text(json.dumps(metadata))
    with pytest.raises(AssumptionViolation, match="H-02.*visual_metadata.json"):
        build_verified_parts_library(tmp_path, out_dir=out)
    with pytest.raises(AssumptionViolation, match="H-02.*fixture.pdf"):
        extract_datasheet(pdf)
    assert load_catalog(out) == before and get_part_bundle(out, "Example") == bundle
    record["sha256"] = spec.pdf_provenance.sha256
    package["page_citations"]["thermal"] = [9]
    sidecar.write_text(json.dumps(metadata))
    with pytest.raises(AssumptionViolation, match="H-02.*page citations"):
        extract_datasheet(pdf)


def test_visual_metadata_explicit_overrides_and_thermal_conflict(tmp_path):
    root = tmp_path / "raw_models"
    root.mkdir()
    pdf = root / "fixture.pdf"
    pdf.write_bytes(b"visual source")
    package = dict(
        package_name="QFN",
        pin_count=16,
        page_citations={"thermal": [1]},
        r_theta_jb_k_per_w=None,
        tj_max_k=423.15,
    )
    record = dict(
        mpn="Visual",
        manufacturer="Visual OEM",
        is_part_datasheet=True,
        filename_matches_content=True,
        total_pages=1,
        sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
        packages=[package],
    )
    sidecar = root / "visual_metadata.json"
    metadata = dict(schema_version="visual_datasheet_metadata.v1", records={pdf.name: record})
    sidecar.write_text(json.dumps(metadata))
    out = tmp_path / "out"

    def build(**overrides):
        build_verified_parts_library(
            tmp_path, out_dir=out, parts_metadata={"raw_models/fixture.pdf": overrides}
        )
        return get_part_bundle(out, "datasheet_fixture")

    bundle = build(mpn="Ordered", manufacturer="Order OEM", r_theta_jb_k_per_w=3.1, tj_max_k=423.15)
    assert (bundle.mpn, bundle.manufacturer) == ("Ordered", "Order OEM")
    (spec,) = bundle.datasheets
    assert (spec.r_theta_jb_k_per_w, spec.tj_max_k) == (3.1, 423.15)
    assert spec.extraction_method == "manual_verified"
    assert build(mpn="Ordered").manufacturer == "Visual OEM"
    assert build(manufacturer="Order OEM").mpn == "Visual"
    with pytest.raises(AssumptionViolation, match="H-02.*tj_max_k"):
        build(tj_max_k=398.15)

    record["packages"].append({**package, "package_name": "SOIC", "tj_max_k": 398.15})
    sidecar.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="one resolved package"):
        build(tj_max_k=423.15)
    (target,) = build(target_package="QFN", tj_max_k=423.15).datasheets
    assert target.package_name == "QFN" and target.extraction_method == "method_b2_hybrid_vision"

    record.update(is_part_datasheet=False, component_type="Application note")
    sidecar.write_text(json.dumps(metadata))
    assert extract_datasheet(pdf).hazards == ["Application note"]
    with pytest.raises(ValueError, match="one resolved package"):
        build(tj_max_k=423.15)
    del record["component_type"]
    sidecar.write_text(json.dumps(metadata))
    assert extract_datasheet(pdf).hazards == ["Not a standalone part datasheet"]


def test_visual_unlisted_pdf_retired_text_router(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(b"unindexed")
    (tmp_path / "visual_metadata.json").write_text(
        json.dumps({"schema_version": "visual_datasheet_metadata.v1", "records": {}})
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected reader"))
    result = extract_datasheet(path)
    (spec,) = result.specs
    assert spec.extraction_method == "method_b2_hybrid_vision" and spec.pin_count is None
    assert result.verdict == spec.verdict == Verdict.INCONCLUSIVE
    assert "visual_metadata_missing: run scripts/luna_pdf_reader.py (pdftotext retired)" in result.hazards


def test_ibis_component_selection_and_passive_controls(tmp_path, monkeypatch):
    path = tmp_path / "family.ibs"
    text = """[IBIS Ver] 5.1
[Component] ABC1X15_DGS
[Pin] signal_name model_name
1 analog pass
2 data rx
[Component] ABC1X14_DGS
[Pin] signal_name model_name
3 unrelated sibling_only
[Component] ABC1X15_RUG
[Pin] signal_name model_name
4 unrelated sibling_only
[Model] pass
Model_type Terminator
[Voltage Range] 3.3
[Model] rx
Model_type Input
C_comp 2p
[Voltage Range] 3.3
[GND Clamp]
-1 -1m
0 0
[End]"""
    check = dict(
        ibischk_executed=True, ibischk_version="IBISCHK7 V7.2.1", ibischk_errors=0, ibischk_warnings=1
    )
    monkeypatch.setattr(ibis, "_check", lambda *_: check)
    path.write_text(text)
    with pytest.raises(ValueError, match="one IBIS component"):
        ibis.qualify_ibis(path, mpn="ABC1113DGSR")
    with pytest.raises(ValueError, match="one IBIS component"):
        ibis.qualify_ibis(path)
    passive, active = ibis.qualify_ibis(path, mpn="ABC1115", package_name="DGS")
    assert passive.component_name == active.component_name == "ABC1X15_DGS"
    assert passive.verdict == active.verdict == Verdict.VERIFIED
    assert not passive.vi_vt_consistency_passed and active.vi_vt_consistency_passed
    path.write_text(text.replace("C_comp 2p", "C_comp 0"))
    assert all(e.verdict == Verdict.INCONCLUSIVE for e in ibis.qualify_ibis(path, mpn="ABC1115DGSR"))
    path.write_text(text.replace("2 data rx", ""))
    assert ibis.qualify_ibis(path, mpn="ABC1115DGSR")[0].verdict == Verdict.INCONCLUSIVE
    for declaration, expected in [
        ("[Rgnd] -5", Verdict.FAILED),
        ("C_comp -2p", Verdict.FAILED),
        ("C_comp -2p\n[Rgnd] 50", Verdict.FAILED),
        ("[GND Clamp]\n-1 NA\n0 0", Verdict.INCONCLUSIVE),
        ("[GND Clamp]\n-1 -1m", Verdict.INCONCLUSIVE),
        ("[Rgnd] NA", Verdict.INCONCLUSIVE),
        ("[Rpower] NA\n[Rgnd] 50", Verdict.INCONCLUSIVE),
        ("[Rac] NA", Verdict.INCONCLUSIVE),
        ("C_comp 0", Verdict.VERIFIED),
    ]:
        path.write_text(text.replace("Model_type Terminator", f"Model_type Terminator\n{declaration}"))
        passive, active = ibis.qualify_ibis(path, mpn="ABC1115DGSR")
        assert active.verdict == Verdict.VERIFIED
        assert passive.verdict == expected, declaration
    path.write_text(text)
    check["ibischk_errors"] = 1
    assert all(e.verdict == Verdict.FAILED for e in ibis.qualify_ibis(path, mpn="ABC1115DGSR"))


def test_ordering_identity_and_murata_fixture(bundles, tmp_path):
    parts = {b.mpn: b for b in bundles if b.spice_models}
    for mpn, package in {
        "AO3400A": "SOT-23",
        "TL431BQDBZTG4": "SOT-23",
        "1N4007": "DO-41",
        "LM358": "SOP-8",
        "78L05": "SOT-89",
        "IRFP250": "TO-247AC",
        "OPA2320AQDGKRQ1": "VSSOP-8",
        "SMBJ100CA": "SMB",
    }.items():
        assert parts[mpn].package_name == package
    assert parts["AO3400A"].spice_models[0].subckt_name == "AO3400"
    manifest = json.loads(MANIFEST.read_bytes()) if MANIFEST.exists() else {}
    registered = {item["relpath"] for item in manifest.get("entries", [])}
    if any(
        manifest.get("schema_version") != "pcb-data-manifest.v1"
        or p.relative_to(DATA).as_posix() in registered
        for p in RAW.glob("ulgp_components_*/ulgp_sqlite_export.json")
    ):
        assert parts["TL431BQDBZTG4"].manufacturer == "TI"
        assert parts["AO3400A"].manufacturer == "HUASHUO"
        assert parts["SS26-E3/52T"].package_name == "SMB (DO-214AA)"
    else:
        assert not any(
            note.startswith("Ordering identity from ") for part in parts.values() for note in part.notes
        )
    choke = parts["DLW21SN900SQ2L"]
    assert choke.manufacturer == "Murata" and choke.category == "cm_choke"
    (model,) = choke.spice_models
    assert model.subckt_name == "DLW21SN900SQ2_spice" and model.model_provenance.source_kind == "official_oem"
    assert model.model_provenance.source_path.endswith("DLW21SN900SQ2_murata_official.mod")
    if PINNED_SPICE:
        assert choke.overall_verdict == model.verdict == Verdict.VERIFIED
        assert not choke.touchstones
        # The live parts_metadata.json supplies limits. Isolate the pair to test both cases.
        source = Path(model.model_provenance.source_path)
        network = source.with_name("DLW21SN900SQ2.s4p")
        paths = {source, network}
        (tmp_path / source.parent).mkdir(parents=True)
        for path in paths:
            shutil.copyfile(DATA / path, tmp_path / path)
        index = source.with_name("touchstone_source_index.json")
        rows = json.loads((DATA / index).read_bytes())
        (tmp_path / index).write_text(json.dumps([row for row in rows if row["filename"] == network.name]))
        entries = [e for e in manifest["entries"] if Path(e["relpath"]) in paths]
        (tmp_path / "manifest.json").write_text(json.dumps(dict(entries=entries)))
        build_verified_parts_library(tmp_path)
        held = get_part_bundle(tmp_path / "parts_library", choke.mpn)
        assert held.overall_verdict == held.spice_models[0].verdict == Verdict.INCONCLUSIVE
        assert not held.touchstones
        result = build_verified_parts_library(
            tmp_path,
            parts_metadata={
                source.as_posix(): dict(expected_z_cm_ohm=90, max_r_dc_ohm=0.35, test_freq_hz=1e8)
            },
        )
        assert result.total_parts == result.verified_parts == 1
        active = get_part_bundle(tmp_path / "parts_library", choke.mpn)
        assert active.part_id == choke.part_id and not active.touchstones
        assert active.provenance_tier == ProvenanceTier.VENDOR_VERIFIED
        (model,) = active.spice_models
        assert model.model_provenance == choke.spice_models[0].model_provenance
        assert model.verdict == Verdict.VERIFIED
        assert model.ngspice_version == "ngspice-44.2"
        m = model.behavioral_measurements
        assert m["r_dc_ohm"] == pytest.approx(0.231, abs=0.005)
        assert m["r_dc_2_ohm"] == pytest.approx(0.231, abs=0.005)
        assert m["z_cm_100mhz_ohm"] == pytest.approx(95.8, abs=1)
    else:
        assert model.verdict == Verdict.INCONCLUSIVE


def test_choke_qualification_bounds():
    _, _, check = spice._fixture("choke", "X", 5, "cm_choke", "", expected_z_cm_ohm=90, max_r_dc_ohm=0.35)
    good = dict(r_dc_ohm=0.35, r_dc_2_ohm=0.35, z_cm_100mhz_ohm=90.0, z_dm_100mhz_ohm=18, isolation_a=0)
    assert check(good)
    for key, value in (
        ("isolation_a", 1.01e-7),
        ("z_dm_100mhz_ohm", 18.001),
        ("r_dc_ohm", 0.351),
        ("r_dc_2_ohm", 0.351),
        ("z_cm_100mhz_ohm", 62.99),
        ("z_cm_100mhz_ohm", 117.01),
    ):
        assert not check({**good, key: value})


def test_ordering_metadata_is_bound_to_model_bytes(tmp_path, monkeypatch):
    root = tmp_path / "raw_models"
    root.mkdir()
    model = root / "switch.lib"
    model.write_text(".model AO3400 NMOS\n")
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    part_id = "libv2_mosfet_ao3400a_sot_23"
    index = root / "spice_source_index.json"
    row = dict(filename=model.name, part_id=part_id, entry_symbol="AO3400", closure_sha256=digest)
    index.write_text(json.dumps([row]))
    export = root / "ulgp_components_example/ulgp_sqlite_export.json"
    export.parent.mkdir()
    order = dict(part_id=part_id, spice_closure_sha256="0" * 64, mpn="Other", manufacturer="Other OEM")
    export.write_text(json.dumps({"parts": [order]}))
    monkeypatch.setattr(shutil, "which", lambda _: None)

    def entry():
        return build_verified_parts_library(tmp_path).entries[0]

    fallback = entry()
    assert (fallback.mpn, fallback.package_name, fallback.manufacturer) == ("AO3400A", "SOT-23", "unknown")
    order.update(spice_closure_sha256=digest, mpn="Exact-Order", manufacturer="Example OEM", package="SOP8")
    export.write_text(json.dumps({"parts": [order]}))
    exact = entry()
    assert (exact.mpn, exact.package_name, exact.manufacturer) == ("Exact-Order", "SOP-8", "Example OEM")

    manifest = dict(
        schema_version="pcb-data-manifest.v1",
        entries=[dict(relpath="raw_models/switch.lib", sha256=digest)],
    )
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert entry() == fallback
    catalog = tmp_path / "parts_library/catalog_manifest.json"
    with_export = catalog.read_bytes()
    export.unlink()
    assert entry() == fallback
    assert catalog.read_bytes() == with_export
    export.write_text(json.dumps({"parts": [order]}))
    manifest["entries"].append(
        dict(
            relpath=export.relative_to(tmp_path).as_posix(),
            sha256=hashlib.sha256(export.read_bytes()).hexdigest(),
        )
    )
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert entry() == exact

    row.update(mpn="Indexed", manufacturer="Indexed OEM", package="SOT-89")
    index.write_text(json.dumps([row]))
    indexed = entry()
    assert (indexed.mpn, indexed.package_name, indexed.manufacturer) == ("Indexed", "SOT-89", "Indexed OEM")


def _pins(*roles):
    return [dict(pin_number=str(n), pin_name=name, role=name.lower()) for n, name in enumerate(roles, 1)]


def _visual_v2(pdf, packages):
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    record = dict(
        mpn="Part1",
        manufacturer="Maker",
        filename_matches_content=True,
        is_part_datasheet=True,
        total_pages=100,
        document_kind="hardware_design_guide",
        engineering_notes=["Bond the exposed pad.", "RθJA = 80"],
        packages=packages,
    )
    pdf.with_name("visual_metadata.json").write_text(
        json.dumps(
            dict(schema_version="visual_datasheet_metadata_sha256.v2", records_by_sha256={sha: record})
        )
    )
    return sha


def test_visual_v2_content_key_and_unknown_count(tmp_path):
    p = tmp_path / "device.pdf"
    p.write_bytes(b"fixture")
    sha = _visual_v2(
        p,
        [
            dict(
                package_name="SOT23",
                pin_count=None,
                pinout=_pins("Gate", "Source", "Drain"),
                page_citations={"pinout": [45]},
                r_theta_ja_k_per_w=90,
            ),
            dict(package_name="X", dielectric_class="C0G", pin_count=None, page_citations={"data": [4]}),
        ],
    )
    renamed = p.rename(tmp_path / "other.pdf")
    s, unknown = extract_datasheet(renamed).specs
    assert s.pdf_provenance.sha256 == sha and s.document_kind == "hardware_design_guide"
    assert s.engineering_notes == ["Bond the exposed pad."] and s.pin_count == 3
    assert s.pinout[0].role == "gate" and s.pages_routed == [45]
    assert unknown.pin_count is None and unknown.dielectric_class == "C0G_NP0"
    assert "r_theta_ja" not in s.model_dump_json()
    sidecar = tmp_path / "visual_metadata.json"
    obj = json.loads(sidecar.read_bytes())
    obj["records_by_sha256"][sha]["sha256"] = "0" * 64
    sidecar.write_text(json.dumps(obj))
    with pytest.raises(AssumptionViolation, match="SHA-256 mismatch"):
        extract_datasheet(renamed)
    renamed.write_bytes(b"other")
    assert extract_datasheet(renamed).verdict == Verdict.INCONCLUSIVE


def test_max232_dual_ron_and_package(bundles):
    routes = [
        e
        for b in bundles
        for e in b.ibis_endpoints
        if e.model_name == "ROUT" and e.component_name == "MAX232"
    ]
    assert len(routes) == 2
    for e in routes:
        assert e.pulldown_r_on_ohm == e.load_line_r_on_ohm == pytest.approx(87, abs=0.1)
        assert e.pullup_r_on_ohm == pytest.approx(689, abs=0.3)
        assert (e.r_pkg_ohm, e.l_pkg_h, e.c_pkg_f) == pytest.approx((0.0489, 1.8e-9, 0.319e-12), abs=1e-20)


_DRIVER = """[IBIS Ver] 5.1
[Component] alternate
[Package]
R_pkg 100m NA NA
L_pkg 2nH NA NA
C_pkg 4pF NA NA
[Pin] signal_name model_name R_pin L_pin C_pin
1 out TX 25m NA 1pF
[Model] TX
Model_type Output
C_comp 1pF
[Voltage Range] 3V
[Pulldown]
0 0
3 .06
[Pullup]
0 0
3 -.03
[Ramp]
dV/dt_r 1/1n
dV/dt_f 1/2n
[Rising Waveform]
R_fixture = 50
V_fixture = 0
0 0
1n 0.2
2n 0.8
4n 1
[Falling Waveform]
R_fixture = 50
V_fixture = 0
0 1
5n 0
[End]
"""


def test_binding_and_aliases_across_four_artifacts(tmp_path, monkeypatch):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "package.pdf"
    pdf.write_bytes(b"fixture")
    _visual_v2(
        pdf,
        [
            dict(
                package_name="SOT-23",
                pin_count=3,
                pinout=_pins("Gate", "Source", "Drain"),
                page_citations={"pinout": [3]},
                rds_on_ohm=0.1,
            )
        ],
    )
    (raw / "fet.mod").write_text(".model fet NMOS(VTO=1 KP=1)\n")
    (raw / "driver.ibs").write_text(_DRIVER)
    (raw / "network.s1p").write_text("# MHz S RI R 50\n1 0.1 0\n")
    monkeypatch.setattr(ibis, "find_ibischk", lambda: None)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    identity = dict(mpn="Part1", manufacturer="Maker", package_name="SOT23")
    metadata = {
        "spice_fet": dict(identity, category="mosfet", lcsc_code="C4321", aliases=["old_fet"]),
        "ibis_driver": dict(identity, ibis_component_name="alternate"),
        "touchstone_network": identity,
    }
    catalog = tmp_path / "parts_library"
    manifest = build_verified_parts_library(tmp_path, parts_metadata=metadata)
    (entry,) = manifest.entries
    b = get_part_bundle(catalog, entry.part_id)
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert b.engineering_notes == ["Bond the exposed pad."] and b.package_pin_map == b.datasheets[0].pinout
    assert b.spice_models[0].pin_bindings and not b.spice_models[0].pin_binding_verified
    assert b.touchstones[0].measurement_topology == "one_port"
    (e,) = b.ibis_endpoints
    assert (e.r_pkg_ohm, e.l_pkg_h, e.c_pkg_f) == pytest.approx((0.025, 2e-9, 1e-12), abs=1e-20)
    assert (e.t_rise_s, e.t_fall_s) == pytest.approx((1e-9, 3e-9), abs=1e-16)
    assert (e.pulldown_r_on_ohm, e.pullup_r_on_ohm) == pytest.approx((50, 100))
    for alias in ["datasheet_package", "spice_fet", "ibis_driver", "touchstone_network", "old_fet", "C4321"]:
        assert alias in b.aliases and get_part_bundle(catalog, alias.swapcase()) == b
        assert query_parts(catalog, search=alias) == [entry]
    assert (
        build_verified_parts_library(tmp_path, parts_metadata=dict(reversed(list(metadata.items()))))
        == manifest
    )
    metadata["spice_fet"]["package_name"] = "SOIC8"
    assert build_verified_parts_library(tmp_path, parts_metadata=metadata).total_parts == 2
    with pytest.raises(KeyError):
        get_part_bundle(catalog, "Part1")


@pytest.mark.parametrize(
    "device,roles,order,numbers",
    [
        ("NMOS", ["gate", "source", "drain"], "DGS", ["3", "1", "2"]),
        ("PNP", ["base", "emitter", "collector"], "CBE", ["3", "1", "2"]),
        ("D", ["cathode", "anode"], "AK", ["2", "1"]),
    ],
)
def test_model_physical_pin_binding(tmp_path, monkeypatch, device, roles, order, numbers):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    path = tmp_path / "part.mod"
    path.write_text(f".model part {device}\n")
    pins = _pins(*roles)
    s = qualify_spice(path, package_pin_map=pins)
    assert s.subckt_terminals == list(order) and not s.pin_binding_verified
    assert [b.package_pin_numbers for b in s.pin_bindings] == [[n] for n in numbers]
    assert not qualify_spice(path, package_pin_map=pins, pin_count=8).pin_bindings
    pins[-1]["pin_number"] = "1"
    assert not qualify_spice(path, package_pin_map=pins).pin_bindings


def test_parallel_pads_numeric_terminals_and_units(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    p = tmp_path / "part.lib"
    p.write_text(".SUBCKT fet G D\n+ S PARAMS: rs=0.1\n.ends\n")
    pins = _pins("Source", "Source", "Source", "Gate", "Drain", "Drain", "Drain", "Drain")
    s = qualify_spice(p, package_pin_map=pins, category="mosfet")
    assert s.subckt_terminals == ["G", "D", "S"] and not s.pin_binding_verified
    assert s.pin_bindings[1].package_pin_numbers == ["5", "6", "7", "8"]
    p.write_text(".subckt fet 4 1 2\n.ends\n")
    assert not qualify_spice(p, package_pin_map=pins, category="mosfet").pin_bindings
    numeric = qualify_spice(
        p, package_pin_map=pins, category="mosfet", terminal_roles={"4": "drain", "1": "gate", "2": "source"}
    )
    assert numeric.pin_bindings and not numeric.pin_binding_verified
    p.write_text(".subckt amp IN+ IN- VCC VEE OUT\n.ends\n")
    pins = _pins("IN+", "IN-", "OUT", "VCC", "VEE", "IN+", "IN-", "OUT")
    assert not qualify_spice(p, package_pin_map=pins, category="opamp").pin_bindings
    for pin in pins[5:]:
        pin["unit_index"] = 2
    result = qualify_spice(p, package_pin_map=pins, category="opamp")
    assert not result.pin_binding_verified and len(result.pin_bindings) == 10
    assert result.pin_bindings[-1].package_pin_numbers == ["8"]
    p.write_text(".model pair D\n")
    pins = _pins("Anode", "Cathode", "Anode")
    assert not qualify_spice(p, package_pin_map=pins).pin_bindings
    pins[-1]["unit_index"] = 2
    pair = qualify_spice(p, package_pin_map=pins)
    assert pair.pin_bindings and not pair.pin_binding_verified


def test_choke_and_semiconductor_metadata():
    assert spice._fixture("coil", "X", 5, "cm_choke", "") is None
    _, _, accept = spice._fixture(
        "coil", "X", 5, "cm_choke", "", expected_z_cm_ohm=120, test_freq_hz=2e8, max_r_dc_ohm=0.6
    )
    other = dict(r_dc_ohm=0.5, r_dc_2_ohm=0.5, z_cm_100mhz_ohm=60, z_dm_100mhz_ohm=5, isolation_a=0)
    assert accept(dict(other, z_cm_ohm=120))
    assert not accept(dict(other, z_cm_ohm=79))
    deck, _, check = spice._fixture("d", "D", 2, "diode", "", if_test_a=0.05, vf_max_v=0.8)
    assert "If 0 f 0.05" in deck and not check(dict(vf_v=0.81, reverse_a=0))
    deck, _, check = spice._fixture("fet", "PMOS", 3, "mosfet", "", vgs_test_v=4.5, rds_on_max_ohm=0.5)
    assert "Vg g 0 -4.5" in deck and not check(dict(threshold_v=-1, on_v=-0.01, off_a=0))
    _, _, check = spice._fixture("q", "NPN", 3, "bjt", "", beta_max=80)
    assert not check(dict(supply_a=-0.01, base_v=0.7))
    deck, _, _ = spice._fixture(
        "reg", "X", 3, "ldo_reg", "", expected_voltage_v=5, vin_v=9, load_current_a=0.1
    )
    assert "R2 out2 0 50.0" in deck


@live_spice
def test_choke_120_live(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    (raw / "coil.mod").write_text(""".subckt coil 1 2 3 4 5
R1 1 a .4
L1 a 2 100.5n
R2 3 b .4
L2 b 4 100.5n
K12 L1 L2 0.9
.ends
""")
    meta = {
        "spice_coil": dict(category="cm_choke", expected_z_cm_ohm=120, test_freq_hz=2e8, max_r_dc_ohm=0.5)
    }
    build_verified_parts_library(tmp_path, parts_metadata=meta)
    b = get_part_bundle(tmp_path / "parts_library", "spice_coil")
    (s,) = b.spice_models
    assert s.verdict == Verdict.VERIFIED
    assert s.behavioral_measurements["z_cm_ohm"] == pytest.approx(120, rel=0.01)
    assert not s.pin_binding_verified and any("pin_binding_unverified" in note for note in b.notes)

    for roles in (("w1_in", "w1_out", "w2_in", "w2_out"), ("w1_in", "w2_in", "w2_out", "w1_out")):
        bound = qualify_spice(
            raw / "coil.mod", **meta["spice_coil"], terminal_roles=_CHOKE_ROLES, package_pin_map=_pins(*roles)
        )
        assert bound.verdict == Verdict.VERIFIED and bound.pin_binding_verified


@pytest.mark.parametrize(
    "header,mode,bias,temp,material",
    [
        (
            "Measured in Series Mode Connection\n!Operation Temp=25[degC], DC Bias Voltage=0[V] X7R",
            "two_port_series_thru",
            0,
            25,
            "X7R",
        ),
        (
            "VNA shunt-thru, DC bias: -500mV Temperature: -40 °C C0G/NP0",
            "two_port_shunt_thru",
            -0.5,
            -40,
            "C0G_NP0",
        ),
        ("Series  \t\n!Temperature: 27 C", "two_port_series_thru", None, 27, "na"),
        ("Shunt\r\n!Bias: 0 V", "two_port_shunt_thru", 0, None, "na"),
        ("Series\n!Shunt\n!conflict", "unspecified", None, None, "na"),
        ("no topology", "unspecified", None, None, "na"),
    ],
)
def test_touchstone_header_metadata(tmp_path, header, mode, bias, temp, material):
    path = tmp_path / "part.s2p"
    path.write_text(f"!{header}\n# MHz S RI R 50\n1 0 0 0.5 0 0.5 0 0 0\n")
    s = qualify_touchstone(path)
    assert (s.measurement_topology, s.dc_bias_v, s.temp_c, s.dielectric_class) == (mode, bias, temp, material)


def test_multiport_and_quarantine(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    for n in (6, 12):
        (raw / f"net{n}.s{n}p").write_text("# MHz S RI R 50\n1 " + "0 0 " * (n * n) + "\n")
    meta = {}
    for i, name in enumerate(["SOT23-5M", "libv2_ic_active_unknown_x", "L4.3-W2.6-X", "100nF"]):
        (raw / f"stub{i}.s1p").write_text("# MHz S RI R 50\n1 0 0\n")
        meta[f"touchstone_stub{i}"] = dict(mpn=name, category="ic_active")
    manifest = build_verified_parts_library(tmp_path, parts_metadata=meta)
    assert manifest.inconclusive_parts == 4
    for key in meta:
        b = get_part_bundle(tmp_path / "parts_library", key)
        assert any("quarantine" in n for n in b.notes)
    for n in (6, 12):
        s = get_part_bundle(tmp_path / "parts_library", f"net{n}").touchstones[0]
        assert s.port_count == n and s.measurement_topology == "multi_port_coupled"


def test_live_canonical_orders_have_isolated_package_ratings(catalog):
    with pytest.raises(KeyError, match="found 13"):
        get_part_bundle(catalog, "SN74LVC1T45")
    with pytest.raises(KeyError, match="found 0"):
        get_part_bundle(catalog, "datasheet_SN74LVC1T45_TI_ref")
    level = get_part_bundle(catalog, "SN74LVC1T45:DCK")
    assert level == get_part_bundle(catalog, "alt_lvl_sn74lvc1t45dckr")
    assert level == get_part_bundle(catalog, "datasheet_SN74LVC1T45_TI_ref:DCK")
    assert level.mpn == "SN74LVC1T45DCKR" and level.ibis_endpoints
    (sheet,) = level.datasheets
    assert sheet.package_name == "DCK" and sheet.r_theta_jb_k_per_w == 72
    choke = get_part_bundle(catalog, "murata_cm_choke_dlw21sn900sq2l_spice")
    assert get_part_bundle(catalog, "DLW21SN900SQ2L") == choke and choke.datasheets
    assert not choke.touchstones and choke.spice_models
    assert choke.overall_verdict == (Verdict.VERIFIED if PINNED_SPICE else Verdict.INCONCLUSIVE)


def test_long_pdf_visual_sampling_and_no_guessed_count(tmp_path, monkeypatch):
    from scripts import luna_pdf_reader as reader

    image = tmp_path / "stub.png"
    reader.Image.new("RGB", (10, 10)).save(image)
    samples = []

    def render(pdf_path, pages, dpi, out_dir):
        samples.append((dpi, pages))
        return [(n, image) for n in pages]

    monkeypatch.setattr(reader, "_render_pages", render)
    monkeypatch.setattr(reader, "_pdf_page_count", lambda p: 300)

    outline = """
    <outline><item page="8">Pin Configuration</item>
    <item page="137">Absolute Maximum Ratings</item>
    <item page="139">Thermal Information</item>
    <item page="299">Mechanical Drawing</item></outline>
    """

    def read_outline(cmd, **kwargs):
        assert cmd[0] == "pdftohtml"
        return subprocess.CompletedProcess(cmd, 0, stdout=outline)

    monkeypatch.setattr(subprocess, "run", read_outline)
    calls = []

    def luna(images, schema, prompt, work_dir, timeout_s):
        if schema is reader._LONG_PICK_SCHEMA:
            assert len(images) == 8 and schema["properties"]["thermal"]["maxItems"] == 10
            with reader.Image.open(images[0]) as im:
                assert im.size == (2240, 2880)
            assert "137" in prompt and "139" in prompt
            return dict(overview=list(range(2, 12)), thermal=[140], mechanical=[300])
        assert schema is reader.EXTRACT_SCHEMA and timeout_s == 240
        calls.append(prompt)
        if len(calls) == 1:
            assert "pinout" in prompt and len(images) == 10
            return dict(
                mpn="switch",
                packages=[
                    dict(package_name="X", pin_count=None, cited_pages=[8]),
                    dict(package_name="Y", pinout=_pins("Gate", "Source"), cited_pages=[1]),
                ],
            )
        if len(calls) == 2:
            assert "R_theta_JC_bot" in prompt and "Psi_JB" in prompt
            return dict(
                packages=[
                    dict(package_name="Y", r_theta_jb_k_per_w=12, cited_pages=[139]),
                    dict(package_name="x", r_theta_jc_bot_k_per_w=3, tj_max_c=150, cited_pages=[137, 139]),
                ]
            )
        assert "L x W x H" in prompt
        return dict(
            packages=[
                dict(
                    package_name="X", body_width_mm=2, body_length_mm=3, height_max_mm=1.2, cited_pages=[299]
                )
            ]
        )

    monkeypatch.setattr(reader, "_call_luna", luna)
    pdf = tmp_path / "manual.pdf"
    pdf.write_bytes(b"manual")
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
    result = reader.extract_one_pdf(pdf, "12P", sha)
    assert len(calls) == 3 and result["mpn"] == "switch"
    assert samples[0][0] == 90 and len(set(samples[0][1])) == 128 and samples[0][1][-1] == 300
    assert samples[1] == (180, list(range(1, 11)))
    assert samples[2:] == [(180, [137, 139, 140]), (180, [299, 300])]
    (tmp_path / "visual_metadata.json").write_text(
        json.dumps(
            dict(schema_version="visual_datasheet_metadata_sha256.v2", records_by_sha256={sha: result})
        )
    )
    x, y = extract_datasheet(pdf).specs
    assert x.pin_count is None and x.pages_routed == [8, 137, 139, 299]
    assert x.r_theta_jc_bot_k_per_w == 3 and x.tj_max_k == 423.15 and x.r_theta_jb_k_per_w is None
    assert (x.body_length_nm, x.body_width_nm, x.height_nm) == (3000000, 2000000, 1200000)
    assert y.pages_routed == [1, 139] and y.r_theta_jb_k_per_w == 12 and y.height_nm is None
    assert y.pin_count == 2 and len(y.pinout) == 2


def test_luna_refresh_flags(tmp_path, monkeypatch):
    from scripts import luna_pdf_reader as reader

    export = tmp_path / "parts.json"
    export.write_text('{"parts":[]}')
    out = tmp_path / "visual_metadata.json"
    records = {}
    for name, pages in (("short", 64), ("long", 65), ("bad", 0), ("new", None)):
        pdf = tmp_path / f"{name}.pdf"
        pdf.write_bytes(name.encode())
        if pages is not None:
            records[hashlib.sha256(pdf.read_bytes()).hexdigest()] = dict(
                total_pages=pages, corrupt_pdf=not pages
            )
    out.write_text(
        json.dumps(dict(schema_version="visual_datasheet_metadata_sha256.v2", records_by_sha256=records))
    )
    calls = []

    def fake(pdf, hint, sha):
        calls.append(pdf.stem)
        return dict(
            sha256=sha,
            mpn="test",
            manufacturer="test",
            packages=[],
            engineering_notes=[],
            filename_matches_content=True,
            total_pages=2,
        )

    monkeypatch.setattr(reader, "extract_one_pdf", fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reader",
            "--ulgp-export",
            str(export),
            "--assets-dir",
            str(tmp_path),
            "--out",
            str(out),
            "--retry-missing",
            "--upgrade-long-pdfs",
            "--workers",
            "1",
        ],
    )
    assert reader.main() == 0 and sorted(calls) == ["bad", "long", "new"]


def test_package_metadata_applies_to_all_models_independent_of_order():
    pins = _pins("anode", "cathode")
    for order in (0, 1):
        rows = [{}, {}]
        rows[order]["package_pin_map"] = pins
        rows[1 - order]["pin_count"] = 2
        pipeline._package_evidence([], rows)
        for row in rows:
            assert row["expected_pin_count"] == 2
            assert [pin.role for pin in row["package_pin_map"]] == ["anode", "cathode"]
        rows[order]["package_pin_map"] = _pins("cathode", "anode")
        with pytest.raises(ValueError, match="Conflicting package pin maps"):
            pipeline._package_evidence([], rows)


def test_split_sheet_verdict_and_quarantine(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "multi.pdf"
    pdf.write_bytes(b"devices")
    pins = _pins("Gate", "Source")
    pins[0]["pin_number"], pins[1]["pin_number"] = " A1", "a1 "
    sha = _visual_v2(
        pdf,
        [
            dict(package_name="X", pinout=pins, page_citations={"pins": [2]}, engineering_notes=None),
            dict(package_name="Y", pinout=_pins("Gate"), page_citations={"pins": [3]}, rds_on_ohm=0.1),
        ],
    )
    catalog = tmp_path / "parts_library"
    build_verified_parts_library(tmp_path)
    held = get_part_bundle(catalog, "Part1:X")
    good = get_part_bundle(catalog, "Part1:Y")
    assert held.overall_verdict == Verdict.INCONCLUSIVE and not held.package_pin_map
    assert held.provenance_tier == ProvenanceTier.EXPLICIT_HOLD and not held.engineering_notes
    assert good.overall_verdict == Verdict.VERIFIED and good.package_pin_map
    assert good.provenance_tier == ProvenanceTier.DATASHEET_EXTRACTED
    rows = [{}, {"rds_on_max_ohm": 0.12}]
    pipeline._package_evidence([good], rows)
    assert [row["rds_on_max_ohm"] for row in rows] == [0.2, 0.12]

    dirty = {"datasheet_multi": dict(mpn="2.2μF", category="ic_active")}
    assert build_verified_parts_library(tmp_path, parts_metadata=dirty).inconclusive_parts == 2
    assert pipeline._dirty("2.2µF", "id", "ic_active")
    sidecar = raw / "visual_metadata.json"
    data = json.loads(sidecar.read_bytes())
    data["records_by_sha256"][sha]["filename_matches_content"] = False
    sidecar.write_text(json.dumps(data))
    manifest = build_verified_parts_library(tmp_path, parts_metadata=dirty)
    assert manifest.failed_parts == 2 and all(
        e.provenance_tier == ProvenanceTier.EXPLICIT_HOLD for e in manifest.entries
    )


def test_visual_non_datasheet_c0g_and_nullable_notes(tmp_path):
    pdf = tmp_path / "guide.pdf"
    pdf.write_bytes(b"guide")
    sha = _visual_v2(pdf, [dict(package_name="D", engineering_notes=None, page_citations={"p": [2]})])
    sidecar = tmp_path / "visual_metadata.json"
    data = json.loads(sidecar.read_bytes())
    record = data["records_by_sha256"][sha]
    record.update(dielectric_class="C0G", engineering_notes=None)
    for is_part in (False, True):
        record["is_part_datasheet"] = is_part
        sidecar.write_text(json.dumps(data))
        (spec,) = extract_datasheet(pdf).specs
        assert spec.dielectric_class == "C0G_NP0" and spec.engineering_notes == []


def test_unresolved_ibis_and_split_aliases(tmp_path, monkeypatch):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "multi.pdf"
    pdf.write_bytes(b"devices")
    _visual_v2(pdf, [dict(package_name=name, page_citations={"p": [1]}) for name in ("X", "Y")])
    (raw / "driver.ibs").write_text(_DRIVER.replace("alternate", "Part1_X"))
    monkeypatch.setattr(ibis, "find_ibischk", lambda: None)
    metadata = {
        "ibis_driver": dict(manufacturer="Maker", mpn="Part1XR", ibis_component_name="Part1_X"),
        "datasheet_multi": dict(package_pin_map=_pins("Gate"), aliases=["family"]),
    }
    catalog = tmp_path / "parts_library"
    assert pipeline._key("Maker", "Part1XR", "  UnKnown ") is None
    assert build_verified_parts_library(tmp_path, parts_metadata=metadata).total_parts == 3
    assert get_part_bundle(catalog, "family:X").package_name == "X"
    assert not get_part_bundle(catalog, "Part1XR").datasheets
    with pytest.raises(KeyError, match="found 2"):
        get_part_bundle(catalog, "Part1")
    metadata["ibis_driver"]["package_name"] = "SOT23"
    assert build_verified_parts_library(tmp_path, parts_metadata=metadata).total_parts == 2
    attached = get_part_bundle(catalog, "Part1:X")
    assert attached == get_part_bundle(catalog, "family:X") == get_part_bundle(catalog, "datasheet_multi:X")
    assert attached.ibis_endpoints and attached.package_name == "SOT23"
    assert not attached.package_pin_map and attached.datasheets[0].package_name == "X"
    assert get_part_bundle(catalog, "Part1").package_name == "Y"
    for alias in ("datasheet_multi", "family", "multi.pdf"):
        with pytest.raises(KeyError, match="found 0"):
            get_part_bundle(catalog, alias)


def test_alias_and_mpn_matches_are_unioned_by_id(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    for name in ("A", "B"):
        (raw / f"{name}.s1p").write_text("# MHz S RI R 50\n1 0 0\n")
    build_verified_parts_library(
        tmp_path,
        parts_metadata={
            "touchstone_A": dict(mpn="AA", aliases=["aa", "BB"]),
            "touchstone_B": dict(mpn="bb"),
        },
    )
    assert get_part_bundle(tmp_path / "parts_library", "aa").part_id == "touchstone_A"
    with pytest.raises(KeyError, match="found 2"):
        get_part_bundle(tmp_path / "parts_library", "bB")


def test_unknown_terminal_role_is_a_metadata_error(tmp_path):
    model = tmp_path / "diode.lib"
    model.write_text(".subckt d 1 2\n.ends\n")
    with pytest.raises(ValueError, match="Unrecognized terminal_roles"):
        qualify_spice(model, category="diode", terminal_roles={"1": "anode", "2": "cathod"})


def test_shunt_divider_requires_both_voltage_and_reference_current():
    deck, probes, accept = spice._fixture("dut", "X", 3, "shunt_ref", "", expected_voltage_v=2.5)
    assert "Rtop0 out0 div0 10k\nRbot0 div0 0 10k" in deck
    assert "Vref0 div0 ref0 0" in deck and probes["iref0_a"] == "i(vref0)"
    good = dict(
        vout_v=5,
        vout_high_v=5,
        iref0_a=2e-6,
        iref1_a=-2e-6,
        ik0_a=0.002,
        ik1_a=0.004,
        vout_unity_v=2.5,
        iref2_a=1e-6,
        ik2_a=0.011,
    )
    assert accept(good)
    for update in (
        dict(vout_unity_v=5),
        dict(iref2_a=50e-6),
        dict(vout_v=2.5),
        dict(vout_high_v=12.1),
        dict(iref0_a=50e-6),
        dict(iref1_a=-50e-6),
        dict(ik0_a=2e-6),
    ):
        assert not accept(good | update)


@live_spice
def test_tl431_numeric_k_ref_swap(tmp_path):
    model = tmp_path / "shunt.lib"
    for k, ref, verdict in [(1, 3, Verdict.VERIFIED), (3, 1, Verdict.FAILED)]:
        model.write_text(f".subckt TL431 1 2 3\nVb b 2 2.495\nG1 {k} 2 {ref} b 1\n.ends\n")
        result = qualify_spice(model, category="shunt_ref", expected_voltage_v=2.495)
        assert result.verdict == verdict
        m = result.behavioral_measurements
        if verdict == Verdict.VERIFIED:
            assert m["vout_v"] == pytest.approx(4.99, rel=0.01) and abs(m["iref0_a"]) < 50e-6
        else:
            assert abs(m["iref0_a"]) >= 50e-6


@live_spice
def test_verified_spice_isolated_from_failed_network(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    catalog = tmp_path / "parts_library"
    (raw / "diode.mod").write_text(".model diode D\n")
    network = raw / "bad.s1p"
    network.write_text("# MHz S RI R 50\n1 1.1 0\n")
    identity = dict(mpn="D1", manufacturer="Maker", package_name="SOD-123")
    metadata = {"spice_diode": identity, "touchstone_bad": dict(identity, aliases=["bad_net"])}
    manifest = build_verified_parts_library(tmp_path, parts_metadata=metadata)
    assert manifest.total_parts == manifest.verified_parts == 1
    assert query_parts(catalog, has_spice=True, has_touchstone=False) == manifest.entries
    b = get_part_bundle(catalog, "spice_diode")
    assert b.spice_models[0].verdict == b.overall_verdict == Verdict.VERIFIED
    assert not b.touchstones and "bad_net" not in b.aliases
    path = catalog / "quarantine_manifest.json"
    (entry,) = json.loads(path.read_bytes())["entries"]
    assert entry == dict(
        part_id="touchstone_bad",
        mpn="D1",
        modality="touchstone",
        source_path="raw_models/bad.s1p",
        sha256=hashlib.sha256(network.read_bytes()).hexdigest(),
        reason="Non-passive network",
    )
    # If both fail, the catalog itself carries both failures and no stale quarantine.
    (raw / "diode.mod").write_text(".model diode D\n.control\n.endc\n")
    assert build_verified_parts_library(tmp_path, parts_metadata=metadata).failed_parts == 1
    failed = get_part_bundle(catalog, "D1")
    assert failed.touchstones and failed.spice_models and failed.overall_verdict == Verdict.FAILED
    assert json.loads(path.read_bytes())["entries"] == []


@pytest.mark.parametrize("tj_c", [-40, 0, 326.85])
def test_luna_short_pdf_numeric_sanitization(tmp_path, monkeypatch, tj_c):
    from scripts import luna_pdf_reader as reader

    monkeypatch.setattr(reader, "_pdf_page_count", lambda path: 32)
    monkeypatch.setattr(reader, "_make_contact_sheets", lambda *args: [tmp_path / "image"])
    monkeypatch.setattr(reader, "_render_pages", lambda path, pages, **kw: [(p, path) for p in pages])
    calls = []

    def luna(images, schema, prompt, work_dir, timeout_s):
        if schema is reader.PAGE_PICK_SCHEMA:
            return dict(pages=[2, 32])
        calls.append(prompt)
        return dict(
            packages=[
                dict(
                    package_name="P",
                    pin_count=0,
                    cited_pages=[2],
                    tj_max_c=tj_c,
                    operating_temp_min_c=-40,
                    operating_temp_max_c=0,
                    max_voltage_v=-1,
                    max_current_a=0,
                    rds_on_ohm=False,
                    r_theta_jc_bot_k_per_w=-2,
                    r_theta_jc_top_k_per_w=float("nan"),
                    psi_jb_k_per_w=float("inf"),
                    psi_jt_k_per_w=3,
                    height_max_mm=0,
                )
            ]
        )

    monkeypatch.setattr(reader, "_call_luna", luna)
    rec = reader.extract_one_pdf(tmp_path / "short.pdf", "P", "0" * 64)
    assert len(calls) == 1
    assert rec["packages"] == [
        dict(
            package_name="P",
            pin_count=None,
            pinout=[],
            dielectric_class="na",
            page_citations={"visual_luna": [2]},
            operating_temp_min_k=233.15,
            operating_temp_max_k=273.15,
            psi_jt_k_per_w=3,
        )
    ]


def test_luna_visual_toc_fallback_and_per_pass_citations(tmp_path, monkeypatch):
    from scripts import luna_pdf_reader as reader

    monkeypatch.setattr(reader, "_pdf_page_count", lambda path: 33)
    monkeypatch.setattr(reader, "_bookmark_pages", lambda *a: {})
    monkeypatch.setattr(reader, "_make_contact_sheets", lambda *a: [])
    monkeypatch.setattr(reader, "_render_pages", lambda path, pages, **kw: [(p, path) for p in pages])

    def luna(images, schema, prompt, work_dir, timeout_s):
        if schema is reader._LONG_PICK_SCHEMA:
            assert "front matter" in prompt and len(images) == 4
            return dict(overview=[2], thermal=[16], mechanical=[32])
        return dict(packages=[dict(package_name="P", cited_pages=[2])])

    monkeypatch.setattr(reader, "_call_luna", luna)
    with pytest.raises(ValueError, match="Missing rendered-page citations"):
        reader.extract_one_pdf(tmp_path / "long.pdf", "P", "0" * 64)
    with pytest.raises(ValueError, match="Conflicting pin_count"):
        reader._merge_packages({}, [dict(package_name="P", pin_count=4), dict(package_name="p", pin_count=8)])


def test_luna_thermal_refresh_targets_missing_long_packages(tmp_path, monkeypatch):
    from scripts import luna_pdf_reader as reader

    export = tmp_path / "parts.json"
    export.write_text('{"parts":[]}')
    out = tmp_path / "visual_metadata.json"
    records = {}
    for name, pages, packages in [
        ("short", 32, [{}]),
        ("long", 33, [{"tj_max_k": 423.15}]),
        ("empty", 40, []),
        ("mixed", 60, [{"r_theta_jb_k_per_w": 2}, {}]),
        ("covered", 80, [{"psi_jt_k_per_w": 1}]),
    ]:
        pdf = tmp_path / f"{name}.pdf"
        pdf.write_bytes(name.encode())
        records[hashlib.sha256(pdf.read_bytes()).hexdigest()] = dict(total_pages=pages, packages=packages)
    out.write_text(
        json.dumps(dict(schema_version="visual_datasheet_metadata_sha256.v2", records_by_sha256=records))
    )
    calls = []

    def fake(pdf, hint, sha):
        calls.append(pdf.stem)
        return dict(
            sha256=sha,
            mpn="test",
            manufacturer="test",
            packages=[],
            engineering_notes=[],
            filename_matches_content=True,
            total_pages=records[sha]["total_pages"],
        )

    monkeypatch.setattr(reader, "extract_one_pdf", fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reader",
            "--ulgp-export",
            str(export),
            "--assets-dir",
            str(tmp_path),
            "--out",
            str(out),
            "--upgrade-thermal-long-pdfs",
            "--workers",
            "1",
        ],
    )
    assert reader.main() == 0 and sorted(calls) == ["empty", "long", "mixed"]


@pytest.mark.parametrize("read_failed", [False, True])
def test_split_local_failure_vs_document_failure(tmp_path, monkeypatch, read_failed):
    from dataclasses import replace

    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "split.pdf"
    pdf.write_bytes(b"split")
    _visual_v2(pdf, [dict(package_name=name, page_citations={"p": [1]}) for name in ("X", "Y")])
    sheet = extract_datasheet(pdf)
    good, bad = sheet.specs
    mixed = replace(
        sheet, read_failed=read_failed, specs=[good, bad.model_copy(update={"verdict": Verdict.FAILED})]
    )
    monkeypatch.setattr(pipeline, "extract_datasheet", lambda *args, **kwargs: mixed)
    build_verified_parts_library(tmp_path)
    catalog = tmp_path / "parts_library"
    assert get_part_bundle(catalog, "Part1:Y").overall_verdict == Verdict.FAILED
    x = get_part_bundle(catalog, "Part1:X")
    assert x.overall_verdict == (Verdict.FAILED if read_failed else Verdict.VERIFIED)
    assert x.provenance_tier == (
        ProvenanceTier.EXPLICIT_HOLD if read_failed else ProvenanceTier.DATASHEET_EXTRACTED
    )


@pytest.mark.parametrize(
    "mpn,makers",
    [
        ("AMS1117", ["Advanced Monolithic Systems", "Slkor", "UMW"]),
        ("DS18B20", ["Maxim", "UMW"]),
        ("MMBT3904", ["Diodes Incorporated", "ON Semiconductor"]),
        ("S8050", ["Slkor", "UMW"]),
    ],
)
def test_manufacturer_isolation_permutations(tmp_path, mpn, makers):
    from itertools import permutations

    inputs = []
    for i, maker in enumerate(makers):
        path = tmp_path / f"{i}.s1p"
        path.write_text(f"# MHz S RI R 50\n1 0.{i} 0\n")
        row = dict(manufacturer=maker, mpn=mpn, package_name="SOT-23", relpath=path.name)
        inputs.append(("touchstone", "touchstones", path, row))
    expected = list(pipeline._unified(inputs, []))
    assert {b.manufacturer for b in expected} == set(makers)
    for order in permutations(inputs):
        assert list(pipeline._unified(order, [])) == expected


@pytest.mark.parametrize(
    "short,long,canonical",
    [
        ("AOS", "Alpha & Omega Semiconductor (AOS)", "aos"),
        ("Murata", "Murata Manufacturing Co., Ltd.", "murata"),
        ("YANGJIE(Yangjie)", "Yangzhou Yangjie Electronic Technology Co., Ltd. (Yangjie)", "yangjie"),
        ("HUASHUO", "HUASHUO Semiconductor", "huashuo"),
        ("FMS", "Formosa MS", "formosa_ms"),
        ("SMC", "SMC Diode Solutions", "smc"),
        ("Gcore", "Yangzhou Gcore Semiconductor Co., Ltd.", "gcore"),
        ("R+O", "Zhuhai Hongjiangcheng Technology Co., Ltd. (R+O; 宏嘉诚科技)", "r_and_o"),
        ("TI", "Texas Instruments", "texas_instruments"),
        ("ST", "STMicroelectronics", "stmicroelectronics"),
        ("ON", "ON Semiconductor", "onsemi"),
        ("Diodes", "Diodes Incorporated", "diodes_inc"),
        ("Vishay Siliconix", "Vishay Semiconductors", "vishay"),
        ("Espressif", "Espressif Systems", "espressif"),
    ],
)
def test_exact_vendor_and_package_aliases(short, long, canonical):
    assert pipeline._key(short, "Part", "TO-252") == (canonical, "part", "to252")
    assert pipeline._key(long, "PART", "DPAK (TO-252)") == (canonical, "part", "to252")


def test_package_boundaries_and_unresolved_makers():
    for maker in ("Generic", " unknown ", ""):
        assert pipeline._key(maker, "Part", "TO-252") is None
    pkg = pipeline._canonical_package
    assert pkg("SOP8 (D suffix)") == pkg("SOIC-8") == pkg("SOP-8") == "soic8"
    assert pkg("DO-35 (DO-204AH)") == pkg("DO-35") == "do35"
    assert pkg("SOT-23") == pkg("SOT23") == "sot23"
    packages = ["TO-220", "TO-252", "DIP-8", "SOIC-8", "SOT-23", "SOT-23-5", "DO-35", "SOD-123"]
    assert len(set(map(pkg, packages))) == len(packages)


def test_oem_package_merge_and_conflicts(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    raw = tmp_path / "raw_models"
    raw.mkdir()
    (raw / "fet.lib").write_text(".model fet NMOS\n")
    pdf = raw / "fet.pdf"
    pdf.write_bytes(b"package")
    pins = _pins("Gate", "Source", "Drain")
    _visual_v2(pdf, [dict(package_name="TO-252 (DPAK)", pinout=pins, page_citations={"pins": [1]})])
    meta = {
        "datasheet_fet": dict(manufacturer="Alpha & Omega Semiconductor (AOS)", mpn="AOD4185"),
        "spice_fet": dict(manufacturer="AOS", mpn="aod4185", package_name="TO-252"),
    }
    (entry,) = build_verified_parts_library(tmp_path, parts_metadata=meta).entries
    b = get_part_bundle(tmp_path / "parts_library", entry.part_id)
    assert b.datasheets and b.spice_models[0].pin_bindings
    assert b.part_id.startswith("aos_aod4185_to252_")
    meta["spice_fet"]["pin_count"] = 4
    with pytest.raises(ValueError, match="Conflicting package pin counts"):
        build_verified_parts_library(tmp_path, parts_metadata=meta)
    meta["spice_fet"].update(pin_count=3, package_pin_map=_pins("Source", "Gate", "Drain"))
    with pytest.raises(ValueError, match="Conflicting package pin maps"):
        build_verified_parts_library(tmp_path, parts_metadata=meta)


@pytest.mark.parametrize(
    "control,kind,maker,mpn,pkg",
    [
        ("libv2_diode_tl431bqdbztg4_sot_23", "spice", "TI", "TL431BQDBZTG4", "SOT-23"),
        ("datasheet_1N4148W_SOD123_Diodes_clean", "datasheet", "Vishay", "1N4148", "DO-35"),
    ],
)
def test_protected_failure_survives_verified_peer(tmp_path, control, kind, maker, mpn, pkg):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    if kind == "spice":
        path = raw / "control.lib"
        path.write_text(".subckt control 1 2 3\n.control\n.endc\n.ends\n")
    else:
        path = raw / "control.pdf"
        path.write_bytes(b"mismatch")
        _visual_v2(path, [dict(package_name=pkg, page_citations={"pins": [1]})])
        sidecar = raw / "visual_metadata.json"
        sidecar.write_text(
            sidecar.read_text().replace(
                '"filename_matches_content": true', '"filename_matches_content": false'
            )
        )
    (raw / f"{kind}_source_index.json").write_text(json.dumps([dict(filename=path.name, part_id=control)]))
    (raw / "peer.s1p").write_text("# MHz S RI R 50\n1 0 0\n")
    identity = dict(manufacturer=maker, mpn=mpn, package_name=pkg)
    meta = {control: dict(identity, preserve_as_negative_control=True), "touchstone_peer": identity}
    manifest = build_verified_parts_library(tmp_path, parts_metadata=meta)
    assert (manifest.total_parts, manifest.failed_parts, manifest.verified_parts) == (2, 1, 1)
    catalog = tmp_path / "parts_library"
    assert get_part_bundle(catalog, control).overall_verdict == Verdict.FAILED
    assert get_part_bundle(catalog, "touchstone_peer").overall_verdict == Verdict.VERIFIED
    assert json.loads((catalog / "quarantine_manifest.json").read_bytes())["entries"] == []
    if kind == "spice":
        meta[control]["terminal_roles"] = {"1": "ref", "2": "a", "3": "k"}
        with pytest.raises(ValueError, match="terminal_roles"):
            build_verified_parts_library(tmp_path, parts_metadata=meta)


@pytest.mark.parametrize("field", ["touchstones", "spice_models"])
@pytest.mark.parametrize(
    "verdicts",
    [
        (Verdict.VERIFIED, Verdict.VERIFIED),
        (Verdict.VERIFIED, Verdict.INCONCLUSIVE),
        (Verdict.INCONCLUSIVE, Verdict.INCONCLUSIVE),
        (Verdict.FAILED, Verdict.FAILED),
    ],
)
def test_merge_rejects_ambiguous_runtime_models(tmp_path, field, verdicts):
    peers = []
    for i, verdict in enumerate(verdicts):
        if field == "touchstones":
            kind = "touchstone"
            path = tmp_path / f"{i}.s1p"
            path.write_text(f"# MHz S RI R 50\n1 0.{i} 0\n")
        else:
            kind = "spice"
            path = tmp_path / f"{i}.lib"
            path.write_text(f".model d{i} D\n")
        row = dict(manufacturer="Maker", mpn="A", package_name="SOD-123", relpath=path.name)
        b = pipeline._bundle(kind, field, path, row)
        spec = getattr(b, field)[0].model_copy(update={"verdict": verdict})
        peers.append(b.model_copy(update={field: [spec], "overall_verdict": verdict}))
    for order in (peers, peers[::-1]):
        with pytest.raises(ValueError, match=f"Ambiguous runtime {field}"):
            pipeline._merge(pipeline._group_key(peers[0]), order, [], {})


def test_namespace_counts_each_distinct_owner_once(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    for name in ("A", "B"):
        (raw / f"{name}.s1p").write_text("# MHz S RI R 50\n1 0 0\n")
    meta = {
        "touchstone_A": dict(mpn="Same", aliases=["SAME", "Overlap", "onlyA", "ONLYA", "OTHER"]),
        "touchstone_B": dict(mpn="Other", aliases=["sAME", "oVERLAP", "TOUCHSTONE_a"]),
    }
    build_verified_parts_library(tmp_path, parts_metadata=meta)
    catalog = tmp_path / "parts_library"
    assert get_part_bundle(catalog, "OnlyA").part_id == "touchstone_A"
    assert get_part_bundle(catalog, "touchstone_A").part_id == "touchstone_A"
    for token in ("same", "overlap", "TOUCHSTONE_a", "other"):
        with pytest.raises(KeyError, match="found 2"):
            get_part_bundle(catalog, token)


def test_visual_rating_scope_and_variant_roundtrip(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "ratings.pdf"
    pdf.write_bytes(b"ratings")
    variant = {"DLW21SN900SQ2L": {"max_current_a": 0.33, "max_voltage_v": 50.0}}
    sha = _visual_v2(
        pdf,
        [
            dict(
                package_name="A", page_citations={"ratings": [1]}, variant_ratings=variant, max_current_a=0.4
            ),
            dict(
                package_name="B",
                page_citations={"ratings": [2]},
                rating_scope="variant_exact",
                max_voltage_v=50,
            ),
        ],
    )
    sidecar = raw / "visual_metadata.json"
    doc = json.loads(sidecar.read_bytes())
    doc["records_by_sha256"][sha].update(rating_scope="family_envelope", withstand_voltage_v=125.0)
    sidecar.write_text(json.dumps(doc))
    build_verified_parts_library(tmp_path)
    a, b = [get_part_bundle(tmp_path / "parts_library", f"Part1:{pkg}").datasheets[0] for pkg in "AB"]
    assert a.rating_scope == "family_envelope" and a.variant_ratings == variant and a.max_current_a == 0.4
    assert a.withstand_voltage_v == 125 and a.max_voltage_v is None
    assert b.rating_scope == "variant_exact" and b.max_voltage_v == 50 and b.variant_ratings == {}


@pytest.mark.parametrize("level", ["record", "package"])
@pytest.mark.parametrize(
    "key,value",
    [
        ("document_kind", None),
        ("rating_scope", None),
        ("rating_scope", "whole_family"),
        ("variant_ratings", None),
        ("variant_ratings", []),
        ("variant_ratings", {" ": {"max_current_a": 1}}),
        ("variant_ratings", {"A": {}}),
        ("variant_ratings", {"A": []}),
        ("variant_ratings", {"A": {"unknown": 1}}),
    ]
    + [
        (key, value if key == "withstand_voltage_v" else {"A": {"max_voltage_v": value}})
        for key in ("withstand_voltage_v", "variant_ratings")
        for value in (-1, 0, True, "50", float("nan"), float("inf"), float("-inf"))
    ],
)
def test_invalid_visual_ratings(tmp_path, level, key, value):
    pdf = tmp_path / "ratings.pdf"
    pdf.write_bytes(b"ratings")
    sha = _visual_v2(pdf, [dict(package_name="A", page_citations={"ratings": [1]})])
    sidecar = tmp_path / "visual_metadata.json"
    doc = json.loads(sidecar.read_bytes())
    record = doc["records_by_sha256"][sha]
    target = record if level == "record" else record["packages"][0]
    target[key] = value
    sidecar.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match=f"{key}|Invalid JSON constant"):
        extract_datasheet(pdf)


def test_include_hashes_cover_exact_scanned_bytes_without_solver(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    root = tmp_path / "root.mod"
    child = tmp_path / "sub/child.inc"
    child.parent.mkdir()
    root.write_bytes(b'.include "./sub/child.inc"\r\n')
    child.write_bytes(b".model good D\r\n")
    result = qualify_spice(root)
    assert result.verdict == Verdict.INCONCLUSIVE
    assert result.transitive_closure_files == ["root.mod", "sub/child.inc"]
    assert result.transitive_closure_sha256 == {
        "root.mod": hashlib.sha256(root.read_bytes()).hexdigest(),
        "sub/child.inc": hashlib.sha256(child.read_bytes()).hexdigest(),
    }
    child.write_bytes(b".model good D\n")
    changed = qualify_spice(root)
    assert changed.model_provenance == result.model_provenance
    assert changed.transitive_closure_sha256 != result.transitive_closure_sha256


_CHOKE_ROLES = {"1": "w1_in", "2": "w1_out", "3": "w2_in", "4": "w2_out", "5": "ground_ref"}


def test_choke_ground_requires_declaration_and_four_physical_pads(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    path = tmp_path / "choke.mod"
    path.write_text(".subckt coil w1_in w1_out w2_in w2_out gnd\n.ends\n")
    pins = _pins("1a", "1b", "2b", "2a")
    args = dict(category="cm_choke", package_pin_map=pins)
    assert not qualify_spice(path, **args).pin_bindings
    path.write_text(".subckt coil 1 2 3 4 5\n.ends\n")
    args.update(terminal_roles=_CHOKE_ROLES)
    held = qualify_spice(path, **args)
    assert held.pin_bindings[-1].reference_kind == "spice_ground_ref" and not held.pin_binding_verified
    renamed = [dict(pin, pin_number=f"P{i}") for i, pin in enumerate(pins)]
    assert qualify_spice(path, **(args | dict(package_pin_map=renamed))).pin_bindings
    for invalid in (
        pins[:3],
        pins + [dict(pin_number="5", pin_name="gnd", role="ground_ref")],
        [*pins[:3], dict(pins[3], pin_number="1")],
    ):
        assert not qualify_spice(path, **(args | dict(package_pin_map=invalid))).pin_bindings
    with pytest.raises(ValueError, match="cover exactly"):
        qualify_spice(path, **(args | dict(terminal_roles={"5": "gnd"})))


@live_spice
def test_murata_choke_physical_polarity(tmp_path, monkeypatch):
    path = RAW / "touchstone_murata_24/DLW21SN900SQ2_murata_official.mod"
    if not path.is_file():
        pytest.skip("Murata model not mounted")
    assert (
        hashlib.sha256(path.read_bytes()).hexdigest()
        == "f20f353f6be879f24a825ca83aa922b8c9983a166aa7966a483dae865c3c83e1"
    )
    args = dict(category="cm_choke", expected_z_cm_ohm=90, max_r_dc_ohm=0.35, pin_count=4)
    pins = _pins("winding1_in", "winding1_out", "winding2_out", "winding2_in")
    monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path / "correct"))
    good = qualify_spice(path, **args, terminal_roles=_CHOKE_ROLES, package_pin_map=pins)
    assert good.verdict == Verdict.VERIFIED and good.pin_binding_verified
    assert [b.package_pin_numbers for b in good.pin_bindings] == [["1"], ["2"], ["4"], ["3"], []]
    assert good.pin_bindings[-1].reference_kind == "spice_ground_ref"
    m = good.behavioral_measurements
    assert m["r_dc_ohm"] == pytest.approx(0.23, abs=0.005)
    assert abs(m["isolation_a"]) <= 1e-7
    assert m["z_cm_100mhz_ohm"] == pytest.approx(96.25, abs=0.1)
    assert m["z_cm_100mhz_ohm"] / m["z_dm_100mhz_ohm"] >= 5
    roles = _CHOKE_ROLES | {"3": "w2_out", "4": "w2_in"}
    for case, pads, expected in (
        ("reversed-roles", pins, ["1", "2", "3", "4"]),
        ("double-swap", _pins("w1_in", "w1_out", "w2_in", "w2_out"), ["1", "2", "4", "3"]),
    ):
        monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path / case))
        bad = qualify_spice(path, **args, terminal_roles=roles, package_pin_map=pads)
        assert bad.verdict == Verdict.FAILED and not bad.pin_binding_verified
        assert [b.package_pin_numbers for b in bad.pin_bindings] == [[n] for n in expected] + [[]]
        assert bad.behavioral_measurements["z_dm_100mhz_ohm"] == pytest.approx(m["z_cm_100mhz_ohm"])
        assert bad.behavioral_measurements["z_cm_100mhz_ohm"] == pytest.approx(m["z_dm_100mhz_ohm"])


@live_spice
def test_choke_dc_bridge_fails_despite_mode_ratio(tmp_path):
    path = tmp_path / "coupled.mod"
    path.write_text(""".subckt coil 1 2 3 4 5
R1 1 a 0.1
L1 a 2 150n
R2 3 b 0.1
L2 b 4 150n
K1 L1 L2 0.9
Rbridge 1 3 10k
.ends
""")
    result = qualify_spice(path, category="cm_choke", expected_z_cm_ohm=90, max_r_dc_ohm=0.35)
    m = result.behavioral_measurements
    assert m["z_cm_100mhz_ohm"] / m["z_dm_100mhz_ohm"] >= 5
    assert abs(m["isolation_a"]) == pytest.approx(1e-4)
    assert result.verdict == Verdict.FAILED


@live_spice
@pytest.mark.parametrize(
    "category,roles,body,swap,kwargs",
    [
        (
            "opamp",
            ["in+", "in-", "vcc", "vee", "out"],
            "Eamp 5 0 1 2 1e5",
            (0, 1),
            dict(supply_rails_v=[5, 0]),
        ),
        ("mosfet", ["d", "g", "s"], "M1 1 2 3 3 nch\n.model nch NMOS(VTO=1 KP=1)", (1, 2), {}),
        (
            "ldo_reg",
            ["in", "gnd", "out"],
            "Vreg x 2 3.3\nRout x 3 .1",
            (0, 2),
            dict(vin_v=6, expected_voltage_v=3.3),
        ),
        (
            "shunt_ref",
            ["k", "a", "ref"],
            "Vb b 2 2.495\nG1 1 2 3 b 1",
            (0, 2),
            dict(expected_voltage_v=2.495),
        ),
    ],
)
def test_swapped_terminal_behavior(tmp_path, category, roles, body, swap, kwargs):
    path = tmp_path / "device.lib"
    terminals = [str(i + 1) for i in range(len(roles))]
    path.write_text(f".subckt dut {' '.join(terminals)}\n{body}\n.ends\n")
    pins = _pins(*roles)
    mapping = dict(zip(terminals, roles, strict=True))
    args = dict(category=category, terminal_roles=mapping, **kwargs)
    good = qualify_spice(path, package_pin_map=pins, **args)
    assert good.verdict == Verdict.VERIFIED and good.pin_binding_verified
    if category == "opamp":
        # Two sets of signal pins with no unit membership cannot be bound.
        dual = _pins(*roles, "in+", "in-", "out")
        missing = qualify_spice(path, package_pin_map=dual, **args)
        assert (
            missing.verdict == Verdict.VERIFIED
            and not missing.pin_bindings
            and not missing.pin_binding_verified
        )
    a, b = (terminals[i] for i in swap)
    mapping[a], mapping[b] = mapping[b], mapping[a]
    bad = qualify_spice(path, package_pin_map=pins, **args)
    assert bad.pin_bindings and not bad.pin_binding_verified
    assert bad.qualification_status == "failed" and bad.verdict == Verdict.FAILED


@live_spice
def test_locked_reversed_shunt_without_override(tmp_path, monkeypatch):
    monkeypatch.setenv("B1_RECEIPT_DIR", str(tmp_path))
    digest = "239c7cdb9bced084049b4769b9903357b80f1cf143eee2f40526626d35542602"
    path = RAW / "spice_behavioral_74" / f"{digest}.lib"
    if not path.is_file():
        pytest.skip("Reversed shunt model not mounted")
    result = qualify_spice(path, category="shunt_ref", expected_voltage_v=2.495)
    assert result.model_provenance.sha256 == digest
    assert result.verdict == Verdict.FAILED and not result.pin_binding_verified
    assert abs(result.behavioral_measurements["iref0_a"]) >= 50e-6


def test_digest_ledger_conserves_merge_and_detects_losses(tmp_path, monkeypatch):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    monkeypatch.setattr(ibis, "find_ibischk", lambda: None)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    (raw / "a.lib").write_text(".model probe D\n")
    (raw / "b.ibs").write_text(_DRIVER)
    (raw / "c.s1p").write_text("# MHz S RI R 50\n1 0.1 0\n")
    (raw / "bad.s1p").write_text("# MHz S RI R 50\n1 1.3 0\n")
    pdf = raw / "d.pdf"
    pdf.write_bytes(b"document")
    _visual_v2(pdf, [dict(package_name="SOT23", pin_count=3, page_citations={"pins": [1]})])
    catalog = tmp_path / "parts_library"
    baseline = tmp_path / "baseline.json"
    build_verified_parts_library(tmp_path, parts_metadata={"ibis_b": dict(ibis_component_name="alternate")})
    ledger = pipeline.snapshot_baseline_digest_ledger(str(catalog), str(baseline))
    assert json.loads(baseline.read_bytes()) == ledger
    assert len(ledger["entries"]) == 5
    assert {e["modality"] for e in ledger["entries"]} == {"spice", "ibis", "touchstone", "datasheet"}
    assert pipeline.verify_baseline_conservation(str(baseline), str(catalog)) == []
    identity = dict(manufacturer="Maker", mpn="Part1", package_name="SOT-23")
    metadata = {name: identity for name in ("spice_a", "touchstone_c", "touchstone_bad")}
    metadata["ibis_b"] = dict(identity, ibis_component_name="alternate")
    merged = build_verified_parts_library(tmp_path, parts_metadata=metadata)
    assert merged.total_parts == 1
    assert pipeline.verify_baseline_conservation(baseline, catalog) == []
    quarantine = catalog / "quarantine_manifest.json"
    q = json.loads(quarantine.read_bytes())
    (failed,) = q["entries"]
    failed["modality"] = "ibis"
    quarantine.write_text(json.dumps(q))
    (error,) = pipeline.verify_baseline_conservation(baseline, catalog)
    assert failed["sha256"] in error and "touchstone" in error
    digest = hashlib.sha256((raw / "c.s1p").read_bytes()).hexdigest()
    (raw / "c.s1p").unlink()
    del metadata["touchstone_c"]
    build_verified_parts_library(tmp_path, parts_metadata=metadata)
    (error,) = pipeline.verify_baseline_conservation(baseline, catalog)
    assert digest in error and "touchstone_c" in error
    q["entries"].append(dict(failed, modality="touchstone", sha256=digest))
    failed["modality"] = "touchstone"
    quarantine.write_text(json.dumps(q))
    (error,) = pipeline.verify_baseline_conservation(baseline, catalog)
    assert digest in error and "Lost VERIFIED" in error


def test_ledger_reader_note_cannot_replace_verified_spec(tmp_path):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    pdf = raw / "device.pdf"
    pdf.write_bytes(b"datasheet")
    digest = _visual_v2(pdf, [dict(package_name="SOT23", page_citations={"ratings": [1]})])
    catalog = tmp_path / "parts_library"
    manifest = build_verified_parts_library(tmp_path)
    baseline = tmp_path / "baseline.json"
    pipeline.snapshot_baseline_digest_ledger(catalog, baseline)
    (entry,) = manifest.entries
    bundle = _read_bundle(catalog, entry).model_copy(update={"datasheets": []})
    sha = pipeline._write(catalog / entry.bundle_relpath, bundle)
    changed = entry.model_copy(update={"has_datasheet": False, "bundle_sha256": sha})
    pipeline._write(catalog / "catalog_manifest.json", manifest.model_copy(update={"entries": [changed]}))
    (error,) = pipeline.verify_baseline_conservation(baseline, catalog)
    assert "Lost VERIFIED" in error and digest in error


def test_mounted_baseline_conservation(catalog):
    original = DATA / "parts_library"
    baseline = original / "m3_baseline_digest_ledger.json"
    assert hashlib.sha256(baseline.read_bytes()).hexdigest() == (
        "da03fe707a0dbcc9b4c6c109df8814a7a80ba0df4e17c3e94bcea3fe7c7a2488"
    )
    assert pipeline.verify_baseline_conservation(baseline, original) == []
    if PINNED_SPICE and ibis.find_ibischk():
        assert pipeline.verify_baseline_conservation(baseline, catalog) == []


def test_series_pair_requires_both_units(tmp_path):
    path = tmp_path / "pair.lib"
    path.write_text(".model pair D\n")
    pins = _pins("anode", "cathode", "series_junction")
    assert not qualify_spice(path, package_pin_map=pins).pin_bindings
    pins[1]["unit_index"] = 2
    pair = qualify_spice(path, package_pin_map=pins)
    assert [b.package_pin_numbers for b in pair.pin_bindings] == [["1"], ["3"], ["3"], ["2"]]
    pins[0]["role"] = "series_junction"
    assert not qualify_spice(path, package_pin_map=pins).pin_bindings


@pytest.mark.parametrize("filename", ["probe.lib", "probe.pdf"])
def test_pinout_evidence_requires_verified_pdf(tmp_path, filename):
    raw = tmp_path / "raw_models"
    raw.mkdir()
    (raw / filename).write_bytes(b".model probe D\n" if filename.endswith(".lib") else b"%PDF-1.4\n")
    citation = dict(source_path="raw_models/missing.pdf", sha256="0" * 64, locator="page 1")
    with pytest.raises(ValueError, match="Unverified pinout evidence"):
        build_verified_parts_library(tmp_path, parts_metadata={filename: {"pinout_evidence": [citation]}})


def test_live_unit_coverage(bundles):
    parts = {b.mpn: b.spice_models[0] for b in bundles if b.spice_models}
    for mpn, expected in {
        "BAV70": [["1"], ["3"], ["2"], ["3"]],
        "BAV99": [["1"], ["3"], ["3"], ["2"]],
        "MBRD20100CT": [["1"], ["2"], ["3"], ["2"]],
        "TL431": [["2"], ["3"], ["1"]],
        "78L05": [["3"], ["2"], ["1"]],
        "IRFP250": [["2", "4"], ["1"], ["3"]],
    }.items():
        assert [p.package_pin_numbers for p in parts[mpn].pin_bindings] == expected
    for mpn in ("LM324DR2G", "LM324N", "LM358", "TL082", "TL072CDT", "OPA2333AIDR(UMW)", "OPA2320AQDGKRQ1"):
        count = 4 if mpn.startswith("LM324") else 2
        assert Counter(b.unit_index for b in parts[mpn].pin_bindings) == {i: 5 for i in range(1, count + 1)}
    for name in ("MB6S", "MBR2045CT", "Diode", "Red", "Trans", "8550", "TL431BQDBZTG4"):
        assert not parts[name].pin_bindings and not parts[name].pin_binding_verified


def test_oem_inventory_rejects_provenance_drift(tmp_path):
    from scripts.rebuild_data_manifest import rebuild

    folder = tmp_path / "raw_models/oem_fetched_pdfs"
    folder.mkdir(parents=True)
    pdf = folder / "document.pdf"
    pdf.write_bytes(b"visual source")
    row = dict(
        filename=pdf.name,
        source_kind="official_oem",
        rights_tag="oem_public_unspecified",
        source_origin="https://example.org/document.pdf",
        sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
    )
    (folder / "datasheet_source_index.json").write_text(json.dumps([row]))
    output = tmp_path / "manifest.json"
    manifest = rebuild(tmp_path, output)
    (entry,) = [e for e in manifest["entries"] if e["relpath"].endswith(".pdf")]
    for field in ("sha256", "source_kind", "rights_tag", "source_origin"):
        assert entry[field] == row[field]
    pdf.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Invalid OEM source"):
        rebuild(tmp_path, output)


def test_tvs_symmetric_interface_requires_declared_polarity():
    roles = {"Anode1": "terminal_1", "Anode2": "terminal_2"}
    assert spice._terminal_roles("bidirectional_tvs", list(roles), roles) == list(roles.values())
    with pytest.raises(ValueError, match="Unrecognized"):
        spice._terminal_roles("zener_tvs", list(roles), roles)
    with pytest.raises(ValueError, match="conflicts"):
        spice._terminal_roles("bidirectional_tvs", list(roles), dict(zip(roles, reversed(roles.values()))))
