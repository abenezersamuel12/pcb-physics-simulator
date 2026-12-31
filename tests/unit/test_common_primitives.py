"""Wave A1 parity, error contracts, schema transition and dependency boundaries."""

import os
import subprocess
from decimal import Decimal, localcontext
from hashlib import sha256
from math import asin, ceil, pi, sqrt
from pathlib import Path

import numpy as np
import pytest
import skrf
from pydantic import ValidationError

from common_primitives.bilinear import bilinear_s_to_y, two_port_bilinear_error
from common_primitives.outline import (
    CHORD_SAGITTA_NM,
    arc_points,
    check_precision,
    expanded_outline,
    point,
    xy,
)
from common_primitives.pads import (
    courtyard_fallback_ids,
    disc_points,
    has_exposed_pad_pin,
    has_trusted_package_body,
    outer_copper_layer_ids,
    pad_polygon_nm,
    pad_shapely_nm,
    resolve_thermal_pads,
)
from geometry_compiler import lowerer
from operating_sim import pdn_skrf
from schemas import board_ir as ir
from schemas.build_facts import BuildFacts, ViolationRecord
from schemas.canonical_board import CanonicalBoard, SolverGeometryViews
from schemas.coupled_state import OperatingPointResult, PhysicsMetric, PhysicsMetrics
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
)
from schemas.facts_bundle import DeterministicReceipt, FactsBundle
from schemas.field_model import (
    DcRailExtraction,
    ExtractionDiagnostics,
    FieldModel,
    PdnExtraction,
    RfExtraction,
    SiLineExtraction,
    ThermalFieldExtraction,
)
from scripts import ci_checks


def _arc(radius=100_000):
    return ir.ArcSegmentNm(start=point(-radius, 0), mid=point(0, radius), end=point(radius, 0))


@pytest.mark.parametrize("sagitta", [0.25, 45, 2000])
def test_arc_resolution_and_anchors(sagitta):
    arc = _arc()
    points = arc_points(arc, sagitta_nm=sagitta)
    n = ceil((pi / 2) / (4 * asin(sqrt(sagitta / 200_000))))
    assert len(points) == 2 * n + 1
    assert points[::n] == [arc.start, arc.mid, arc.end]
    assert CHORD_SAGITTA_NM == 45
    if sagitta == 45:
        assert points == arc_points(arc)


@pytest.mark.parametrize("reverse", [False, True])
def test_expand_sampled_arc_across_ring_seam(reverse):
    arc = _arc()
    ring = [arc.mid, arc.end, arc.start]
    outline = ir.BoardOutline(
        outer_ring=[point(-2e5, -2e5), point(2e5, -2e5), point(2e5, 2e5), point(-2e5, 2e5)],
        cutouts=[ring[::-1] if reverse else ring],
        analytic_arcs=[arc],
    )
    expanded = expanded_outline(outline)
    assert expanded == lowerer.expanded_outline(outline)
    assert not expanded.analytic_arcs and outline.analytic_arcs == [arc]
    assert set(expanded.cutouts[0]) == set(arc_points(arc))
    with pytest.raises(CandidateViolation, match="Overlapping"):
        expanded_outline(outline.model_copy(update={"analytic_arcs": [arc, arc]}))


def test_invalid_arc_and_precision_limits():
    flat = _arc().model_copy(update={"mid": point(0, 0)})
    with pytest.raises(CandidateViolation, match="Arc requires three non-collinear points") as exc:
        arc_points(flat)
    assert exc.value.violation_code == CandidateViolationCode.CV_SCHEMA
    with pytest.raises(CandidateViolation) as exc:
        arc_points(_arc(10**15))
    assert exc.value.violation_code == CandidateViolationCode.CV_COMPLEXITY
    assert xy(point(2.5, -3.5)) == (2, -4)
    check_precision([point(2**52 - 1, 0)])
    with pytest.raises(CandidateViolation, match="precision"):
        check_precision([point(0, 1 - 2**52)], margin=1)


