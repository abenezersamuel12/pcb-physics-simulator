"""Synthetic B3 inputs and a B2 perimeter parity check. No field solving."""

from hashlib import sha256
from math import acos, atan2, hypot, pi, sin
from time import perf_counter

import pytest
from shapely import LineString, Polygon, Point, box
from shapely.affinity import rotate, translate

from buildability.checker import check_buildability
from buildability.connectivity import check_connectivity
from buildability.dfm_checker import check_dfm
from buildability.insulation_25d import check_insulation
from buildability.rf_keepouts import check_rf_keepouts
from schemas import board_ir as ir, canonical_board as cb
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode as CV,
    HypothesisId,
    SkipReason,
    Verdict,
)

MM = 1_000_000
STACK = ir.StackupSpec(
    layers=[
        dict(layer_id=3, name="B", kind="copper", thickness_nm=35000, z_bottom_nm=0),
        dict(layer_id=2, name="core", kind="dielectric", thickness_nm=1530000, z_bottom_nm=35000),
        dict(layer_id=1, name="T", kind="copper", thickness_nm=35000, z_bottom_nm=1565000),
    ]
)
ORIGIN = ir.PointNm(x_nm=0, y_nm=0)


def points(shape):
    return [ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM)) for x, y in list(shape.exterior.coords)[:-1]]


def board(**changes):
    options = dict(
        board_id="B3",
        source_format="synthetic",
        stackup=STACK,
        outline=dict(outer_ring=points(box(-10, -10, 10, 10))),
        nets=[dict(net_id=i, name=f"N{i}", is_ground=i == 2) for i in (1, 2)],
        voltage_domains=dict(
            domains=[
                dict(
                    domain_id=i,
                    name=f"D{i}",
                    net_ids=[i],
                    min_voltage_mv=0,
                    max_voltage_mv=5000,
                    nominal_voltage_mv=5000,
                )
                for i in (1, 2)
            ]
        ),
    )
    return ir.BoardIR(**(options | changes))


def canonical(b, metal=(), islands=(), resolved=(), shorts=(), pre=()):
    regions = [
        cb.LayerNetCopperRegion(
            region_id=i,
            layer_id=layer,
            net_id=net,
            polygons=[
                cb.IntPolygonNm(exterior=points(shape), holes=[points(Polygon(r)) for r in shape.interiors])
            ],
            total_area_nm2=round(shape.area * MM**2),
        )
        for i, (layer, net, shape) in enumerate(metal, 1)
    ]
    view = cb.ExactFabView(outline=b.outline, post_drill_copper=regions, pre_drill_pth_shorts=list(pre))
    graph = cb.PhysicalTopologyGraph(
        components=list(islands),
        resolved_terminals=list(resolved),
        cross_net_shorts=list(shorts),
        cw_h1_witness=dict(
            num_vertices=0,
            num_edges=0,
            num_faces=0,
            betti_0_components=len(islands),
            betti_1_loops=0,
            euler_characteristic=len(islands),
            independent_graph_matches=True,
        ),
    )
    # Intentionally omit all unrelated views. Access to one would raise AttributeError.
    return cb.CanonicalBoard.model_construct(
        board_id=b.board_id,
        board_ir_sha256=sha256(ir.dumps_canonical_board_ir(b)).hexdigest(),
        exact_fab_view=view,
        topology=graph,
    )


def component(cid, nets=(), **changes):
    return ir.ComponentInstance(
        **(
            dict(
                component_id=cid,
                refdes=f"C{cid}",
                part_id="cap",
                side="top",
                center=ORIGIN,
                pads=[
                    dict(
                        component_id=cid,
                        pad_id=100 * cid + p,
                        pin_id=p,
                        logical_pin_group_id=p,
                        pin_number=str(p),
                        net_id=n,
                        layer_ids=[1],
                        center=ir.PointNm(x_nm=2 * (p - 1) * MM, y_nm=2 * (cid - 1) * MM),
                        shape="rect",
                        width_nm=MM,
                        height_nm=MM,
                    )
                    for p, n in enumerate(nets, 1)
                ],
            )
            | changes
        )
    )


def island(cid, nets, pads, drills=()):
    return cb.ConductorComponent(
        topology_component_id=cid,
        net_ids_present=nets,
        pad_ids=pads,
        drill_ids=list(drills),
        total_area_nm2=MM**2,
    )


def link(cid, pin, net):
    return ir.NetPinLink(component_id=cid, logical_pin_group_id=pin, net_id=net)


@pytest.mark.parametrize("bank", [False, True], ids=["S2", "Sk"])
def test_symmetry_is_bijective_and_counts_changed_links(bank):
    components = [component(1, [2]), component(2, [1])] if bank else [component(1, [2, 1])]
    second = 201 if bank else 102
    links = [link(1, 1, 1), link(2, 1, 2) if bank else link(1, 2, 2)]
    eq = (
        dict(instance_equivalence_groups=[dict(group_id=1, component_ids=[1, 2])])
        if bank
        else dict(pin_equivalence_classes=[dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2])])
    )
    b = board(components=components, contract=dict(expected_net_pins=links, **eq))
    c = canonical(b, islands=[island(1, [2], [101]), island(2, [1], [second])])
    fact = check_connectivity(b, c)
    assert fact.symmetry_matches_applied == fact.connected_links == 2
    assert fact.verdict == Verdict.VERIFIED
    fixed = board(components=components, contract=dict(expected_net_pins=links))
    assert check_connectivity(fixed, c).connected_links == 0
    partial = check_connectivity(b, canonical(b, islands=[island(1, [2], [101])]))
    assert partial.connected_links == 1 and partial.open_nets == [1]


def test_no_partial_instance_permutation_or_reused_pin():
    b = board(
        components=[component(1, [1, 1]), component(2, [2, 2])],
        contract=dict(
            expected_net_pins=[link(1, 1, 1), link(1, 2, 2), link(2, 1, 2), link(2, 2, 1)],
            instance_equivalence_groups=[dict(group_id=1, component_ids=[1, 2])],
        ),
    )
    fact = check_connectivity(
        b, canonical(b, islands=[island(1, [1], [101, 102]), island(2, [2], [201, 202])])
    )
    assert fact.connected_links == 2 and fact.symmetry_matches_applied == 0
    assert fact.verdict == Verdict.FAILED


def test_split_expected_net_and_both_short_sources_survive_aggregation():
    b = board(
        components=[component(1, [1, 1])], contract=dict(expected_net_pins=[link(1, 1, 1), link(1, 2, 1)])
    )
    c = canonical(
        b,
        islands=[island(1, [1], [101]), island(2, [1], [102])],
        shorts=[dict(net_a_id=2, net_b_id=1)],
        pre=[
            dict(
                drill_id=3,
                layer_id=1,
                drill_net_id=1,
                contacted_net_id=2,
                drill_outer_radius_nm=200000,
                min_distance_nm=0,
            )
        ],
    )
    result = check_buildability(b, c)
    assert result.overall_verdict == Verdict.FAILED
    assert result.connectivity.open_nets == [1]
    assert [v.code for v in result.all_violations].count(CV.CV_SHORT) == 2
    assert result.all_violations[1].drill_ids == [3]
    assert all(v.severity == "fatal" for v in result.all_violations)


@pytest.mark.parametrize(
    "nets,pads,wired", [([0], [101], False), ([1], [101], True), ([0], [101, 102], True)]
)
def test_nc(nets, pads, wired):
    b = board(
        components=[component(1, [0, 0])],
        contract=dict(nc_pins=[dict(component_id=1, logical_pin_group_id=1)]),
    )
    fact = check_connectivity(b, canonical(b, islands=[island(1, nets, pads)]))
    assert bool(fact.wired_nc_pins) == wired
    if wired:
        assert fact.violations[0].code == CV.CV_DFM


# Physical endpoint identities from pcb-data/redteam_fixtures/ex_10601_l2_50_spec.json.
RAILS = [("VCC_12_4", "H1", 1, 2, "U29", 7, 6, 18), ("VCC5V", "H3", 7, 8, "U1", 1, 3, 21)]


def rail_fixture(case, fault):
    name, header, src, rs, load, dst, rd, count = case

    def part(cid, ref, s, r):
        nets = [0] * 8
        nets[s - 1], nets[r - 1] = 1, 2
        return component(cid, nets, refdes=ref)

    comps = [part(1, header, src, rs), part(2, load, dst, rd)]
    terms, physical = [], []
    severed = fault == "severed"
    for tid, (cid, pin, role, net) in enumerate(
        [
            (1, src, "source", 1),
            (2, dst, "load", 1),
            (1, rs, "return", 2),
            (2, rd, "return", 2),
            (2, dst, "sense_pos", 1),
            (2, rd, "sense_neg", 2),
        ],
        1,
    ):
        terms.append(
            dict(
                terminal_group_id=tid,
                component_id=cid,
                logical_pin_group_id=pin,
                name=f"{comps[cid - 1].refdes}.{pin}",
                role=role,
                net_id=net,
            )
        )
        if (fault == "missing" and tid == 2) or (fault == "sense" and tid == 6):
            continue
        if fault == "substitute" and tid == 2:
            cid, pin = 1, src
        physical.append(
            dict(
                terminal_group_id=tid,
                component_id=cid,
                logical_pin_group_id=pin,
                pad_id=cid * 100 + pin,
                center=comps[cid - 1].pads[pin - 1].center,
                net_id=net,
                layer_ids=[1],
                polygon=dict(
                    exterior=points(box(2 * pin - 2.5, 2 * cid - 2.5, 2 * pin - 1.5, 2 * cid - 1.5))
                ),
                topology_component_id=(
                    3 if cid == 2 and (severed and net == 1 or fault == "return" and net == 2) else net
                ),
            )
        )
    rail = dict(
        rail_id=name,
        supply_net_id=1,
        return_net_id=2,
        source_terminals=[1],
        load_terminals=[2],
        return_terminals=[3, 4],
        source_voltage_mv=5000,
        load_current_ua=1000,
        sense_pairs=[dict(label="kelvin", pos_terminal_group_id=5, neg_terminal_group_id=6)],
    )
    b = board(components=comps, contract=dict(terminals=terms, dc_rails=[rail]))
    islands = [
        island(1, [1], [100 + src] + ([] if severed else [200 + dst]), range(1, 3 if severed else count + 1)),
        island(2, [2], [100 + rs] + ([] if fault == "return" else [200 + rd])),
    ]
    if severed:
        islands.append(island(3, [1], [200 + dst]))
    if fault == "return":
        islands.append(island(3, [2], [200 + rd]))
    shorts = [dict(net_a_id=1, net_b_id=2)] if fault == "short" else []
    return b, canonical(b, islands=islands, resolved=physical, shorts=shorts)


@pytest.mark.parametrize("case", RAILS, ids=[r[0] for r in RAILS])
@pytest.mark.parametrize(
    "fault,disconnected",
    [
        ("intact", []),
        ("severed", [2, 5]),
        ("missing", [2]),
        ("substitute", [2]),
        ("sense", [6]),
        ("return", [4, 6]),
        ("short", [1, 2, 3, 4, 5, 6]),
    ],
)
def test_ex_10601(case, fault, disconnected):
    b, c = rail_fixture(case, fault)
    result = check_buildability(b, c)
    (status,) = result.connectivity.rail_statuses
    assert status.disconnected_terminal_group_ids == disconnected
    assert status.verdict == result.overall_verdict == (Verdict.FAILED if disconnected else Verdict.VERIFIED)
    assert status.sense_terminals_connected == (not set(disconnected).intersection([5, 6]))
    assert status.return_connected == (not set(disconnected).intersection([3, 4]))
    assert status.source_to_load_connected == (not set(disconnected).intersection([1, 2]))
    assert bool(
        [
            v
            for v in result.all_violations
            if v.rule_id == "terminal_reachability_open" and v.code == CV.CV_OPEN and v.severity == "fatal"
        ]
    ) == bool(disconnected)


def safety(
    metal, slots=(), outer=None, creep=6, air=3, dti=1, plated=False, islands=(), cutouts=(), **changes
):
    domains = board().voltage_domains.domains
    domains[0] = domains[0].model_copy(update={"max_voltage_mv": 300_000})
    barrier = dict(
        barrier_id=1,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=round(air * MM),
        min_creepage_nm=round(creep * MM),
        min_dti_nm=round(dti * MM),
        working_voltage_peak_mv=300000,
    )
    outline = dict(
        outer_ring=points(outer if outer is not None else box(-10, -10, 10, 10)),
        cutouts=[points(c) for c in cutouts],
        milled_slots=[
            dict(slot_id=i, polygon=points(shape), width_nm=MM, plated=plated)
            for i, shape in enumerate(slots, 1)
        ],
    )
    b = board(outline=outline, voltage_domains=dict(domains=domains, galvanic_barriers=[barrier]), **changes)
    result = check_buildability(b, canonical(b, metal, islands=islands))
    (measurement,) = result.insulation.measurements
    assert measurement.passed == (result.insulation.verdict == Verdict.VERIFIED)
    if not measurement.passed:
        assert result.overall_verdict == Verdict.FAILED
        assert any(v.code == CV.CV_ISOLATION and v.severity == "fatal" for v in result.all_violations)
    return measurement


GAP = [(1, 1, box(-4, -1.5, -1.6, 1.5)), (1, 2, box(1.6, -1.5, 4, 1.5))]


@pytest.mark.parametrize("angle,width", [(0, 1), (35, 1), (0, 0.999999), (0, 0.75)])
def test_bp_5a(angle, width):
    def turn(shape):
        return rotate(shape, angle, origin=(0, 0))

    slot = turn(box(-0.5, -4, width - 0.5, 4))
    m = safety([(layer, n, turn(shape)) for layer, n, shape in GAP], [slot])
    expected = 1 + 2 * hypot(1.1, 2.5) if width == 1 else 3.2
    print(
        f"BP-5A {angle=} {width=} creepage_nm={m.measured_creepage_25d_nm} air_nm={m.measured_air_clearance_nm}"
    )
    assert m.measured_air_clearance_nm == pytest.approx(3200000, abs=2)
    assert m.measured_creepage_25d_nm == pytest.approx(expected * MM, abs=2)
    assert m.slot_grooves_effective == ([1] if width == 1 else [])
    assert m.slot_grooves_rejected_narrow == ([] if width == 1 else [1])
    assert m.passed == (width == 1)


def test_exterior_notch():
    outer = box(-10, -10, 10, 10).difference(box(-0.5, -4, 0.5, 11))
    m = safety(GAP, outer=outer)
    assert m.measured_creepage_25d_nm == 6462600 and m.measured_air_clearance_nm == 3200000


@pytest.mark.parametrize("dti,passed", [(1.53, True), (1.531, False)])
def test_wrap_and_dti(dti, passed):
    face = box(7, -1, 9, 1)
    m = safety([(1, 1, face), (3, 2, face)], creep=3.53, air=3.53, dti=dti)
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == 3530000
    assert m.measured_dti_nm == 1530000 and m.passed == passed


def test_diagonal_wall_unfolding():
    m = safety([(1, 1, box(8, -2, 9, -1)), (3, 2, box(8, 1, 9, 2))], creep=4)
    assert m.measured_creepage_25d_nm == round(hypot(3.53, 2) * MM)


def test_cross_slot_routed_air():
    m = safety([GAP[0], (3, 2, GAP[1][2])], [box(-0.5, -4, 0.5, 4)], creep=4)
    assert m.measured_air_clearance_nm == round((2.2 + hypot(1, 1.53)) * MM)
    assert m.measured_creepage_25d_nm == 7064906


@pytest.mark.parametrize("shield", [True, False])
def test_floating_bridge(shield):
    shape = box(-1, -1, 1, 1)
    parts = [component(3, is_shield=True, body_outline=points(shape))] if shield else []
    m = safety(GAP + ([] if shield else [(1, 0, shape)]), components=parts, creep=3)
    assert m.floating_metal_bridged and not m.passed
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == 1200000
    far = safety(GAP + [(1, 0, box(6, 6, 7, 7))], creep=3)
    assert not far.floating_metal_bridged and far.passed


def test_explicit_domains_required_even_without_barriers():
    b = board()
    with pytest.raises(AssumptionViolation, match="H-08"):
        check_insulation(b.model_copy(update={"voltage_domains": ir.VoltageDomainMap()}), canonical(b))


@pytest.mark.parametrize(
    "override",
    [
        {"max_voltage_mv": 60_001},
        {"min_voltage_mv": -60_001},
        {"nominal_voltage_mv": 60_001},
        {"nominal_voltage_mv": -60_001},
        {"is_mains_or_hv": True},
    ],
)
def test_hv_requires_barrier(override):
    b = board()
    domains = b.voltage_domains.domains
    domains[1] = domains[1].model_copy(update=override)
    with pytest.raises(AssumptionViolation, match="requires explicit galvanic_barriers") as error:
        check_insulation(b, canonical(b))
    assert error.value.hypothesis_id == HypothesisId.H08


def barrier(i=1, clearance=3_000_000, creep=3_200_000, dti=1_500_000):
    return ir.GalvanicBarrierSpec(
        barrier_id=i,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=clearance,
        min_creepage_nm=creep,
        min_dti_nm=dti,
        working_voltage_peak_mv=300_000,
    )


