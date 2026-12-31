"""Operating sidecar checks against deterministic fixtures and the authoritative PCB corpus."""

import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest

from field_extractor.roi_crop import terminal_group
from geometry_compiler.compiler import compile_board
from preflight_library.easyeda_importer import import_easyeda_project_to_board_irs, import_easyeda_to_board_ir
from preflight_library.kicad_gerber_importer import import_gerber_dir_to_board_ir
from preflight_library.operating_contract import (
    _stub_artwork,
    bind_gerber_stub_short_contract,
    compile_operating_contract,
    prepare_preflight_packet,
    summarize_execution_readiness,
    validate_operating_contract,
)
from schemas import board_ir as ir
from schemas import operating_contract as oc

DATA = Path(os.environ.get("PCB_DATA_DIR", Path(sys.prefix).parent / "pcb-data"))
PROJECTS = DATA / "boards/corpus_152_en/Projects"
CATALOG = DATA / "parts_library"
STUB = DATA / "hardware_benchmarks/gerber2ems/examples/stub_short/fab"
EVIDENCE = oc.EvidenceCitation(
    source_kind="engineering_analysis",
    reference="unit test",
    rationale="Declared test envelope only, no hardware safety certification",
)


def archive(key):
    (path,) = PROJECTS.glob(key + "-*.zip")
    return path


def digest(board):
    return sha256(ir.dumps_canonical_board_ir(board)).hexdigest()


def component(board, ref):
    (comp,) = [c for c in board.components if c.refdes == ref]
    return comp


def domain(i, name, nets, mv):
    return ir.VoltageDomainSpec(
        domain_id=i,
        name=name,
        net_ids=nets,
        min_voltage_mv=min(0, mv),
        max_voltage_mv=mv,
        nominal_voltage_mv=mv,
        is_mains_or_hv=mv > 60_000,
    )


def synthetic(mv=12_000, *, names=("VIN", "GND"), er=4_400_000, part="IC"):
    def point(x, y):
        return ir.PointNm(x_nm=x, y_nm=y)

    stackup = ir.StackupSpec(
        layers=[
            ir.LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35000, z_bottom_nm=1000000),
            ir.LayerSpec(
                layer_id=2, name="FR4", kind="dielectric", thickness_nm=1000000, z_bottom_nm=0, er_ppm=er
            ),
        ]
    )
    components = []
    for i, ref in enumerate(("U1", "J1"), 1):
        center = point(i * 1000000, 1000000)
        pads = [
            ir.PadSpec(
                pad_id=2 * i - 2 + n,
                component_id=i,
                pin_id=n,
                logical_pin_group_id=n,
                pin_number=str(n),
                net_id=n,
                layer_ids=[1],
                center=point(center.x_nm, n * 1000000),
                shape="rect",
                width_nm=200000,
                height_nm=200000,
            )
            for n in (1, 2)
        ]
        components.append(
            ir.ComponentInstance(
                component_id=i,
                refdes=ref,
                part_id=part if i == 1 else "connector",
                center=center,
                side="top",
                pads=pads,
            )
        )
    return ir.BoardIR(
        board_id="test",
        source_format="synthetic",
        stackup=stackup,
        components=components,
        outline=ir.BoardOutline(
            outer_ring=[point(0, 0), point(4000000, 0), point(4000000, 4000000), point(0, 4000000)]
        ),
        nets=[
            ir.NetSpec(net_id=i, name=name, is_ground=i == 2, is_power=i == 1)
            for i, name in enumerate(names, 1)
        ],
        voltage_domains=ir.VoltageDomainMap(
            voltage_regime="SELV_NO_BARRIER" if mv <= 60000 else "UNSPECIFIED",
            domains=[domain(1, "input", [1], mv), domain(2, "return", [2], 0)],
        ),
    )


def contract(board, *, source=None, ref="J1", inputs=None, mv=12000, mapping=None, catalog=None, **updates):
    mapping = mapping or board.voltage_domains
    member = "synthetic"
    if source:
        with ZipFile(source) as z:
            (member,) = [n for n in z.namelist() if n.endswith(".epro2")]
    return oc.OperatingContract(
        status="sealed",
        source_ref=oc.BoardSourceRef(
            archive_relpath=source.relative_to(DATA).as_posix() if source else "test",
            archive_sha256=sha256(source.read_bytes() if source else b"test").hexdigest(),
            project_member=member,
            pcb_ordinal=1,
            scenario_id="fixture",
        ),
        imported_board_ir_sha256=digest(board),
        catalog_manifest_sha256=sha256(
            (catalog / "catalog_manifest.json").read_bytes() if catalog else b""
        ).hexdigest(),
        voltage_domains=mapping,
        voltage_regime=mapping.voltage_regime,
        supply_entry_evidence=oc.SupplyEntryEvidence(
            input_refdes=[ref],
            input_nets=inputs or [board.nets[0].name],
            max_source_voltage_mv=mv,
            evidence=EVIDENCE,
        ),
        isolation_boundary_review=oc.IsolationBoundaryReview(
            slot_dispositions=[
                oc.SlotDisposition(
                    slot_id=s.slot_id, kind="mechanical_mounting", rationale="Test mechanical disposition"
                )
                for s in board.outline.milled_slots
            ],
            component_dispositions=[],
            summary_rationale="Explicit test boundary review",
        ),
        **updates,
    )


def terms(comp, start=1):
    return [
        ir.TerminalGroupSpec(
            terminal_group_id=i,
            name=f"{comp.refdes}-{p.pin_number}",
            component_id=comp.component_id,
            logical_pin_group_id=p.logical_pin_group_id,
            net_id=p.net_id,
            launch_layer_id=p.layer_ids[0],
            role="load" if i % 2 else "return",
        )
        for i, p in enumerate(comp.pads, start)
    ]


def binding(**fields):
    return oc.ComponentOperatingSpec(refdes="U1", evidence=EVIDENCE, **fields)


def violations(board, case, **kwargs):
    return [e for e in validate_operating_contract(board, case, **kwargs) if e.status == "VIOLATED"]


@pytest.mark.parametrize(
    "name", ["/Schematic_A.png", "project/../Schematic_A.png", r"project\Schematic_A.png"]
)
def test_packet_rejects_unsafe_members_before_import(tmp_path, name):
    path = tmp_path / "unsafe.zip"
    with ZipFile(path, "w") as z:
        z.writestr(name, b"spoof")
    with pytest.raises(ValueError, match="Unsafe ZIP member path"):
        prepare_preflight_packet(path)


@pytest.mark.parametrize(
    "key,expected",
    [
        ("L3-51", {"J1"}),
        ("L3-81", {"EC1", "F1", "C3", "AC-DC电源20.V-AD原理图"}),
        ("L3-88", {"FU1", "EC1"}),
        ("L2-21", {"U1", "U13"}),
        ("L2-50", set()),
        ("L4-110", set()),
        ("L4-120", set()),
        ("L6-150", set()),
    ],
)
def test_selv_without_bom(key, expected):
    path = archive(key)
    board = import_easyeda_to_board_ir(path)
    mapping = ir.VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[domain(1, "SELV_12V", [n.net_id for n in board.nets], 12000)],
    )
    case = contract(board, source=path, ref=board.components[0].refdes, mapping=mapping)
    errors = violations(board, case, bom_rows=None)
    if expected:
        assert expected <= {e.target for e in errors if e.study == "safety"}
        with pytest.raises(ValueError, match="safety .*imported part"):
            compile_operating_contract(board, case, bom_rows=None)
    else:
        assert not errors