@pytest.mark.parametrize("bad", [0, -1, np.inf, np.nan])
def test_invalid_sagitta(bad):
    with pytest.raises(CandidateViolation, match="sagitta"):
        arc_points(_arc(), sagitta_nm=bad)


def _pad(pad_id=1, group=7, **changes):
    return ir.PadSpec(
        **(
            dict(
                pad_id=pad_id,
                component_id=3,
                pin_id=pad_id,
                pin_number=str(pad_id),
                logical_pin_group_id=group,
                net_id=1,
                layer_ids=[1],
                shape="rect",
                center=point(2**51 + 1, -555),
                width_nm=500_001,
                height_nm=300_003,
                rotation_mdeg=-32_153,
            )
            | changes
        )
    )


@pytest.mark.parametrize("sides", [12, 48, 73])
def test_disc_lattice(sides):
    center = point(17, -21)
    assert disc_points(center, 300.5, sides) == lowerer.disc(center, 300.5, sides).exterior
    assert disc_points(center, 1) == lowerer.disc(center, 1).exterior
    with pytest.raises(CandidateViolation, match="Disc radius"):
        disc_points(center, 0.5)


@pytest.mark.parametrize(
    "params",
    [
        {},
        dict(shape="circle", height_nm=500_001),
        dict(shape="oval"),
        dict(shape="oval", width_nm=300_003),
        dict(shape="roundrect"),
        dict(shape="roundrect", corner_radius_nm=0),
        dict(shape="roundrect", corner_radius_nm=97_201, rotation_mdeg=451_123),
        dict(shape="polygon", polygon=[point(1, 2), point(2, 0), point(0, 0), point(1, 2)]),
    ],
)
def test_pad_vertex_for_vertex_parity(params):
    pad = _pad(**params)
    expected = lowerer.pad_polygon(pad)
    assert pad_polygon_nm(pad) == expected
    assert pad_shapely_nm(pad).equals_exact(lowerer.geometry(expected), 0)


@pytest.mark.parametrize(
    "params,reason",
    [
        (dict(shape="roundrect", corner_radius_nm=150_002), "corner_radius_nm"),
        (dict(shape="polygon"), "Missing polygon"),
        (dict(shape="circle"), "unequal diameters"),
        (dict(shape="polygon", polygon=[point(0, 0), point(1, 1), point(2, 2)]), "Degenerate"),
    ],
)
def test_invalid_pad(params, reason):
    with pytest.raises(CandidateViolation, match=reason) as exc:
        pad_polygon_nm(_pad(**params))
    assert exc.value.violation_code == CandidateViolationCode.CV_SCHEMA


def _component(*pads, group=None):
    return ir.ComponentInstance(
        component_id=3,
        refdes="U3",
        part_id="chip",
        side="top",
        center=point(0, 0),
        pads=list(pads),
        thermal_pad_group_id=group,
    )


def _package_board(comp):
    return ir.BoardIR(
        board_id="thermal",
        source_format="fixture",
        components=[comp],
        stackup=dict(layers=[dict(layer_id=1, name="L1", kind="copper", thickness_nm=35_000, z_bottom_nm=0)]),
        outline=dict(outer_ring=[point(0, 0), point(10, 0), point(0, 10)]),
        voltage_domains={},
        contract=dict(
            terminals=[
                dict(
                    component_id=3,
                    terminal_group_id=9,
                    logical_pin_group_id=7,
                    name="thermal",
                    net_id=1,
                    role="load",
                )
            ]
        ),
    )


def test_explicit_thermal_group_maps_by_component_and_never_selects_nc():
    a, b = _pad(2), _pad(4)
    comp = _component(b, _pad(3, is_nc=True), _pad(1, 9, is_thermal_pad=True), a, group=9)
    board = _package_board(comp)
    assert resolve_thermal_pads(board, comp) == [a, b]
    assert resolve_thermal_pads({(3, 9): 7}, comp) == [a, b]
    assert resolve_thermal_pads({(4, 9): 7}, comp) == [comp.pads[2]]
    assert comp.pads[0] == b