@pytest.mark.parametrize("rated", [False, True])
@pytest.mark.parametrize("name", ["UNRATED", "unrated", " UNRATED "])
def test_unrated_even_with_barrier(rated, name):
    b = board()
    domains = b.voltage_domains.domains
    domains[1] = domains[1].model_copy(update={"name": name})
    if rated:
        b.voltage_domains.galvanic_barriers.append(barrier())
    with pytest.raises(AssumptionViolation, match="Unrated voltage domains") as error:
        check_insulation(b, canonical(b))
    assert error.value.hypothesis_id == HypothesisId.H08


@pytest.mark.parametrize(
    "regime,barriers,high",
    [
        ("BARRIER_RATED", [], False),
        ("SELV_NO_BARRIER", [barrier()], False),
        ("SELV_NO_BARRIER", [], True),
        ("BARRIER_RATED", [barrier().model_copy(update={"domain_b_id": 1})], False),
    ],
)
def test_inconsistent_regime_or_self_barrier(regime, barriers, high):
    b = board()
    mapping = b.voltage_domains.model_copy(update={"voltage_regime": regime, "galvanic_barriers": barriers})
    if high:
        mapping.domains[0] = mapping.domains[0].model_copy(update={"is_mains_or_hv": True})
    b = b.model_copy(update={"voltage_domains": mapping})
    with pytest.raises(AssumptionViolation) as error:
        check_buildability(b, canonical(b))
    assert error.value.hypothesis_id == HypothesisId.H08


@pytest.mark.parametrize(
    "override",
    [
        {"max_voltage_mv": 400_000},
        {"min_voltage_mv": -70_000},
        {"nominal_voltage_mv": 70_000},
        {"is_mains_or_hv": True},
    ],
)
def test_unrelated_barrier_cannot_cover_third_domain(override):
    b = board()
    b.nets.append(ir.NetSpec(net_id=3, name="N3"))
    mapping = b.voltage_domains
    mapping.domains.append(
        mapping.domains[0].model_copy(update={"domain_id": 3, "name": "D3", "net_ids": [3], **override})
    )
    mapping.galvanic_barriers.append(barrier())
    with pytest.raises(AssumptionViolation) as error:
        check_insulation(b, canonical(b))
    assert error.value.hypothesis_id == HypothesisId.H08
    mapping.galvanic_barriers.append(barrier(2).model_copy(update={"domain_b_id": 3}))
    assert len(check_insulation(b, canonical(b)).measurements) == 2


@pytest.mark.parametrize("low,high", [(-40_000, 40_000), (-60_000, 60_000), (-30_000, 30_001)])
def test_unbarriered_voltage_span(low, high):
    b = board()
    domains = b.voltage_domains.domains
    domains[0] = domains[0].model_copy(update={"min_voltage_mv": low})
    domains[1] = domains[1].model_copy(update={"max_voltage_mv": high})
    with pytest.raises(AssumptionViolation) as error:
        check_insulation(b, canonical(b))
    assert error.value.hypothesis_id == HypothesisId.H08


@pytest.mark.parametrize("low,high", [(0, 60_000), (-60_000, 0), (-30_000, 30_000)])
def test_selv_inclusive_voltage_bounds(low, high):
    b = board()
    domains = b.voltage_domains.domains
    for i, voltage in enumerate((low, high)):
        domains[i] = domains[i].model_copy(
            update={"min_voltage_mv": voltage, "max_voltage_mv": voltage, "nominal_voltage_mv": voltage}
        )
    result = check_buildability(b, canonical(b))
    assert result.overall_verdict == Verdict.VERIFIED
    fact = result.insulation
    assert fact.verdict == Verdict.SKIPPED and fact.skip_reason == SkipReason.NOT_APPLICABLE_SELV
    assert fact.voltage_regime == "SELV_NO_BARRIER" and fact.min_margin_nm is None
    assert fact.measurements == fact.violations == []


def test_skip_reason_alone_cannot_exclude_insulation(monkeypatch):
    b = board()
    view = canonical(b)
    fact = check_insulation(b, view).model_copy(update={"voltage_regime": "BARRIER_RATED"})
    monkeypatch.setattr("buildability.checker.check_insulation", lambda *_: fact)
    assert check_buildability(b, view).overall_verdict == Verdict.INCONCLUSIVE


def test_empty_polygon_turns():
    from buildability.insulation_25d import _turns

    assert _turns(Polygon()).shape == (0, 2)


@pytest.mark.parametrize("sign", [1, -1])
def test_signed_margins_across_barriers(sign):
    b = board()
    b.voltage_domains.galvanic_barriers.extend(
        [
            barrier(),
            barrier(2, 3_530_000 - sign * 10_000, 3_530_000 - sign * 20_000, 1_530_000 - sign * 30_000),
        ]
    )
    face = box(7, -1, 9, 1)
    fact = check_insulation(b, canonical(b, [(1, 1, face), (3, 2, face)]))
    a, z = fact.measurements
    assert fact.voltage_regime == "BARRIER_RATED" and fact.skip_reason == SkipReason.NONE
    assert (a.clearance_margin_nm, a.creepage_margin_nm, a.dti_margin_nm) == (530_000, 330_000, 30_000)
    assert (z.clearance_margin_nm, z.creepage_margin_nm, z.dti_margin_nm) == (
        sign * 10_000,
        sign * 20_000,
        sign * 30_000,
    )
    assert fact.min_margin_nm == (10_000 if sign > 0 else -30_000)
    assert fact.verdict == (Verdict.VERIFIED if sign > 0 else Verdict.FAILED)


def test_no_route_has_negative_surface_margins():
    m = safety(GAP[:1])
    assert (m.clearance_margin_nm, m.creepage_margin_nm, m.dti_margin_nm) == (-3 * MM, -6 * MM, None)
    assert not m.passed


@pytest.mark.parametrize("stage", ["B2", "direct B3"])
@pytest.mark.parametrize("cutout", [False, True])
@pytest.mark.parametrize("case", ["overlap", "overlap reversed", "duplicate D", "crossing", "zero area"])
def test_invalid_outline_parity(stage, cutout, case):
    from geometry_compiler.compiler import compile_board_bytes

    def p(x, y):
        return ir.PointNm(x_nm=x * MM, y_nm=y * MM)

    a, b, c, d, e = p(5, 0), p(3, 4), p(0, 5), p(-3, 4), p(-5, 0)
    ring = [a, b, c, d, e]
    arc = ir.ArcSegmentNm
    if case.startswith("overlap"):
        arcs = [arc(start=a, mid=b, end=c), arc(start=b, mid=c, end=d)]
        if case == "overlap reversed":
            arcs.reverse()
    elif case == "duplicate D":
        arcs = [arc(start=a, mid=c, end=e), arc(start=e, mid=c, end=a)]
    elif case == "crossing":
        # Replacing the chord with a semicircle crosses the opposite side twice.
        ring = [a, e, p(-5, 2), p(5, 2)]
        arcs = [arc(start=a, mid=c, end=e)]
    else:
        ring = [a, ORIGIN, e]
        arcs = []
    outline = ir.BoardOutline(
        outer_ring=points(box(-10, -10, 10, 10)) if cutout else ring,
        cutouts=[ring] if cutout else [],
        analytic_arcs=arcs,
    )
    fixture = board(outline=outline)
    with pytest.raises(CandidateViolation) as error:
        if stage == "B2":
            compile_board_bytes(ir.dumps_canonical_board_ir(fixture))
        else:
            check_dfm(fixture, canonical(fixture))
    assert error.value.violation_code == CV.CV_SCHEMA


@pytest.mark.parametrize("sampled", [False, True])
def test_curved_outline_matches_lowered_fab_and_direct_views(sampled):
    from common_primitives.outline import expanded_outline
    from geometry_compiler.compiler import compile_board_bytes

    arcs = []

    def circle(radius):
        # 3-4-5 points give exact integer midpoints on each quadrant.
        ring = []
        x, y = radius, 0
        u, v = radius * 3 // 5, radius * 4 // 5
        for _ in range(4):
            start = ir.PointNm(x_nm=x, y_nm=y)
            mid = ir.PointNm(x_nm=u, y_nm=v)
            x, y, u, v = -y, x, -v, u
            arcs.append(ir.ArcSegmentNm(start=start, mid=mid, end=ir.PointNm(x_nm=x, y_nm=y)))
            ring.append(start)
            if sampled:
                ring.append(mid)
        return ring

    outline = ir.BoardOutline(outer_ring=circle(5 * MM), cutouts=[circle(MM)[::-1]], analytic_arcs=arcs)
    # The third patch is inside the round board but outside its endpoint diamond.
    metal = [(1, 1, box(-2.2, -0.1, -2, 0.1)), (1, 2, box(2, -0.1, 2.2, 0.1)), (1, 1, box(-3.2, 3, -3, 3.2))]
    b = board(
        outline=outline,
        fab_rules={"allow_floating_copper_stubs": True},
        copper=[
            dict(primitive_id=i, layer_id=lid, net_id=net, kind="fill", polygon=points(shape))
            for i, (lid, net, shape) in enumerate(metal, 1)
        ],
    )
    b.voltage_domains.galvanic_barriers.append(barrier(creep=4_300_000))
    raw = ir.dumps_canonical_board_ir(b)
    decoded, compiled = compile_board_bytes(raw)
    assert ir.dumps_canonical_board_ir(decoded) == raw
    fab = compiled.exact_fab_view
    assert fab.outline == expanded_outline(outline)
    assert fab.preserved_arcs == arcs and not fab.outline.analytic_arcs
    assert len(fab.outline.outer_ring) > 100 and len(fab.outline.cutouts[0]) > 100
    # The path around the hole has two tangent legs joined by a circular arc.
    radius_to_corner = hypot(2, 0.1)
    creep = 2 * (radius_to_corner**2 - 1) ** 0.5 + pi - 2 * (atan2(0.1, 2) + acos(1 / radius_to_corner))
    for view in (compiled, canonical(b, metal)):
        dfm = check_dfm(b, view)
        assert dfm.verdict == Verdict.VERIFIED
        assert abs(dfm.min_observed_edge_clearance_nm - (5 - hypot(3.2, 3.2)) * MM) < 1000
        fact = check_insulation(b, view)
        assert fact.verdict == Verdict.VERIFIED
        assert abs(fact.measurements[0].measured_creepage_25d_nm - creep * MM) < 1000


def drill(i, x=0, y=0, **changes):
    return ir.DrillHole(
        **(
            dict(
                drill_id=i,
                kind="via",
                net_id=1,
                center=ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM)),
                drill_diameter_nm=200000,
                pad_diameter_nm=400000,
                plating_thickness_nm=20000,
                start_layer_id=1,
                end_layer_id=3,
            )
            | changes
        )
    )


def test_drill_spacing_annulus_and_coaxial_duplicates():
    b = board(
        drills=[
            drill(1),
            drill(2),
            drill(3, 0.4, pad_diameter_nm=300000),
            drill(4, 2, kind="npth", net_id=0, plating_thickness_nm=0, pad_diameter_nm=0),
        ]
    )
    copper = [
        (lid, 1, g) for lid in (1, 3) for g in (box(-0.2, -0.2, 0.2, 0.2), box(0.25, -0.15, 0.55, 0.15))
    ]
    fact = check_dfm(b, canonical(b, copper))
    assert fact.min_observed_annular_ring_nm == 50000
    assert [v.drill_ids for v in fact.violations if v.rule_id == "min_drill_spacing"] == [[1, 3], [2, 3]]
    assert [v.drill_ids for v in fact.violations if v.rule_id == "min_annular_ring"] == [[3]]


def test_exact_metal_clearances_and_teardrop():
    tracks = [
        dict(primitive_id=i, kind="track", layer_id=1, net_id=1, width_nm=50000, is_teardrop=i == 1)
        for i in [1, 2]
    ]
    b = board(copper=tracks)
    metal = [
        (1, 1, box(-1, -1, 1, 1)),
        (1, 2, box(1.05, 0, 9.9, 1)),
        (3, 1, box(1.05, 0, 3, 1)),
        (1, 0, box(-5, -5, -4, -4)),
    ]
    fact = check_dfm(b, canonical(b, metal))
    assert fact.min_observed_clearance_nm == 50000
    assert fact.min_observed_edge_clearance_nm == 100000
    assert fact.floating_copper_island_count == 1
    assert sorted(v.rule_id for v in fact.violations) == sorted(
        ["min_clearance", "min_edge_clearance", "min_trace_width", "floating_copper_stub"]
    )
    allowed = board(fab_rules=dict(allow_floating_copper_stubs=True))
    fact = check_dfm(allowed, canonical(allowed, [metal[-1]]))
    assert fact.floating_copper_island_count == 1 and fact.verdict == Verdict.VERIFIED


@pytest.mark.parametrize("kind", ["pth_pad", "slot_pth", "npth", "slot_npth"])
def test_w04(kind):
    body = points(box(-1, -1, 1, 1))
    parts = [
        component(1, is_tht=kind != "slot_pth"),
        component(2, body_outline=body),
        component(3, side="bottom", body_outline=body),
    ]
    slot = points(box(-0.1, -0.5, 0.1, 0.5)) if kind.startswith("slot") else []
    b = board(components=parts, drills=[drill(1, kind=kind, component_id=1, slot_outline=slot)])
    fact = check_dfm(b, canonical(b, [(lid, 1, box(-0.3, -0.7, 0.3, 0.7)) for lid in (1, 3)]))
    assert fact.tht_cross_side_collisions == 1
    assert fact.violations[0].component_ids == [1, 3] and fact.violations[0].code == CV.CV_DFM