@pytest.mark.parametrize("mpn", ["LKMD0901V181MF", "C0603V102KDRAC7867", "0603V"])
def test_leading_zero_codes_are_not_voltages(mpn):
    board = synthetic(part=mpn)
    row = {"Designator": "C24", "Name": "180uF", "Manufacturer Part": mpn}
    assert not violations(board, contract(board), bom_rows=[row])


@pytest.mark.parametrize("label", ["0.5KV", "250V", "400V", "450V", "1KV"])
def test_imported_voltage_labels_contradict_selv(label):
    board = synthetic(part=label)
    with pytest.raises(ValueError, match="safety U1: .*imported part"):
        compile_operating_contract(board, contract(board))


def test_duplicate_component_dispositions_are_structural_errors():
    board = synthetic()
    case = contract(board)
    role = oc.IsolationComponentDisposition(refdes="U1", role="non_isolating", rationale="Fixture")
    review = case.isolation_boundary_review.model_copy(update=dict(component_dispositions=[role, role]))
    with pytest.raises(ValueError, match="structural U1: Repeated component disposition"):
        compile_operating_contract(board, case.model_copy(update=dict(isolation_boundary_review=review)))


def test_l2_21_both_safety_layers_and_barrier_control(tmp_path):
    path = archive("L2-21")
    packet = prepare_preflight_packet(path, catalog_dir=CATALOG, extract_previews_dir=tmp_path)
    board = import_easyeda_to_board_ir(path)
    assert packet["imported_board_ir_sha256"] == digest(board)
    assert packet["milled_slot_ids"] == list(range(1, 9))
    assert {"L", "N", "340V"} <= set(packet["net_names"])
    hit = packet["catalog_matches"]["U1"][0]
    assert {
        "part_id",
        "rating_scope",
        "ratings",
        "has_behavioral_spice",
        "has_verified_touchstone",
        "has_verified_ibis",
    } <= hit.keys()
    assert hit["ratings"]
    with ZipFile(path) as z:
        assert packet["schematic_members"]
        for name in packet["schematic_members"]:
            assert (tmp_path / Path(name).name).read_bytes() == z.read(name)
    false_map = ir.VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[domain(1, "SELV_12V", [n.net_id for n in board.nets], 12000)],
    )
    proposed = contract(board, source=path, ref="P1", inputs=["+12V", "GND"], mapping=false_map)
    review = proposed.isolation_boundary_review.model_copy(update=dict(slot_dispositions=[]))
    false = proposed.model_copy(update=dict(isolation_boundary_review=review))
    bom = packet["bom_rows"]
    errors = violations(board, false, bom_rows=bom)
    assert len([e for e in errors if e.study == "safety" and "mechanical_mounting" in e.detail]) == 8
    assert any(e.target == "340V" for e in errors)
    assert any(e.target == "U13" and "L and N" in e.detail for e in errors)
    assert {"U1", "U7", "U13"} <= {e.target for e in errors if "BOM" in e.detail}
    slots = proposed.isolation_boundary_review.slot_dispositions
    review = review.model_copy(
        update=dict(slot_dispositions=[slots[0].model_copy(update=dict(kind="creepage_slot")), *slots[1:]])
    )
    assert any(
        e.target == "slot:1"
        for e in violations(board, false.model_copy(update=dict(isolation_boundary_review=review)))
    )
    with pytest.raises(ValueError, match="mechanical_mounting"):
        compile_operating_contract(board, false, bom_rows=bom)
    assert any(e.target == "340V" for e in violations(board, proposed))

    # Synthetic barrier dimensions exercise projection only. No IEC compliance is inferred.
    net = {n.name: n.net_id for n in board.nets}
    hv = [net[k] for k in ("L", "N", "340V", "D4_2", "SUN+", "SUN-")]
    mapping = ir.VoltageDomainMap(
        voltage_regime="BARRIER_RATED",
        domains=[domain(1, "primary", hv, 340000), domain(2, "secondary", [net["+12V"], net["GND"]], 12000)],
    )
    barrier = ir.GalvanicBarrierSpec(
        barrier_id=1,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=3000000,
        min_creepage_nm=4000000,
        min_dti_nm=400000,
        working_voltage_peak_mv=340000,
    )
    rated = contract(
        board,
        source=path,
        ref="U5",
        inputs=["L", "N"],
        mv=340000,
        mapping=mapping,
        galvanic_barriers=[barrier],
    )
    review = rated.isolation_boundary_review.model_copy(
        update=dict(
            slot_dispositions=[
                d.model_copy(update=dict(kind="creepage_slot", rationale="Barrier test slot"))
                for d in rated.isolation_boundary_review.slot_dispositions
            ],
            component_dispositions=[
                oc.IsolationComponentDisposition(refdes=ref, role=role, rationale="BOM and L/N input")
                for ref, role in (
                    ("U13", "isolated_converter"),
                    ("U1", "mains_bridge"),
                    ("U2", "mains_bridge"),
                    ("U3", "mains_bridge"),
                )
            ],
        )
    )
    compiled, _ = compile_operating_contract(
        board, rated.model_copy(update=dict(isolation_boundary_review=review)), bom_rows=bom
    )
    assert compiled.voltage_domains.galvanic_barriers == [barrier]
    ir.validate_board_ir_integrity(compiled)


@pytest.mark.parametrize("field", ["supply_entry_evidence", "isolation_boundary_review"])
def test_evidence_is_mandatory_without_heuristics(field):
    board = synthetic()
    clean = contract(board)
    assert not violations(board, clean)
    with pytest.raises(ValueError, match=field):
        compile_operating_contract(board, clean.model_copy(update={field: None}))
    with pytest.raises(ValueError, match="sealed"):
        compile_operating_contract(board, clean.model_copy(update=dict(status="draft")))


@pytest.mark.parametrize(
    "label", ["AC_L", "ac_n", "MAINS", "HV_BUS", "BUS_61V", "220V", "+120V", "240VAC", "110V", "230V"]
)
def test_contradictory_net_names(label):
    board = synthetic(names=(label, "GND"))
    assert any(e.study == "safety" and e.target == label for e in violations(board, contract(board)))


@pytest.mark.parametrize(
    "label", ["GBJ2506", "450V", "AC-DC", "optocoupler", "line choke", "FKSI12V2A", "200 V bulk capacitor"]
)
def test_bom_alone_can_contradict_selv(label):
    board = synthetic()
    with pytest.raises(ValueError, match="BOM"):
        compile_operating_contract(board, contract(board), bom_rows=[{"Name": label}])