def test_unresolved_group_never_falls_back():
    comp = _component(_pad(is_nc=True), _pad(2, 9, is_thermal_pad=True), group=7)
    with pytest.raises(AssumptionViolation, match="U3: unresolved thermal pad group 7") as exc:
        resolve_thermal_pads({}, comp, fallback_to_non_nc=True)
    assert exc.value.hypothesis_id == HypothesisId.H11
    assert resolve_thermal_pads({}, comp, require_explicit_group=False, fallback_to_non_nc=True) == []


def test_thermal_flags_and_opt_in_fallback():
    a, b = _pad(1), _pad(4)
    nc = _pad(2, is_thermal_pad=True, is_nc=True)
    comp = _component(b, nc, a)
    assert resolve_thermal_pads({}, comp) == []
    assert resolve_thermal_pads({}, comp, fallback_to_non_nc=True) == [a, b]
    thermal = _pad(3, is_thermal_pad=True)
    assert resolve_thermal_pads({}, _component(b, nc, thermal, a), fallback_to_non_nc=True) == [thermal]


def test_exposed_pad_requires_a_non_nc_flag_or_resolved_group():
    comp = _component(_pad(), group=9)
    assert has_exposed_pad_pin(_package_board(comp), comp)
    assert has_exposed_pad_pin({(3, 9): 7}, comp)
    assert has_exposed_pad_pin({}, _component(_pad(is_thermal_pad=True)))
    assert not has_exposed_pad_pin({}, _component(_pad(), _pad(2, is_thermal_pad=True, is_nc=True)))
    unmatched = _component(_pad(is_nc=True), _pad(2, 8, is_thermal_pad=True), group=7)
    with pytest.raises(AssumptionViolation, match="unresolved thermal pad group"):
        has_exposed_pad_pin({}, unmatched)
    assert not has_exposed_pad_pin({}, unmatched, require_explicit_group=False)


def test_trusted_body_requires_measured_dimensions_and_non_courtyard_provenance():
    outline = [point(0, 0), point(5, 0), point(0, 5)]
    comp = _component().model_copy(update={"body_outline": outline, "height_nm": 500_000})
    board = _package_board(comp)
    assert has_trusted_package_body(board, comp)
    for edit in ({"height_nm": 0}, {"height_nm": -1}, {"body_outline": outline[:2]}):
        assert not has_trusted_package_body(board, comp.model_copy(update=edit))
    assert not has_trusted_package_body(board.model_copy(update={"source_format": "easyeda"}), comp)
    entry = ir.PreFlightAuditEntry(
        category="human_texture_preserved", code="COURTYARD_FALLBACK", detail="fixture", affected_ids=[1, 2]
    )
    audit = [
        entry,
        entry.model_copy(update={"affected_ids": [2, 3]}),
        entry.model_copy(update={"code": "OTHER", "affected_ids": [4]}),
    ]
    fallback = board.model_copy(update={"preflight_audit": audit})
    ids = courtyard_fallback_ids(fallback)
    assert ids == {1, 2, 3}
    assert not has_trusted_package_body(fallback, comp)
    assert not has_trusted_package_body(fallback, comp, courtyard_ids=ids)
    assert has_trusted_package_body(fallback, comp.model_copy(update={"component_id": 4}), courtyard_ids=ids)


def test_outer_copper_layers_use_physical_order_and_ignore_dielectrics():
    board = _package_board(_component())
    assert outer_copper_layer_ids(board) == (1, 1)
    layers = [
        ir.LayerSpec(layer_id=lid, name=str(lid), kind=kind, thickness_nm=35_000, z_bottom_nm=z)
        for lid, kind, z in (
            (2, "copper", 300_000),
            (1, "dielectric", 0),
            (9, "copper", 200_000),
            (7, "copper", 100_000),
            (5, "dielectric", 400_000),
        )
    ]
    stackup = ir.StackupSpec(layers=layers)
    assert outer_copper_layer_ids(board.model_copy(update={"stackup": stackup})) == (7, 2)
    dielectric = ir.StackupSpec(layers=[layers[1]])
    with pytest.raises(AssumptionViolation, match="copper layer") as exc:
        outer_copper_layer_ids(board.model_copy(update={"stackup": dielectric}))
    assert exc.value.hypothesis_id == HypothesisId.H11


