"""M3-5. Public lookups and conservation across package splits and merges."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path

import pytest

from preflight_library.parts_query import get_part_bundle, load_catalog, query_parts

DATA = Path(os.environ.get("PCB_DATA_DIR", Path(__file__).resolve().parents[2] / "pcb-data"))
CATALOG = DATA / "parts_library"


def test_m3_5_visual_sources_and_frozen_capabilities():
    manifest = load_catalog(CATALOG)
    assert (
        manifest.total_parts == manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts
    )
    ledger = (CATALOG / "m3_baseline_digest_ledger.json").read_bytes()
    assert (
        hashlib.sha256(ledger).hexdigest()
        == "da03fe707a0dbcc9b4c6c109df8814a7a80ba0df4e17c3e94bcea3fe7c7a2488"
    )
    # Check evidence through public serialized artifacts, independently of the B1 builder.
    sources, verified, oem = set(), set(), set()
    methods = Counter()
    dual = noted = 0
    for entry in manifest.entries:
        raw = (CATALOG / entry.bundle_relpath).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry.bundle_sha256
        data = json.loads(raw)
        noted += bool(data["engineering_notes"] or any(s["engineering_notes"] for s in data["datasheets"]))
        for ep in data["ibis_endpoints"]:
            dual += bool(ep["pullup_r_on_ohm"] and ep["pulldown_r_on_ohm"])
        for ds in data["datasheets"]:
            methods[ds["extraction_method"]] += 1
            pdf = ds["pdf_provenance"]
            if pdf["source_path"].startswith("raw_models/oem_fetched_pdfs/"):
                assert pdf["source_kind"] == "official_oem" and pdf["rights_tag"] == "oem_public_unspecified"
                if ds["verdict"] == "VERIFIED":
                    oem.add(pdf["sha256"])
        for kind, field, key in (
            ("datasheet", "datasheets", "pdf_provenance"),
            ("spice", "spice_models", "model_provenance"),
            ("ibis", "ibis_endpoints", "ibis_provenance"),
            ("touchstone", "touchstones", "touchstone_provenance"),
        ):
            for spec in data[field]:
                identity = kind, spec[key]["sha256"]
                sources.add(identity)
                if spec["verdict"] == "VERIFIED":
                    verified.add(identity)
        for note in data["notes"]:
            if note.startswith("{") and '"visual_metadata_sha256"' in note:
                sources.add(("datasheet", json.loads(note)["source"]["sha256"]))
    for row in json.loads((CATALOG / "quarantine_manifest.json").read_bytes())["entries"]:
        sources.add((row["modality"], row["sha256"]))
    for row in json.loads(ledger)["entries"]:
        eligible = verified if row["verdict"] == "VERIFIED" else sources
        assert (row["modality"], row["source_sha256"]) in eligible, row
    assert set(methods) == {"method_b2_hybrid_vision"} and methods["method_b2_hybrid_vision"] >= 2345
    assert dual >= 814 and noted >= 2264
    index = DATA / "raw_models/oem_fetched_pdfs/datasheet_source_index.json"
    new = json.loads(index.read_bytes())
    assert len(new) >= 13 and all(item["sha256"] in oem for item in new)


def test_variant_ratings_and_semantic_queries():
    (bridge,) = query_parts(CATALOG, search="GBJ2506", verdict="verified", has_datasheet=True)
    (sheet,) = get_part_bundle(CATALOG, bridge.part_id).datasheets
    assert sheet.rating_scope == "family_envelope" and sheet.max_voltage_v == 1000
    assert sheet.variant_ratings["GBJ2506"] == {"max_voltage_v": 600, "max_current_a": 25}
    assert query_parts(CATALOG, mpn="ADS1115IDGSR", verdict="verified", has_ibis=True)
    (hit,) = query_parts(CATALOG, mpn="TL431", verdict="verified", has_spice=True)
    (shunt,) = get_part_bundle(CATALOG, hit.part_id).spice_models
    assert shunt.pin_binding_verified
    assert 4.8 <= shunt.behavioral_measurements["vout_v"] <= 5.2
    assert 2.37 <= shunt.behavioral_measurements["vout_unity_v"] <= 2.62


@pytest.mark.parametrize("mpn", ["AMS1117", "DS18B20", "MMBT3904", "S8050"])
def test_same_mpn_different_manufacturers(mpn):
    hits = [e for e in query_parts(CATALOG, mpn=mpn) if e.mpn == mpn]
    assert len({e.manufacturer for e in hits}) >= 2
    assert len({e.part_id for e in hits}) == len(hits)
    with pytest.raises(KeyError):
        get_part_bundle(CATALOG, mpn)