@pytest.mark.parametrize("count", [1000, 2000])
def test_indexed_vias(count):
    b = board(
        drills=[drill(i + 1, i % 40, (i // 40), net_id=1 + i % 2) for i in range(count)],
        outline=dict(outer_ring=points(box(-1, -1, 41, count // 40 + 1))),
    )
    metal = []
    for d in b.drills:
        center = Point(d.center.x_nm / MM, d.center.y_nm / MM)
        annulus = center.buffer(0.2, quad_segs=4).difference(center.buffer(0.1, quad_segs=4))
        metal.extend((layer, d.net_id, annulus) for layer in (1, 3))
    c = canonical(b, metal)
    start = perf_counter()
    fact = check_dfm(b, c)
    elapsed = perf_counter() - start
    print(f"DFM {len(b.drills)} drills {elapsed:.6f} s")
    assert (
        fact.verdict == Verdict.VERIFIED and fact.min_observed_annular_ring_nm == 96157
    )  # apothem of snapped 16-gon less bore radius
    assert fact.min_observed_clearance_nm == 600000
    assert elapsed < 2


def zone_board(plane=False, exempt=True, **changes):
    return board(
        components=[component(1, [1], is_ceramic_patch_antenna=plane)],
        keepouts=[
            dict(
                keepout_id=1,
                name="RF",
                layer_ids=[1],
                kind="rf_keepout",
                polygon=points(box(-2, -2, 2, 2)),
                owner_component_id=1,
                requires_ground_plane=plane,
                exempt_owner_launch_pads=exempt,
            )
        ],
        **changes,
    )


def test_w16_plane_coverage_and_polarity():
    b = zone_board(True)
    for pieces, ok in [
        ([], False),
        ([box(-2, -2, 0, 2)], False),
        ([box(-2, -2, 0, 2), box(0, -2, 2, 2)], True),
        ([box(-3, -3, 3, 3).difference(box(0, 0, 0.1, 0.1))], False),
    ]:
        c = canonical(b, [(1, 2, p) for p in pieces] + [(3, 2, box(-3, -3, 3, 3))])
        result = check_rf_keepouts(b, c)
        assert result.checked_keepouts == 1
        assert (result.verdict == Verdict.VERIFIED) == ok
        if not ok:
            assert result.violations[0].rule_id == "missing_ground_plane"


def test_w18_only_owner_footprint_exempt_even_after_same_net_union():
    pad = box(-0.5, -0.5, 0.5, 0.5)
    launch = box(0.4, -0.1, 1, 0.1)
    b = zone_board(
        contract=dict(expected_net_pins=[link(1, 1, 1)]),
        copper=[
            dict(
                primitive_id=1,
                layer_id=1,
                net_id=1,
                kind="track",
                component_id=1,
                polygon=points(launch),
                width_nm=200000,
            )
        ]
    )
    owned = pad.union(launch)
    good = canonical(b, [(1, 1, owned), (3, 2, pad)], islands=[island(1, [1], [101])])
    assert check_buildability(b, good).overall_verdict == Verdict.VERIFIED
    for fixture, metal in [
        (b, [(1, 1, owned.union(box(0.9, -0.1, 1.1, 0.1)))]),
        (b, [(1, 2, pad)]),
        (zone_board(exempt=False), [(1, 1, pad)]),
    ]:
        result = check_buildability(fixture, canonical(fixture, metal))
        assert result.overall_verdict == Verdict.FAILED
        assert result.rf_keepouts.violations[0].code == CV.CV_KEEPOUT


def test_one_missing_pad_invalidates_whole_terminal():
    b, c = rail_fixture(RAILS[0], "intact")
    header, load = b.components
    extra = load.pads[6].model_copy(update={"pad_id": 999})
    changed = load.model_copy(update={"pads": [*load.pads, extra]})
    b = b.model_copy(update={"components": [header, changed]})
    (status,) = check_connectivity(b, c).rail_statuses
    assert status.disconnected_terminal_group_ids == [2, 5]


def test_floating_islands_bridge_independently():
    m = safety(GAP + [(1, 0, box(-1, -1, -0.5, 1)), (1, 0, box(0.5, -1, 1, 1))])
    assert m.floating_metal_bridged
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == 2200000


def test_aggregation_has_no_safety_filter():
    b = zone_board()
    barrier = ir.GalvanicBarrierSpec(
        barrier_id=1,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=4 * MM,
        min_creepage_nm=6 * MM,
        min_dti_nm=MM,
        working_voltage_peak_mv=100000,
    )
    b = b.model_copy(
        update={
            "voltage_domains": ir.VoltageDomainMap(
                domains=b.voltage_domains.domains, galvanic_barriers=[barrier]
            ),
            "contract": ir.SchematicAndTerminalContract(expected_net_pins=[link(1, 1, 1)]),
            "drills": [drill(1, pad_diameter_nm=210000)],
        }
    )
    result = check_buildability(b, canonical(b, GAP, shorts=[dict(net_a_id=1, net_b_id=2)]))
    assert {v.code for v in result.all_violations} == {
        CV.CV_OPEN,
        CV.CV_SHORT,
        CV.CV_DFM,
        CV.CV_KEEPOUT,
        CV.CV_ISOLATION,
    }
    assert result.overall_verdict == Verdict.FAILED


def test_same_coordinates_distinct_layers_no_dfm_gap():
    b = board()
    square = box(-1, -1, 1, 1)
    fact = check_dfm(b, canonical(b, [(1, 1, square), (3, 2, square)]))
    assert fact.min_observed_clearance_nm is None and fact.verdict == Verdict.VERIFIED


def test_identity_reordering_does_not_change_symmetry_count():
    comps = [component(i, [1]) for i in (1, 2, 3)]
    for ids in ([1, 2, 3], [3, 1, 2]):
        b = board(
            components=comps,
            contract=dict(
                expected_net_pins=[link(cid, 1, 1) for cid in ids],
                instance_equivalence_groups=[dict(group_id=1, component_ids=ids)],
            ),
        )
        fact = check_connectivity(b, canonical(b, islands=[island(1, [1], [101, 201, 301])]))
        assert fact.connected_links == 3 and fact.symmetry_matches_applied == 0


def test_w18_arc_is_local_to_launch():
    b = zone_board(
        copper=[
            dict(
                primitive_id=1,
                component_id=1,
                kind="arc",
                layer_id=1,
                net_id=1,
                start=ir.PointNm(x_nm=-MM, y_nm=0),
                mid=ir.PointNm(x_nm=0, y_nm=MM),
                end=ir.PointNm(x_nm=MM, y_nm=0),
                width_nm=200000,
            )
        ]
    )
    for y, expected in [(1, Verdict.VERIFIED), (-1, Verdict.FAILED)]:
        c = canonical(b, [(1, 1, box(-0.05, y - 0.05, 0.05, y + 0.05))])
        assert check_rf_keepouts(b, c).verdict == expected


def test_exposed_inner_layer_on_milled_wall():
    stack = ir.StackupSpec(
        layers=[
            STACK.layers[0],
            dict(layer_id=2, name="lower", kind="dielectric", thickness_nm=765000, z_bottom_nm=35000),
            dict(layer_id=4, name="inner", kind="copper", thickness_nm=35000, z_bottom_nm=800000),
            dict(layer_id=5, name="upper", kind="dielectric", thickness_nm=730000, z_bottom_nm=835000),
            STACK.layers[-1],
        ]
    )
    metal = [(1, 1, box(1.5, -1, 2, 1)), (4, 2, box(0.5, -1, 1, 1))]
    m = safety(metal, [box(-0.5, -4, 0.5, 4)], stackup=stack, creep=1, air=1, dti=0.73)
    assert m.measured_dti_nm == round(hypot(500000, 730000))
    assert m.measured_creepage_25d_nm == m.measured_air_clearance_nm == 1730000
    assert m.passed


# Four copper layers with 150 um prepreg on both sides.
FOUR = ir.StackupSpec(
    layers=[
        STACK.layers[0],
        dict(layer_id=6, name="prepreg1", kind="dielectric", thickness_nm=150000, z_bottom_nm=35000),
        dict(layer_id=4, name="inner1", kind="copper", thickness_nm=35000, z_bottom_nm=185000),
        dict(layer_id=2, name="core", kind="dielectric", thickness_nm=1160000, z_bottom_nm=220000),
        dict(layer_id=5, name="inner2", kind="copper", thickness_nm=35000, z_bottom_nm=1380000),
        dict(layer_id=7, name="prepreg2", kind="dielectric", thickness_nm=150000, z_bottom_nm=1415000),
        STACK.layers[-1],
    ]
)


@pytest.mark.parametrize("gap,expected", [(0.099, False), (0.1, True)])
def test_buried_same_layer_dti_only(gap, expected):
    m = safety([(4, 1, box(-1, -1, 0, 1)), (4, 2, box(gap, -1, 1, 1))], stackup=FOUR, dti=0.1)
    assert m.measured_dti_nm == round(gap * MM)
    assert m.clearance_margin_nm is m.creepage_margin_nm is None
    assert m.dti_margin_nm == round(gap * MM) - 100_000
    assert m.passed == expected


def test_dti_lateral_separation_on_four_layers():
    # Both domains have surface access. The inner strip is far from the other net.
    metal = [(1, 1, box(-11, -1, -10, 1)), (1, 2, box(10, -1, 11, 1)), (5, 1, box(-11, -1, -10, 1))]
    m = safety(metal, stackup=FOUR, outer=box(-15, -15, 15, 15))
    assert m.measured_dti_nm == round(hypot(20, 0.15) * MM) and m.passed


def test_routing_budget_50_pads_rounded_slot():
    from shapely import LineString

    slot = LineString([(0, -3.4), (0, 3.4)]).buffer(0.6, quad_segs=4)
    assert len(slot.exterior.coords) - 1 == 18
    metal = []
    for i in range(25):
        y = -0.15 * i
        metal.extend([(1, 1, box(-2, y, -1, y + 0.1)), (3, 2, box(1, y, 2, y + 0.1))])
    start = perf_counter()
    m = safety(metal, [slot])
    elapsed = perf_counter() - start
    print(f"50 pads, 18 edges, full B3 including fixture {elapsed:.6f} s")
    assert m.slot_grooves_effective == [1]
    assert m.measured_air_clearance_nm == round((0.8 + hypot(1.2, 1.53)) * MM)
    assert elapsed < 0.5


def test_pth_bridges_only_connected_floating_parts():
    metal = [
        (1, 1, box(-3, -1, -2, 1)),
        (3, 2, box(2, -1, 3, 1)),
        (1, 0, box(-1.5, -0.5, 0.5, 0.5)),
        (3, 0, box(-0.5, -0.5, 1.5, 0.5)),
    ]
    via = drill(1, net_id=0)
    connected = island(7, [0], [], [1]).model_copy(update={"layer_ids_present": [1, 3]})
    m = safety(metal, drills=[via], islands=[connected])
    assert m.floating_metal_bridged and m.measured_creepage_25d_nm == m.measured_air_clearance_nm == MM
    assert safety(metal).measured_air_clearance_nm > MM


def test_plated_slot_is_conductive_on_both_sides():
    slot = box(-0.5, -4, 0.5, 4)
    m = safety([GAP[0], (3, 2, GAP[1][2])], [slot], plated=True)
    assert m.floating_metal_bridged and m.slot_grooves_effective == []
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == 2200000
    assert not m.passed


def test_y_offset_diagonal_across_slot():
    m = safety([(1, 1, box(-3, -2, -1.5, -1)), (3, 2, box(1.5, 1, 3, 2))], [box(-0.5, -5, 0.5, 5)])
    assert m.measured_air_clearance_nm == round(MM * hypot(2 + hypot(1, 1.53), 2))
    assert m.measured_creepage_25d_nm > m.measured_air_clearance_nm


def test_direct_air_contact_at_offset_slot_lips():
    m = safety([(1, 1, box(-3, -2, -0.5, -1)), (3, 2, box(0.5, 1, 3, 2))], [box(-0.5, -5, 0.5, 5)])
    assert m.measured_air_clearance_nm == round(MM * hypot(1, 1.53, 2))


def test_straddling_pour_wall_unfolding():
    # Top pour crosses the extension of the left wall beyond the slot end.
    pour = box(-3, -2, -1.5, -1).union(box(-3, -6, -2.8, -1)).union(box(-3, -6, 1, -5))
    m = safety([(1, 1, pour), (3, 2, box(-3, 1, -1.5, 2))], [box(-0.5, -4, 0.5, 4)])
    assert m.measured_creepage_25d_nm == round(MM * hypot(3.53, 2))


def test_inner_wall_turn_at_inner_elevation():
    m = safety(
        [(4, 1, box(-1, -0.1, -0.5, 0)), (4, 2, box(0, 1, 0.1, 2))], [box(-0.5, -1, 0.5, 1)], stackup=FOUR
    )
    assert m.measured_creepage_25d_nm == 1500000


def test_wall_face_threshold_excludes_outer_copper():
    face = box(7, -1, 9, 1)
    m = safety([(1, 1, face), (3, 2, face)], creep=3.56, air=3.56)
    assert not m.passed and m.measured_creepage_25d_nm == 3530000


def test_unnetted_island_clearance_and_minimum():
    b = board(fab_rules=dict(allow_floating_copper_stubs=True))
    metal = [(1, 0, box(0, 0, 1, 1)), (1, 0, box(1, 0, 2, 1)), (1, 0, box(2.06, 0, 3, 1))]
    fact = check_dfm(b, canonical(b, metal))
    assert fact.min_observed_clearance_nm == 60000
    assert fact.floating_copper_island_count == 2
    assert [(v.rule_id, v.net_ids, v.measured_nm) for v in fact.violations] == [
        ("min_clearance", [0, 0], 60000)
    ]


@pytest.mark.parametrize("pre", [True, False])
@pytest.mark.parametrize("right,expected", [(0.3, 100000), (0.14, 40000), (0.09, 0), (None, 0)])
def test_actual_rectangular_annulus(pre, right, expected):
    b = board(drills=[drill(1, kind="pth_pad", pad_diameter_nm=0 if right == 0.3 else 600000)])
    pieces = []
    for lid in (1, 3):
        if right is None and lid == 3:
            continue
        pad = box(-0.2, -0.2, right if lid == 3 else 0.3, 0.2)
        if not pre:
            pad = pad.difference(Point(0, 0).buffer(0.1))
        pieces.append((lid, 1, pad))
    c = canonical(b, pieces)
    if pre:
        view = c.exact_fab_view
        c = c.model_copy(
            update={
                "exact_fab_view": view.model_copy(
                    update={"pre_drill_copper": view.post_drill_copper, "post_drill_copper": []}
                )
            }
        )
    fact = check_dfm(b, c)
    assert fact.min_observed_annular_ring_nm == expected
    assert [v.measured_nm for v in fact.violations if v.rule_id == "min_annular_ring"] == (
        [expected] if expected < 75000 else []
    )


@pytest.mark.parametrize("bank", [False, True])
def test_fixed_ports_cannot_be_permuted(bank):
    comps = [component(1, [2]), component(2, [1])] if bank else [component(1, [2, 1])]
    eq = (
        dict(instance_equivalence_groups=[dict(group_id=1, component_ids=[1, 2])])
        if bank
        else dict(pin_equivalence_classes=[dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2])])
    )
    terminal = dict(
        terminal_group_id=1, name="fixed", component_id=1, logical_pin_group_id=1, net_id=1, role="rf_port"
    )
    b = board(
        components=comps,
        contract=dict(
            terminals=[terminal],
            expected_net_pins=[link(1, 1, 1), link(2, 1, 2) if bank else link(1, 2, 2)],
            **eq,
        ),
    )
    fact = check_connectivity(
        b, canonical(b, islands=[island(1, [2], [101]), island(2, [1], [201 if bank else 102])])
    )
    assert fact.connected_links == fact.symmetry_matches_applied == 0
    assert fact.open_nets == [1, 2]


def test_witness_disagreement_and_union():
    b = board()
    c = canonical(b, shorts=[dict(net_a_id=1, net_b_id=2)])
    graph = c.topology
    for matches in (True, False):
        witness = graph.cw_h1_witness.model_copy(
            update=dict(
                independent_graph_matches=matches,
                cross_net_short_pairs=[
                    cb.NetShortPair(net_a_id=2, net_b_id=1),
                    cb.NetShortPair(net_a_id=1, net_b_id=3),
                ],
            )
        )
        candidate = c.model_copy(update={"topology": graph.model_copy(update={"cw_h1_witness": witness})})
        if not matches:
            with pytest.raises(AssumptionViolation, match="H-05"):
                check_buildability(b, candidate)
        else:
            fact = check_connectivity(b, candidate)
            assert [v.net_ids for v in fact.violations if v.code == CV.CV_SHORT] == [[1, 2], [1, 3]]


@pytest.mark.parametrize("net", [1, 2])
def test_rail_fails_pre_drill_short_to_unrelated_net(net):
    b, c = rail_fixture(RAILS[0], "intact")
    pre = cb.PreDrillPthShortWitness(
        drill_id=1,
        drill_net_id=3,
        contacted_net_id=net,
        layer_id=1,
        drill_outer_radius_nm=50000,
        min_distance_nm=0,
    )
    c = c.model_copy(
        update={"exact_fab_view": c.exact_fab_view.model_copy(update={"pre_drill_pth_shorts": [pre]})}
    )
    fact = check_connectivity(b, c)
    assert fact.rail_statuses[0].verdict == Verdict.FAILED
    assert fact.violations[0].code == CV.CV_SHORT


@pytest.mark.parametrize("fault", ["none", "shared", "ambiguous", "net"])
def test_nc_from_pad_with_multiple_physical_contacts(fault):
    c = component(1, [0, 0, 0])
    pads = [
        c.pads[0].model_copy(update={"is_nc": True}),
        c.pads[1].model_copy(update={"logical_pin_group_id": 1}),
        c.pads[2],
    ]
    b = board(components=[c.model_copy(update={"pads": pads})])
    islands = [island(1, [1] if fault == "net" else [0], [101, 102] + ([103] if fault == "shared" else []))]
    if fault == "ambiguous":
        islands.append(island(2, [0], [101]))
    fact = check_connectivity(b, canonical(b, islands=islands))
    assert len(fact.wired_nc_pins) == int(fault != "none")


@pytest.mark.parametrize(
    "layer,net,gap,fail",
    [(1, 2, 74999, True), (3, 2, 75000, False), (1, 1, 50000, False), (4, 2, 50000, False)],
)
def test_mask_dams(layer, net, gap, fail):
    c = component(1, [1, net])
    pads = [
        p.model_copy(update=dict(layer_ids=[layer], center=ir.PointNm(x_nm=i * (MM + gap), y_nm=0)))
        for i, p in enumerate(c.pads)
    ]
    b = board(components=[c.model_copy(update={"pads": pads})], stackup=FOUR)
    fact = check_dfm(b, canonical(b))
    assert [(v.rule_id, v.measured_nm) for v in fact.violations] == ([("min_mask_dam", gap)] if fail else [])


def test_drill_bounds_and_concentric_spacing():
    b = board(
        drills=[
            drill(i, x, kind="npth", net_id=0, drill_diameter_nm=size)
            for i, x, size in [
                (1, 0, 200000),
                (2, 0, 400000),
                (3, 0.1, 200000),
                (4, 6, 10000000),
                (5, 0.85, 100000),
            ]
        ]
    )
    result = check_dfm(b, canonical(b))
    assert [(v.drill_ids, v.measured_nm) for v in result.violations] == [
        ([1, 2], 0),
        ([1, 3], 0),
        ([2, 3], 0),
        ([4, 5], 100000),
    ]


def test_orphan_copper_flagged_once_per_connected_component():
    b = board()
    result = check_dfm(
        b, canonical(b, islands=[island(1, [1], []), island(2, [1], [1]), island(3, [2], [], [3])])
    )
    assert result.floating_copper_island_count == 1
    assert [(v.rule_id, v.net_ids) for v in result.violations] == [("floating_copper_stub", [1])]


@pytest.mark.parametrize("shape,angle", [("roundrect", 0), ("rect", 35), ("circle", 0)])
def test_owner_masks_cover_rounded_fab_vertices(shape, angle):
    from buildability.rf_keepouts import _pad_mask

    b = zone_board()
    c = b.components[0]
    pad = c.pads[0].model_copy(update=dict(shape=shape, rotation_mdeg=angle * 1000))
    b = b.model_copy(update={"components": [c.model_copy(update={"pads": [pad]})]})
    if shape == "roundrect":
        geom = box(-0.25, -0.25, 0.25, 0.25).buffer(0.25, quad_segs=16)
    elif shape == "circle":
        geom = Point(0, 0).buffer(0.5, quad_segs=16)
    else:
        geom = rotate(box(-0.5, -0.5, 0.5, 0.5), angle)
    assert len(_pad_mask(pad).exterior.coords) <= 261
    assert check_rf_keepouts(b, canonical(b, [(1, 1, geom)])).verdict == Verdict.VERIFIED
    if shape == "roundrect":
        assert (
            check_rf_keepouts(b, canonical(b, [(1, 1, box(0.46, 0.46, 0.49, 0.49))])).verdict
            == Verdict.FAILED
        )


def test_keepout_tangent_and_one_nm_overlap():
    b = zone_board()
    for x, expected in [(2, Verdict.VERIFIED), (1.999999, Verdict.FAILED)]:
        assert check_rf_keepouts(b, canonical(b, [(1, 2, box(x, 0, 3, 1))])).verdict == expected


def test_visibility_can_project_onto_interior_ring():
    from buildability.insulation_25d import _visible_gap

    base = box(-12, -12, 12, 12) - box(-0.8, -0.4, -0.2, 0.4)
    pour = Polygon(box(-10, -10, 10, 10).exterior, [[(-1, -4), (2, -4), (2, 1), (2, 4), (-1, 4)]])
    assert _visible_gap(pour, Point(0, 0), base) == 2
    assert _visible_gap(pour, Point(0, 0), base - box(0.9, -0.1, 1.1, 0.1)) == pytest.approx(hypot(2, 1))


def test_tightening_rejects_obstructed_face_leg():
    from buildability.insulation_25d import _routes
    from shapely.affinity import scale

    def nm(g):
        return scale(g, MM, MM, origin=(0, 0))

    solid = nm(box(-10, 0, 15, 10))
    face = solid - nm(box(2.1, 0.01, 3.2, 1.11))
    contacts = [(0, 0, nm(box(1, 1, 2, 2))), (1, 1530000, nm(box(6, 1, 7, 2)))]
    air, creep, _ = _routes(solid, face, contacts, 1530000, 2)
    assert round(air) == round(hypot(4, 3.53) * MM)
    assert creep > air


def test_w18_stroke_vertex_limit():
    from shapely import LineString
    from buildability.rf_keepouts import _stroke

    stroke = _stroke(LineString([(0, 0), (MM, 0)]), MM / 2)
    assert len(stroke.exterior.coords) <= 261
    assert stroke.covers(Point(MM, MM / 2))


def test_oblique_slot_air_visibility_is_rotation_invariant():
    def turn(g):
        return rotate(g, 35, origin=(0, 0))

    metal = [(1, 1, turn(box(-3, -2, -1.5, -1))), (3, 2, turn(box(1.5, 1, 3, 2)))]
    m = safety(metal, [turn(box(-0.5, -5, 0.5, 5))])
    assert m.measured_air_clearance_nm == pytest.approx(MM * hypot(2 + hypot(1, 1.53), 2), abs=2)
    reference = safety([(1, 1, box(-3, -2, -1.5, -1)), (3, 2, box(1.5, 1, 3, 2))], [box(-0.5, -5, 0.5, 5)])
    assert abs(m.measured_creepage_25d_nm - reference.measured_creepage_25d_nm) <= 2


def test_one_fully_buried_domain_needs_solid_check():
    m = safety(
        [(1, 1, box(-11, -1, -10, 1)), (5, 2, box(10, -1, 11, 1))], stackup=FOUR, outer=box(-15, -15, 15, 15)
    )
    assert m.passed and m.measured_dti_nm == round(MM * hypot(20, 0.15))


@pytest.mark.parametrize("width", [1.0, 0.75])
def test_narrow_slot_keeps_through_wall(width):
    # Fix the right lip and shrink from the other side. Both pads are 1 mm from the wall.
    slot = box(0.5 - width, -3, 0.5, 3)
    pad = box(1.5, -1, 2.5, 1)
    m = safety([(1, 1, pad), (3, 2, pad)], [slot], creep=3.54, air=3.5)
    print(f"through-wall slot {width} mm, creepage {m.measured_creepage_25d_nm} nm")
    assert m.measured_creepage_25d_nm == m.measured_air_clearance_nm == 3530000
    assert m.slot_grooves_rejected_narrow == ([1] if width < 1 else [])
    assert not m.passed


@pytest.mark.parametrize("angle", [0, 17, 35, 73])
@pytest.mark.parametrize("slope", [0, 0.125], ids=["narrow", "trapezoid"])
def test_slanted_exposed_inner_wall(angle, slope):
    def turn(shape):
        return rotate(shape, angle, origin=(0, 0))

    low, high = (0.5 - 2 * slope, -2), (0.5 + 2 * slope, 2)
    left = -0.25 if not slope else -1
    slot = Polygon([(left, -2), low, high, (left, 2)])
    # Shared endpoints are snapped identically on both the wall and the copper.
    inner = Polygon([low, (1, -2), (1, 2), high])
    bottom = box(1.5, -0.5, 2, 0.5)
    m = safety(
        [(4, 1, turn(inner)), (3, 2, turn(bottom))], [turn(slot)], stackup=FOUR, air=1, creep=1, dti=0.1
    )
    expected = MM * (0.15 + (1 - 0.5 * slope) / hypot(1, slope))
    assert m.measured_air_clearance_nm == pytest.approx(expected, abs=2)
    assert m.measured_creepage_25d_nm == pytest.approx(expected, abs=2)
    assert m.passed
    assert m.slot_grooves_rejected_narrow == ([] if slope else [1])


@pytest.mark.parametrize("angle", [17, 35, 73])
def test_rotated_inner_corner_turn(angle):
    def turn(shape):
        return rotate(shape, angle, origin=(0, 0))

    slot = Polygon([(-0.5, -1), (0.5, -1), (0.5, 1), (0, 1), (-0.5, 1), (-0.5, 0)])
    m = safety(
        [(4, 1, turn(box(-1, -1, -0.5, 0))), (4, 2, turn(box(0, 1, 0.5, 2)))], [turn(slot)], stackup=FOUR
    )
    assert m.measured_creepage_25d_nm == pytest.approx(1500000, abs=2)
    assert m.measured_air_clearance_nm == pytest.approx(hypot(1, 0.5) * MM, abs=2)


@pytest.mark.parametrize("separate_slots", [True, False], ids=["two_slots", "opposite_edges"])
def test_inner_to_inner_air_via_face_portals(separate_slots):
    if separate_slots:
        slots = [box(-4, -2, -3, 2), box(3, -2, 4, 2)]
        metal = [(4, 1, box(-3, -1, -2, 1)), (4, 2, box(2, -1, 3, 1))]
        span = 6
    else:
        slots = []
        metal = [(4, 1, box(-10, -1, -9, 1)), (4, 2, box(9, -1, 10, 1))]
        span = 20
    m = safety(metal, slots, stackup=FOUR)
    assert 0 < m.measured_air_clearance_nm <= m.measured_creepage_25d_nm
    assert m.measured_air_clearance_nm == round((span + 2 * 0.15) * MM)
    assert m.passed


def test_visibility_does_not_hide_midpoint_obstacle():
    from buildability.insulation_25d import _plane

    a, b = Point(0, 0), Point(3000, 4000)
    plane = box(-5000, -5000, 5000, 5000)
    assert _plane(plane, [a, b])[0, 1] == 5000
    assert _plane(plane - box(1490, 1990, 1510, 2010), [a, b])[0, 1] == float("inf")


def test_groove_width_uses_sub_nm_tolerance():
    from unittest.mock import patch
    import shapely as sh

    from buildability.insulation_25d import _groove_diameter

    _groove_diameter.cache_clear()
    with patch(
        "buildability.insulation_25d.maximum_inscribed_circle", wraps=sh.maximum_inscribed_circle
    ) as mic:
        m = safety(GAP, [box(-0.5, -4, 0.5, 4)])
    assert mic.call_args.kwargs == {"tolerance": 0.5}
    assert m.slot_grooves_effective == [1]


def test_isolated_nc_is_anchored_but_still_needs_clearance():
    comp = component(1, [0])
    comp = comp.model_copy(update={"pads": [comp.pads[0].model_copy(update={"is_nc": True})]})
    b = board(components=[comp], contract=dict(nc_pins=[dict(component_id=1, logical_pin_group_id=1)]))
    pad = (1, 0, box(-0.5, -0.5, 0.5, 0.5))
    anchored = island(7, [0], [101])
    for extra, expected in [([], Verdict.VERIFIED), ([(1, 2, box(0.55, 0, 0.8, 0.3))], Verdict.FAILED)]:
        facts = check_buildability(b, canonical(b, [pad, *extra], islands=[anchored]))
        assert not facts.connectivity.wired_nc_pins
        assert facts.connectivity.verdict == Verdict.INCONCLUSIVE
        assert facts.dfm.verdict == expected
        assert facts.overall_verdict == (Verdict.FAILED if extra else Verdict.INCONCLUSIVE)
        assert facts.dfm.floating_copper_island_count == 0
        if extra:
            assert [(v.rule_id, v.measured_nm) for v in facts.dfm.violations] == [("min_clearance", 50000)]
    orphan = check_dfm(b, canonical(b, [pad, (1, 0, box(2, 2, 3, 3))], islands=[anchored]))
    assert orphan.floating_copper_island_count == 1
    assert [v.rule_id for v in orphan.violations] == ["floating_copper_stub"]


@pytest.mark.parametrize(
    "shape,n", [("circle", n) for n in (12, 24, 32, 36, 48)] + [("oval", 18), ("roundrect", 18)]
)
def test_w18_circumscribed_launch_at_35_degrees(shape, n):
    from math import copysign, cos, sin, tau

    b = zone_board()
    owner = b.components[0]
    width = 1 if shape == "circle" else 1.6
    pad = owner.pads[0].model_copy(update=dict(shape=shape, width_nm=round(width * MM), rotation_mdeg=35000))
    b = b.model_copy(update={"components": [owner.model_copy(update={"pads": [pad]})]})
    # Independent samples on the analytic circular portions, then snap to the fab grid.
    r = 0.25 if shape == "roundrect" else 0.5
    vertices = []
    for k in range(n):
        angle = tau * k / n
        x, y = cos(angle), sin(angle)
        vertices.append((copysign(width / 2 - r, x) + r * x, copysign(0.5 - r, y) + r * y))
    shape_35 = rotate(Polygon(vertices), 35, origin=(0, 0))
    assert shape_35.is_valid and len(shape_35.exterior.coords) == n + 1
    c = canonical(b, [(1, 1, shape_35)])
    assert check_rf_keepouts(b, c).verdict == Verdict.VERIFIED
    foreign = box(1.1, 0, 1.2, 0.1)
    assert check_rf_keepouts(b, canonical(b, [(1, 1, shape_35), (1, 1, foreign)])).verdict == Verdict.FAILED


@pytest.mark.parametrize("kind", ["track", "arc"])
def test_owner_endcap_and_collinear_arc(kind):
    from shapely import LineString

    start = ir.PointNm(x_nm=-MM, y_nm=MM)
    end = ir.PointNm(x_nm=MM, y_nm=MM)
    launch = dict(
        primitive_id=1, component_id=1, net_id=1, kind=kind, layer_id=1, width_nm=400000, start=start, end=end
    )
    if kind == "arc":
        launch["mid"] = ir.PointNm(x_nm=0, y_nm=MM)
    b = zone_board(copper=[launch])
    rounded = LineString([(-1, 1), (1, 1)]).buffer(0.2, quad_segs=9)
    c = canonical(b, [(1, 1, rounded)])
    if kind == "arc":
        with pytest.raises(CandidateViolation, match="non-collinear") as error:
            check_rf_keepouts(b, c)
        assert error.value.violation_code == CV.CV_SCHEMA
    else:
        assert check_rf_keepouts(b, c).verdict == Verdict.VERIFIED


@pytest.mark.parametrize(
    "second,conflict", [((1, 5), False), ((5, 1), False), ((5, 4), True), ((1, 3), True)]
)
def test_blind_drill_spacing_requires_shared_depth(second, conflict):
    # Layer numbering does not follow Z. Drill 1 spans the bottom and its adjacent plane.
    holes = [
        drill(1, start_layer_id=3, end_layer_id=4),
        drill(2, 0.4, start_layer_id=second[0], end_layer_id=second[1]),
    ]
    b = board(stackup=FOUR, drills=holes)
    metal = [(lid, 1, box(-0.2, -0.2, 0.6, 0.2)) for lid in {3, 4, *second}]
    facts = check_dfm(b, canonical(b, metal))
    assert [(v.rule_id, v.measured_nm) for v in facts.violations] == (
        [("min_drill_spacing", 200000)] if conflict else []
    )


@pytest.mark.parametrize(
    "plating,offset,ring",
    [(0, 90, 100000), (20000, 19000, 100000), (20000, 20000, 100000), (20000, 21000, 0)],
)
def test_own_bore_cutout_tolerance(plating, offset, ring):
    b = board(drills=[drill(1, plating_thickness_nm=plating)])
    opening = Point(0, 0).buffer((100000 + offset) / MM, quad_segs=9)
    pad = box(-0.2, -0.2, 0.2, 0.2).difference(opening)
    fact = check_dfm(b, canonical(b, [(lid, 1, pad) for lid in (1, 3)]))
    assert fact.min_observed_annular_ring_nm == ring
    assert [v.rule_id for v in fact.violations] == ([] if ring else ["min_annular_ring"])


def test_foreign_hole_near_bore_still_limits_ring():
    b = board(drills=[drill(1, plating_thickness_nm=20000)])
    pad = (
        box(-0.25, -0.25, 0.25, 0.25)
        .difference(Point(0, 0).buffer(0.1))
        .difference(box(0.11, -0.01, 0.115, 0.01))
    )
    fact = check_dfm(b, canonical(b, [(lid, 1, pad) for lid in (1, 3)]))
    assert fact.min_observed_annular_ring_nm == 10000
    assert [v.rule_id for v in fact.violations] == ["min_annular_ring"]


def test_blocked_dti_shortcut_has_shorter_visible_plane_gap():
    a = box(-2, -2, -0.6, 2) | box(-0.6, -0.5, -0.55, 0.5)
    b = box(0.6, -2, 2, 2) | box(0.55, -0.5, 0.6, 0.5)
    m = safety([(4, 1, a), (4, 2, b)], [box(-0.5, -1, 0.5, 1)], stackup=FOUR, dti=2, air=1)
    assert m.measured_dti_nm == 1200000 and not m.passed


@pytest.mark.parametrize("length", [4, 6, 9.9, 11])
@pytest.mark.parametrize("cutout", [False, True])
@pytest.mark.parametrize("outer", [False, True])
def test_blocked_dti_buried_thin_walls(length, cutout, outer):
    split = box(-0.1, -length, 0.1, length)
    pads = [(1, 1, box(-8, 4, -7, 5)), (1, 2, box(7, 4, 8, 5))] if outer else []
    m = safety(
        [(4, 1, box(-2, -1, -0.15, 1)), (4, 2, box(0.15, -1, 2, 1))] + pads,
        [] if cutout else [split],
        cutouts=[split] if cutout else [],
        stackup=FOUR,
        air=10,
        creep=10,
        dti=1 if outer else 10,
    )
    assert m.measured_dti_nm == 100000 and not m.passed


@pytest.mark.parametrize("angle", [17, 35, 73])
def test_split_rotated_inner_wall_air(angle):
    def turn(shape):
        return rotate(shape, angle, origin=(0, 0))

    slot = Polygon([(-0.5, -2), (0.5, -2), (0.5, -1), (0.5, 0), (0.5, 1), (0.5, 2), (-0.5, 2)])
    m = safety(
        [(4, 1, turn(box(0.5, -2, 1, -1))), (5, 2, turn(box(0.5, 1, 1, 2)))], [turn(slot)], stackup=FOUR
    )
    print(f"split wall {angle} degrees {m.measured_air_clearance_nm=} {m.measured_creepage_25d_nm=}")
    assert 0 < m.measured_air_clearance_nm <= m.measured_creepage_25d_nm
    assert m.measured_creepage_25d_nm == pytest.approx(MM * hypot(2, 1.16), abs=2)


@pytest.mark.parametrize("start", [0, 2])
def test_c2_diagonal_split_outer_wall(start):
    ring = [(-10, -10), (10, -10), (10, 0), (10, 10), (-10, 10)]
    m = safety(
        [(1, 1, box(8, -2, 9, -1)), (3, 2, box(8, 1, 9, 2))], outer=Polygon(ring[start:] + ring[:start])
    )
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == round(MM * hypot(3.53, 2))


@pytest.mark.parametrize("end", [1, -1], ids=["overlap", "offset"])
def test_rejected_slot_opposite_faces(end):
    metal = [(1, 1, box(-2, -2, -1, end)), (3, 2, box(1, -end, 2, 2))]
    m = safety(metal, [box(-0.35, -4, 0.35, 4)])
    assert m.measured_creepage_25d_nm == round(MM * hypot(3.53, max(0, -2 * end)))
    assert 0 < m.measured_air_clearance_nm <= m.measured_creepage_25d_nm


def test_rejected_slot_two_inner_contacts():
    metal = [(4, 1, box(-1, -2, -0.375, -1)), (4, 2, box(0.375, 1, 1, 2))]
    m = safety(metal, [box(-0.375, -4, 0.375, 4)], stackup=FOUR)
    assert m.measured_creepage_25d_nm == round(MM * hypot(0.15 + 0.75 + 0.15, 2))
    assert m.measured_air_clearance_nm == round(MM * hypot(0.75, 2))


@pytest.mark.parametrize("slot", [False, True], ids=["bottom_outer_wall", "top_slot_wall"])
def test_offset_inner_to_face_unfolding(slot):
    if slot:
        metal = [(4, 1, box(0.5, -3, 1, -1)), (1, 2, box(1.5, 1, 2, 3))]
        slots = [box(-0.5, -4, 0.5, 4)]
        height = 1.345
    else:
        metal = [(4, 1, box(9, -8, 10, -1)), (3, 2, box(8, 1, 9, 8))]
        slots = []
        height = 0.15
    m = safety(metal, slots, stackup=FOUR)
    assert m.measured_creepage_25d_nm == m.measured_air_clearance_nm == round(MM * hypot(1 + height, 2))


@pytest.mark.parametrize(
    "angle,plating,expansion,ok",
    [(0, 20000, 19000, True), (35, 0, 1, True), (0, 20000, 21000, False)]
    + [(a, 20000, 20000, True) for a in (0, 17, 35, 73)],
)
def test_plated_slot_own_opening(angle, plating, expansion, ok):
    bore = rotate(box(-0.1, -0.4, 0.1, 0.4), angle)
    cutout = bore.buffer(expansion / MM, quad_segs=4)
    b = board(drills=[drill(1, kind="slot_pth", slot_outline=points(bore), plating_thickness_nm=plating)])
    metal = box(-1, -1, 1, 1).difference(cutout)
    fact = check_dfm(b, canonical(b, [(lid, 1, metal) for lid in (1, 3)]))
    assert (fact.min_observed_annular_ring_nm > 75000) == ok
    assert (fact.verdict == Verdict.VERIFIED) == ok


def test_odd_rect_launch_rounding_envelope():
    b = zone_board()
    owner = b.components[0]
    pad = owner.pads[0].model_copy(update={"width_nm": 1000001})
    b = b.model_copy(update={"components": [owner.model_copy(update={"pads": [pad]})]})
    for extent, expected in [(500001, Verdict.VERIFIED), (500002, Verdict.FAILED)]:
        c = canonical(b, [(1, 1, box(-extent / MM, -0.5, extent / MM, 0.5))])
        assert check_rf_keepouts(b, c).verdict == expected


@pytest.mark.parametrize("lid,rise", [(1, 1.345), (3, 0.15)])
def test_offset_inner_to_opposite_lip(lid, rise):
    metal = [(4, 1, box(-1, -2, -0.375, -1)), (lid, 2, box(1, 1, 2, 2))]
    m = safety(metal, [box(-0.375, -4, 0.375, 4)], stackup=FOUR)
    assert m.measured_air_clearance_nm == round(MM * hypot(0.625 + hypot(0.75, rise), 2))
    assert m.measured_creepage_25d_nm == round(MM * hypot(1.375 + rise, 2))
    assert m.measured_air_clearance_nm <= m.measured_creepage_25d_nm


@pytest.mark.parametrize("layer", [1, 4])
@pytest.mark.parametrize("joined", [False, True])
def test_visible_projection_onto_far_arm(layer, joined):
    if joined:
        arms = [
            box(-1.5, -7.5, -0.6, 7.5)
            | box(2.5, -7.5, 3.5, 7.5)
            | box(-1.5, 6.5, 3.5, 7.5)
            | box(-1.5, -7.5, 3.5, -6.5)
        ]
    else:
        arms = [box(-1.5, -5, -0.6, 5), box(2.5, -5, 3.5, 5)]
    metal = [(layer, 1, arm) for arm in arms] + [(layer, 2, box(0.6, -0.5, 0.7, 0.5))]
    m = safety(metal, [box(-0.5, -6, 0.5, 6)], stackup=FOUR, creep=3, dti=3, air=1)
    assert (m.measured_creepage_25d_nm if layer == 1 else m.measured_dti_nm) == 1800000
    assert not m.passed


@pytest.mark.parametrize("cutout", [False, True])
@pytest.mark.parametrize("pads", [False, True])
def test_split_substrate_with_unrelated_slot(cutout, pads):
    split = box(-0.1, -11, 0.1, 11)
    metal = [(4, 1, box(-2, -1, -0.15, 1)), (4, 2, box(0.15, -1, 2, 1))]
    if pads:
        metal += [(1, 1, box(-8, 3, -7, 4)), (1, 2, box(7, 3, 8, 4))]
    slots = [box(-9, -9, -8, -8)] + ([] if cutout else [split])
    m = safety(metal, slots, cutouts=[split] if cutout else [], stackup=FOUR)
    assert m.measured_dti_nm == 100000 and not m.passed


@pytest.mark.parametrize("layer", [1, 4])
def test_wide_slot_severing_laminate_still_checks_walls(layer):
    metal = [(4, 1, box(-2, -1, -0.65, 1)), (layer, 2, box(0.65, -1, 2, 1))]
    m = safety(metal, [box(-0.6, -11, 0.6, 11)], stackup=FOUR, dti=2)
    assert m.slot_grooves_effective == [1]
    assert m.measured_dti_nm == round(hypot(100000, 1345000 if layer == 1 else 0)) and not m.passed


def moved(shape, angle):
    return translate(rotate(shape, angle, origin=(0, 0)), 0.123456, 0.456789)


@pytest.mark.parametrize("angle", [0, 17, 35, 73])
@pytest.mark.parametrize("case", ["outer", "same", "opposite", "inner"])
def test_quantized_wall_splits(angle, case):
    def measure(split):
        x = 10 if case == "outer" else 0.5
        y = 10 if case == "outer" else 5
        wall = Polygon([(-x, -y), (x, -y), *[(x, k) for k in (-1, 0, 1) if split], (x, y), (-x, y)])
        a = box(1.5, -2, 3, -1)
        b = box(1.5, 1, 3, 2)
        if case == "outer":
            a, b = box(8, -2, 9, -1), box(8, 1, 9, 2)
        elif case == "opposite":
            a = box(-3, -2, -1.5, -1)
        elif case == "inner":
            a = box(0.5, -3, 1, -1)
        args = dict(outer=moved(wall, angle)) if case == "outer" else dict(slots=[moved(wall, angle)])
        return safety(
            [(4 if case == "inner" else 1, 1, moved(a, angle)), (3, 2, moved(b, angle))], stackup=FOUR, **args
        )

    plain, split = measure(False), measure(True)
    assert plain.measured_air_clearance_nm == pytest.approx(split.measured_air_clearance_nm, abs=2)
    assert plain.measured_creepage_25d_nm == pytest.approx(split.measured_creepage_25d_nm, abs=2)
    if case == "opposite":
        assert plain.measured_creepage_25d_nm == pytest.approx(MM * hypot(3.53, 10), abs=5)
        assert plain.measured_air_clearance_nm == pytest.approx(4318814, abs=20)
    else:
        expected = hypot(1.15 if case == "inner" else 3.53, 2) * MM
        assert plain.measured_air_clearance_nm == pytest.approx(expected, abs=20)
        assert plain.measured_creepage_25d_nm == pytest.approx(expected, abs=20)


@pytest.mark.parametrize("angle", [0, 17, 35, 73])
@pytest.mark.parametrize("lid,rise", [(4, 0), (1, 1.345), (3, 0.15)])
def test_translated_opposing_lips(angle, lid, rise):
    slot = moved(box(-0.375, -4, 0.375, 4), angle)
    a = moved(box(-1, -2, -0.375, -1), angle)
    b = moved(box(0.375 if lid == 4 else 1, 1, 2, 2), angle)
    m = safety([(4, 1, a), (lid, 2, b)], [slot], stackup=FOUR)
    access = 0 if lid == 4 else 0.625
    assert m.measured_air_clearance_nm == pytest.approx(MM * hypot(access + hypot(0.75, rise), 2), abs=20)
    assert m.measured_creepage_25d_nm == pytest.approx(
        MM * hypot(1.05 if lid == 4 else 1.375 + rise, 2), abs=20
    )


@pytest.mark.parametrize("angle", [17, 35, 73])
def test_integer_clipped_inner_exposure(angle):
    from shapely import set_precision
    from buildability.insulation_25d import _wall_contact

    slot = set_precision(moved(box(-0.375, -4.0001, 0.375, 4), angle), 1 / MM)
    a = set_precision(moved(box(-1, -2, 0, -1), angle).difference(slot), 1 / MM)

    def nm(shape):
        return Polygon([(pt.x_nm, pt.y_nm) for pt in points(shape)])

    contact = _wall_contact(nm(a), nm(slot).boundary)
    assert contact.length == pytest.approx(MM, abs=2)
    # Probe each end of the same one-millimetre exposure from the opposite wall.
    for start in (-3, -1):
        b = set_precision(moved(box(0, start, 1, start + 1), angle).difference(slot), 1 / MM)
        m = safety([(4, 1, a), (4, 2, b)], [slot], stackup=FOUR)
        assert m.measured_air_clearance_nm == pytest.approx(750000, abs=2)
        assert not m.passed


@pytest.mark.parametrize("wall", [False, True])
def test_extra_copper_cannot_hide_shorter_route(wall):
    if wall:
        metal = [(4, 1, box(-1.1, -0.5, -1, 0.5)), (4, 2, box(1, -0.5, 1.1, 0.5))]
        slots = [box(-1, -4, 1, 4), box(-5, -4, -2.85, 4)]
        decoy = (4, 2, box(-2.85, -0.5, -2.8, 0.5))
        limit = 2.1
    else:
        metal = [(1, 1, box(1.5, 1, 2, 2)), (3, 2, box(1.5, 3.9, 2, 7))]
        slots = [box(-0.5, -4, 0.5, 4)]
        decoy = (1, 1, box(0.6, 6.8, 1, 7))
        limit = 4.1
    before, after = [
        safety(pieces, slots, stackup=FOUR, air=limit, creep=1, dti=0.1)
        for pieces in (metal, metal + [decoy])
    ]
    assert after.measured_air_clearance_nm <= before.measured_air_clearance_nm + 2
    assert after.measured_creepage_25d_nm <= before.measured_creepage_25d_nm + 2
    assert not before.passed and not after.passed


@pytest.mark.parametrize("reverse", [True, False])
def test_annulus_inside_pour_opening(reverse):
    b = board(drills=[drill(1)])
    parts = [
        box(-2, -2, 2, 2) - box(-0.5, -0.5, 0.5, 0.5),
        box(-0.2, -0.2, 0.2, 0.2) - Point(0, 0).buffer(0.1),
    ]
    if reverse:
        parts.reverse()
    fact = check_dfm(b, canonical(b, [(lid, 1, p) for lid in (1, 3) for p in parts]))
    assert fact.min_observed_annular_ring_nm == 100000


@pytest.mark.parametrize("bank", [True, False])
def test_overlapping_equivalences_cannot_reuse_contact(bank):
    groups = [(1, [1, 2]), (2, [2, 3])]
    if bank:
        eq = dict(instance_equivalence_groups=[dict(group_id=i, component_ids=g) for i, g in groups])
        comp = component(2, [1])
    else:
        eq = dict(
            pin_equivalence_classes=[
                dict(class_id=i, component_id=1, logical_pin_group_ids=g) for i, g in groups
            ]
        )
        comp = component(1, [0, 1])
    links = [link(1, 1, 1), link(3, 1, 1) if bank else link(1, 3, 1)]
    b = board(components=[comp], contract=dict(expected_net_pins=links, **eq))
    fact = check_connectivity(b, canonical(b, islands=[island(1, [1], [201 if bank else 102])]))
    assert fact.connected_links == 1 and fact.verdict == Verdict.FAILED


def test_nc_smd_with_unnetted_via():
    nc = ir.NcPinSpec(component_id=1, logical_pin_group_id=1)
    b = board(components=[component(1, [0])], drills=[drill(1, net_id=0)], contract=dict(nc_pins=[nc]))
    fact = check_connectivity(b, canonical(b, islands=[island(1, [0], [101], [1])]))
    assert fact.wired_nc_pins == [nc] and fact.verdict == Verdict.FAILED


def test_shield_requires_copper_stack():
    shield = component(1, is_shield=True, body_outline=points(box(-1, -1, 1, 1)))
    with pytest.raises(AssumptionViolation, match="H-08"):
        safety([], components=[shield], stackup=ir.StackupSpec(layers=[STACK.layers[1]]))


def test_canonical_identity_mismatch():
    b = board()
    with pytest.raises(AssumptionViolation, match="H-05"):
        check_buildability(b, canonical(board(board_id="other")))


def test_rectangular_slot_tightening_and_decoy():
    metal = [(1, 1, box(-3, 3, -1.5, 4)), (3, 2, box(1.5, 0, 3, 1))]
    base, extra = [
        safety(metal + pieces, [box(-0.6, -3.5, 0.6, 3.5)])
        for pieces in ([], [(1, 1, box(-0.65, -3.4, -0.62, -3.3))])
    ]
    assert base.measured_creepage_25d_nm == pytest.approx(5326613, abs=5)
    assert extra.measured_creepage_25d_nm <= base.measured_creepage_25d_nm + 1


def test_pill_arc_length_tightening():
    from shapely import LineString

    slot = LineString([(0, -2.5), (0, 2.5)]).buffer(0.6, quad_segs=6)
    m = safety([(1, 1, box(-3, -0.5, -2.4, 0.5)), (3, 2, box(2.4, -0.5, 3, 0.5))], [slot])
    # Straight access to both tangencies and the unrolled 12-chord cap.
    cap = 12 * 1.2 * sin(pi / 24)
    assert m.measured_creepage_25d_nm == pytest.approx(MM * (2 * hypot(1.8, 2) + hypot(cap, 1.53)), abs=5)
    assert 0 < m.measured_air_clearance_nm <= m.measured_creepage_25d_nm <= 7909000


def test_l_slot_bounds():
    slot = box(-0.6, -3, 0.6, 3) | box(-0.6, 1.8, 3, 3)
    m = safety([(1, 1, box(-4, -2, -1.9, -1)), (3, 2, box(2, 1, 4, 1.7))], [slot])
    assert 0 < m.measured_air_clearance_nm <= 6558000
    assert m.measured_air_clearance_nm <= m.measured_creepage_25d_nm <= 7682000


@pytest.mark.parametrize("taper", [True, False])
def test_taper_and_l_board_monotone(taper):
    if taper:
        args = dict(slots=[Polygon([(-0.6, -5), (0.55, -5), (0.65, 5), (-0.6, 5)])])
        metal = [(1, 1, box(-4, -3, -2.5, -2)), (3, 2, box(2.5, 2, 4, 3))]
        decoy = box(-0.8, 4, -0.7, 4.1)
    else:
        args = dict(outer=box(-8, -8, 8, 8) - box(0, 0, 9, 9))
        metal = [(1, 1, box(-4, 1, -2, 2)), (3, 2, box(1, -4, 2, -2))]
        decoy = box(-0.2, 5, -0.1, 5.1)
    a, b = [safety(metal + add, **args) for add in ([], [(1, 1, decoy)])]
    assert 0 < a.measured_air_clearance_nm <= (7101603 if taper else 7450000)
    if taper:
        # Minimum over lip coordinates u,v of the two access legs and
        # the diagonal through the taper, width(v)=1.2+0.01v mm.
        assert a.measured_air_clearance_nm == pytest.approx(6997765, abs=5)
    else:
        assert a.measured_creepage_25d_nm <= 7660000
    assert b.measured_air_clearance_nm <= a.measured_air_clearance_nm + 1


def test_two_slot_inner_diagonal():
    slots = [box(-3.5, -4, -2.5, 4), box(2.5, -4, 3.5, 4)]
    m = safety([(4, 1, box(-2.5, -2, -2, -1)), (4, 2, box(2, 1, 2.5, 2))], slots, stackup=FOUR)
    assert m.measured_creepage_25d_nm == m.measured_air_clearance_nm == round(MM * hypot(5.3, 2))


@pytest.mark.parametrize("angle", [17, 35, 73])
def test_integer_clipped_outer_pours(angle):
    from shapely import set_precision

    slot = set_precision(moved(box(-0.5, -4, 0.5, 4), angle), 1 / MM)

    def pour(x):
        return set_precision(moved(box(min(x, 0), -1, max(x, 0), 1), angle).difference(slot), 1 / MM)

    m = safety([(1, 1, pour(-10.5)), (1, 2, pour(10.5))], [slot])
    assert m.measured_creepage_25d_nm == pytest.approx(7000000, abs=5)


@pytest.mark.parametrize("gap", [0.25, 1.01])
def test_dti_extra_arm_preserves_shortcut(gap):
    a, b = box(-2, -1, -0.15, 1), box(0.15, -1, 2, 1)
    arm = box(-2, 0, -1, 5) | box(-2, 4.5, 3.5, 5) | box(2 + gap, 0, 3.5, 5)
    for left in [a, a | arm]:
        m = safety([(4, 1, left), (4, 2, b)], [box(-0.1, -4, 0.1, 4)], stackup=FOUR)
        assert m.measured_dti_nm == 100000 and not m.passed


def test_mixed_inner_outer_shortcut():
    m = safety(
        [(4, 1, box(-2, -1, -0.15, 1)), (3, 2, box(0.15, -1, 2, 1))], [box(-0.1, -4, 0.1, 4)], stackup=FOUR
    )
    assert m.measured_dti_nm == round(hypot(100000, 150000)) and not m.passed


@pytest.mark.parametrize("clearance", [1.2, 3])
def test_wide_slot_credit_independent_of_clearance(clearance):
    m = safety(
        [(4, 1, box(-2, -1, -0.65, 1)), (4, 2, box(0.65, -1, 2, 1))],
        [box(-0.6, -4, 0.6, 4)],
        stackup=FOUR,
        air=clearance,
    )
    assert m.measured_dti_nm == round(MM * (1.2 + 2 * hypot(3, 0.05)))
    assert m.passed


def test_tht_nc_only_owns_group_drills():
    c = component(1, [0], is_tht=True)
    pad = c.pads[0].model_copy(update=dict(drill_id=1, is_nc=True))
    b = board(
        components=[c.model_copy(update=dict(pads=[pad]))],
        drills=[drill(1, kind="pth_pad", net_id=0), drill(2, x=1, net_id=0)],
    )
    for drills in ([1], [1, 2]):
        f = check_connectivity(b, canonical(b, islands=[island(1, [0], [101], drills)]))
        assert bool(f.wired_nc_pins) == (len(drills) > 1)


def test_equivalent_pin_prefers_connected_island():
    b = board(
        components=[component(1, [1, 1]), component(2, [1])],
        contract=dict(
            expected_net_pins=[link(1, 1, 1), link(2, 1, 1)],
            pin_equivalence_classes=[dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2])],
        ),
    )
    f = check_connectivity(b, canonical(b, islands=[island(1, [1], [101]), island(2, [1], [102, 201])]))
    assert f.connected_links == 2 and f.symmetry_matches_applied == 1 and f.verdict == Verdict.VERIFIED


def test_l_slot_bore_inside_annulus():
    slot = box(-0.5, -0.5, 0.5, -0.3) | box(-0.5, -0.5, -0.3, 0.5)
    assert not slot.covers(slot.centroid)
    b = board(drills=[drill(1, kind="slot_pth", slot_outline=points(slot))])
    pad = box(-0.6, -0.6, 0.6, 0.6) - slot
    assert (
        check_dfm(b, canonical(b, [(lid, 1, pad) for lid in (1, 3)])).min_observed_annular_ring_nm == 100000
    )


def test_offset_drilled_opening_reduces_ring():
    b = board(drills=[drill(1)])
    pad = box(-0.17, -0.17, 0.17, 0.17) - Point(0.02, 0).buffer(0.1)
    assert check_dfm(b, canonical(b, [(lid, 1, pad) for lid in (1, 3)])).min_observed_annular_ring_nm == 50000


def test_stale_canonical_sha():
    b = board()
    with pytest.raises(AssumptionViolation, match="H-05"):
        check_buildability(b, canonical(b).model_copy(update={"board_ir_sha256": "0" * 64}))


def test_long_board_edge_not_starved_by_slot_samples_or_decoy():
    outer = box(0, 0, 60, 6)
    slot = box(29, 1, 30, 5.5)
    metal = [(1, 1, box(27.4, 5.8, 27.6, 5.9)), (3, 2, box(27.4, 5.8, 27.6, 5.9))]
    m = safety(metal, [slot], outer=outer)
    assert m.measured_air_clearance_nm == pytest.approx(1730000, abs=5)
    assert m.measured_creepage_25d_nm == pytest.approx(1730000, abs=5)

    outer2 = box(0, 0, 60, 10)
    slot2 = box(29, 1, 30, 6)
    a_base = box(27.4, 9.7, 27.6, 9.8)
    a_decoy = a_base | box(27.4, 4.0, 27.5, 9.8) | box(27.4, 4.0, 28.2, 4.2)
    b_full = box(27.4, 3.0, 27.6, 9.8)
    m0 = safety([(1, 1, a_base), (3, 2, b_full)], [slot2], outer=outer2)
    m1 = safety([(1, 1, a_decoy), (3, 2, b_full)], [slot2], outer=outer2)
    assert m0.measured_air_clearance_nm == pytest.approx(1930000, abs=5)
    assert m1.measured_air_clearance_nm <= m0.measured_air_clearance_nm + 1
    assert m1.measured_creepage_25d_nm <= m0.measured_creepage_25d_nm + 1


@pytest.mark.parametrize("notch", [False, True])
def test_2l_vertical_corner_slide_air_exact(notch):
    if notch:
        outer = box(-10, -10, 10, 10) - (box(-0.6, -3, 0.6, 3) | box(-0.6, 1.8, 11, 3))
        slots = []
    else:
        outer = box(-10, -10, 10, 10)
        slots = [box(-0.6, -3, 0.6, 3) | box(-0.6, 1.8, 3, 3)]
    metal = [(1, 1, box(-1.5, 0.4, -0.6, 0.5)), (3, 2, box(2.5, 3.0, 2.6, 4.0))]
    m = safety(metal, slots, outer=outer)
    expected = round(MM * hypot(hypot(1.2, 1.3) + hypot(1.9, 1.2), 1.53))
    assert m.measured_air_clearance_nm == pytest.approx(expected, abs=10)


def test_point_wall_contact_not_dropped():
    slot = Polygon([(0, 0), (2, 1), (1, 2)])
    metal = [(4, 1, box(-1, -1, 1, -0.000001)), (3, 2, box(3, -1, 4, 1))]
    m = safety(metal, [slot], stackup=FOUR)
    assert m.measured_air_clearance_nm > 0 and m.measured_creepage_25d_nm > 0


def test_plated_slot_shorts_z_in_dti():
    metal = [(4, 1, box(-2, -1, -0.55, 1)), (5, 2, box(0.55, -1, 2, 1))]
    m = safety(metal, [box(-0.5, -4, 0.5, 4)], plated=True, stackup=FOUR, dti=1)
    assert m.measured_dti_nm == 100000 and not m.passed


def milled_board(path, declared=MM, *, required=MM):
    return board(
        outline=dict(
            outer_ring=points(box(-10, -10, 10, 10)),
            milled_slots=[dict(slot_id=7, polygon=path, width_nm=declared)],
        ),
        fab_rules=dict(min_slot_groove_width_nm=required),
    )


@pytest.mark.parametrize(
    "vertices",
    [
        [(0, 0), (1, 0), (2, 0)],
        [(1, 1)] * 3,
        [(0, 0), (2, 2), (0, 2), (2, 0)],
    ],
    ids=["collinear", "collapsed", "bowtie"],
)
def test_dfm_invalid_milled_slot(vertices):
    b = milled_board([ir.PointNm(x_nm=x * MM, y_nm=y * MM) for x, y in vertices])
    with pytest.raises(
        CandidateViolation, match="Milled slot 7 polygon must be a simple polygon with positive area"
    ) as error:
        check_dfm(b, canonical(b))
    assert error.value.violation_code == CV.CV_SCHEMA


def test_dfm_milled_slot_precision():
    b = milled_board(points(box(0, 0, 1, 4)))
    b.outline.milled_slots[0].polygon[0] = ir.PointNm(x_nm=2**52, y_nm=0)
    with pytest.raises(CandidateViolation, match="precision") as error:
        check_dfm(b, canonical(b))
    assert error.value.violation_code == CV.CV_SCHEMA


def test_dfm_milled_slot_mismatched_fab_view():
    b = milled_board(points(box(0, 0, 1, 4)))
    with pytest.raises(CandidateViolation, match="Milled slots disagree") as error:
        check_dfm(b, canonical(board()))
    assert error.value.violation_code == CV.CV_SCHEMA


@pytest.mark.parametrize("angle", [0, 35])
@pytest.mark.parametrize(
    "slot",
    [
        box(-0.5, -4, 0.5, 4),
        LineString([(0, -3), (0, 3)]).buffer(0.5),
        box(0, 0, 1, 4) | box(0, 0, 4, 1),
        box(-0.5, 0, 0.5, 4) | box(-3, 0, 3, 1),
        Polygon([(0, 0), (5, 0), (4, 1), (0, 1)]),
        box(0, 0, 1, 4) | box(0, 0, 2.2, 1) | box(1.2, 0, 2.2, 4),
    ],
    ids=["rectangle", "stadium", "L", "T", "acute", "U-exterior-gap"],
)
def test_dfm_milled_slot_at_minimum_width(slot, angle):
    b = milled_board(points(rotate(slot, angle)))
    fact = check_dfm(b, canonical(b))
    assert fact.verdict == Verdict.VERIFIED
    assert not fact.violations


@pytest.mark.parametrize("angle", [1, 5, 17, 35, 45, 73])
def test_dfm_subdivided_slot_walls(angle):
    slot = box(-5, -1, 5, 1).segmentize(0.5)
    b = milled_board(points(rotate(slot, angle)))
    assert check_dfm(b, canonical(b)).verdict == Verdict.VERIFIED


@pytest.mark.parametrize(
    "slot",
    [
        box(0, 0, 10, 5) | Point(5, 4.1).buffer(1),
        Polygon([(0, 0), (10, 0), (10, 5), (6, 5), (5.4, 5.2), (4.6, 5.2), (4, 5), (0, 5)]),
        Polygon([(0, 0), (10, 0), (10, 5), (6, 5), (5.4, 5.001), (4.6, 5.001), (4, 5), (0, 5)]),
        box(0, 0, 10, 5) | box(4.5, 5, 5.5, 5.001),
        box(0, 0, 6, 2).buffer(-0.5).buffer(0.5) | LineString([(3, 1.5), (3, 1.8)]).buffer(0.5),
        box(0, 0, 2, 6) | box(0, 0, 6, 2) | Point(2, 2).buffer(0.5),
        box(0, 0, 3, 6) | Point(3, 3).buffer(0.5),
    ],
    ids=[
        "bulge", "shallow-widening", "1um-widening", "1um-step", "stadium-plunge", "L-dogbone", "side-plunge"
    ],
)
def test_dfm_reachable_slot_features(slot):
    b = milled_board(points(slot))
    assert check_dfm(b, canonical(b)).verdict == Verdict.VERIFIED


def test_dfm_large_cutter_reaches_square_corners():
    slot = box(-9, -9, 2, 9) | box(-9, -9, 9, 2)
    b = milled_board(points(slot), declared=10 * MM, required=10 * MM)
    assert check_dfm(b, canonical(b)).verdict == Verdict.VERIFIED


@pytest.mark.parametrize(
    "slot",
    [
        box(0, 0, 4, 1.5) | Polygon([(0, 1.5), (1.2, 1.5), (0.5, 5), (0, 5)]),
        box(-2, -1, 0, 1) | Polygon([(0, -0.6), (2, -0.6), (4, -0.25), (4, 0.25), (2, 0.6), (0, 0.6)]),
        box(-2, -1, 0, 1) | Polygon([(0, -0.6), (2, -0.5), (4, -0.25), (4, 0.25), (2, 0.5), (0, 0.6)]),
    ],
    ids=["single-reflex-L", "straight-then-tapered-keyhole", "two-segment-keyhole"],
)
def test_dfm_unreachable_tapered_slot_arm(slot):
    b = milled_board(points(slot))
    fact = check_dfm(b, canonical(b))
    assert fact.verdict == Verdict.FAILED
    (v,) = fact.violations
    assert (v.code, v.rule_id, v.severity) == (CV.CV_DFM, "min_slot_groove_width", "fatal")
    assert v.measured_nm < v.required_nm == MM


@pytest.mark.parametrize(
    "slot,expected",
    [
        (box(0, 0, 0.9, 4) | box(0, 0, 4, 0.9), 900_000),
        (box(-0.4, 0, 0.4, 4) | box(-3, 0, 3, 0.8), 800_000),
        (box(-1, -1, 1, 1) | box(0, -0.25, 4, 0.25), 500_000),
        (box(-4, -1, -2, 1) | box(-3, 0, 3, 0.999999) | box(2, -1, 4, 1), MM - 1),
        # The taper reports the inscribed diameter of the unreachable region.
        (box(-1, -1, 1, 1) | Polygon([(1, -0.6), (4, -0.25), (4, 0.25), (1, 0.6)]), 749_291),
        (rotate(box(0, 0, 0.9, 4) | box(0, 0, 4, 1.5), 35).reverse(), 900_000),
    ],
    ids=["L", "T", "keyhole", "neck", "taper", "rotated-unequal-L"],
)
def test_dfm_milled_slot_narrow_arm_or_neck(slot, expected):
    b = milled_board(points(slot))
    fact = check_dfm(b, canonical(b))
    assert fact.verdict == Verdict.FAILED
    (v,) = fact.violations
    assert (v.code, v.rule_id, v.severity) == (CV.CV_DFM, "min_slot_groove_width", "fatal")
    assert (v.measured_nm, v.required_nm) == (expected, MM)


@pytest.mark.parametrize("declared,geometric", [(MM - 1, MM), (MM, MM - 1)])
def test_dfm_milled_slot_uses_narrower_width(declared, geometric):
    slot = box(0, -4, geometric / MM, 4)
    b = milled_board(points(slot), declared)
    result = check_buildability(b, canonical(b))
    assert result.dfm.verdict == result.overall_verdict == Verdict.FAILED
    (v,) = result.dfm.violations
    assert (v.code, v.rule_id, v.severity) == (CV.CV_DFM, "min_slot_groove_width", "fatal")
    assert (v.measured_nm, v.required_nm) == (MM - 1, MM)
    assert "slot 7" in v.message and v in result.all_violations


@pytest.mark.parametrize("limit,expected", [(1_200_000, Verdict.VERIFIED), (1_500_000, Verdict.FAILED)])
def test_milled_slot_fab_limit_does_not_change_insulation(limit, expected):
    b = board(
        outline=dict(
            outer_ring=points(box(-10, -10, 10, 10)),
            milled_slots=[dict(slot_id=1, polygon=points(box(-0.6, -4, 0.6, 4)), width_nm=1_200_000)],
        ),
        voltage_domains=dict(
            domains=board().voltage_domains.domains, galvanic_barriers=[barrier(creep=6 * MM)]
        ),
        fab_rules=dict(min_slot_groove_width_nm=limit),
    )
    result = check_buildability(b, canonical(b, GAP))
    assert result.dfm.verdict == expected
    assert result.insulation.verdict == Verdict.VERIFIED
    (m,) = result.insulation.measurements
    assert m.slot_grooves_effective == [1]
    assert m.measured_creepage_25d_nm == round((1.2 + 2 * hypot(1, 2.5)) * MM)


def test_groove_credit_uses_pollution_degree_even_with_stricter_fab_rules():
    m = safety(GAP, [box(-0.6, -4, 0.6, 4)], fab_rules=dict(min_slot_groove_width_nm=1_500_000))
    assert m.slot_grooves_effective == [1] and m.slot_grooves_rejected_narrow == []
    assert m.measured_creepage_25d_nm == round((1.2 + 2 * hypot(1, 2.5)) * MM)


def test_offset_opening_checks_adjacent_interior_antipad():
    b = board(drills=[drill(1, plating_thickness_nm=20000)])
    pour = box(-2, -2, 2, 2) - Point(0.03, 0).buffer(0.10, quad_segs=16) - box(0.18, -0.5, 0.5, 0.5)
    fact = check_dfm(b, canonical(b, [(lid, 1, pour) for lid in (1, 3)]))
    assert fact.min_observed_annular_ring_nm == pytest.approx(50000, abs=100)
    assert fact.verdict == Verdict.FAILED


def test_mitered_plated_slot_own_opening():
    slot = box(-0.5, -0.5, 0.5, -0.3) | box(-0.5, -0.5, -0.3, 0.5)
    b = board(drills=[drill(1, kind="slot_pth", slot_outline=points(slot), plating_thickness_nm=20000)])
    pad = box(-0.8, -0.8, 0.8, 0.8) - slot.buffer(0.02, join_style="mitre")
    fact = check_dfm(b, canonical(b, [(lid, 1, pad) for lid in (1, 3)]))
    assert fact.min_observed_annular_ring_nm == pytest.approx(300000, abs=50)
    assert fact.verdict == Verdict.VERIFIED


def test_pin_equiv_capacity_and_shared_island_tiebreak():
    # Repro A: Island 10 has 1 pad, Island 20 has 2 pads -> must pick Island 20
    b1 = board(
        components=[component(1, [1, 1, 1])],
        contract=dict(
            expected_net_pins=[link(1, 1, 1), link(1, 2, 1)],
            pin_equivalence_classes=[dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2, 3])],
        ),
    )
    f1 = check_connectivity(b1, canonical(b1, islands=[island(10, [1], [101]), island(20, [1], [102, 103])]))
    assert f1.connected_links == 2 and f1.verdict == Verdict.VERIFIED

    # Repro B: Symmetric 2-component pin-eq across 2 islands -> must align on one island
    b2 = board(
        components=[component(1, [1, 1]), component(2, [1, 1])],
        contract=dict(
            expected_net_pins=[link(1, 1, 1), link(2, 1, 1)],
            pin_equivalence_classes=[
                dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2]),
                dict(class_id=2, component_id=2, logical_pin_group_ids=[1, 2]),
            ],
        ),
    )
    f2 = check_connectivity(
        b2, canonical(b2, islands=[island(10, [1], [101, 202]), island(20, [1], [102, 201])])
    )
    assert f2.connected_links == 2 and f2.verdict == Verdict.VERIFIED


