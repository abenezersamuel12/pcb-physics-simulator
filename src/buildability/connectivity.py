"""Compare the schematic against 3D islands. Fixed ports never participate in permutations."""

from collections import defaultdict
from itertools import combinations

from scipy.cluster.hierarchy import DisjointSet
from scipy.optimize import linear_sum_assignment

from schemas.board_ir import BoardIR, NcPinSpec
from schemas.build_facts import ConnectivityFact, RailConnectivityStatus, ViolationRecord
from schemas.canonical_board import CanonicalBoard, NetShortPair
from schemas.errors import AssumptionViolation, HypothesisId, CandidateViolationCode as CV, Verdict


def _key(pin):
    return pin.component_id, pin.logical_pin_group_id


def _assign(rows, columns, options, weight, support):
    """Prefer complete matches, then co-located links, then unchanged identities."""
    if not rows:
        return []
    if len(rows) == len(columns) == 1:
        return options[rows[0], columns[0]]

    def score(matches):
        return len(matches) * weight**3 + sum(weight * support[i, root] - moved for i, root, moved in matches)

    matrix = [[score(options[r, c]) for c in columns] for r in rows]
    ri, ci = linear_sum_assignment(matrix, maximize=True)
    return [m for i, j in zip(ri, ci) for m in options[rows[i], columns[j]]]


def _equivalences(groups, fixed):
    """Close overlapping declarations transitively before assigning physical columns."""
    sets = DisjointSet()
    for group in groups:
        movable = sorted(set(group) - fixed)
        for member in movable:
            sets.add(member)
            sets.merge(movable[0], member)
    result = {}
    for subset in sets.subsets():
        bank = tuple(sorted(subset))
        for member in bank:
            result[member] = bank
    return result


def _match(contract, pads, islands):
    links = contract.expected_net_pins
    weight = len(links) + 1
    by_component = defaultdict(list)
    for i, link in enumerate(links):
        by_component[link.component_id].append(i)
    fixed = {_key(t) for t in contract.terminals}
    anchored = {cid for cid, _ in fixed}
    pin_groups = defaultdict(list)
    for cls in contract.pin_equivalence_classes:
        pin_groups[cls.component_id].append(cls.logical_pin_group_ids)
    classes = {
        cid: _equivalences(groups, {p for c, p in fixed if c == cid}) for cid, groups in pin_groups.items()
    }

    banks = _equivalences((g.component_ids for g in contract.instance_equivalence_groups), anchored)
    # Count per-component capacity-bounded links that can actually share each physical island.
    bank_demands = defaultdict(lambda: defaultdict(set))
    bank_supplies = defaultdict(lambda: defaultdict(set))
    bank_all_links = defaultdict(set)
    for i, link in enumerate(links):
        cid, pin = _key(link)
        bank = banks.get(cid, (cid,))
        cls = classes.get(cid, {}).get(pin, (pin,))
        for dst in bank:
            for group in cls:
                ids = {islands.get(pad.pad_id) for pad in pads.get((dst, group), ())}
                if len(ids) == 1 and None not in ids:
                    island = ids.pop()
                    if link.net_id in island.nets:
                        key = (link.net_id, island.id, bank, cls)
                        bank_all_links[key].add(i)
                        bank_demands[key][cid].add(i)
                        bank_supplies[key][dst].add(group)
    capacity = defaultdict(int)
    by_net = defaultdict(set)
    for key in bank_all_links:
        nid, root, _, _ = key
        demands = sorted((len(v) for v in bank_demands[key].values()), reverse=True)
        supplies = sorted((len(v) for v in bank_supplies[key].values()), reverse=True)
        capacity[nid, root] += sum(min(d, s) for d, s in zip(demands, supplies))
        by_net[nid].add(root)
    preferred = {
        nid: max(roots, key=lambda r: (capacity[nid, r], -r)) for nid, roots in by_net.items()
    }
    support = defaultdict(int)
    for (nid, root, _, _), ids in bank_all_links.items():
        bonus = 1 if preferred.get(nid) == root else 0
        for i in ids:
            support[i, root] = capacity[nid, root] + bonus

    def match_instance(src, dst):
        groups = defaultdict(list)
        for i in by_component[src]:
            pin = links[i].logical_pin_group_id
            groups[classes.get(src, {}).get(pin, (pin,))].append(i)
        result = []
        for pins, indices in groups.items():
            options = {}
            for i in indices:
                for pin in pins:
                    key = dst, pin
                    ids = {islands.get(p.pad_id) for p in pads.get(key, ())}
                    options[i, pin] = []
                    if len(ids) == 1 and None not in ids:
                        island = ids.pop()
                        if links[i].net_id in island.nets:
                            options[i, pin] = [(i, island.id, key != _key(links[i]))]
            result.extend(_assign(indices, pins, options, weight, support))
        return result

    matches = {}
    for bank in sorted({banks.get(cid, (cid,)) for cid in by_component}):
        rows = [cid for cid in bank if cid in by_component]
        choices = {(a, b): match_instance(a, b) for a in rows for b in bank}
        for i, island, moved in _assign(rows, bank, choices, weight, support):
            matches[i] = island, moved
    return matches