def test_murata_series_thru():
    model = Path("raw_models/touchstone_murata_24/GRM21BR61A106KE19.s2p")
    path = Path(os.environ.get("PCB_DATA_DIR", "pcb-data")) / model
    if not path.exists() and "PCB_DATA_DIR" not in os.environ and Path(".git").is_file():
        common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
        path = Path(common).parent / "pcb-data" / model
    if not path.exists():
        pytest.skip(f"Missing vendor model {path}")
    assert (
        sha256(path.read_bytes()).hexdigest()
        == "82fc1767c8cc310d393455a78e894f649cd2f5ec47667403fe6c85b4e6465e96"
    )
    network = skrf.Network(str(path))
    s, refs = network.s, network.z0.real
    assert s.shape == (401, 2, 2)
    y, err = bilinear_s_to_y(s, refs)
    expected, reference_err = pdn_skrf.bilinear_s_to_y(s, refs)
    np.testing.assert_array_equal(y, expected)
    assert err == reference_err == two_port_bilinear_error(y, refs, s)
    assert err < 1e-14


def test_off_diagonal_residual_preserves_irrational_root():
    y = np.array([[0, 1], [0, 0]])
    s = np.array([[1, -2 * np.sqrt(3750.0)], [0, 1]])
    with localcontext() as ctx:
        ctx.prec = 60
        exact = abs(Decimal(float(s[0, 1])) + 2 * Decimal(3750).sqrt())
    assert two_port_bilinear_error(y, [50, 75], s) == pytest.approx(float(exact), rel=1e-14, abs=0)


def test_two_port_detects_lost_common_mode_and_singular_inverse():
    r = 2.0**-40
    s = (-0.5 + r) * np.array([[1, -1], [-1, 1]])
    lossy = (np.ones((2, 2)) - s / r) / 50
    assert two_port_bilinear_error(lossy, [50, 50], s) > 5e-6
    with pytest.raises(AssumptionViolation, match="round-trip") as exc:
        bilinear_s_to_y(s)
    assert exc.value.hypothesis_id == HypothesisId.H02
    with pytest.raises(AssumptionViolation, match="Singular"):
        two_port_bilinear_error(-np.eye(2), [1, 1], np.zeros((2, 2)))


def test_two_port_short_open_and_subnormal():
    s = np.array([np.eye(2), -np.eye(2), [[0, 1], [1, 0]], [[1e-310j, 1], [1, 0]]])
    original = s.copy()
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(s)
    np.testing.assert_array_equal(s, original)
    np.testing.assert_array_equal(y[0], 0)
    assert np.all(y[1].diagonal().real > 1e10)
    np.testing.assert_array_equal(y[2].sum(axis=1), 0)
    assert np.isfinite(y).all() and 0 < err <= 1e-12


@pytest.mark.parametrize(
    "s,z0",
    [
        (np.zeros((2, 3)), 50),
        ([[0, np.nan], [0, 0]], 50),
        (np.eye(2), [0, 1]),
        (np.eye(2), [1, 2, 3]),
        (np.eye(2), 50 + 1j),
        (-np.eye(2), 1e-300),
    ],
)
def test_bilinear_invalid_inputs(s, z0):
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y(s, z0)
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize("n", [1, 2, 4])
def test_matched_ports_and_empty_batch(n):
    refs = np.arange(n) + 50.0
    y, err = bilinear_s_to_y(np.zeros((n, n)), refs)
    np.testing.assert_allclose(y, np.diag(1 / refs))
    assert err <= 1e-12
    y, err = bilinear_s_to_y(np.empty((0, n, n)), refs)
    assert y.shape == (0, n, n) and err == 0