def test_tht_nc_forward_drill_pad_id_not_flagged_wired():
    c = component(1, [0], is_tht=True)
    pad = c.pads[0].model_copy(update=dict(drill_id=None, is_nc=True))
    b = board(
        components=[c.model_copy(update=dict(pads=[pad]))],
        drills=[drill(1, kind="pth_pad", net_id=0, pad_id=101)],
    )
    f = check_connectivity(b, canonical(b, islands=[island(1, [0], [101], [1])]))
    assert f.wired_nc_pins == [] and f.verdict == Verdict.INCONCLUSIVE


def test_single_ring_rounded_notch_does_not_starve_long_edge():
    from shapely import LineString

    outer = box(0, 0, 60, 6) - LineString([(26.25, -1), (26.25, 4.7)]).buffer(0.6, quad_segs=8)
    metal = [(1, 1, box(26.15, 5.8, 26.35, 5.9)), (3, 2, box(26.15, 5.8, 26.35, 5.9))]
    m = safety(metal, [], outer=outer, air=2, creep=2)
    assert m.measured_air_clearance_nm == pytest.approx(1730000, abs=5)
    assert m.measured_creepage_25d_nm == pytest.approx(1730000, abs=5)
    assert not m.passed


def test_plated_slot_dti_cannot_teleport_through_opposite_domain():
    metal = [(4, 1, box(-5, -1, -3, 1)), (5, 2, box(-5, -1, 4.95, 1))]
    m = safety(metal, [box(5, -1, 6, 1)], plated=True, stackup=FOUR, dti=1)
    assert m.measured_dti_nm == 1160000 and m.passed

    # Outer board corners and unplated cutouts must never act as Z-shorting plated slots.
    corner_metal = [(4, 1, box(-9.9, -9.9, -9, -9)), (5, 2, box(-9.9, -9.9, -9, -9))]
    m_corner = safety(corner_metal, [box(8, 8, 9, 9)], plated=True, stackup=FOUR, dti=1)
    assert m_corner.measured_dti_nm == 1160000 and m_corner.passed

    cutout_metal = [(4, 1, box(-5, -1, -4, 1)), (5, 2, box(-5, -1, -4, 1))]
    m_cutout = safety(
        cutout_metal,
        [box(8, 8, 9, 9)],
        cutouts=[box(-4.1, -0.1, -3.9, 0.1)],
        plated=True,
        stackup=FOUR,
        air=1,
        creep=1,
        dti=1,
    )
    assert m_cutout.measured_dti_nm == 1160000 and m_cutout.passed

    m_cutout_buried = safety(
        cutout_metal,
        [box(8, 8, 9, 9)],
        cutouts=[box(-3.9, -0.1, -3.7, 0.1)],
        plated=True,
        stackup=FOUR,
        dti=1,
    )
    assert m_cutout_buried.measured_dti_nm == 1160000 and m_cutout_buried.passed


