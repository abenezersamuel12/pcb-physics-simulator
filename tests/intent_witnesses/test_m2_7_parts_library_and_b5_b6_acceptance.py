"""M2-7. Check runtime model selection and the public catalog's negative controls."""

import hashlib
import json
import os
from pathlib import Path

from preflight_library.parts_query import get_part_bundle, load_catalog, query_parts
from schemas.errors import Verdict
from schemas.part_bundle import PartBundle

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("PCB_DATA_DIR", ROOT / "pcb-data"))
CATALOG = DATA / "parts_library"


def test_m2_7_expanded_parts_library_and_zero_host_paths():
    assert not list((ROOT / "src").rglob("*vector_fit*"))
    manifest = load_catalog(CATALOG)
    assert (
        manifest.total_parts == manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts
    )
    for capability, floor in (
        ("has_spice", 74),
        ("has_ibis", 12),
        ("has_touchstone", 23),
        ("has_datasheet", 2109),
    ):
        assert len(query_parts(CATALOG, verdict="verified", **{capability: True})) >= floor

    # Staging archives belong in the raw inventory only.
    inventory = (DATA / "manifest.json").read_bytes()
    home = b"/Users" + b"/"
    archive = "ibis_touchstone_corpus_409/models/archives/repos"
    assert home not in inventory
    assert all(archive not in row["relpath"] for row in json.loads(inventory)["entries"])
    for path in CATALOG.rglob("*.json"):
        raw = path.read_bytes()
        assert home not in raw and archive.encode() not in raw
        # The missing visual metadata diagnostic names the retired reader.
        assert b"pdftotext" not in raw.replace(b"pdftotext retired", b"")
    metadata = json.loads((DATA / "raw_models/parts_metadata.json").read_bytes())
    for control in ("libv2_diode_tl431bqdbztg4_sot_23", "datasheet_1N4148W_SOD123_Diodes_clean"):
        assert metadata[control]["preserve_as_negative_control"] is True
        assert "terminal_roles" not in metadata[control]
        failed = get_part_bundle(CATALOG, control)
        assert failed.part_id == control and failed.overall_verdict == Verdict.FAILED
        assert all(not model.pin_binding_verified for model in failed.spice_models)
    official = get_part_bundle(CATALOG, "datasheet_1N4148W_SOD123_Diodes_official")
    assert official.overall_verdict == Verdict.VERIFIED and official.mpn == "1N4148W"


def test_runtime_models_and_physical_coverage():
    # Pinout holds require an explicit reason. Dropping a map cannot silently
    # shrink the set of matchable models.
    no_package = {"Diode", "Red", "Trans", "8550", "MBR2045CT"}
    missing_drawing = {"BB910", "SS14-E"}
    conflicting_package = {"1N4148", "2N3906", "BZT52C12", "BZT52C24", "SS24", "SS34"}
    incomplete_bridge = {"MB6S"}
    holds = no_package | missing_drawing | conflicting_package | incomplete_bridge
    bound = 0
    for entry in load_catalog(CATALOG).entries:
        raw = (CATALOG / entry.bundle_relpath).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry.bundle_sha256
        part = PartBundle.model_validate_json(raw)
        assert entry.part_id == part.part_id
        for group in (part.spice_models, part.touchstones):
            assert sum(m.verdict == Verdict.VERIFIED for m in group) <= 1
        for model in part.spice_models:
            source = DATA / model.model_provenance.source_path
            closure = model.transitive_closure_sha256
            assert closure[source.name] == model.model_provenance.sha256
            assert set(closure) == set(model.transitive_closure_files)
            for name, digest in closure.items():
                assert hashlib.sha256((source.parent / name).read_bytes()).hexdigest() == digest
            if model.verdict == Verdict.VERIFIED and not model.pin_binding_verified:
                assert part.mpn in holds
            if model.verdict != Verdict.VERIFIED or not part.package_pin_map:
                assert not model.pin_binding_verified
                continue
            assert model.ngspice_version == "ngspice-44.2" and model.pin_binding_verified
            physical = {n for binding in model.pin_bindings for n in binding.package_pin_numbers}
            assert physical == {p.pin_number for p in part.package_pin_map if p.role != "nc"}
            bound += 1
    assert bound >= 60


def test_choke_order_and_nonpassive_network():
    (hit,) = query_parts(CATALOG, search="DLW21SN900SQ2L")
    assert hit.has_behavioral_spice and hit.has_datasheet and hit.overall_verdict == Verdict.VERIFIED
    part = get_part_bundle(CATALOG, "dlw21sn900sq2l")
    assert part.part_id == hit.part_id and not part.touchstones
    (sheet,) = part.datasheets
    assert sheet.rating_scope == "family_envelope"
    assert (sheet.max_voltage_v, sheet.max_current_a, sheet.withstand_voltage_v) == (50, 0.33, 125)
    assert sheet.variant_ratings[part.mpn] == dict(
        max_voltage_v=50, max_current_a=0.33, withstand_voltage_v=125
    )
    (model,) = part.spice_models
    assert model.pin_binding_verified
    assert [(p.subckt_terminal, p.package_pin_numbers, p.reference_kind) for p in model.pin_bindings] == [
        ("1", ["1"], "package_pin"),
        ("2", ["2"], "package_pin"),
        ("3", ["4"], "package_pin"),
        ("4", ["3"], "package_pin"),
        ("5", [], "spice_ground_ref"),
    ]
    m = model.behavioral_measurements
    assert m["test_freq_hz"] == 1e8 and abs(m["isolation_a"]) <= 1e-7
    assert 0 < m["r_dc_ohm"] <= 0.35 and 0 < m["r_dc_2_ohm"] <= 0.35
    assert 70 <= m["z_cm_100mhz_ohm"] <= 120
    assert m["z_cm_100mhz_ohm"] >= 5 * m["z_dm_100mhz_ohm"] > 0
    quarantine = json.loads((CATALOG / "quarantine_manifest.json").read_bytes())
    assert any(
        e["source_path"].endswith("DLW21SN900SQ2.s4p") and "Non-passive" in e["reason"]
        for e in quarantine["entries"]
    )
