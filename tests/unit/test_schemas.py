"""Unit tests for passive schemas/, strict canonical JSON decoding, and disjoint error contracts."""

from __future__ import annotations

import json
import pytest

from schemas.board_ir import (
    BoardIR,
    BoardOutline,
    ComponentInstance,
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
from schemas.tokens import CoupledThermalResult, SupervisedExecutionReceipt, ThinWaistEnvelope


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
        envelope=ThinWaistEnvelope(trace_id="trace-1", causal_assumptions=[HypothesisId.H04, HypothesisId.H07]),
        overall_verdict=Verdict.FAILED,
        accounting=ledger,
        receipt=DeterministicReceipt(
            platform_arch="arm64",
            container_digest="sha256:test",
            git_commit_sha="bc0f333",
            board_ir_sha256="a" * 64,
            config_sha256="b" * 64,
            fidelity_mode=FidelityMode.TWO_D_ONLY,
        ),
        supervisor_token=SupervisedExecutionReceipt(network_disabled=True, orphan_processes_detected=0),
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


def test_m2_calibration_thermal_and_multiphysics_schemas_roundtrip() -> None:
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
    pm = PhysicsMetrics(
        board_id="minimal_board",
        board_ir_sha256="a" * 64,
        thermal_token=CoupledThermalResult(energy_balance_residual=1e-8),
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
    assert bundle.spice_models[0].pin_binding_verified is True
    assert bundle.ibis_endpoints[0].pullup_r_on_ohm == pytest.approx(688.83)
    assert bundle.touchstones[0].measurement_topology == "two_port_series_thru"

    board = _minimal_board()
    assert board.stackup.copper_rho_ref_temp_mk == 293_150
    cell = SpatialTempCell(layer_id=1, x_nm=0, y_nm=0, temp_k=330.5)
    assert cell.temp_k == pytest.approx(330.5)
