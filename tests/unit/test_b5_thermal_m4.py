"""Post-drill contact and B4/B5 single-junction reconciliation."""

import json

import pytest

from field_extractor.thermal_2d import extract_thermal_2d
from operating_sim.thermal_coupling import evaluate_thermal_coupling
from schemas import board_ir as ir, canonical_board as cb
from schemas.errors import AssumptionViolation
from schemas.field_model import ExtractionDiagnostics, FieldModel
from test_b4_thermal import MM, case, rect


def package_case(bc=None):
    b, c = case(bc, pads=((3, 3, 5, 7), (5, 4, 6, 6)), power=0.1)
    comp = b.components[0]
    b.components[0] = comp.model_copy(
        update=dict(
            pads=[p.model_copy(update={"is_thermal_pad": True}) for p in comp.pads],
            body_outline=rect(2, 2, 8, 8).exterior,
            height_nm=MM,
            r_theta_jc_bot_mk_per_w=5000,
            r_theta_jb_mk_per_w=20000,
            r_theta_jc_top_mk_per_w=18000,
        )
    )
    c.topology.component_attachments.append(
        cb.ComponentAttachmentFlag(component_id=1, attached=False, attached_pad_count=0, total_pad_count=2)
    )
    return b, c


def device(b, c, field):
    model = FieldModel(
        board_id=b.board_id,
        board_ir_sha256=c.board_ir_sha256,
        fidelity_mode="2d_only",
        thermal_field=field,
        overall_verdict=field.verdict,
        diagnostics=ExtractionDiagnostics(
            mesher_backend=field.solver_backend,
            total_mesh_elements=field.territory_fine_cells + field.coarse_cells,
            max_kcl_residual=0,
            max_joule_residual=0,
            converged_rails=0,
            skipped_rails=0,
            failed_rails=0,
        ),
    )
    return evaluate_thermal_coupling(b, c, model)[0][0]


def test_post_drill_area_beats_unrouted_signal_and_edge_touch():
    b, c = package_case()
    b.components[0] = b.components[0].model_copy(update={"r_theta_jc_top_mk_per_w": None})
    field = extract_thermal_2d(b, c)
    temp = field.pad_temperatures_k["U1"]
    assert device(b, c, field).t_junction_k == pytest.approx(temp + 0.4)
    # First pad overlaps, second shares a line only.
    c.exact_fab_view.post_drill_copper[-1].polygons[:] = [rect(0, 0, 5, 10)]
    assert device(b, c, field).t_junction_k == pytest.approx(temp + 2.0)


@pytest.mark.parametrize("enclosed", [False, True])
def test_single_junction_partition_and_bad_receipt(enclosed):
    e = ir.EnclosureSpec(
        length_nm=20 * MM,
        width_nm=20 * MM,
        height_nm=14 * MM,
        top_clearance_nm=6 * MM,
        bottom_clearance_nm=6 * MM,
        side_clearance_nm=5 * MM,
    )
    b, c = package_case(ir.ThermalBoundarySpec(enclosure=e if enclosed else None))
    field = extract_thermal_2d(b, c)
    dev = device(b, c, field)
    qb = (dev.t_junction_k - dev.t_board_pad_k) / 4
    qt = (dev.t_junction_k - dev.t_case_top_k) / 18
    assert 0 < qt < dev.power_w
    assert qb + qt == pytest.approx(dev.power_w, abs=1e-10)
    assert field.total_dissipated_power_w == pytest.approx(qb + qt, rel=1e-6)
    k = next(i for i, n in enumerate(field.notes) if n.startswith("package.v1 "))
    field.notes[k] = "package.v1 " + json.dumps([1, 0.1, qt, dev.t_case_top_k, 0.01])
    with pytest.raises(AssumptionViolation, match="partition"):
        device(b, c, field)


def test_audited_courtyard_cannot_cool_package():
    b, c = package_case()
    b.preflight_audit.append(
        ir.PreFlightAuditEntry(
            category="human_texture_preserved", code="COURTYARD_FALLBACK", affected_ids=[1], detail="F.CrtYd"
        )
    )
    field = extract_thermal_2d(b, c)
    assert device(b, c, field).t_case_top_k is None
    b.components[0] = b.components[0].model_copy(update={"body_outline": []})
    assert field == extract_thermal_2d(b, c)


def test_missing_package_receipt_cannot_reapply_all_power():
    b, c = package_case()
    f = extract_thermal_2d(b, c)
    f.notes[:] = [s for s in f.notes if not s.startswith("package.v1 ")]
    with pytest.raises(AssumptionViolation, match="missing or unexpected package"):
        device(b, c, f)