@pytest.mark.parametrize(
    "opening",
    [
        box(-0.08, -0.5, 0.8, 0.5),
        Point(0.22, 0).buffer(0.30, quad_segs=16),
        Point(0.04, 0).buffer(0.15, quad_segs=16),
    ],
)
def test_oversized_or_noncircular_offset_opening_not_treated_as_own_bore(opening):
    b = board(drills=[drill(1, plating_thickness_nm=20000)])
    pour = box(-2, -2, 2, 2) - opening
    fact = check_dfm(b, canonical(b, [(lid, 1, pour) for lid in (1, 3)]))
    assert fact.min_observed_annular_ring_nm == 0 and fact.verdict == Verdict.FAILED


def test_combined_instance_and_pin_equiv_respects_per_dst_capacity():
    b = board(
        components=[component(1, [1, 1, 1]), component(2, [1, 1, 1])],
        contract=dict(
            expected_net_pins=[link(1, 1, 1), link(2, 1, 1)],
            instance_equivalence_groups=[dict(group_id=1, component_ids=[1, 2])],
            pin_equivalence_classes=[
                dict(class_id=1, component_id=1, logical_pin_group_ids=[1, 2, 3]),
                dict(class_id=2, component_id=2, logical_pin_group_ids=[1, 2, 3]),
            ],
        ),
    )
    f = check_connectivity(
        b, canonical(b, islands=[island(10, [1], [101, 102]), island(20, [1], [103, 201])])
    )
    assert f.connected_links == 2 and f.verdict == Verdict.VERIFIED