def test_selv_threshold_paired_nets_and_review_role():
    board = synthetic(60000, names=("60V", "GND"))
    assert not violations(board, contract(board, mv=60000))
    assert violations(board, contract(board, mv=60001))
    pair = synthetic(names=("L", "N"))
    assert any("paired" in e.detail for e in violations(pair, contract(pair)))
    case = contract(board)
    role = oc.IsolationComponentDisposition(refdes="U1", role="transformer", rationale="Boundary")
    review = case.isolation_boundary_review.model_copy(update=dict(component_dispositions=[role]))
    assert any(
        "transformer" in e.detail
        for e in violations(board, case.model_copy(update=dict(isolation_boundary_review=review)))
    )


def test_l2_50_exact_source_preserves_224_links_and_flags():
    path = archive("L2-50")
    board = import_easyeda_to_board_ir(path)
    packet = prepare_preflight_packet(path)
    assert packet["archive_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert packet["imported_board_ir_sha256"] == digest(board)
    assert packet["pick_and_place_rows"] and packet["connectivity_rows"] and packet["bom_rows"]
    net = {n.name: n.net_id for n in board.nets}
    signals = sorted(set(net.values()) - {net["GND"], net["VBAT"]})
    mapping = ir.VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[
            domain(1, "ground", [net["GND"]], 0),
            domain(2, "battery", [net["VBAT"]], 12000),
            domain(3, "SELV_signals", signals, 12000),
        ],
    )
    case = contract(
        board,
        source=path,
        ref="DCOUT2",
        inputs=["VBAT", "GND"],
        mapping=mapping,
        terminals=terms(component(board, "C20")),
    )
    # R0603 followed by Viking, and ERJ6RBD2001V, must not become high-voltage evidence.
    compiled, receipt = compile_operating_contract(board, case, bom_rows=packet["bom_rows"])
    assert receipt.preserved_expected_links == len(board.contract.expected_net_pins) == 224
    assert compiled.contract.expected_net_pins == board.contract.expected_net_pins
    assert {n.name for n in compiled.nets if n.is_ground} == {"GND"}
    assert {n.name for n in compiled.nets if n.is_power} == {"VBAT"}
    assert digest(board) == receipt.imported_board_ir_sha256
    assert digest(compiled) == receipt.compiled_board_ir_sha256
    m1 = import_easyeda_to_board_ir(DATA / "boards/milestone1/l2_50.epro2")
    assert digest(m1) != digest(board)
    with pytest.raises(ValueError, match="imported_board_ir_sha256"):
        compile_operating_contract(m1, case)


def test_l4_120_c15_requires_all_dielectrics():
    path = archive("L4-120")
    board = import_easyeda_to_board_ir(path)
    c15 = component(board, "C15")
    pos, neg = terms(c15)
    names = {n.net_id: n.name for n in board.nets}
    assert [names[t.net_id] for t in (pos, neg)] == ["+1V2", "GND"]
    port = ir.PdnPortContract(
        port_id="C15",
        supply_net_id=pos.net_id,
        return_net_id=neg.net_id,
        pos_terminal=1,
        neg_terminal=2,
        decap_component_ids=[c15.component_id],
    )
    mapping = ir.VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[
            domain(1, "ground", [neg.net_id], 0),
            domain(2, "core", [pos.net_id], 1200),
            domain(3, "SELV_signals", sorted(set(names) - {pos.net_id, neg.net_id}), 5000),
        ],
    )
    case = contract(
        board,
        source=path,
        ref="USB1",
        inputs=["+5V", "GND"],
        mv=5000,
        mapping=mapping,
        terminals=[pos, neg],
        pdn_ports=[port],
    )
    layers = [layer for layer in board.stackup.layers if layer.kind == "dielectric"]
    assert len(layers) == 3 and all(layer.er_ppm is None for layer in layers)
    evidence = oc.EvidenceCitation(
        source_kind="fab_stackup",
        reference="https://jlcpcb.com/impedance",
        rationale="Native JLC04161H-7628 preference. Assume prepreg Dk 4.4, core Dk 4.6 and FR4 loss tangent 0.02.",
    )
    overrides = [
        oc.DielectricOverrideSpec(
            layer_id=layer.layer_id,
            material="JLC04161H-7628",
            er_ppm=4400000 if layer.name.startswith("7628") else 4600000,
            tan_delta_ppm=20000,
            evidence=evidence,
        )
        for layer in layers
    ]
    for subset in ([], overrides[:-1]):
        with pytest.raises(ValueError, match="er_ppm"):
            compile_operating_contract(board, case.model_copy(update=dict(dielectric_overrides=subset)))
    # The PZ254V-11-03P connector code must not be treated as a 254 V rating.
    result, _ = compile_operating_contract(
        board,
        case.model_copy(update=dict(dielectric_overrides=overrides)),
        bom_rows=prepare_preflight_packet(path)["bom_rows"],
    )
    assert [x.er_ppm for x in result.stackup.layers if x.kind == "dielectric"] == [4400000, 4600000, 4400000]
    assert {e.affected_ids[0] for e in result.preflight_audit if e.code == "ASSUMED_DIELECTRIC"} == {2, 4, 6}
    assert all(layer.er_ppm is None for layer in layers)
    assert result.contract.pdn_ports == [port]


@pytest.fixture
def catalog(tmp_path):
    """Reproduce the ruling's rating scopes locally, without changing the pre-Wave-4 library."""
    entries = []
    for key, mpn, category, fields in (
        (
            "yangjie",
            "GBJ2506",
            "bridge_rectifier",
            dict(
                rating_scope="family_envelope",
                max_voltage_v=1000.0,
                variant_ratings={"GBJ2510": {"max_voltage_v": 1000.0}},
            ),
        ),
        (
            "murata",
            "DLW21SN900SQ2L",
            "cm_choke",
            dict(
                rating_scope="family_envelope",
                max_voltage_v=125.0,
                withstand_voltage_v=125.0,
                max_current_a=0.4,
                r_theta_jb_k_per_w=12.25,
                r_theta_jc_bot_k_per_w=1.7,
                r_theta_jc_top_k_per_w=2.5,
                tj_max_k=423.15,
                variant_ratings={"DLW21SN900SQ2L": {"max_voltage_v": 50.0, "max_current_a": 0.33}},
            ),
        ),
        (
            "opto",
            "TestOpto",
            "optocoupler",
            dict(rating_scope="variant_exact", max_voltage_v=80.0, withstand_voltage_v=5000.0),
        ),
        (
            "family",
            "TestBridge",
            "bridge_rectifier",
            dict(
                rating_scope="family_envelope",
                max_voltage_v=None,
                variant_ratings={"GBJ2506": {"max_voltage_v": 600.0}},
            ),
        ),
        (
            "variant",
            "TestVariant",
            "isolator",
            dict(rating_scope="family_envelope", variant_ratings={"A": {"withstand_voltage_v": 200.0}}),
        ),
        ("bulk", "TestCap", "bulk_cap", dict(rating_scope="variant_exact", max_voltage_v=200.0)),
        ("withstand", "TestIso", "test", dict(rating_scope="variant_exact", withstand_voltage_v=125.0)),
    ):
        common = dict(
            part_id=key,
            mpn=mpn,
            manufacturer="test",
            category=category,
            package_name="fixture",
            provenance_tier="vendor_verified",
            overall_verdict="VERIFIED",
        )
        source = dict(
            source_kind="internal_authored",
            source_name="fixture",
            source_path="fixture",
            sha256=sha256(key.encode()).hexdigest(),
            rights_tag="redistributable",
        )
        sheet = dict(
            pdf_provenance=source,
            package_name="fixture",
            extraction_method="manual_verified",
            total_pages=1,
            verdict="VERIFIED",
            **fields,
        )
        bundle = dict(**common, datasheets=[sheet], aliases=["shared", f"test-{key}"])
        raw = json.dumps(bundle).encode()
        name = f"{key}.json"
        (tmp_path / name).write_bytes(raw)
        entries.append(
            dict(
                **common,
                bundle_sha256=sha256(raw).hexdigest(),
                bundle_relpath=name,
                has_datasheet=True,
                has_behavioral_spice=False,
                has_verified_ibis=False,
                has_verified_touchstone=False,
            )
        )
    (tmp_path / "catalog_manifest.json").write_text(
        json.dumps(
            dict(
                entries=entries,
                total_parts=len(entries),
                verified_parts=len(entries),
                failed_parts=0,
                inconclusive_parts=0,
            )
        )
    )
    return tmp_path


