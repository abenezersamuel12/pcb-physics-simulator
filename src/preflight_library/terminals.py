"""Bind named board pins to logical terminals for a simulation contract."""

from collections import defaultdict

import schemas.board_ir as ir
from schemas.errors import AssumptionViolation, HypothesisId


class Terminals:
    """Resolve reference.pin names, reusing each terminal for a given role."""

    def __init__(self, board: ir.BoardIR) -> None:
        self.contract = ir.SchematicAndTerminalContract()
        self.pins = defaultdict(set)
        for c in board.components:
            for p in c.pads:
                self.pins[f"{c.refdes}.{p.pin_number}"].add(
                    (c.component_id, p.logical_pin_group_id, p.net_id)
                )

    def bind(self, name: str, role: str) -> ir.TerminalGroupSpec:
        matches = self.pins[name]
        if len(matches) != 1:
            raise AssumptionViolation(HypothesisId.H01, f"Missing or ambiguous terminal {name}")
        cid, group, net = next(iter(matches))
        link = ir.NetPinLink(net_id=net, component_id=cid, logical_pin_group_id=group)
        if link not in self.contract.expected_net_pins:
            self.contract.expected_net_pins.append(link)
        for t in self.contract.terminals:
            if t.name == name and t.role == role:
                return t
        terminal = ir.TerminalGroupSpec(
            terminal_group_id=len(self.contract.terminals) + 1, name=name, role=role, **link.model_dump()
        )
        self.contract.terminals.append(terminal)
        return terminal