@pytest.mark.parametrize(
    "mode",
    ["intact", "severed", "sense_severed", "return_split", "missing_source", "shorted", "shorted_other_island"],
)
def test_single_net_kelvin_rail_connectivity(mode):
    comps = [component(1, [1, 1]), component(2, [1, 1])]
    terms = [
        dict(terminal_group_id=1, name="src", role="source", component_id=1, logical_pin_group_id=1, net_id=1),
        dict(terminal_group_id=2, name="load", role="load", component_id=2, logical_pin_group_id=1, net_id=1),
        dict(terminal_group_id=3, name="ret", role="return", component_id=2, logical_pin_group_id=1, net_id=1),
        dict(
            terminal_group_id=4, name="sp", role="sense_pos", component_id=1, logical_pin_group_id=2, net_id=1
        ),
        dict(
            terminal_group_id=5, name="sn", role="sense_neg", component_id=2, logical_pin_group_id=2, net_id=1
        ),
    ]
    if mode == "return_split":
        comps = [component(1, [1, 1]), component(2, [1, 1, 1])]
        terms[2]["logical_pin_group_id"] = 3
    resolved = [
        dict(
            terminal_group_id=t["terminal_group_id"],
            component_id=t["component_id"],
            logical_pin_group_id=t["logical_pin_group_id"],
            pad_id=t["component_id"] * 100 + t["logical_pin_group_id"],
            center=comps[t["component_id"] - 1].pads[t["logical_pin_group_id"] - 1].center,
            net_id=1,
            layer_ids=[1],
            polygon=dict(exterior=points(box(0, 0, 1, 1))),
            topology_component_id=(
                2
                if (
                    (mode == "severed" and t["component_id"] == 2)
                    or (mode == "sense_severed" and t["terminal_group_id"] == 5)
                    or (mode == "return_split" and t["terminal_group_id"] == 3)
                )
                else 1
            ),
        )
        for t in terms
        if not (mode == "missing_source" and t["terminal_group_id"] == 1)
    ]
    rail = dict(
        rail_id="J4.12",
        supply_net_id=1,
        return_net_id=1,
        source_terminals=[1],
        load_terminals=[2],
        return_terminals=[3],
        source_voltage_mv=0,
        load_current_ua=1_000_000,
        sense_pairs=[dict(label="TP10-TP9", pos_terminal_group_id=4, neg_terminal_group_id=5)],
    )
    b = board(components=comps, contract=dict(terminals=terms, dc_rails=[rail]))
    if mode == "severed":
        islands_list = [island(1, [1], [101, 102]), island(2, [1], [201, 202])]
        shorts_list = []
    elif mode == "sense_severed":
        islands_list = [island(1, [1], [101, 102, 201]), island(2, [1], [202])]
        shorts_list = []
    elif mode == "return_split":
        islands_list = [island(1, [1], [101, 102, 201, 202]), island(2, [1], [203])]
        shorts_list = []
    elif mode == "shorted":
        islands_list = [island(1, [1, 2], [101, 102, 201, 202])]
        shorts_list = [dict(net_a_id=1, net_b_id=2)]
    elif mode == "shorted_other_island":
        islands_list = [island(1, [1], [101, 102, 201, 202]), island(2, [1, 2], [])]
        shorts_list = [dict(net_a_id=1, net_b_id=2)]
    else:
        islands_list = [island(1, [1], [101, 102, 201, 202])]
        shorts_list = []
    fact = check_connectivity(b, canonical(b, islands=islands_list, resolved=resolved, shorts=shorts_list))
    (status,) = fact.rail_statuses
    if mode == "intact":
        assert status.verdict == fact.verdict == Verdict.VERIFIED
        assert status.source_to_load_connected and status.return_connected and status.sense_terminals_connected
        assert not status.disconnected_terminal_group_ids and not fact.open_nets
    else:
        assert status.verdict == fact.verdict == Verdict.FAILED
        if mode == "severed":
            assert status.disconnected_terminal_group_ids == [2, 3, 5]
            assert not status.source_to_load_connected and not status.return_connected
            assert fact.open_nets == [1]
        elif mode == "sense_severed":
            assert status.disconnected_terminal_group_ids == [5]
            assert status.source_to_load_connected and status.return_connected and not status.sense_terminals_connected
            assert fact.open_nets == [1]
        elif mode == "return_split":
            assert status.disconnected_terminal_group_ids == [3]
            assert status.source_to_load_connected and not status.return_connected and status.sense_terminals_connected
            assert fact.open_nets == [1]
        elif mode == "missing_source":
            assert status.disconnected_terminal_group_ids == [1]
            assert not status.source_to_load_connected and fact.open_nets == [1]
        elif mode == "shorted_other_island":
            assert not status.disconnected_terminal_group_ids and not fact.open_nets
            assert any(v.code == CV.CV_SHORT for v in fact.violations)