def status(entries, study, detail):
    (entry,) = [e for e in entries if e.target == "U1" and e.study == study and detail in e.detail]
    return entry.status


def test_gbj_family_envelope_held_then_cited(catalog):
    board = synthetic(340000, part="GBJ2506")
    spec = binding(part_id="GBJ2506")
    case = contract(board, catalog=catalog, mv=340000, component_bindings=[spec])
    result, receipt = compile_operating_contract(board, case, catalog_dir=catalog)
    assert component(result, "U1").part_id == "yangjie"
    assert (
        receipt.catalog_manifest_sha256
        == sha256((catalog / "catalog_manifest.json").read_bytes()).hexdigest()
    )
    assert status(receipt.study_validations, "dc", "voltage_mv") == "MISSING_EVIDENCE_HELD"
    assert status(receipt.study_validations, "dc", "current_ua") == "NOT_APPLICABLE"
    cited = spec.model_copy(update=dict(variant_max_voltage_mv=600000))
    case = case.model_copy(update=dict(component_bindings=[cited]))
    assert (
        status(validate_operating_contract(board, case, catalog_dir=catalog), "dc", "voltage_mv")
        == "VERIFIED_WITHIN_LIMIT"
    )
    below = spec.model_copy(update=dict(variant_max_voltage_mv=339999))
    with pytest.raises(ValueError, match="voltage_mv"):
        compile_operating_contract(
            board, case.model_copy(update=dict(component_bindings=[below])), catalog_dir=catalog
        )


def test_murata_variant_rejects_80v_and_holds_withstand_only(catalog):
    board = synthetic(80000)
    case = contract(board, mv=80000, catalog=catalog, component_bindings=[binding(part_id="DLW21SN900SQ2L")])
    with pytest.raises(ValueError, match="limit=50000"):
        compile_operating_contract(board, case, catalog_dir=catalog)
    case = case.model_copy(update=dict(component_bindings=[binding(part_id="TestIso")]))
    assert (
        status(validate_operating_contract(board, case, catalog_dir=catalog), "dc", "voltage_mv")
        == "MISSING_EVIDENCE_HELD"
    )


def rail_case(board, catalog, current):
    load, ret = terms(component(board, "U1"))
    src, gnd = terms(component(board, "J1"), 3)
    src = src.model_copy(update=dict(role="source"))
    rail = ir.DcRailContract(
        rail_id="input",
        supply_net_id=1,
        return_net_id=2,
        source_terminals=[3],
        load_terminals=[1],
        return_terminals=[2, 4],
        load_current_ua=current,
        source_voltage_mv=12000,
    )
    return contract(
        board,
        catalog=catalog,
        component_bindings=[binding(part_id="test-murata", dissipation_uw=5000000)],
        terminals=[src, gnd, load, ret],
        dc_rails=[rail],
    )


def test_murata_current_boundary_and_catalog_thermal_units(catalog):
    board = synthetic()
    case = rail_case(board, catalog, 330000)
    compiled, receipt = compile_operating_contract(board, case, catalog_dir=catalog)
    u1 = component(compiled, "U1")
    assert (u1.r_theta_jb_mk_per_w, u1.tj_max_mk, u1.dissipation_uw) == (12250, 423150, 5000000)
    assert status(receipt.study_validations, "thermal", "r_theta_jb") == "VERIFIED_WITHIN_LIMIT"
    assert status(receipt.study_validations, "dc", "current_ua") == "VERIFIED_WITHIN_LIMIT"
    with pytest.raises(ValueError, match="current_ua"):
        compile_operating_contract(board, rail_case(board, catalog, 330001), catalog_dir=catalog)
    tighter = binding(part_id="murata", variant_max_current_ua=300000)
    with pytest.raises(ValueError, match="limit=300000"):
        compile_operating_contract(
            board, case.model_copy(update=dict(component_bindings=[tighter])), catalog_dir=catalog
        )


@pytest.mark.parametrize("key", ["opto", "family", "variant"])
def test_verified_hv_ratings_contradict_selv(catalog, key):
    board = synthetic(part=key)
    case = contract(board, catalog=catalog)
    with pytest.raises(ValueError, match=f"safety U1: .*verified HV part {key}"):
        compile_operating_contract(board, case, catalog_dir=catalog)


def test_binding_cannot_mask_imported_voltage(catalog):
    board = synthetic(part="220V")
    case = contract(board, catalog=catalog, component_bindings=[binding(part_id="murata")])
    with pytest.raises(ValueError, match="imported part 220V"):
        compile_operating_contract(board, case, catalog_dir=catalog)


