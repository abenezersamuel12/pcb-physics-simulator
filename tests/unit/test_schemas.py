"""Unit tests for passive schemas/, strict canonical JSON decoding, and disjoint error contracts."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from pydantic import ValidationError
import pytest

from geometry_compiler.compiler import decode_board_ir
from schemas.operating_contract import CompiledContractReceipt, OperatingContract
from schemas.board_ir import (
    BoardIR,
    BoardOutline,
    ComponentInstance,
    EnclosureSpec,
    FabProcessCalibration,
    LayerSpec,
    NetSpec,
    PdnPortContract,
    PointNm,
    RfPortContract,
    SchematicAndTerminalContract,
    SiRouteContract,
    StackupSpec,
    TerminalGroupSpec,
    ThermalBoundarySpec,
    ThermalContract,
    VoltageDomainMap,
    VoltageDomainSpec,
    dumps_canonical_board_ir,
    loads_strict_board_ir,
    validate_board_ir_integrity,
)
from schemas.coupled_state import (
    DeviceThermalResult,
    OperatingPointResult,
    PdnImpedanceResult,
    PhysicsMetrics,
)
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    SkipReason,
    Verdict,
)
from schemas.facts_bundle import (
    AccountingLedger,
    DeterministicReceipt,
    FactsBundle,
    seal_facts_bundle,
)
from schemas.field_model import (
    CropBoxNm,
    ErrorDecomposition,
    PdnExtraction,
    RfExtraction,
    SiLineExtraction,
    SpatialTempCell,
    ThermalFieldExtraction,
)
from schemas.part_bundle import (
    DatasheetSpec,
    IbisEndpointSpec,
    PackagePinSpec,
    PartBundle,
    SourceProvenance,
    SpiceModelSpec,
    SubcktPinBinding,
    TouchstoneSpec,
)
from schemas.interfaces import SimulationRequestConfig


def _minimal_board() -> BoardIR:
    return BoardIR(
        board_id="minimal_board",
        source_format="easyeda_pro",
        stackup=StackupSpec(
            layers=[
                LayerSpec(layer_id=1, name="L1", kind="copper", thickness_nm=35_000, z_bottom_nm=1_565_000),
                LayerSpec(
                    layer_id=2,
                    name="CORE",
                    kind="dielectric",
                    thickness_nm=1_530_000,
                    z_bottom_nm=35_000,
                    er_ppm=4_400_000,
                    tan_delta_ppm=20_000,
                ),
                LayerSpec(layer_id=3, name="L2", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
            ]
        ),
        outline=BoardOutline(
            outer_ring=[
                PointNm(x_nm=0, y_nm=0),
                PointNm(x_nm=10_000_000, y_nm=0),
                PointNm(x_nm=10_000_000, y_nm=10_000_000),
                PointNm(x_nm=0, y_nm=10_000_000),
            ]
        ),
        nets=[
            NetSpec(net_id=1, name="GND", is_ground=True),
            NetSpec(net_id=2, name="VCC5V", is_power=True),
        ],
        voltage_domains=VoltageDomainMap(
            domains=[
                VoltageDomainSpec(
                    domain_id=1,
                    name="SELV_5V",
                    net_ids=[1, 2],
                    min_voltage_mv=0,
                    max_voltage_mv=5_000,
                    nominal_voltage_mv=5_000,
                )
            ]
        ),
    )


def test_canonical_board_ir_roundtrip() -> None:
    board = _minimal_board()
    raw = dumps_canonical_board_ir(board)
    decoded, sha = loads_strict_board_ir(raw, require_canonical_bytes=True)
    assert decoded == board
    assert len(sha) == 64


def test_board_ir_rejects_floats() -> None:
    raw = dumps_canonical_board_ir(_minimal_board()).decode("utf-8")
    mutated = raw.replace("10000000", "10000000.0", 1)
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(mutated)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_unknown_field() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["unexpected_extra_field"] = 42
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_duplicate_json_key() -> None:
    raw = dumps_canonical_board_ir(_minimal_board()).decode("utf-8")
    # Inject duplicate key at top level
    mutated = raw[:-1] + ',"board_id":"spoofed"}'
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(mutated)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_duplicate_net_id() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["nets"].append({"is_ground": False, "is_power": False, "name": "DUP", "net_id": 1})
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_missing_voltage_domain() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["voltage_domains"]["domains"][0]["net_ids"] = [1]
    with pytest.raises(AssumptionViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.hypothesis_id == HypothesisId.H08


def test_board_ir_rejects_oversized_payload() -> None:
    raw = dumps_canonical_board_ir(_minimal_board())
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(raw, max_bytes=128)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_COMPLEXITY


def test_error_decomposition_consistency() -> None:
    ok = ErrorDecomposition(
        e_numerical=0.003,
        e_model=0.004,
        e_dimensional=0.0,
        e_input=0.0,
        e_total=0.005,
        unit="ohm",
    )
    assert ok.e_total == pytest.approx(0.005)
    with pytest.raises(ValueError):
        ErrorDecomposition(
            e_numerical=0.003,
            e_model=0.004,
            e_dimensional=0.0,
            e_input=0.0,
            e_total=0.001,
            unit="ohm",
        )


def test_accounting_ledger_and_seal_determinism() -> None:
    ledger = AccountingLedger(
        expected_ids=["build:connectivity", "dc:VCC5V"],
        verified_ids=["build:connectivity"],
        held_ids=["dc:VCC5V"],
        skip_reasons={"dc:VCC5V": SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE},
    )
    bundle = FactsBundle(
        board_id="minimal_board",
        overall_verdict=Verdict.FAILED,
        accounting=ledger,
        receipt=DeterministicReceipt(
            platform_arch="arm64",
            container_digest="sha256:test",
            git_commit_sha="bc0f333",
            board_ir_sha256="a" * 64,
            config_sha256="b" * 64,
            fidelity_mode=FidelityMode.TWO_D_ONLY,
            network_disabled=True,
            orphan_processes_detected=0,
        ),
    )
    s1, b1, h1 = seal_facts_bundle(bundle)
    s2, b2, h2 = seal_facts_bundle(bundle)
    assert b1 == b2
    assert h1 == h2
    assert s1.sealed_token is not None
    assert s1.sealed_token.bundle_sha256 == h1

    with pytest.raises(ValueError):
        AccountingLedger(
            expected_ids=["a", "b"],
            verified_ids=["a"],
            held_ids=[],
        )


def _multiphysics_board() -> BoardIR:
    base = _minimal_board()
    comp = ComponentInstance(
        component_id=1,
        refdes="U1",
        part_id="demo_ic",
        side="top",
        center=PointNm(x_nm=5_000_000, y_nm=5_000_000),
        dissipation_uw=1_500_000,
        r_theta_jc_bot_mk_per_w=3_500,
        r_theta_jb_mk_per_w=12_000,
        tj_max_mk=398_150,
        power_temp_coeff_ppm_per_k=2_000,
    )
    t1 = TerminalGroupSpec(
        terminal_group_id=1, name="P1", component_id=1, logical_pin_group_id=1, net_id=1, role="rf_port"
    )
    t2 = TerminalGroupSpec(
        terminal_group_id=2, name="P2", component_id=1, logical_pin_group_id=2, net_id=2, role="return"
    )
    board = base.model_copy(
        update={
            "components": [comp],
            "fab_process_calibration": FabProcessCalibration(
                trace_overetch_per_edge_nm=35_000,
                copper_thickness_scale_ppm=980_000,
                via_plating_thickness_nm=18_000,
            ),
            "thermal_boundary": ThermalBoundarySpec(
                ambient_temp_mk=298_150,
                top_convection_mode="forced_flat_plate",
                bottom_convection_mode="cold_plate",
                air_velocity_mm_per_s=2_000,
                cold_plate_temp_mk=298_150,
            ),
            "contract": SchematicAndTerminalContract(
                terminals=[t1, t2],
                thermal=ThermalContract(monitored_component_ids=[1]),
                si_routes=[
                    SiRouteContract(
                        route_id="line_50mm",
                        net_id=1,
                        layer_id=1,
                        trace_width_nm=300_000,
                        length_nm=50_000_000,
                    )
                ],
                pdn_ports=[PdnPortContract(port_id="pdn_3v3", supply_net_id=1, return_net_id=2, pos_terminal=1, neg_terminal=2)],
                rf_ports=[
                    RfPortContract(
                        port_id="ant_2g4",
                        kind="shunt_fed_antenna",
                        feed_net_id=1,
                        return_net_id=2,
                        feed_terminal=1,
                        return_terminal=2,
                        allow_dc_short_shunt=True,
                    )
                ],
            ),
        }
    )
    return board


def test_m2_calibration_thermal_and_multiphysics_schemas_roundtrip() -> None:
    board = _multiphysics_board()
    raw = dumps_canonical_board_ir(board)
    decoded, sha = loads_strict_board_ir(raw, require_canonical_bytes=True)
    assert len(sha) == 64
    assert decoded.fab_process_calibration is not None
    assert decoded.fab_process_calibration.trace_overetch_per_edge_nm == 35_000
    assert decoded.thermal_boundary is not None
    assert decoded.thermal_boundary.top_convection_mode == "forced_flat_plate"

    # Floats inside fab_process_calibration must still be rejected fail-loud (H-04).
    bad = json.loads(raw)
    bad["fab_process_calibration"]["trace_overetch_per_edge_nm"] = 35.5
    with pytest.raises(CandidateViolation) as exc:
        loads_strict_board_ir(json.dumps(bad).encode("utf-8"))
    assert exc.value.violation_code == CandidateViolationCode.CV_SCHEMA

    # Verify M2 FieldModel / PhysicsMetrics / SimulationRequestConfig contracts validate cleanly.
    err = ErrorDecomposition(
        e_numerical=0.1, e_model=0.2, e_dimensional=0.3, e_input=0.4, e_total=(0.1**2 + 0.2**2 + 0.3**2 + 0.4**2) ** 0.5, unit="K"
    )
    crop = CropBoxNm(min_x_nm=0, min_y_nm=0, max_x_nm=10_000_000, max_y_nm=10_000_000, halo_nm=2_000_000, trigger_reason="hotspot")
    th = ThermalFieldExtraction(
        verdict=Verdict.VERIFIED, solver_backend="thermal_territories_2d", ambient_temp_k=298.15, crop_box=crop, temp_error_bounds=err
    )
    si = SiLineExtraction(route_id="line_50mm", observable_key="si:line_50mm", net_id=1, verdict=Verdict.VERIFIED, solver_backend="skfem_2d_tem", z0_ohm=50.1)
    pdn = PdnExtraction(port_id="pdn_3v3", observable_key="pi:pdn_3v3", supply_net_id=1, return_net_id=2, verdict=Verdict.VERIFIED, solver_backend="palace_3d", l_loop_h=1.2e-9, c_diff_f=3.4e-10)
    rf = RfExtraction(port_id="ant_2g4", observable_key="rf:ant_2g4", verdict=Verdict.VERIFIED, solver_backend="openems_3d", shunt_dc_short_allowed=True, f_res_ghz=2.45)
    assert th.air_enthalpy_residual is th.air_mass_balance_residual is th.enclosure_internal_air_temp_k is None
    for field, bad in (("air_mass_balance_residual", -1), ("air_enthalpy_residual", -1),
                       ("enclosure_internal_air_temp_k", 0)):
        with pytest.raises(ValidationError):
            ThermalFieldExtraction(**(th.model_dump() | {field: bad}))
    assert rf.s11_re == rf.s11_im == rf.s21_re == rf.s21_im == []
    pairs = dict(s11_re=[0.1], s11_im=[-0.1], s21_re=[0.9], s21_im=[0.0])
    assert RfExtraction(**(rf.model_dump() | pairs)).model_dump(include=set(pairs)) == pairs
    pm = PhysicsMetrics(
        board_id="minimal_board",
        board_ir_sha256="a" * 64,
        device_thermals=[
            DeviceThermalResult(
                component_id=1, refdes="U1", part_id="demo_ic", power_w=1.5, t_board_pad_k=320.0, t_junction_k=325.25,
                r_theta_jc_bot_k_per_w=3.5, r_theta_jb_k_per_w=12.0, verdict=Verdict.VERIFIED, error_bounds=err
            )
        ],
        pdn_impedances=[PdnImpedanceResult(port_id="pdn_3v3", observable_key="pi:pdn_3v3", verdict=Verdict.VERIFIED, z_peak_ohm=0.12, f_peak_hz=1e8)],
        operating_points=[OperatingPointResult(case_id="op_1", verdict=Verdict.VERIFIED, node_voltages_v={"vout": -12.0})],
        overall_verdict=Verdict.VERIFIED,
    )
    cfg = SimulationRequestConfig(
        fidelity_mode=FidelityMode.TWO_D_PLUS_3D_ROI,
        domain_fidelity={"thermal": FidelityMode.FULL_3D, "rf": FidelityMode.TWO_D_PLUS_3D_ROI},
        timeout_s=1200.0,
    )
    assert th.verdict == si.verdict == pdn.verdict == rf.verdict == pm.overall_verdict == Verdict.VERIFIED
    assert cfg.timeout_s == 1200.0


def test_operating_point_and_thermal_evidence_defaults():
    op = OperatingPointResult(case_id="op", verdict=Verdict.VERIFIED)
    assert op.skip_reason is SkipReason.NONE
    for name in ("MISSING_THERMAL_EVIDENCE", "NOT_APPLICABLE_UNSTIMULATED", "CIRCUIT_BINDING_UNAVAILABLE"):
        held = OperatingPointResult(case_id="op", verdict=Verdict.INCONCLUSIVE, skip_reason=name)
        assert held.skip_reason is SkipReason[name]
        assert OperatingPointResult.model_validate_json(held.model_dump_json()) == held
    with pytest.raises(ValidationError):
        OperatingPointResult(case_id="op", verdict=Verdict.SKIPPED, skip_reason="unknown")

    fields = dict(board_id="test", board_ir_sha256="a" * 64, overall_verdict=Verdict.INCONCLUSIVE)
    metrics = PhysicsMetrics(**fields)
    assert metrics.unverified_thermal_refdes == []
    metrics.unverified_thermal_refdes.append("U1")
    assert PhysicsMetrics(**fields).unverified_thermal_refdes == []
    assert PhysicsMetrics.model_validate_json(metrics.model_dump_json()) == metrics


def test_wave2_zero_guesswork_schema_extensions() -> None:
    prov = SourceProvenance(
        source_kind="official_oem",
        source_name="TI",
        source_path="raw_models/demo.pdf",
        sha256="b" * 64,
        rights_tag="oem_public_unspecified",
    )
    pin = PackagePinSpec(pin_number="1", pin_name="G", role="gate", unit_index=1)
    ds = DatasheetSpec(
        pdf_provenance=prov,
        package_name="SOT-23",
        extraction_method="method_b2_hybrid_vision",
        document_kind="datasheet",
        total_pages=5,
        pin_count=None,
        pinout=[pin],
        engineering_notes=["Place 100 nF bypass cap within 2 mm of VIN pin."],
        dielectric_class="X7R",
        verdict=Verdict.VERIFIED,
    )
    sp = SpiceModelSpec(
        model_provenance=prov,
        subckt_name="AO3400",
        subckt_terminals=["D", "G", "S"],
        pin_bindings=[
            SubcktPinBinding(subckt_terminal="G", role="gate", package_pin_numbers=["1"]),
            SubcktPinBinding(subckt_terminal="S", role="source", package_pin_numbers=["2"]),
            SubcktPinBinding(subckt_terminal="D", role="drain", package_pin_numbers=["3"]),
        ],
        pin_binding_verified=True,
        security_scan_passed=True,
        ngspice_version="44.2",
        behavioral_fixture="mosfet",
        qualification_status="pass_behavioral",
        verdict=Verdict.VERIFIED,
    )
    ibis = IbisEndpointSpec(
        ibis_provenance=prov,
        ibis_version="5.0",
        component_name="MAX232",
        model_name="ROUT",
        pin_name="12",
        direction="output",
        vcc_v=5.0,
        ibischk_executed=True,
        ibischk_errors=0,
        ibischk_warnings=0,
        power_clamp_vcc_minus_vpin_verified=True,
        load_line_r_on_ohm=86.99,
        pullup_r_on_ohm=688.83,
        pulldown_r_on_ohm=86.99,
        r_pkg_ohm=0.12,
        l_pkg_h=1.5e-9,
        c_pkg_f=0.4e-12,
        t_rise_s=2.1e-9,
        t_fall_s=1.9e-9,
        vi_vt_consistency_passed=True,
        verdict=Verdict.VERIFIED,
    )
    ts = TouchstoneSpec(
        touchstone_provenance=prov,
        port_count=2,
        port_z0_ohm=[50.0, 50.0],
        freq_count=10,
        freq_min_hz=1e6,
        freq_max_hz=1e9,
        measurement_topology="two_port_series_thru",
        dc_bias_v=0.0,
        temp_c=25.0,
        dielectric_class="X5R",
        utf8_comment_hygiene_ok=True,
        kurokawa_max_sv=0.99,
        kurokawa_passive=True,
        reciprocity_max_err=1e-6,
        verdict=Verdict.VERIFIED,
    )
    bundle = PartBundle(
        part_id="ao3400_sot23",
        mpn="AO3400A",
        manufacturer="Alpha & Omega",
        category="mosfet",
        package_name="SOT-23",
        provenance_tier="vendor_verified",
        datasheets=[ds],
        spice_models=[sp],
        ibis_endpoints=[ibis],
        touchstones=[ts],
        package_pin_map=[pin],
        engineering_notes=ds.engineering_notes,
        aliases=["libv2_mosfet_ao3400a_sot_23"],
        overall_verdict=Verdict.VERIFIED,
    )
    assert sp.transitive_closure_sha256 == {} and sp.pin_bindings[0].reference_kind == "package_pin"
    assert ds.rating_scope == "unspecified" and ds.variant_ratings == {}
    ratings = dict(
        rating_scope="variant_exact",
        withstand_voltage_v=600.0,
        variant_ratings={"GBJ2506": {"max_voltage_v": 600.0}},
    )
    rated = DatasheetSpec(**(ds.model_dump() | ratings))
    assert rated.variant_ratings["GBJ2506"]["max_voltage_v"] == rated.withstand_voltage_v == 600.0
    with pytest.raises(ValidationError):
        DatasheetSpec(**(rated.model_dump() | {"withstand_voltage_v": 0.0}))
    model = sp.model_dump()
    model.update(transitive_closure_files=["child.inc"], transitive_closure_sha256={"child.inc": "a" * 64})
    assert SpiceModelSpec(**model).transitive_closure_sha256 == {"child.inc": "a" * 64}
    for bad in ("a" * 63, "A" * 64, "g" * 64, "a" * 65):
        model["transitive_closure_sha256"]["child.inc"] = bad
        with pytest.raises(ValidationError):
            SpiceModelSpec(**model)
    # Declare the malformed paths so membership alone cannot satisfy the test.
    for rel in ("", ".", "../escape.inc", "/abs/path.inc", r"a\b.inc", "./a.inc", "a//b.inc"):
        model.update(transitive_closure_files=[rel], transitive_closure_sha256={rel: "a" * 64})
        with pytest.raises(ValidationError, match="transitive_closure_sha256"):
            SpiceModelSpec(**model)
    model.update(transitive_closure_files=["child.inc"], transitive_closure_sha256={"other.inc": "a" * 64})
    with pytest.raises(ValidationError, match="transitive_closure_sha256"):
        SpiceModelSpec(**model)
    assert bundle.spice_models[0].pin_binding_verified is True
    assert bundle.ibis_endpoints[0].pullup_r_on_ohm == pytest.approx(688.83)
    assert bundle.touchstones[0].measurement_topology == "two_port_series_thru"

    board = _minimal_board()
    assert board.stackup.copper_rho_ref_temp_mk == 293_150
    cell = SpatialTempCell(layer_id=1, x_nm=0, y_nm=0, temp_k=330.5)
    assert cell.temp_k == pytest.approx(330.5)


CAVITY = dict(
    length_nm=40_000_000,
    width_nm=30_000_000,
    height_nm=10_000_000,
    top_clearance_nm=5_000_000,
    bottom_clearance_nm=2_000_000,
    side_clearance_nm=1_000_000,
)


@pytest.mark.parametrize(
    "edit",
    [
        {"width_nm": 30_000_000.0},
        {"fan_velocity_mm_per_s": 100},
        {"bottom_clearance_nm": 5_000_000},
        {"top_clearance_nm": 10_000_000},
        {"side_clearance_nm": 15_000_000},
        {"length_nm": 1_999_999},
        {"wall_emissivity_ppm": 1_000_001},
        {"gravity_axis": "up"},
    ],
)
def test_enclosure_constraints(edit):
    with pytest.raises(ValidationError):
        EnclosureSpec(**(CAVITY | edit))


@pytest.mark.parametrize("edit", [{"fan_velocity_mm_per_s": 100}, {"wall_emissivity_ppm": 1_000_001}])
def test_board_ir_rejects_invalid_copied_enclosure(edit):
    enclosure = EnclosureSpec(**CAVITY).model_copy(update=edit)
    boundary = ThermalBoundarySpec().model_copy(update={"enclosure": enclosure})
    board = _minimal_board().model_copy(update={"thermal_boundary": boundary})
    with pytest.raises(CandidateViolation, match="CV-SCHEMA.*enclosure"):
        dumps_canonical_board_ir(board)


def test_m3_canonical_bytes_and_m4_roundtrip():
    board = _multiphysics_board()
    raw = dumps_canonical_board_ir(board)
    # Captured before ADR-011 on 523a567801b9b47dba08371f8294e5740199b9dc.
    assert (
        hashlib.sha256(raw).hexdigest() == "9c36da816577b941fb4e6c601896561c5a9f06e20a4ffa7b32f0581eb5bfad95"
    )
    assert all(key not in raw for key in (b'"enclosure"', b'"eval_freq_start_hz"', b'"eval_freq_stop_hz"'))
    assert decode_board_ir(raw, require_canonical_bytes=True) == board
    payload = board.model_dump(mode="json")
    with pytest.raises(AssumptionViolation, match="H-04"):
        decode_board_ir(
            json.dumps(payload, sort_keys=True, separators=(",", ":")), require_canonical_bytes=True
        )
    payload["thermal_boundary"]["enclosure"] = CAVITY | dict(vent_open_area_ppm=1, fan_velocity_mm_per_s=500)
    payload["contract"]["rf_ports"][0].update(
        eval_freq_start_hz=2_350_000_000, eval_freq_stop_hz=2_550_000_000
    )
    populated = BoardIR.model_validate(payload)
    encoded = dumps_canonical_board_ir(populated)
    assert json.loads(encoded)["thermal_boundary"]["enclosure"]["wall_emissivity_ppm"] == 850_000
    assert decode_board_ir(encoded, require_canonical_bytes=True) == populated
    assert dumps_canonical_board_ir(board) == raw


@pytest.mark.parametrize("start,stop", [(1, None), (None, 2), (1, 5), (2, 2), (5, 4), (2, 7)])
def test_rf_eval_window(start, stop):
    board = _multiphysics_board()
    port = board.contract.rf_ports[0]
    sweep = dict(freq_start_hz=2, freq_stop_hz=6)
    RfPortContract(**(port.model_dump() | sweep | dict(eval_freq_start_hz=2, eval_freq_stop_hz=6)))
    edit = sweep | dict(eval_freq_start_hz=start, eval_freq_stop_hz=stop)
    with pytest.raises(ValidationError):
        RfPortContract(**(port.model_dump() | edit))
    board.contract.rf_ports[0] = port.model_copy(update=edit)
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        dumps_canonical_board_ir(board)


def test_omitted_and_null_package_options_have_identical_legacy_bytes():
    board = _multiphysics_board()
    legacy = dumps_canonical_board_ir(board)
    payload = json.loads(legacy)
    assert "thermal_model_kind" not in payload["components"][0]
    assert "spice_component_ids" not in payload["contract"]
    payload["components"][0]["thermal_model_kind"] = None
    payload["contract"]["spice_component_ids"] = None
    decoded, _ = loads_strict_board_ir(json.dumps(payload))
    assert decoded == board
    assert dumps_canonical_board_ir(decoded) == legacy


@pytest.mark.parametrize("ids", [[], [1]])
@pytest.mark.parametrize("kind", ["junction_2r", "pad_surface_only"])
def test_board_package_options_roundtrip(ids, kind):
    payload = _multiphysics_board().model_dump()
    payload["components"][0]["thermal_model_kind"] = kind
    payload["contract"]["spice_component_ids"] = ids
    board = BoardIR.model_validate(payload)
    decoded, _ = loads_strict_board_ir(dumps_canonical_board_ir(board), require_canonical_bytes=True)
    assert decoded.components[0].thermal_model_kind == kind
    assert decoded.contract.spice_component_ids == ids


@pytest.mark.parametrize("ids", [[2], [1, 1], [True], [1.0], ["1"], [[]], (1,)])
def test_copied_spice_scope_must_reference_unique_integer_components(ids):
    board = _multiphysics_board()
    contract = board.contract.model_copy(update={"spice_component_ids": ids})
    with pytest.raises(CandidateViolation, match="spice_component_ids") as exc:
        validate_board_ir_integrity(board.model_copy(update={"contract": contract}))
    assert exc.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_invalid_thermal_kind_rejected_even_on_copied_component():
    board = _multiphysics_board()
    comp = board.components[0]
    with pytest.raises(ValidationError):
        ComponentInstance.model_validate(comp.model_dump() | {"thermal_model_kind": "guess"})
    invalid = comp.model_copy(update={"thermal_model_kind": "guess"})
    with pytest.raises(CandidateViolation, match="thermal_model_kind") as exc:
        dumps_canonical_board_ir(board.model_copy(update={"components": [invalid]}))
    assert exc.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_spice_reference_has_no_package_pin():
    ref = dict(subckt_terminal="5", role="ground", reference_kind="spice_ground_ref")
    assert SubcktPinBinding(**ref).package_pin_numbers == []
    with pytest.raises(ValidationError):
        SubcktPinBinding(**ref, package_pin_numbers=["5"])


@pytest.fixture
def operating_contract() -> OperatingContract:
    digest = "a" * 64
    citation = dict(source_kind="datasheet_pdf", reference="p1", rationale="3.3 V input")
    return OperatingContract(
        source_ref=dict(
            archive_relpath="demo.zip",
            archive_sha256=digest,
            project_member="demo",
            pcb_ordinal=1,
            scenario_id="nominal",
        ),
        imported_board_ir_sha256=digest,
        catalog_manifest_sha256=digest,
        voltage_regime="SELV_NO_BARRIER",
        voltage_domains=dict(voltage_regime="SELV_NO_BARRIER"),
        supply_entry_evidence=dict(
            input_refdes=["J1"], input_nets=["VCC"], max_source_voltage_mv=3300, evidence=citation
        ),
        isolation_boundary_review=dict(
            slot_dispositions=[dict(slot_id=1, kind="mechanical_mounting", rationale="Mounting tab")],
            component_dispositions=[dict(refdes="U1", role="non_isolating", rationale="Linear regulator")],
            summary_rationale="Single 3.3 V domain",
        ),
        component_bindings=[dict(refdes="U1", dissipation_uw=10, evidence=citation)],
        dielectric_overrides=[
            dict(layer_id=2, material="FR4", er_ppm=4_200_000, tan_delta_ppm=20_000, evidence=citation)
        ],
        thermal_boundary=dict(enclosure=CAVITY),
        study_validations=[dict(study="thermal", target="U1", status="MISSING_EVIDENCE_HELD", detail="Tj")],
        notes=["0.5 W limit"],
    )


@pytest.mark.parametrize("refs,kind", [([], "pad_surface_only"), (["U1"], "junction_2r")])
def test_operating_contract_package_options(operating_contract, refs, kind):
    data = operating_contract.model_dump()
    data["spice_component_refdes"] = refs
    data["component_bindings"][0]["thermal_model_kind"] = kind
    contract = OperatingContract.model_validate(data)
    decoded = OperatingContract.model_validate_json(contract.model_dump_json())
    assert decoded.component_bindings[0].thermal_model_kind == kind
    assert decoded.spice_component_refdes == refs


@pytest.mark.parametrize("refs", [[""], ["  "], ["U1", "U1"], [1]])
def test_invalid_spice_reference_designators(operating_contract, refs):
    with pytest.raises(ValidationError, match="spice_component_refdes"):
        OperatingContract.model_validate(operating_contract.model_dump() | {"spice_component_refdes": refs})


def test_sealed_flagship_contracts_keep_legacy_json_projection():
    directory = Path(__file__).resolve().parents[1] / "fixtures" / "flagship_contracts"
    files = sorted(directory.glob("*.operating_contract.json"))
    assert len(files) == 30
    for path in files:
        contract = OperatingContract.model_validate_json(path.read_bytes())
        assert contract.status == "sealed"
        assert contract.spice_component_refdes is None
        assert all(c.thermal_model_kind is None for c in contract.component_bindings)
        payload = contract.model_dump(mode="json")
        assert "spice_component_refdes" not in payload
        assert all("thermal_model_kind" not in c for c in payload["component_bindings"])


def test_operating_contract_terminal_roundtrip(operating_contract):
    data = operating_contract.model_dump()
    data["terminals"] = [
        dict(
            terminal_group_id=i,
            name=name,
            component_id=component,
            logical_pin_group_id=i,
            net_id=net,
            role=role,
        )
        for i, name, component, net, role in (
            (1, "VIN", 1, 2, "source"),
            (2, "VCC", 2, 2, "load"),
            (3, "GND", 2, 1, "return"),
            (4, "ANT", 2, 3, "rf_port"),
        )
    ]
    data["dc_rails"] = [
        dict(
            rail_id="3v3",
            supply_net_id=2,
            return_net_id=1,
            source_terminals=[1],
            load_terminals=[2],
            return_terminals=[3],
            load_current_ua=100_000,
            source_voltage_mv=3300,
        )
    ]
    data["pdn_ports"] = [
        dict(port_id="pdn", supply_net_id=2, return_net_id=1, pos_terminal=2, neg_terminal=3)
    ]
    data["rf_ports"] = [
        dict(port_id="rf", feed_net_id=3, return_net_id=1, feed_terminal=4, return_terminal=3)
    ]
    contract = OperatingContract.model_validate(data)
    assert OperatingContract.model_validate_json(contract.model_dump_json()) == contract


@pytest.mark.parametrize(
    "path,value",
    [
        (("source_ref", "archive_relpath"), ""),
        (("source_ref", "project_member"), ""),
        (("source_ref", "scenario_id"), ""),
        (("supply_entry_evidence", "evidence", "reference"), ""),
        (("supply_entry_evidence", "evidence", "rationale"), ""),
        (("supply_entry_evidence", "input_refdes"), []),
        (("supply_entry_evidence", "input_nets"), []),
        (("supply_entry_evidence", "input_refdes", 0), ""),
        (("supply_entry_evidence", "input_nets", 0), ""),
        (("isolation_boundary_review", "slot_dispositions", 0, "slot_id"), "1"),
        (("isolation_boundary_review", "slot_dispositions", 0, "slot_id"), 0),
        (("isolation_boundary_review", "slot_dispositions", 0, "rationale"), ""),
        (("isolation_boundary_review", "component_dispositions", 0, "refdes"), ""),
        (("isolation_boundary_review", "component_dispositions", 0, "rationale"), ""),
        (("isolation_boundary_review", "summary_rationale"), ""),
        (("dielectric_overrides", 0, "material"), ""),
        (("component_bindings", 0, "refdes"), ""),
        (("component_bindings", 0, "part_id"), ""),
        (("component_bindings", 0, "thermal_model_kind"), "guess"),
        (("study_validations", 0, "target"), ""),
        (("study_validations", 0, "detail"), ""),
    ],
)
def test_operating_contract_rejects_invalid_evidence(operating_contract, path, value):
    data = operating_contract.model_dump()
    parent = data
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(ValidationError) as exc:
        OperatingContract.model_validate(data)
    assert exc.value.errors()[0]["loc"] == path


def test_operating_contract_voltage_consistency(operating_contract):
    data = operating_contract.model_dump()
    barrier = dict(
        barrier_id=1,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=1_000_000,
        min_creepage_nm=2_000_000,
        min_dti_nm=500_000,
        working_voltage_peak_mv=325_000,
    )
    domains = data["voltage_domains"]
    populated = (([barrier], []), ([], [barrier]), ([barrier], [barrier]))
    for outer, inner in populated:
        data["galvanic_barriers"] = outer
        domains["galvanic_barriers"] = inner
        with pytest.raises(ValidationError, match="SELV_NO_BARRIER"):
            OperatingContract.model_validate(data)
    data["galvanic_barriers"] = []
    domains["galvanic_barriers"] = []
    data["voltage_regime"] = "BARRIER_RATED"
    with pytest.raises(ValidationError, match="voltage_regime"):
        OperatingContract.model_validate(data)
    domains["voltage_regime"] = "BARRIER_RATED"
    for outer, inner in populated:
        data["galvanic_barriers"] = outer
        domains["galvanic_barriers"] = inner
        OperatingContract.model_validate(data)
    data["galvanic_barriers"] = [barrier]
    domains["galvanic_barriers"] = [barrier | {"min_clearance_nm": 2_000_000}]
    with pytest.raises(ValidationError, match="galvanic_barriers"):
        OperatingContract.model_validate(data)


def test_operating_contract_integer_units_and_receipt(operating_contract):
    contract = operating_contract
    digest = "a" * 64
    assert OperatingContract.model_validate_json(contract.model_dump_json()) == contract
    assert contract.status == "draft"
    for key, value in (
        ("dissipation_uw", 10.0),
        ("height_nm", True),
        ("tj_max_mk", 273_150),
        ("variant_max_voltage_mv", "3300"),
        ("r_theta_ja_mk_per_w", 1000),
    ):
        data = contract.model_dump()
        data["component_bindings"][0][key] = value
        with pytest.raises(ValidationError):
            OperatingContract.model_validate_json(json.dumps(data))
    for field, value in (("pcb_ordinal", 1.0), ("archive_sha256", "z" * 64)):
        data = contract.model_dump()
        data["source_ref"][field] = value
        with pytest.raises(ValidationError):
            OperatingContract.model_validate(data)
    receipt = CompiledContractReceipt(
        operating_contract_sha256=digest,
        imported_board_ir_sha256=digest,
        compiled_board_ir_sha256=digest,
        catalog_manifest_sha256=digest,
        preserved_expected_links=0,
        study_validations=contract.study_validations,
    )
    assert CompiledContractReceipt.model_validate_json(receipt.model_dump_json()) == receipt


def test_sealed_m3_bundles():
    library = Path(os.environ.get("PCB_DATA_DIR", Path(sys.prefix).parent / "pcb-data")) / "parts_library"
    if not library.is_dir():
        pytest.skip("Set PCB_DATA_DIR to the authoritative pcb-data for the sealed catalog")
    catalog = json.loads((library / "catalog_manifest.json").read_bytes())
    paths = {p.relative_to(library).as_posix() for p in (library / "bundles").rglob("*.json")}
    assert paths == {entry["bundle_relpath"] for entry in catalog["entries"]}
    assert catalog["total_parts"] == (
        catalog["verified_parts"] + catalog["failed_parts"] + catalog["inconclusive_parts"]
    )
    assert len(paths) == len(catalog["entries"]) == catalog["total_parts"] >= 2_457
    for entry in catalog["entries"]:
        raw = (library / entry["bundle_relpath"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["bundle_sha256"], entry["part_id"]
        assert PartBundle.model_validate_json(raw).part_id == entry["part_id"]