def _rail_status(rail, terminals, resolved, pads, islands, short_pairs):
    supply, ret = rail.supply_net_id, rail.return_net_id
    single_net = supply == ret
    short = not single_net and tuple(sorted((supply, ret))) in short_pairs

    def resolve(tid, net):
        term = terminals.get(tid)
        actual = resolved.get(tid, ())
        if term is None or term.net_id != net or not actual or short:
            return None
        expected = {p.pad_id for p in pads.get(_key(term), ())}
        if expected != {r.pad_id for r in actual}:
            return None
        ids = set()
        for r in actual:
            island = islands.get(r.pad_id)
            if (
                island is None
                or _key(r) != _key(term)
                or r.net_id != net
                or r.topology_component_id not in (None, island.id)
                or island.nets - {0} != {net}
            ):
                return None
            ids.add(island.id)
        return ids.pop() if len(ids) == 1 else None

    def side(main, sense, net):
        found = {tid: resolve(tid, net) for tid in main + sense}
        anchor = next((found[t] for t in main if found[t] is not None), None)
        bad = {t for t, v in found.items() if v is None or v != anchor}
        return bad, sorted(set(found.values()) - {None})

    pos = [s.pos_terminal_group_id for s in rail.sense_pairs]
    neg = [s.neg_terminal_group_id for s in rail.sense_pairs]
    power = rail.source_terminals + rail.load_terminals
    if single_net:
        # Two-terminal single-net Kelvin measurement: all ports must share one island.
        bad_all, all_ids = side(power + rail.return_terminals, pos + neg, supply)
        bad_p, p_ids = bad_all, all_ids
        bad_r, r_ids = bad_all, all_ids
    else:
        bad_p, p_ids = side(power, pos, supply)
        bad_r, r_ids = side(rail.return_terminals, neg, ret)
    # A short to a third net invalidates the rail even when every port is reachable.
    unsafe = any(supply in pair or ret in pair for pair in short_pairs)
    status = RailConnectivityStatus(
        rail_id=rail.rail_id,
        supply_net_id=supply,
        return_net_id=ret,
        source_to_load_connected=bad_p.isdisjoint(power),
        return_connected=bad_r.isdisjoint(rail.return_terminals),
        sense_terminals_connected=bad_p.isdisjoint(pos) and bad_r.isdisjoint(neg),
        disconnected_terminal_group_ids=sorted(bad_p | bad_r),
        supply_component_ids=p_ids,
        return_component_ids=r_ids,
        verdict=Verdict.FAILED if unsafe or bad_p or bad_r else Verdict.VERIFIED,
    )
    open_nets = [supply] if (single_net and bad_p) else [net for net, bad in ((supply, bad_p), (ret, bad_r)) if bad]
    return status, open_nets


class _Island:
    def __init__(self, component):
        self.id = component.topology_component_id
        self.nets = set(component.net_ids_present)
        self.pads = set(component.pad_ids)
        self.drills = set(component.drill_ids)


def _audit_pad_nets(board, islands, opens, violations):
    """Without schematic links, count physical pads, with no pin permutations."""
    groups = defaultdict(list)
    for component in board.components:
        for pad in component.pads:
            if pad.net_id:
                groups[pad.net_id].append(pad)
    total = connected = 0
    for net, group in sorted(groups.items()):
        total += len(group)
        roots = {islands.get(p.pad_id) for p in group}
        if len(roots) == 1 and None not in roots and net in next(iter(roots)).nets:
            connected += len(group)
            continue
        opens.add(net)
        violations.append(
            ViolationRecord(
                code=CV.CV_OPEN,
                severity="fatal",
                rule_id="pad_net_open",
                message=f"Missing or split physical pads on net {net}",
                component_ids=sorted({p.component_id for p in group}),
                net_ids=[net],
            )
        )
    violations.append(
        ViolationRecord(
            code=CV.CV_SCHEMA,
            severity="advisory",
            rule_id="pad_net_audit_without_expected_net_pins" if groups else "pad_net_audit",
            message=(
                f"No schematic expected_net_pins or DC rails. Audited {total} pads on {len(groups)} nets."
                if groups
                else "No schematic expected_net_pins, DC rails or nonzero pad nets to audit."
            ),
        )
    )
    return total, connected