@pytest.mark.parametrize("radius", [None, 0, 1, 91_357, 500_000])
@pytest.mark.parametrize("width,angle", [(MM, 0), (1_600_001, 35123)])
def test_roundrect_b2_b3_parity(radius, width, angle):
    from buildability.dfm_checker import pad_geometry
    from geometry_compiler.lowerer import geometry, pad_polygon

    p = (
        component(1, [1])
        .pads[0]
        .model_copy(
            update=dict(
                shape="roundrect",
                corner_radius_nm=radius,
                width_nm=width,
                rotation_mdeg=angle,
                center=ir.PointNm(x_nm=123, y_nm=-987),
            )
        )
    )
    fab = geometry(pad_polygon(p))
    assert pad_geometry(p).equals(fab)
    assert pad_geometry(p, launch=True).covers(fab)


@pytest.mark.parametrize("launch", [False, True])
def test_circle_pad_rejects_unequal_diameters(launch):
    from buildability.dfm_checker import pad_geometry

    pad = component(1, [1]).pads[0].model_copy(update=dict(shape="circle", width_nm=MM + 1))
    with pytest.raises(CandidateViolation) as error:
        pad_geometry(pad, launch=launch)
    assert error.value.violation_code == CV.CV_SCHEMA


def test_roundrect_b3_rejects_oversize_radius():
    c = component(1, [1])
    c.pads[0] = c.pads[0].model_copy(update=dict(shape="roundrect", corner_radius_nm=500_001))
    b = board(components=[c])
    with pytest.raises(CandidateViolation, match="CV-SCHEMA.*corner_radius_nm"):
        check_dfm(b, canonical(b))


@pytest.mark.parametrize("connected", [True, False], ids=["intact", "deleted_trace"])
def test_empty_contract_physical_continuity(connected):
    from geometry_compiler.compiler import compile_board_bytes

    parts = [component(i, [1]) for i in (1, 2)]
    trace = ir.CopperPrimitive(
        primitive_id=1,
        layer_id=1,
        kind="track",
        net_id=1,
        width_nm=200_000,
        start=parts[0].pads[0].center,
        end=parts[1].pads[0].center,
    )
    b = board(components=parts, copper=[trace] if connected else [])
    result = check_buildability(*compile_board_bytes(ir.dumps_canonical_board_ir(b)))
    fact = result.connectivity
    assert fact.total_expected_links == 2 and fact.connected_links == (2 if connected else 0)
    assert fact.verdict == result.overall_verdict == (Verdict.INCONCLUSIVE if connected else Verdict.FAILED)
    assert fact.open_nets == ([] if connected else [1])
    fatal = [(v.code, v.net_ids) for v in fact.violations if v.severity == "fatal"]
    assert fatal == ([] if connected else [(CV.CV_OPEN, [1])])
    assert [v.rule_id for v in fact.violations if v.severity == "advisory"] == [
        "pad_net_audit_without_expected_net_pins"
    ]


def test_empty_contract_audits_all_pad_nets_and_missing_membership():
    b = board(components=[component(1, [1, 2]), component(2, [1, 2])])
    c = canonical(b, islands=[island(1, [1], [101, 201]), island(2, [2], [102])])
    fact = check_connectivity(b, c)
    assert (fact.connected_links, fact.total_expected_links) == (2, 4)
    assert fact.open_nets == [2] and fact.verdict == Verdict.FAILED


@pytest.mark.parametrize("nets", [[], [0, 0]])
def test_empty_contract_no_pad_nets(nets):
    b = board(components=[component(1, nets)])
    fact = check_buildability(b, canonical(b))
    assert fact.overall_verdict == fact.connectivity.verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize("expansion,dam", [(0, None), (37_500, None), (50_000, 50_000), (90_000, 0)])
def test_mask_expansion_on_both_sides(expansion, dam):
    c = component(1, [1, 2])
    c.pads[1] = c.pads[1].model_copy(update={"center": ir.PointNm(x_nm=1_150_000, y_nm=0)})
    b = board(components=[c], fab_rules=dict(soldermask_expansion_per_side_nm=expansion))
    fact = check_dfm(b, canonical(b))
    assert fact.verdict == (Verdict.VERIFIED if dam is None else Verdict.FAILED)
    if dam is not None:
        (v,) = fact.violations
        assert (v.rule_id, v.measured_nm, v.required_nm) == ("min_mask_dam", dam, 75_000)


@pytest.mark.parametrize(
    "side,shield,height,offset,collision",
    [
        ("top", False, 2 * MM, 0, True),
        ("top", False, 2 * MM, 3, False),  # Touching only.
        ("bottom", False, MM, 0, False),
        ("top", True, MM - 1, 0, True),
        ("top", True, MM, 0, True),
        ("top", True, MM + 1, 0, False),
        ("top", True, 2 * MM, 2, True),  # Crosses the side wall.
    ],
)
def test_same_side_body_and_shield_height(side, shield, height, offset, collision):
    outer = component(1, body_outline=points(box(-2, -2, 2, 2)), height_nm=height, is_shield=shield)
    inner = component(2, body_outline=points(box(offset - 1, -1, offset + 1, 1)), height_nm=MM, side=side)
    for parts in ([outer, inner], [inner, outer]):
        b = board(components=parts)
        fact = check_dfm(b, canonical(b))
        assert fact.verdict == (Verdict.FAILED if collision else Verdict.VERIFIED)
        if collision:
            (v,) = fact.violations
            assert v.code == CV.CV_DFM and v.rule_id == "body_collision" and v.severity == "fatal"
            assert sorted(v.component_ids) == [1, 2]
            if shield and not offset:
                assert (v.measured_nm, v.required_nm) == (height, MM + 1)


@pytest.mark.parametrize("shield_h,part_h", [(0, 0), (0, MM), (2 * MM, 0)])
def test_shield_requires_both_heights(shield_h, part_h):
    shield = component(1, is_shield=True, height_nm=shield_h, body_outline=points(box(-2, -2, 2, 2)))
    part = component(2, height_nm=part_h, body_outline=points(box(-1, -1, 1, 1)))
    for parts in ([shield, part], [part, shield]):
        b = board(components=parts)
        fact = check_dfm(b, canonical(b))
        assert fact.verdict == Verdict.FAILED
        (v,) = fact.violations
        assert (v.code, v.rule_id, v.severity) == (CV.CV_DFM, "body_collision", "fatal")
        assert v.component_ids == [1, 2]


def test_same_side_pad_hulls_collide_between_disjoint_pads():
    horizontal = component(1, [1, 2])
    vertical = component(2, [1, 2])
    for i, y in enumerate((-2, 2)):
        vertical.pads[i] = vertical.pads[i].model_copy(update={"center": ir.PointNm(x_nm=MM, y_nm=y * MM)})
    b = board(components=[horizontal, vertical])
    fact = check_dfm(b, canonical(b))
    assert fact.verdict == Verdict.FAILED
    (v,) = fact.violations
    assert (v.rule_id, v.component_ids) == ("body_collision", [1, 2])


@pytest.mark.parametrize("nets", [[], [1]])
def test_zero_or_one_pad_does_not_imply_a_body(nets):
    b = board(components=[component(1, nets), component(2, body_outline=points(box(-1, -1, 1, 1)))])
    assert check_dfm(b, canonical(b)).verdict == Verdict.VERIFIED


def test_tht_cross_side_hits_pad_hull_away_from_pad_centers():
    b = board(
        components=[component(1, [1, 2]), component(2, side="bottom", is_tht=True)],
        drills=[drill(1, x=1, y=0.4, kind="npth", component_id=2, net_id=0, plating_thickness_nm=0)],
    )
    fact = check_dfm(b, canonical(b))
    assert fact.tht_cross_side_collisions == 1
    (v,) = fact.violations
    assert (v.rule_id, v.component_ids) == ("tht_cross_side_collision", [2, 1])


def test_pd2_slot_credited_with_four_mm_clearance():
    metal = [(1, 1, box(-4, -1, -2, 1)), (1, 2, box(2, -1, 4, 1))]
    m = safety(metal, [box(-0.75, -4, 0.75, 4)], air=4)
    assert m.slot_grooves_effective == [1] and not m.slot_grooves_rejected_narrow
    assert m.measured_air_clearance_nm == 4 * MM
    assert m.measured_creepage_25d_nm == 8 * MM and m.passed