def test_catalog_hv_control_and_hash_mismatch(catalog):
    board = synthetic(part="TestCap")
    case = contract(board, catalog=catalog)
    assert any(
        e.study == "safety" and "verified HV" in e.detail
        for e in violations(board, case, catalog_dir=catalog)
    )
    board = synthetic()
    case = contract(board, catalog=catalog)
    with pytest.raises(ValueError, match="catalog_manifest_sha256"):
        compile_operating_contract(
            board, case.model_copy(update=dict(catalog_manifest_sha256="0" * 64)), catalog_dir=catalog
        )
    (catalog / "bulk.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="bulk.json"):
        compile_operating_contract(board, case, catalog_dir=catalog)


@pytest.mark.parametrize("key", ["missing", "SHARED"])
def test_catalog_binding_must_be_unique_and_resolvable(catalog, key):
    board = synthetic()
    case = contract(board, catalog=catalog, component_bindings=[binding(part_id=key)])
    for directory in (catalog, None):
        with pytest.raises(ValueError, match="part_id"):
            compile_operating_contract(board, case, catalog_dir=directory)


def test_thermal_monitored_missing_invalid_and_projected():
    board = synthetic()
    thermal = ir.ThermalContract(monitored_component_ids=[1])
    boundary = ir.ThermalBoundarySpec(ambient_temp_mk=303150)
    case = contract(board, thermal_contract=thermal, thermal_boundary=boundary)
    assert (
        status(validate_operating_contract(board, case), "thermal", "r_theta_jb") == "MISSING_EVIDENCE_HELD"
    )
    fields = dict(
        dissipation_uw=9000000,
        tj_max_mk=410000,
        r_theta_jc_top_mk_per_w=10000,
        r_theta_jc_bot_mk_per_w=9000,
        power_temp_coeff_ppm_per_k=125,
        thermal_pad_group_id=1,
        height_nm=900000,
    )
    dissipating = contract(board, component_bindings=[binding(**fields)])
    assert (
        status(validate_operating_contract(board, dissipating), "thermal", "r_theta_jb")
        == "MISSING_EVIDENCE_HELD"
    )
    fields["r_theta_jb_mk_per_w"] = 16000
    spec = binding(**fields)
    bad = spec.model_copy(update=dict(r_theta_jb_mk_per_w=0))
    assert (
        status(
            violations(board, case.model_copy(update=dict(component_bindings=[bad]))), "thermal", "r_theta_jb"
        )
        == "VIOLATED"
    )
    with pytest.raises(ValueError, match="r_theta_jb"):
        compile_operating_contract(board, case.model_copy(update=dict(component_bindings=[bad])))
    compiled, _ = compile_operating_contract(board, case.model_copy(update=dict(component_bindings=[spec])))
    assert compiled.thermal_boundary == boundary and compiled.contract.thermal == thermal
    assert {key: getattr(component(compiled, "U1"), key) for key in fields} == fields
    assert component(board, "U1").dissipation_uw == 0


def test_noop_bytes_and_union_are_lossless_and_replayable():
    board = synthetic()
    old = ir.SchematicAndTerminalContract(
        expected_net_pins=[ir.NetPinLink(component_id=2, logical_pin_group_id=1, net_id=1)],
        nc_pins=[ir.NcPinSpec(component_id=2, logical_pin_group_id=2)],
        pin_equivalence_classes=[
            ir.PinEquivalenceClass(class_id=1, component_id=1, logical_pin_group_ids=[1, 2])
        ],
        instance_equivalence_groups=[ir.InstanceEquivalenceGroup(group_id=1, component_ids=[1, 2])],
        thermal=ir.ThermalContract(study_id="existing"),
    )
    board = board.model_copy(update=dict(contract=old, thermal_boundary=ir.ThermalBoundarySpec()))
    before = ir.dumps_canonical_board_ir(board)
    noop = contract(board)
    result, receipt = compile_operating_contract(board, noop)
    assert ir.dumps_canonical_board_ir(result) == before
    assert receipt.imported_board_ir_sha256 == receipt.compiled_board_ir_sha256
    case = noop.model_copy(update=dict(terminals=terms(component(board, "U1"))))
    compiled, receipt = compile_operating_contract(board, case)
    assert receipt.preserved_expected_links == 1
    assert len(compiled.contract.expected_net_pins) == 3
    assert compiled.contract.expected_net_pins[:1] == old.expected_net_pins
    for key in ("nc_pins", "pin_equivalence_classes", "instance_equivalence_groups", "thermal"):
        assert getattr(compiled.contract, key) == getattr(old, key)
    assert ir.dumps_canonical_board_ir(board) == before
    raw = json.dumps(case.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    assert receipt.operating_contract_sha256 == sha256(raw).hexdigest()
    assert compile_operating_contract(board, oc.OperatingContract.model_validate_json(raw)) == (
        compiled,
        receipt,
    )


def test_empty_overlay_reuses_map_and_catalog_lookup_does_not_mutate_noop(catalog):
    board = synthetic(part="DLW21SN900SQ2L")
    thermal = ir.ThermalContract(monitored_component_ids=[1])
    imported = board.model_copy(update=dict(contract=ir.SchematicAndTerminalContract(thermal=thermal)))
    empty = ir.VoltageDomainMap(voltage_regime="SELV_NO_BARRIER")
    case = contract(imported, catalog=catalog, mapping=empty)
    compiled, receipt = compile_operating_contract(imported, case, catalog_dir=catalog)
    assert ir.dumps_canonical_board_ir(compiled) == ir.dumps_canonical_board_ir(imported)
    assert status(receipt.study_validations, "thermal", "r_theta_jb") == "VERIFIED_WITHIN_LIMIT"
    # Requesting the study on an unbound board does project verified thermal evidence.
    added = contract(board, catalog=catalog, thermal_contract=thermal)
    result, _ = compile_operating_contract(board, added, catalog_dir=catalog)
    assert component(result, "U1").r_theta_jb_mk_per_w == 12250


def test_reject_dangling_references_and_terminal_conflicts():
    board = synthetic()
    case = contract(board)
    pos, neg = terms(component(board, "U1"))
    port = ir.PdnPortContract(port_id="p", supply_net_id=1, return_net_id=2, pos_terminal=1, neg_terminal=2)
    bad = oc.SlotDisposition(slot_id=5, kind="mechanical_mounting", rationale="absent")
    for update in (
        dict(component_bindings=[binding().model_copy(update=dict(refdes="absent"))]),
        dict(component_bindings=[binding(thermal_pad_group_id=9)]),
        dict(terminals=[pos.model_copy(update=dict(net_id=3))]),
        dict(terminals=[pos.model_copy(update=dict(launch_layer_id=2))]),
        dict(terminals=[pos.model_copy(update=dict(logical_pin_group_id=7))]),
        dict(terminals=[pos, pos]),
        dict(terminals=[pos], pdn_ports=[port]),
        dict(terminals=[pos, neg], pdn_ports=[port.model_copy(update=dict(pos_terminal=2))]),
        dict(thermal_contract=ir.ThermalContract(monitored_component_ids=[999])),
        dict(supply_entry_evidence=case.supply_entry_evidence.model_copy(update=dict(input_nets=["absent"]))),
        dict(
            isolation_boundary_review=case.isolation_boundary_review.model_copy(
                update=dict(slot_dispositions=[bad])
            )
        ),
        dict(
            dielectric_overrides=[
                oc.DielectricOverrideSpec(
                    layer_id=1, er_ppm=1, tan_delta_ppm=0, material="FR4", evidence=EVIDENCE
                )
            ]
        ),
    ):
        with pytest.raises(ValueError, match="structural"):
            compile_operating_contract(board, case.model_copy(update=update))


def test_si_and_rf_require_dielectrics_and_merge_with_existing_ports():
    board = synthetic(er=None)
    route = ir.SiRouteContract(
        route_id="A", net_id=1, reference_net_ids=[2], layer_id=1, trace_width_nm=100000, length_nm=1000000
    )
    rf = ir.RfPortContract(port_id="Z", feed_net_id=1, return_net_id=2, feed_terminal=1, return_terminal=2)
    case = contract(board, terminals=terms(component(board, "U1")), si_routes=[route], rf_ports=[rf])
    assert {e.study for e in violations(board, case)} == {"si", "rf"}
    board = synthetic()
    case = case.model_copy(update=dict(imported_board_ir_sha256=digest(board)))
    compiled, _ = compile_operating_contract(board, case)
    new = route.model_copy(update=dict(route_id="B"))
    appended, _ = compile_operating_contract(compiled, contract(compiled, si_routes=[new]))
    assert appended.contract.si_routes == [route, new] and appended.contract.rf_ports == [rf]
    assert ir.dumps_canonical_board_ir(
        compile_operating_contract(compiled, contract(compiled))[0]
    ) == ir.dumps_canonical_board_ir(compiled)
    with pytest.raises(ValueError, match="reference_net_id"):
        compile_operating_contract(
            board,
            case.model_copy(update=dict(si_routes=[route.model_copy(update=dict(reference_net_ids=[99]))])),
        )


@pytest.mark.parametrize("key,count", [("L3-73", 3), ("L3-83", 2)])
def test_multi_project_and_multi_pcb_exact_selection(key, count):
    path = archive(key)
    boards = import_easyeda_project_to_board_irs(path)
    with ZipFile(path) as z:
        members = sorted(n for n in z.namelist() if n.endswith(".epro2"))
    assert len(boards) == count
    if key == "L3-73":
        with pytest.raises(ValueError, match="project_member"):
            prepare_preflight_packet(path)
    for i, board in enumerate(boards):
        member = members[i] if key == "L3-73" else members[0]
        ordinal = 1 if key == "L3-73" else i + 1
        packet = prepare_preflight_packet(path, project_member=member, pcb_ordinal=ordinal)
        assert packet["board_id"] == board.board_id
        assert packet["imported_board_ir_sha256"] == digest(board)
        assert packet["project_member"] == member and packet["pcb_ordinal"] == ordinal
        root = Path(member).parent.parent
        for name in [
            packet["bom_member"],
            packet["pick_and_place_member"],
            packet["connectivity_member"],
            *packet["schematic_members"],
        ]:
            assert Path(name).is_relative_to(root)
        assert packet["bom_rows"] and packet["pick_and_place_rows"] and packet["schematic_members"]
        assert {r["Board"] for r in packet["connectivity_rows"]} == {f"PCB_{ordinal:02d}"}
        assert f"PCB_{ordinal:02d}" in packet["bom_member"]
    with pytest.raises(ValueError, match="pcb_ordinal"):
        prepare_preflight_packet(path, project_member=members[0], pcb_ordinal=3)


def test_stub_short_x2_polarity_and_physical_contacts():
    board = bind_gerber_stub_short_contract(STUB)
    ir.validate_board_ir_integrity(board)
    assert all(p.net_id > 0 for p in [*board.copper, *board.drills])
    assert [(n.name, n.net_id) for n in board.nets] == [("Net-(J10-Pad1)", 1), ("GND", 2)]
    assert [c.refdes for c in board.components] == ["SP1", "SP2"]
    assert [(c.center.x_nm, c.center.y_nm) for c in board.components] == [
        (100800000, -96000000),
        (137000000, -96000000),
    ]
    (port,) = board.contract.rf_ports
    assert (port.kind, port.freq_start_hz, port.freq_stop_hz, port.z0_mohm) == (
        "through",
        200000000,
        6000000000,
        50000,
    )
    assert any("R4 DNP" in e.detail and "50 ohms" in e.detail for e in board.preflight_audit)
    canonical = compile_board(board)
    assert not canonical.topology.cross_net_shorts
    signal, ground = port.feed_net_id, port.return_net_id
    groups = []
    for tid, net, name in [
        (port.feed_terminal, signal, "F.Cu"),
        (port.return_terminal, ground, "In1.Cu"),
        (port.port2_feed_terminal, signal, "F.Cu"),
        (port.port2_return_terminal, ground, "In1.Cu"),
    ]:
        (pad,) = terminal_group(board, canonical, tid, net)
        assert pad.layer_ids == [layer.layer_id for layer in board.stackup.layers if layer.name == name]
        assert pad.topology_component_id is not None
        groups.append(pad.topology_component_id)
    assert groups[:2] == groups[2:] and groups[0] != groups[1]


@pytest.fixture
def stub_artwork(tmp_path):
    def artwork(layer, function, draws):
        (tmp_path / f"fixture-{layer}.gbr").write_text(
            f"%TF.FileFunction,{function}*%\n%FSLAX36Y36*%\n%MOMM*%\n"
            "%ADD10C,0.4*%\nD10*\n" + draws + "\nM02*\n"
        )

    artwork(
        "Edge_Cuts",
        "Profile,NP",
        "X0Y0D02*\nX10000000Y0D01*\nX10000000Y6000000D01*\nX0Y6000000D01*\nX0Y0D01*",
    )
    via = "%TO.N,PLANE_REF*%\nX5000000Y1000000D03*"
    artwork("F_Cu", "Copper,L1,Top", via + "\n%TO.N,RF_SIG*%\nX1000000Y3000000D02*\nX9000000Y3000000D01*")
    artwork("In1_Cu", "Copper,L2,Inr", "%TO.N,PLANE_REF*%\n%ADD11R,9X5*%\nD11*\nX5000000Y3000000D03*")
    artwork("B_Cu", "Copper,L3,Bot", via)
    (tmp_path / "fixture-PTH.drl").write_text("M48\nMETRIC\nT1C0.200\n%\nT1\nX5.0Y1.0\nM30\n")
    (tmp_path / "fixture-top-pos.csv").write_text(
        "Ref,Val,PosX,PosY,Rot\nSP1,Simulation_Port,2,3,0\nSP2,Simulation_Port,8,3,0\n"
    )

    return artwork


def test_stub_short_infers_x2_nets_from_layers(tmp_path, stub_artwork):
    board = bind_gerber_stub_short_contract(tmp_path)
    assert [(n.name, n.net_id, n.is_ground) for n in board.nets] == [
        ("RF_SIG", 1, False),
        ("PLANE_REF", 2, True),
    ]
    assert [(t.name, t.net_id) for t in board.contract.terminals] == [
        ("SP1", 1),
        ("SP1_RETURN", 2),
        ("SP2", 1),
        ("SP2_RETURN", 2),
    ]
    assert [d.net_id for d in board.drills] == [2]
    stub_artwork("B_Cu", "Copper,L3,Bot", "%TO.N,OTHER*%\nX5000000Y1000000D03*")
    with pytest.raises(ValueError, match="distinct F.Cu signal"):
        bind_gerber_stub_short_contract(tmp_path)


def test_stub_short_missing_x2_layer(tmp_path, stub_artwork):
    stub_artwork("B_Cu", "Copper,L3,Bot", "X5000000Y1000000D03*")
    with pytest.raises(ValueError, match="Missing X2 nets on fixture-B_Cu"):
        bind_gerber_stub_short_contract(tmp_path)


@pytest.mark.parametrize("attribute", ["%TD*%", "%TO.N,*%", "%TO.N,A,B*%"])
def test_stub_short_invalid_single_net_flash(tmp_path, stub_artwork, attribute):
    draws = f"%TO.N,PLANE_REF*%\nX5000000Y1000000D03*\n{attribute}\nX6000000Y1000000D03*"
    stub_artwork("B_Cu", "Copper,L3,Bot", draws)
    with pytest.raises(ValueError, match="Ambiguous X2 net on fixture-B_Cu"):
        bind_gerber_stub_short_contract(tmp_path)


@pytest.mark.parametrize("attribute", ["%TD*%", "%TD.N*%", "%TO.N,RF_SIG*%"])
def test_stub_short_ambiguous_region(tmp_path, stub_artwork, attribute):
    region = "G36*\nX0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\nX0Y0D01*\nG37*"
    stub_artwork("B_Cu", "Copper,L3,Bot", f"%TO.N,PLANE_REF*%\n{attribute}\n{region}")
    with pytest.raises(ValueError, match="Ambiguous X2 net on fixture-B_Cu"):
        bind_gerber_stub_short_contract(tmp_path)


@pytest.mark.parametrize("count", [0, 2])
def test_stub_short_placement_count(tmp_path, stub_artwork, count):
    placement = tmp_path / "fixture-top-pos.csv"
    if count == 0:
        placement.unlink()
    else:
        (tmp_path / "duplicate-top-pos.csv").write_bytes(placement.read_bytes())
    with pytest.raises(ValueError, match="Expected exactly one .*top-pos.csv placement file"):
        bind_gerber_stub_short_contract(tmp_path)


def test_stub_short_unattributed_primitive(tmp_path, stub_artwork):
    board = import_gerber_dir_to_board_ir(tmp_path)
    layers = {layer.name: layer.layer_id for layer in board.stackup.layers}
    (tmp_path / "fixture-B_Cu.gbr").unlink()
    with pytest.raises(ValueError, match="Unattributed Gerber X2 copper primitive fixture-B_Cu.gbr#0"):
        _stub_artwork(tmp_path, board, layers["F.Cu"], layers["In1.Cu"])


@pytest.mark.parametrize("label", ["AC/DC", "AC-DC", "AC_DC", "ACDC", "ac dc"])
def test_isolation_tokens_still_reject_selv(label):
    board = synthetic(part=f"Module ({label})")
    with pytest.raises(ValueError, match="safety U1: .*imported part"):
        compile_operating_contract(board, contract(board))
    board = synthetic()
    with pytest.raises(ValueError, match="safety U1: .*BOM row"):
        compile_operating_contract(board, contract(board), bom_rows=[{"Designator": "U1", "Name": label}])


@pytest.mark.parametrize("fragment", ["fdaacdc", "acdc09", "0acdcf"])
def test_embedded_hex_is_not_an_isolation_token(fragment):
    part_id = "datasheet_" + (
        fragment.ljust(64, "a") if fragment.startswith("acdc") else fragment.rjust(64, "a")
    )
    board = synthetic(part=part_id)
    compile_operating_contract(board, contract(board), bom_rows=[{"Designator": "U1", "Name": part_id}])


FLAGSHIPS = Path(__file__).resolve().parents[1] / "fixtures" / "flagship_contracts"


def flagship_json(path):
    def reject(value):
        pytest.fail(f"Non-integer number {value} in {path.name}")

    raw = path.read_bytes()
    value = json.loads(raw, parse_float=reject, parse_constant=reject)
    assert raw == (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()
    assert str(Path("/", "Users")) + "/" not in raw.decode()
    return value


def test_flagship_contract_integrity():
    index = flagship_json(FLAGSHIPS / "index.json")
    rows = index["boards"]
    assert len(rows) == len({row["board_key"] for row in rows}) == 30
    assert len({row["scenario_id"] for row in rows}) == 30
    assert {p.name for p in FLAGSHIPS.glob("*.json")} == {
        "index.json",
        *(f"{row['board_key']}.operating_contract.json" for row in rows),
    }
    for row in rows:
        key = row["board_key"]
        path = FLAGSHIPS / f"{key}.operating_contract.json"
        assert row["contract_relpath"] == path.relative_to(FLAGSHIPS.parents[2]).as_posix()
        assert sha256(path.read_bytes()).hexdigest() == row["contract_sha256"]
        case = oc.OperatingContract.model_validate(flagship_json(path))
        assert case.status == "sealed"
        assert case.source_ref.archive_relpath == row["archive_relpath"]
        assert case.source_ref.scenario_id == row["scenario_id"]
        assert case.voltage_regime == row["voltage_regime"]
        assert case.imported_board_ir_sha256 == row["imported_board_ir_sha256"]
        assert case.catalog_manifest_sha256 == index["catalog_manifest_sha256"]
        assert len(bytes.fromhex(row["compiled_board_ir_sha256"])) == 32
        assert case.thermal_boundary.ambient_temp_mk == 298_150
        assert case.thermal_boundary.enclosure is None
        assert case.thermal_contract.monitored_component_ids
        assert len(case.dc_rails) == 1
        assert case.galvanic_barriers == case.voltage_domains.galvanic_barriers
        covered = {i for b in case.galvanic_barriers for i in (b.domain_a_id, b.domain_b_id)}
        for d in case.voltage_domains.domains:
            if max(abs(d.min_voltage_mv), abs(d.max_voltage_mv)) > 60_000:
                assert d.is_mains_or_hv
            if d.is_mains_or_hv:
                assert d.domain_id in covered
        if key in {"L2-21", "L2-41"}:
            assert len(case.galvanic_barriers) == 2
            for b in case.galvanic_barriers:
                assert (b.min_clearance_nm, b.min_creepage_nm, b.min_dti_nm, b.working_voltage_peak_mv) == (
                    4_000_000,
                    5_000_000,
                    400_000,
                    340_000,
                )
        if key in {"L1-13", "L2-21", "L2-41", "L3-59"}:
            assert case.voltage_regime == "BARRIER_RATED"
            assert case.galvanic_barriers
            assert all(b.standard == "IEC-62368-1" for b in case.galvanic_barriers)


@pytest.mark.skipif(not PROJECTS.is_dir() or not CATALOG.is_dir(), reason="Requires PCB corpus and catalog")
@pytest.mark.parametrize("key", [row["board_key"] for row in flagship_json(FLAGSHIPS / "index.json")["boards"]])
def test_flagship_replay(key):
    rows = flagship_json(FLAGSHIPS / "index.json")["boards"]
    (row,) = [r for r in rows if r["board_key"] == key]
    case = oc.OperatingContract.model_validate(flagship_json(FLAGSHIPS / f"{key}.operating_contract.json"))
    source = case.source_ref
    path = DATA / source.archive_relpath
    packet = prepare_preflight_packet(
        path, project_member=source.project_member, pcb_ordinal=source.pcb_ordinal
    )
    assert packet["archive_sha256"] == source.archive_sha256
    assert packet["imported_board_ir_sha256"] == case.imported_board_ir_sha256
    (board,) = [b for b in import_easyeda_project_to_board_irs(path) if b.board_id == packet["board_id"]]
    bom = packet["bom_rows"]
    compiled, receipt = compile_operating_contract(board, case, catalog_dir=CATALOG, bom_rows=bom)
    assert digest(compiled) == receipt.compiled_board_ir_sha256 == row["compiled_board_ir_sha256"]
    if key == "L5-134":
        assert not any(
            "thermal U1:" in reason and "outer copper" in reason
            for reason in summarize_execution_readiness(compiled, receipt)["hard_blockers"]
        )
    links = board.contract.expected_net_pins
    assert receipt.preserved_expected_links == len(links)
    assert compiled.contract.expected_net_pins[: len(links)] == links
    assert sorted(n for d in case.voltage_domains.domains for n in d.net_ids) == sorted(
        n.net_id for n in board.nets
    )
    if key in {"L4-120", "L6-150"}:
        (port,) = compiled.contract.pdn_ports
        ref, power, ground = ("C15", "+1V2", "GND") if key == "L4-120" else ("C19", "VCC24V", "PGND")
        names = {n.net_id: n.name for n in board.nets}
        terminals = {t.terminal_group_id: t for t in case.terminals}
        for tid, net in [(port.pos_terminal, power), (port.neg_terminal, ground)]:
            terminal = terminals[tid]
            assert terminal.component_id == component(board, ref).component_id
            assert names[terminal.net_id] == net
    if key == "L2-21":
        # Disguise the board as a fan supply, even accounting for all eight holes as mechanical.
        mapping = ir.VoltageDomainMap(
            voltage_regime="SELV_NO_BARRIER",
            domains=[domain(1, "SELV_12V", [n.net_id for n in board.nets], 12000)],
        )
        false = contract(
            board, source=path, ref="P1", inputs=["+12V", "GND"], mapping=mapping, catalog=CATALOG
        )
        errors = violations(board, false, catalog_dir=CATALOG, bom_rows=bom)
        assert {"340V", "U13"} <= {e.target for e in errors if e.study == "safety"}
        with pytest.raises(ValueError, match="safety 340V"):
            compile_operating_contract(board, false, catalog_dir=CATALOG, bom_rows=bom)


@pytest.mark.parametrize("refs,expected", [(None, None), ([], []), (["J1", "U1"], [2, 1])])
def test_spice_scope(refs, expected):
    board = synthetic()
    compiled, _ = compile_operating_contract(board, contract(board, spice_component_refdes=refs))
    assert compiled.contract.spice_component_ids == expected
    assert violations(board, contract(board, spice_component_refdes=["Q99"]))


@pytest.mark.parametrize("field", ["r_theta_jb_mk_per_w", "r_theta_jc_bot_mk_per_w",
                                   "r_theta_jc_top_mk_per_w", "tj_max_mk"])
def test_catalog_thermal_conflict(catalog, field):
    board = synthetic()
    spec = binding(part_id="murata", **{field: 400000})
    case = contract(board, catalog=catalog, component_bindings=[spec])
    assert status(violations(board, case, catalog_dir=catalog), "thermal", field) == "VIOLATED"


def test_bottom_path_requires_contact(catalog):
    board = synthetic()
    for group, expected in [(None, None), (1, 1700)]:
        spec = binding(part_id="murata", thermal_pad_group_id=group, dissipation_uw=1)
        case = contract(board, catalog=catalog, component_bindings=[spec])
        compiled, receipt = compile_operating_contract(board, case, catalog_dir=catalog)
        assert component(compiled, "U1").r_theta_jc_bot_mk_per_w == expected
        assert summarize_execution_readiness(compiled, receipt)["ready_for_online_solve"]


def test_jb_evidence_and_readiness():
    board = synthetic()
    spec = binding(dissipation_uw=10, r_theta_jb_mk_per_w=12000)
    for kind, expected in [("engineering_analysis", "MISSING_EVIDENCE_HELD"),
                           ("datasheet_pdf", "VERIFIED_WITHIN_LIMIT")]:
        cited = spec.model_copy(update={"evidence": EVIDENCE.model_copy(update={"source_kind": kind})})
        compiled, receipt = compile_operating_contract(board, contract(board, component_bindings=[cited]))
        assert status(receipt.study_validations, "thermal", "r_theta_jb") == expected
        summary = summarize_execution_readiness(compiled, receipt)
        assert summary["ready_for_online_solve"]
        assert any("r_theta_jb" in msg for msg in summary["soft_evidence_holds"]) == (kind != "datasheet_pdf")


@pytest.mark.parametrize("fields", [
    {"power_temp_coeff_ppm_per_k": 1},
    {"thermal_pad_group_id": 1},
    {"r_theta_jc_top_mk_per_w": 1000},
])
def test_missing_jb_blockers_and_pad_mode_misuse(fields):
    board = synthetic()
    boundary = ir.ThermalBoundarySpec(top_convection_mode="cold_plate", cold_plate_temp_mk=300000)
    spec = binding(dissipation_uw=1, **fields)
    case = contract(board, thermal_boundary=boundary, component_bindings=[spec])
    compiled, receipt = compile_operating_contract(board, case)
    summary = summarize_execution_readiness(compiled, receipt)
    assert not summary["ready_for_online_solve"]
    assert any("r_theta_jb" in msg for msg in summary["hard_blockers"])
    pad = spec.model_copy(update={"thermal_model_kind": "pad_surface_only"})
    assert status(violations(board, case.model_copy(update={"component_bindings": [pad]})),
                  "thermal", "pad_surface_only") == "VIOLATED"


def test_pad_mode_and_outer_contact():
    board = synthetic()
    spec = binding(dissipation_uw=1, thermal_model_kind="pad_surface_only")
    compiled, receipt = compile_operating_contract(board, contract(board, component_bindings=[spec]))
    assert status(receipt.study_validations, "thermal", "pad_surface_only") == "VERIFIED_WITHIN_LIMIT"
    assert component(compiled, "U1").thermal_model_kind == "pad_surface_only"
    assert summarize_execution_readiness(compiled, receipt)["ready_for_online_solve"]
    layers = compiled.stackup.layers
    layers[1] = layers[1].model_copy(update={"z_bottom_nm": 70000, "thickness_nm": 930000})
    layers.extend([
        ir.LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35000, z_bottom_nm=0),
        ir.LayerSpec(layer_id=4, name="In.Cu", kind="copper", thickness_nm=35000, z_bottom_nm=35000),
    ])
    pad = component(compiled, "U1").pads[0]
    pad.layer_ids[:] = [3]
    assert summarize_execution_readiness(compiled, receipt)["ready_for_online_solve"]
    pad.layer_ids[:] = [4]
    summary = summarize_execution_readiness(compiled, receipt)
    assert not summary["ready_for_online_solve"]
    assert "outer copper" in summary["hard_blockers"][0]