def test_leaf_import_guard(monkeypatch, tmp_path):
    src = tmp_path / "src"
    leaf = src / "common_primitives"
    leaf.mkdir(parents=True)
    monkeypatch.setattr(ci_checks, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(ci_checks, "SRC_DIR", src)
    monkeypatch.setattr(ci_checks, "SCHEMAS_DIR", tmp_path / "schemas")
    (leaf / "outline.py").write_text("from schemas.board_ir import PointNm\n")
    module = leaf / "pads.py"
    allowed = "import math, numpy as np\nfrom shapely.geometry import Polygon\nfrom .outline import xy\n"
    module.write_text(allowed)
    for package in ci_checks.SUBSYSTEM_PACKAGES:
        (src / package).mkdir()
        (src / package / "consumer.py").write_text("from common_primitives.pads import pad_polygon_nm\n")
    assert ci_checks.check_acyclic_imports() == []
    ci_checks.SCHEMAS_DIR.mkdir()
    schema = ci_checks.SCHEMAS_DIR / "board_ir.py"
    schema.write_text("import common_primitives.pads\n")
    assert any("forbidden cross-subsystem" in e for e in ci_checks.check_acyclic_imports())
    schema.write_text("")
    for forbidden in ("skrf", "scipy", "gmsh", "PIL", "gerbonara", "pydantic", "requests", "operating_sim"):
        module.write_text(allowed + f"def inner():\n    from {forbidden}.submodule import item as alias\n")
        errors = ci_checks.check_acyclic_imports()
        assert any("common_primitives" in e and forbidden in e for e in errors)
    module.write_text("import numpy, unrelated_io\n")
    assert any("unrelated_io" in e for e in ci_checks.check_acyclic_imports())
    path = module.relative_to(tmp_path)
    for statement, targets in (
        ("from .. import operating_sim", ("operating_sim",)),
        ("from .. import operating_sim as op", ("operating_sim",)),
        ("def f(): from .. import operating_sim", ("operating_sim",)),
        ("from ..operating_sim import pdn_skrf", ("operating_sim", "operating_sim.pdn_skrf")),
        ("from .. import *", ()),
        ("from ... import scipy", ("scipy",)),
        ("from .. import numpy", ()),
    ):
        module.write_text(f"\n{statement}\n")
        assert set(ci_checks.check_acyclic_imports()) == {
            f"{path}:2: relative import escapes top-level package",
            *(f"{path}: forbidden common_primitives leaf import `{target}`" for target in targets),
        }, statement
    module.write_text("import scipy as sp\n")
    assert ci_checks.check_acyclic_imports() == [f"{path}: forbidden common_primitives leaf import `scipy`"]
    module.write_text(allowed)
    (leaf / "outline.py").write_text("from . import pads\n")
    assert any("Circular import" in e for e in ci_checks.check_acyclic_imports())


def test_retired_schema_fields_are_absent():
    for model, fields in [
        (CanonicalBoard, ("input_token", "metal_token")),
        (SolverGeometryViews, ("thermal_view_ready", "rf_roi_view_ready")),
        (BuildFacts, ("build_token",)),
        (ViolationRecord, ("location_x_nm", "location_y_nm")),
        (FieldModel, ("field_token", "dc_token", "field_3d_token")),
        (PhysicsMetrics, ("thermal_token",)),
        (OperatingPointResult, ("bipolar_supported",)),
        (FactsBundle, ("envelope", "supervisor_token")),
        (ir.PadSpec, ("die_length_nm",)),
        (ir.SiRouteContract, ("driver_terminal", "receiver_terminal", "data_rate_mbps", "rise_time_ps")),
    ]:
        assert set(fields).isdisjoint(model.model_fields)


def test_optional_diagnostics_and_fidelity_defaults():
    for model, fields in [
        (ExtractionDiagnostics, ("gmsh_random_seed", "gmsh_num_threads")),
        (DcRailExtraction, ("copper_loss_error_bounds", "max_via_current_density_error_bounds")),
    ]:
        for name in fields:
            assert model.model_fields[name].default is None
    for model in (FieldModel, DeterministicReceipt):
        assert model.model_fields["requested_fidelity_mode"].default is FidelityMode.TWO_D_ONLY
    for model in (
        DcRailExtraction,
        ThermalFieldExtraction,
        SiLineExtraction,
        PdnExtraction,
        RfExtraction,
        PhysicsMetric,
    ):
        expected = FidelityMode.TWO_D_PLUS_3D_ROI if model is RfExtraction else FidelityMode.TWO_D_ONLY
        assert model.model_fields["executed_fidelity_mode"].default is expected
        assert "fidelity_mode" in model.model_fields


def test_field_model_roundtrip_separates_request_from_execution():
    errors = dict(e_numerical=0.1, e_model=0.0, e_dimensional=0.0, e_input=0.0, e_total=0.1)
    rail = DcRailExtraction(
        rail_id="vcc",
        observable_key="dc:vcc",
        supply_net_id=1,
        return_net_id=2,
        load_current_a=1.0,
        verdict="INCONCLUSIVE",
        executed_fidelity_mode="2d_only",
        copper_loss_error_bounds=dict(errors, unit="W"),
        max_via_current_density_error_bounds=dict(errors, unit="A/mm2"),
    )
    model = FieldModel(
        board_id="sample",
        board_ir_sha256="a" * 64,
        dc_rails=[rail],
        fidelity_mode="2d_only",
        requested_fidelity_mode="full_3d",
        overall_verdict="INCONCLUSIVE",
        diagnostics=dict(
            mesher_backend="fixture",
            total_mesh_elements=0,
            max_kcl_residual=0.0,
            max_joule_residual=0.0,
            converged_rails=0,
            skipped_rails=0,
            failed_rails=0,
        ),
    )
    decoded = FieldModel.model_validate_json(model.model_dump_json())
    assert decoded == model
    with pytest.raises(ValidationError, match="executed_fidelity_mode"):
        DcRailExtraction.model_validate({**rail.model_dump(), "executed_fidelity_mode": None})
    assert decoded.diagnostics.gmsh_random_seed is decoded.diagnostics.gmsh_num_threads is None
    assert decoded.requested_fidelity_mode is FidelityMode.FULL_3D
    assert decoded.dc_rails[0].executed_fidelity_mode is FidelityMode.TWO_D_ONLY
    assert decoded.dc_rails[0].copper_loss_error_bounds.unit == "W"
    assert decoded.dc_rails[0].max_via_current_density_error_bounds.unit == "A/mm2"


def test_receipt_and_bundle_without_tokens():
    legacy = dict(
        platform_arch="arm64",
        container_digest="fixture",
        git_commit_sha="fixture",
        board_ir_sha256="a" * 64,
        config_sha256="b" * 64,
        fidelity_mode="2d_only",
    )
    receipt = DeterministicReceipt(**legacy)
    assert receipt.requested_fidelity_mode is FidelityMode.TWO_D_ONLY
    with pytest.raises(ValidationError, match="requested_fidelity_mode"):
        DeterministicReceipt(**legacy, requested_fidelity_mode=None)
    assert receipt.network_disabled is False and receipt.orphan_processes_detected == 0
    bundle = FactsBundle(board_id="sample", overall_verdict="INCONCLUSIVE", accounting={}, receipt=receipt)
    assert bundle.receipt == receipt and bundle.sealed_token is None
    updated = DeterministicReceipt(
        **legacy, requested_fidelity_mode="full_3d", network_disabled=True, orphan_processes_detected=2
    )
    assert updated.requested_fidelity_mode is FidelityMode.FULL_3D
    assert updated.fidelity_mode is FidelityMode.TWO_D_ONLY
    with pytest.raises(ValidationError):
        DeterministicReceipt(**legacy, orphan_processes_detected=-1)