@pytest.mark.parametrize("pd,width", [(1, 250_000), (2, MM), (3, 1_500_000), (4, 2_500_000)])
def test_pd_groove_threshold_per_barrier(pd, width):
    domains = board().voltage_domains.domains
    domains[0] = domains[0].model_copy(update={"pollution_degree": 1})
    domains[1] = domains[1].model_copy(update={"pollution_degree": pd})
    for w in (width - 1, width):
        slot = box(-w / (2 * MM), -4, w / (2 * MM), 4)
        # Keep the one-nm boundary case on the integer lattice.
        slot = translate(slot, xoff=(w % 2) / (2 * MM))
        b = board(
            outline=dict(
                outer_ring=points(box(-10, -10, 10, 10)),
                milled_slots=[dict(slot_id=1, polygon=points(slot), width_nm=w)],
            ),
            voltage_domains=dict(domains=domains, galvanic_barriers=[barrier()]),
        )
        (m,) = check_insulation(b, canonical(b, GAP)).measurements
        assert m.slot_grooves_effective == ([1] if w == width else [])
        assert m.slot_grooves_rejected_narrow == ([] if w == width else [1])
        assert (m.measured_creepage_25d_nm > 3_200_000) == (w == width)


def test_unplated_drill_slot_and_duplicate_milling():
    slot = box(-0.75, -4, 0.75, 4)
    d = drill(
        9,
        kind="slot_npth",
        slot_outline=points(slot)[::-1],
        drill_diameter_nm=1_500_000,
        net_id=0,
        plating_thickness_nm=0,
        pad_diameter_nm=0,
    )
    reference = safety(GAP, [slot])
    drilled = safety(GAP, drills=[d])
    assert drilled.slot_grooves_effective == [9]
    assert drilled.measured_creepage_25d_nm == reference.measured_creepage_25d_nm > 3_200_000
    assert safety(GAP, [slot], drills=[d]) == reference


@pytest.mark.parametrize("count", [0, 1, 2])
def test_direct_b3_short_slot_outline(count):
    path = points(box(-0.5, -4, 0.5, 4))[:count]
    d = drill(9, kind="slot_npth", slot_outline=path, net_id=0, plating_thickness_nm=0)
    b = board(
        drills=[d],
        voltage_domains=dict(domains=board().voltage_domains.domains, galvanic_barriers=[barrier()]),
    )
    with pytest.raises(AssumptionViolation, match="slot 9") as error:
        check_insulation(b, canonical(b, GAP))
    assert error.value.hypothesis_id == HypothesisId.H08


def test_shared_slot_id_does_not_discard_larger_drill_outline():
    short = box(-0.5, -1, 0.5, 1)
    long = box(-0.5, -4, 0.5, 4)
    d = drill(1, kind="slot_npth", slot_outline=points(long), net_id=0, plating_thickness_nm=0)
    m = safety(GAP, [short], drills=[d])
    assert m.slot_grooves_effective == [1]
    assert m.measured_creepage_25d_nm == safety(GAP, [long]).measured_creepage_25d_nm


def test_conductive_body_bridges_air_and_creepage_like_a_shield():
    shape = points(box(-1, -1, 1, 1))
    control = safety(GAP, components=[component(3, body_outline=shape)], creep=3)
    assert control.passed and not control.floating_metal_bridged
    body = component(3, is_conductive_floating_body=True, body_outline=shape)
    m = safety(GAP, components=[body], creep=3)
    assert m == safety(GAP, components=[component(3, is_shield=True, body_outline=shape)], creep=3)
    assert m.floating_metal_bridged and not m.passed
    assert m.measured_air_clearance_nm == m.measured_creepage_25d_nm == 1_200_000


def exclusion(flags, layer=1, **changes):
    return ir.KeepoutRegion(
        keepout_id=1,
        name="test",
        kind="copper_keepout",
        layer_ids=[layer],
        polygon=points(box(-2, -2, 2, 2)),
        prohibited_primitives=flags,
        **changes,
    )


@pytest.mark.parametrize("kind", [None, "pour", "fill", "region"])
def test_pour_only_exclusion_on_same_net_merged_metal(kind):
    from geometry_compiler.compiler import compile_board_bytes

    copper = [
        dict(
            primitive_id=1,
            layer_id=1,
            net_id=1,
            kind="track",
            start=ORIGIN,
            end=ir.PointNm(x_nm=MM, y_nm=0),
            width_nm=200_000,
        )
    ]
    if kind:
        # The pour lies entirely inside a permitted pad and track.
        copper.append(
            dict(primitive_id=2, layer_id=1, net_id=1, kind=kind, polygon=points(box(0, 0, 0.2, 0.1)))
        )
    b = board(
        keepouts=[exclusion(["copperpour"])],
        components=[component(1, [1])],
        copper=copper,
        drills=[drill(1, x=1)],
    )
    fact = check_rf_keepouts(*compile_board_bytes(ir.dumps_canonical_board_ir(b)))
    assert fact.verdict == (Verdict.FAILED if kind else Verdict.VERIFIED)
    if kind:
        (v,) = fact.violations
        assert v.code == CV.CV_KEEPOUT and v.net_ids == [1] and v.rule_id == "keepout_intrusion"


def test_direct_b3_arc_without_midpoint():
    arc = ir.CopperPrimitive(
        primitive_id=1,
        layer_id=1,
        net_id=1,
        kind="arc",
        width_nm=200_000,
        start=ORIGIN,
        end=ir.PointNm(x_nm=MM, y_nm=0),
    )
    b = board(copper=[arc], keepouts=[exclusion(["tracks"])])
    with pytest.raises(CandidateViolation, match="midpoint") as error:
        check_rf_keepouts(b, canonical(b))
    assert error.value.violation_code == CV.CV_SCHEMA


@pytest.mark.parametrize("kind", ["track", "arc", "pad", "component_pad", "via", "footprint"])
def test_only_selected_kicad_flag_blocks_source(kind):
    b = board()
    if kind in ("track", "arc"):
        expected = "tracks"
        b.copper.append(
            ir.CopperPrimitive(
                primitive_id=1,
                layer_id=1,
                net_id=1,
                kind=kind,
                width_nm=200_000,
                start=ir.PointNm(x_nm=-3 * MM, y_nm=0),
                end=ir.PointNm(x_nm=3 * MM, y_nm=0),
                mid=ir.PointNm(x_nm=0, y_nm=MM) if kind == "arc" else None,
            )
        )
    elif kind == "pad":
        expected = "pads"
        b.copper.append(
            ir.CopperPrimitive(
                primitive_id=1,
                layer_id=1,
                net_id=1,
                kind="pad",
                polygon=points(box(-1, -1, 1, 1)),
            )
        )
    elif kind == "component_pad":
        expected = "pads"
        b.components.append(component(1, [1]))
    elif kind == "via":
        expected = "vias"
        b.drills.append(drill(7))
    else:
        expected = "footprints"
        b.components.append(component(1, body_outline=points(box(-1, -1, 1, 1))))
    for flag in ("tracks", "pads", "vias", "footprints", "copperpour"):
        b.keepouts[:] = [exclusion([flag])]
        result = check_rf_keepouts(b, canonical(b, [(1, 1, box(-1, -1, 1, 1))]))
        assert result.verdict == (Verdict.FAILED if flag == expected else Verdict.VERIFIED)
        if flag == expected:
            (v,) = result.violations
            assert v.drill_ids == ([7] if kind == "via" else [])
            if kind == "footprint":
                assert v.component_ids == [1]


@pytest.mark.parametrize("layer,blocked", [(1, False), (5, True), (4, True), (3, True)])
def test_keepout_via_span_and_bottom_body_use_physical_stack(layer, blocked):
    b = board(
        keepouts=[exclusion(["vias", "footprints"], layer)],
        stackup=FOUR,
        drills=[drill(1, start_layer_id=5, end_layer_id=3)],
        components=[component(1, side="bottom", body_outline=points(box(-1, -1, 1, 1)))],
    )
    result = check_rf_keepouts(b, canonical(b))
    assert result.verdict == (Verdict.FAILED if blocked else Verdict.VERIFIED)
    assert len(result.violations) == int(blocked) + int(layer == 3)


@pytest.mark.parametrize("net,ok", [(1, True), (2, False)])
def test_sourced_reference_overrides_ground_flag_for_patch(net, ok):
    zone = exclusion([], owner_component_id=1, requires_ground_plane=True, reference_net_ids=[1])
    b = board(keepouts=[zone], components=[component(1, is_ceramic_patch_antenna=True)])
    fact = check_rf_keepouts(b, canonical(b, [(1, net, box(-2, -2, 2, 2))]))
    assert fact.checked_keepouts == 1
    assert fact.verdict == (Verdict.VERIFIED if ok else Verdict.FAILED)
    assert any(v.rule_id == "missing_ground_plane" for v in fact.violations) == (not ok)


@pytest.mark.parametrize("side,under", [("top", 3), ("bottom", 1)])
def test_ceramic_patch_without_zone_requires_underlying_plane(side, under):
    area = box(-1, -1, 1, 1)
    patch = component(1, side=side, is_ceramic_patch_antenna=True, body_outline=points(area))
    b = board(components=[patch])
    for metal, ok in [
        ([], False),
        ([(4 - under, 2, area)], False),
        ([(under, 1, area)], False),
        ([(under, 2, box(-1, -1, 0, 1))], False),
        ([(under, 2, area)], True),
    ]:
        fact = check_rf_keepouts(b, canonical(b, metal))
        assert fact.checked_keepouts == 1
        assert fact.verdict == (Verdict.VERIFIED if ok else Verdict.FAILED)
        if not ok:
            (v,) = fact.violations
            assert (v.code, v.rule_id, v.component_ids) == (CV.CV_KEEPOUT, "missing_ground_plane", [1])


def test_two_barriers_use_independent_degrees_in_either_order():
    b = board(
        outline=dict(
            outer_ring=points(box(-10, -10, 10, 10)),
            milled_slots=[dict(slot_id=1, polygon=points(box(-0.75, -4, 0.75, 4)), width_nm=1_500_000)],
        )
    )
    b.nets.append(ir.NetSpec(net_id=3, name="N3"))
    mapping = b.voltage_domains
    mapping.domains.append(
        mapping.domains[0].model_copy(update=dict(domain_id=3, name="D3", net_ids=[3], pollution_degree=4))
    )
    high = barrier(2).model_copy(update={"domain_a_id": 3})
    metal = [*GAP, (1, 3, box(-4, 2, -1.6, 2.5))]
    for order in ([barrier(), high], [high, barrier()]):
        mapping.galvanic_barriers[:] = order
        measurements = check_insulation(b, canonical(b, metal)).measurements
        by_id = {m.barrier_id: m for m in measurements}
        assert by_id[1].slot_grooves_effective == [1]
        assert by_id[2].slot_grooves_rejected_narrow == [1]


@pytest.mark.parametrize("reverse", [False, True])
def test_dense_contacts_match_exhaustive_floating_paths(reverse):
    """Independent enumeration, including two floating islands and a zero-cost leg."""
    from itertools import pairwise, permutations
    from buildability.insulation_25d import _routes

    solid = box(-10 * MM, -10 * MM, 10 * MM, 10 * MM)
    banks = [
        [box(x * MM, k * 50000, (x + width) * MM, k * 50000 + 20000) for k in range(24)]
        for x, width in [(-6, 1), (5, 1), (-4, 3), (-1, 4)]
    ]
    contacts = [(i, 0, part) for i, parts in enumerate(banks) for part in parts]
    # Opposite-face decoys cannot improve a path shorter than the board thickness.
    contacts += [(0, 5 * MM, box(0, 0, 10, 10)), (1, 5 * MM, box(7 * MM, 0, 8 * MM, MM))]
    if reverse:
        contacts.reverse()

    def gap(i, j):
        return min(a.distance(b) for a in banks[i] for b in banks[j])

    expected = min(
        sum(gap(i, j) for i, j in pairwise((0, *via, 1)))
        for n in range(3)
        for via in permutations([2, 3], n)
    )
    assert expected == 3 * MM
    assert _routes(solid, solid, contacts, 5 * MM, 4) == (expected, expected, True)


def test_dense_wrap_streams_rays_and_never_allocates_pair_table(monkeypatch):
    import numpy as np
    import shapely as sh
    from buildability.insulation_25d import _BATCH, _routes

    solid = box(-10 * MM, -10 * MM, 10 * MM, 10 * MM)
    # More segments on a single pad than fit in a batch. The right lip is 1 mm away.
    pad = Polygon([(9 * MM, y) for y in range(-3000, 3001)] + [(8 * MM, 3000), (8 * MM, -3000)])
    shortest, full = sh.shortest_line, np.full
    sizes = []

    def bounded(a, b, **kwargs):
        sizes.append(np.broadcast(a, b).size)
        assert sizes[-1] <= _BATCH
        return shortest(a, b, **kwargs)

    def no_square(shape, *args, **kwargs):
        assert not (isinstance(shape, tuple) and len(shape) == 2 and shape[0] == shape[1] > 1)
        return full(shape, *args, **kwargs)

    monkeypatch.setattr(sh, "shortest_line", bounded)
    monkeypatch.setattr(np, "full", no_square)
    monkeypatch.setattr(np, "triu_indices", lambda *_: pytest.fail("dense triangle"))
    contacts = [(0, 0, pad), (1, 1530000, box(8 * MM, -100, 9 * MM, 100))]
    assert _routes(solid, solid, contacts, 1530000, 2) == (3530000, 3530000, False)
    assert sum(sizes) > _BATCH


def test_nested_contacts_keep_point_and_interior_overlap():
    from shapely import GeometryCollection, MultiLineString
    from buildability.insulation_25d import _routes

    solid = box(0, 0, 10 * MM, 10 * MM)
    left = GeometryCollection([
        MultiLineString([[(0, 0), (0, MM)], [(0, 2 * MM), (0, 3 * MM)]]),
        GeometryCollection([Point(0, 6 * MM)]),
    ])
    right = box(MM, 6 * MM, 2 * MM, 7 * MM)
    assert _routes(solid, solid, [(0, 0, left), (1, 0, right)], MM, 2) == (MM, MM, False)
    # Distance between nested areas is zero despite their disjoint boundaries.
    inner = right.buffer(-100)
    assert _routes(solid, solid, [(0, 0, inner), (1, 0, right)], MM, 2) == (0, 0, False)


def test_dense_blocked_nearest_uses_other_visible_contacts():
    from buildability.insulation_25d import _routes

    solid = box(-10 * MM, -10 * MM, 10 * MM, 10 * MM) - box(-MM, -4 * MM, MM, 4 * MM)
    a = box(-2 * MM, -MM, -1500000, MM)
    b = box(1500000, -MM, 2 * MM, MM)
    far = Point(-8 * MM, 0).buffer(500000, quad_segs=1100)
    c, d = box(-3 * MM, 6 * MM, -2 * MM, 7 * MM), box(2 * MM, 6 * MM, 3 * MM, 7 * MM)
    contacts = [(0, 0, a), (0, 0, c), (1, 0, b), (1, 0, d), (0, 0, far)]
    assert _routes(solid, solid, contacts, 1530000, 2) == (a.distance(b), c.distance(d), False)


def test_invalid_insulation_copper_rejected_before_nearest_query():
    b = board()
    b.voltage_domains.galvanic_barriers.append(barrier())
    bow = Polygon([(0, 0), (3, 2), (0, 2), (2, 0)])
    with pytest.raises(AssumptionViolation, match="Invalid copper"):
        check_insulation(b, canonical(b, [(1, 1, bow), GAP[1]]))


@pytest.mark.parametrize("reverse", [False, True])
def test_plated_chain_preserves_both_zero_cost_crossings(reverse):
    slots = [box(-2, -3, -1, 3), box(1, -3, 2, 3)]
    if reverse:
        slots.reverse()
    # Two 0.25 mm access gaps plus the 2 mm strip between plated walls.
    left, right = box(-3, -1, -2.25, 1), box(2.25, -1, 3, 1)
    buried = safety([(4, 1, left), (5, 2, right)], slots, plated=True, stackup=FOUR)
    assert buried.measured_dti_nm == 2500000
    exposed = safety([(1, 1, left), (3, 2, right)], slots, plated=True)
    assert exposed.floating_metal_bridged
    assert exposed.measured_air_clearance_nm == exposed.measured_creepage_25d_nm == 2500000


def test_wall_attach_stops_when_only_disconnected_island_remains():
    from unittest.mock import patch

    import numpy as np
    from shapely import MultiPolygon
    from buildability.insulation_25d import _mesh, _Wall

    solid = MultiPolygon([box(0, 0, MM, MM), box(2 * MM, 0, 3 * MM, MM)])
    pad = box(100, 100, 200, 200)
    mesh = _mesh(solid, [(0, 0, pad)], MM)
    graph = _Wall(mesh, solid, solid.buffer(-1), MM, air=False)
    with patch.object(graph, "legs", wraps=graph.legs) as legs:
        dist, _, _ = graph.attach(mesh[5][0][1])

    reachable = graph.loops[:graph.n] == 0
    assert reachable[0] and not reachable.all()
    np.testing.assert_array_equal(np.isfinite(dist), reachable)
    # One contact batch, then one relaxation per reachable node on this small mesh.
    assert legs.call_count == 1 + reachable.sum()


def test_invalid_floating_body_outline_rejected_before_grouping():
    bow = Polygon([(0, 0), (3, 2), (0, 2), (2, 0)])
    b = board(components=[component(1, is_shield=True, body_outline=points(bow))])
    b.voltage_domains.galvanic_barriers.append(barrier())
    with pytest.raises(AssumptionViolation, match="Invalid floating body outline"):
        check_insulation(b, canonical(b, GAP))