def check_connectivity(board: BoardIR, canonical: CanonicalBoard) -> ConnectivityFact:
    contract = board.contract
    topology = canonical.topology
    witness = topology.cw_h1_witness
    if not witness.independent_graph_matches:
        raise AssumptionViolation(HypothesisId.H05, "Independent topology witness disagrees with graph")
    violations = []
    shorts = []
    short_pairs = set()

    def add_short(a, b, layer, drill=None):
        a, b = sorted((a, b))
        short_pairs.add((a, b))
        shorts.append(NetShortPair(net_a_id=a, net_b_id=b, layer_id=layer))
        violations.append(
            ViolationRecord(
                code=CV.CV_SHORT,
                severity="fatal",
                rule_id="pre_drill_pth_short" if drill else "cross_net_short",
                message=f"Contact between nets {a} and {b}",
                net_ids=[a, b],
                layer_id=layer,
                drill_ids=[drill] if drill else [],
            )
        )

    seen = set()
    for pair in topology.cross_net_shorts + witness.cross_net_short_pairs:
        key = (*sorted((pair.net_a_id, pair.net_b_id)), pair.layer_id)
        if key not in seen:
            add_short(*key)
            seen.add(key)
    for w in canonical.exact_fab_view.pre_drill_pth_shorts:
        add_short(w.drill_net_id, w.contacted_net_id, w.layer_id, w.drill_id)

    pads = defaultdict(list)
    for comp in board.components:
        for p in comp.pads:
            pads[_key(p)].append(p)
    islands = {}
    for component in topology.components:
        island = _Island(component)
        for pid in island.pads:
            # Ambiguous membership is not a resolution.
            islands[pid] = island if pid not in islands else None
        for a, b in combinations(sorted(island.nets - {0}), 2):
            if (a, b) not in short_pairs:
                add_short(a, b, None)

    links = contract.expected_net_pins
    matches = _match(contract, pads, islands)
    per_net = defaultdict(set)
    for i, (cid, _) in matches.items():
        per_net[links[i].net_id].add(cid)
    opens = set()
    connected = moved = 0
    for i, link in enumerate(links):
        if i in matches and len(per_net[link.net_id]) == 1:
            connected += 1
            moved += int(matches[i][1])
        else:
            opens.add(link.net_id)
            violations.append(
                ViolationRecord(
                    code=CV.CV_OPEN,
                    severity="fatal",
                    rule_id="net_pin_open",
                    message=f"Missing or split pin {_key(link)} on net {link.net_id}",
                    component_ids=[link.component_id],
                    net_ids=[link.net_id],
                )
            )

    wired = []
    pad_drills = defaultdict(set)
    for d in board.drills:
        if d.pad_id is not None:
            pad_drills[d.pad_id].add(d.drill_id)
    nc_keys = {_key(nc) for nc in contract.nc_pins}
    nc_keys.update(key for key, group in pads.items() if any(p.is_nc for p in group))
    for key in sorted(nc_keys):
        nc = NcPinSpec(component_id=key[0], logical_pin_group_id=key[1])
        group = pads.get(key, ())
        group_ids = {p.pad_id for p in group}
        group_drills = {p.drill_id for p in group if p.drill_id is not None}
        for p in group:
            group_drills.update(pad_drills[p.pad_id])
        for pad in group:
            island = islands.get(pad.pad_id)
            ambiguous = pad.pad_id in islands and island is None
            if (
                pad.net_id
                or ambiguous
                or (
                    island
                    and (island.nets - {0} or island.pads - group_ids or bool(island.drills - group_drills))
                )
            ):
                wired.append(nc)
                violations.append(
                    ViolationRecord(
                        code=CV.CV_DFM,
                        severity="fatal",
                        rule_id="wired_nc_pin",
                        message=f"NC pin {_key(nc)} is wired",
                        component_ids=[nc.component_id],
                    )
                )
                break

    terminals = {t.terminal_group_id: t for t in contract.terminals}
    resolved = defaultdict(list)
    for r in topology.resolved_terminals:
        resolved[r.terminal_group_id].append(r)
    statuses = []
    for rail in contract.dc_rails:
        status, failed = _rail_status(rail, terminals, resolved, pads, islands, short_pairs)
        statuses.append(status)
        if failed:
            opens.update(failed)
            violations.append(
                ViolationRecord(
                    code=CV.CV_OPEN,
                    severity="fatal",
                    rule_id="terminal_reachability_open",
                    net_ids=failed,
                    message=f"{rail.rail_id} disconnected groups {status.disconnected_terminal_group_ids}",
                )
            )
    total = len(links)
    verdict = Verdict.VERIFIED
    if not links and not contract.dc_rails and (board.components or board.copper or board.drills):
        total, connected = _audit_pad_nets(board, islands, opens, violations)
        # Physical continuity alone cannot establish schematic intent.
        verdict = Verdict.INCONCLUSIVE
    if any(v.severity == "fatal" for v in violations):
        verdict = Verdict.FAILED
    return ConnectivityFact(
        total_expected_links=total,
        connected_links=connected,
        symmetry_matches_applied=moved,
        open_nets=sorted(opens),
        shorted_net_pairs=shorts,
        wired_nc_pins=wired,
        rail_statuses=statuses,
        violations=violations,
        verdict=verdict,
    )
