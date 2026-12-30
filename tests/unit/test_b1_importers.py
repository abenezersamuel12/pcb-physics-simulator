"""Offline regression checks on the original CAD, fab artwork and bench data."""

import ast
import csv
import json
import subprocess
from collections import Counter
from hashlib import sha256
from io import BytesIO
from math import cos, dist, radians, sin
from pathlib import Path
from zipfile import ZipFile

import gerbonara as gn
import pytest
from gerbonara import graphic_primitives as gp
from gerbonara.aperture_macros.primitive import VectorLine
from shapely import LineString, Point, Polygon, box

import schemas.board_ir as ir
from common_primitives.outline import arc_points
from preflight_library.easyeda_importer import (
    _arc,
    _layers,
    export_board_ir_to_easyeda,
    import_easyeda_to_board_ir,
    import_easyeda_project_to_board_irs,
)
from preflight_library.kicad_gerber_importer import (
    _alignment,
    _compose,
    _role,
    _shape,
    import_gerber_dir_to_board_ir,
    import_kicad_pcb_to_board_ir,
)
from preflight_library.preflight_audit import (
    MM,
    audit,
    build_domains,
    certify,
    circular,
    fail,
    outline,
    point,
    sample_arc,
    stack,
    xy,
)
from preflight_library.terminals import Terminals
from schemas.errors import AssumptionViolation, CandidateViolation, HypothesisId

DATA = (
    Path(
        subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True
        ).strip()
    ).parent
    / "pcb-data"
)
BOARDS = DATA / "boards/milestone1"
PILOT = DATA / "hardware_benchmarks/atx_padne/pilot"
SPEC = DATA / "redteam_fixtures/ex_10601_l2_50_spec.json"
ART = BOARDS / "l2_50_152en.zip"
RF = DATA / "hardware_benchmarks/rf_si_corpora"
RING = RF / "hwu-ring/Resonator_Design/Ring_Resonator_with_solder_mask.kicad_pcb"
IFA = RF / "kicad2ant/examples/ti_ifa/ifa.kicad_pcb"
PROJECTS = DATA / "boards/corpus_152_en/Projects"
CASES = {"L1-20": 4, "L3-52": 6, "L3-56": 4, "L3-66": 6, "L3-94": 2}


def build_l2_50_contract(board: ir.BoardIR) -> ir.BoardIR:
    ports = Terminals(board)
    nets = {n.name: n.net_id for n in board.nets}
    for rail, mv, pins in [
        ("VCC5V", 5000, ("H3.7", "U1.1", "H3.8", "U1.3")),
        ("VCC_12_4", 12000, ("H1.1", "U29.7", "H1.2", "U29.6")),
    ]:
        source, load, r1, r2 = [
            ports.bind(n, r) for n, r in zip(pins, ("source", "load", "return", "return"))
        ]
        if not (source.net_id == load.net_id == nets[rail] and r1.net_id == r2.net_id != source.net_id):
            fail(f"Incorrect terminal net for {rail}")
        ports.contract.dc_rails.append(
            ir.DcRailContract(
                rail_id=rail,
                supply_net_id=source.net_id,
                return_net_id=r1.net_id,
                source_terminals=[source.terminal_group_id],
                load_terminals=[load.terminal_group_id],
                return_terminals=[r1.terminal_group_id, r2.terminal_group_id],
                load_current_ua=1000000,
                source_voltage_mv=mv,
            )
        )
    return board.model_copy(update={"contract": ports.contract})


# Positive probe designators per selector. Calibration and comparison mappings
# follow the pilot protocol. Via rows follow the layout and chains the J4 nets.
_PORTS = {
    2: [61],
    3: [63],
    4: [65],
    5: [67],
    6: [34, 36],
    7: [30, 32],
    8: [26, 28],
    9: [22, 24],
    10: [18, 20],
    11: [14, 16],
    12: [10, 12],
    13: [4, 3, 8, 6],
    14: [38, 41, 40, 42],
    16: [44, 45],
    17: [47, 59],
    18: [48, 58],
    19: [51],
    20: [50, 57],
    21: [54, 56],
}


def parse_padne_readings(readings_path: str | Path) -> dict[str, list[dict[str, object]]]:
    """Read only literal Measurement arguments. Never execute the replay file."""
    tree = ast.parse(Path(readings_path).read_text(encoding="utf8"))
    sets = next(
        n.value
        for n in tree.body
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "TEST_SETS"
    )
    ports = {f"TP{tp}": port for port, probes in _PORTS.items() for tp in probes}
    result = {}
    for key, ts in zip(sets.keys, sets.values):
        fab = ast.literal_eval(key).removeprefix("test_set_1_")
        rows = []
        for field in ts.keywords:
            if field.arg not in ("cal_traces", "measurements"):
                continue
            for row in field.value.elts:
                call = row.args[0] if field.arg == "cal_traces" else row
                if not isinstance(call, ast.Call) or getattr(call.func, "id", None) != "M":
                    fail("Malformed measurement")
                pos, neg = map(ast.literal_eval, call.args[:2])
                kw = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
                rows.append(
                    dict(
                        port=ports[pos],
                        tp_pos=pos,
                        tp_neg=neg,
                        measured_v=kw["measured_v"],
                        via_cal=kw.get("via_cal", False),
                        is_resistor_chain=ports[pos] >= 17,
                    )
                )
        if Counter(r["tp_pos"] for r in rows) != Counter(ports.keys()):
            fail(f"Incomplete or duplicate readings for {fab}")
        result[fab] = rows
    if set(result) != {"aisler", "eurocircuits"}:
        fail("Missing or unexpected fabricator")
    return result


def build_atx_padne_board_ir(
    padne_dir: str | Path,
    *,
    fabricator: str = "aisler",
    port: int | None = None,
    include_all_ports: bool = False,
    include_resistor_chains: bool = False,
) -> ir.BoardIR:
    base = Path(padne_dir)
    if (base / "pilot").is_dir():
        base = base / "pilot"
    protocol = json.loads((base / "protocol/padne-v1.json").read_text())
    data = parse_padne_readings(base / "replay/readings.txt")
    if fabricator not in data:
        raise ValueError(f"Unknown fabricator {fabricator}")
    if port is not None and include_all_ports:
        raise ValueError("Choose one port or all ports")
    available = [p for p in _PORTS if include_resistor_chains or p < 17]
    selected = available if include_all_ports else [protocol["native_port"] if port is None else port]
    if port in _PORTS and port not in available:
        raise ValueError("Resistor ports require include_resistor_chains=True")
    if any(p not in _PORTS for p in selected):
        raise ValueError(f"Unmeasured port {port}")
    board = import_kicad_pcb_to_board_ir(
        base / "design/test_set_1/test_set_1.kicad_pcb",
        board_id=f"atx_padne_{fabricator}",
        explicit_voltage_mv={"GND": 0},
    )
    ports = Terminals(board)
    for p in selected:
        src = ports.bind(f"J4.{p}", "source")
        # Current-driven two-terminal measurement: J1.2 is both sink and return.
        sink = ports.bind("J1.2", "load")
        ret = ports.bind("J1.2", "return")
        if p < 17 and src.net_id != ret.net_id:
            fail(f"J4.{p} and J1.2 must share the return net")
        pairs = []
        for row in data[fabricator]:
            if row["port"] != p:
                continue
            pos, neg = row["tp_pos"], row["tp_neg"]
            pairs.append(
                ir.SensePairSpec(
                    label=f"{pos}-{neg}",
                    pos_terminal_group_id=ports.bind(f"{pos}.1", "sense_pos").terminal_group_id,
                    neg_terminal_group_id=ports.bind(f"{neg}.1", "sense_neg").terminal_group_id,
                )
            )
        ports.contract.dc_rails.append(
            ir.DcRailContract(
                rail_id=f"J4.{p}",
                supply_net_id=src.net_id,
                return_net_id=ret.net_id,
                source_terminals=[src.terminal_group_id],
                load_terminals=[sink.terminal_group_id],
                return_terminals=[ret.terminal_group_id],
                sense_pairs=pairs,
                load_current_ua=round(protocol["current_A"] * 1e6),
                source_voltage_mv=0,
            )
        )
    if any(p >= 17 for p in selected):
        audit(
            board.preflight_audit,
            "RESISTOR_CHAINS",
            "J4.17 through J4.21 require external resistor models for physical interpretation",
        )
    return certify(board.model_copy(update={"contract": ports.contract}))


def project(name):
    (path,) = PROJECTS.glob(name + "-*.zip")
    return path


def fix_count(board: ir.BoardIR) -> int:
    return sum(e.category == "out_of_magnitude_fixed" for e in board.preflight_audit)


def check(board: ir.BoardIR):
    assert isinstance(board, ir.BoardIR)
    raw = ir.dumps_canonical_board_ir(board)
    decoded, digest = ir.loads_strict_board_ir(raw, require_canonical_bytes=True)
    assert decoded == board
    assert digest == sha256(raw).hexdigest()
    assert sorted(n for d in board.voltage_domains.domains for n in d.net_ids) == sorted(
        n.net_id for n in board.nets
    )
    print(
        board.board_id,
        digest,
        len(raw),
        len(board.nets),
        len(board.components),
        sum(len(c.pads) for c in board.components),
        Counter(d.kind for d in board.drills),
        Counter(o.kind for o in board.copper),
        Counter(e.code for e in board.preflight_audit),
    )


@pytest.fixture(scope="module")
def l2():
    board = import_easyeda_to_board_ir(BOARDS / "l2_50.epro2")
    check(board)
    return board


def test_no_benchmark_dependencies_in_production():
    root = Path(__file__).resolve().parents[2] / "src/preflight_library"
    forbidden = (
        "+12V",
        "+5V",
        "+3V3",
        "GND",
        "VCC5V",
        "VCC_12_4",
        "Main_Board_4",
        "orig_faithful",
        "build_l2_50",
        "atx_padne",
        "parse_padne",
        "_PORTS",
    )
    for source in root.rglob("*.py"):
        text = source.read_text()
        assert not [name for name in forbidden if name in text], source


def test_l2_unrated_by_default(l2):
    assert {"VCC5V", "VCC_12_4", "GND"} <= {net.name for net in l2.nets}
    assert l2.voltage_domains.voltage_regime == "UNSPECIFIED"
    (domain,) = l2.voltage_domains.domains
    assert domain.name == "UNRATED"
    assert domain.min_voltage_mv == domain.max_voltage_mv == domain.nominal_voltage_mv == 0
    assert domain.net_ids == [net.net_id for net in l2.nets]
    assert all(not net.is_ground and not net.is_power for net in l2.nets)
    (entry,) = [e for e in l2.preflight_audit if e.code == "UNRATED"]
    assert entry.affected_ids == domain.net_ids
    assert "explicit voltage declarations" in entry.detail.lower() and "safety/HV" in entry.detail


def test_l2_explicit_ratings(l2):
    ratings = {"GND": 0, "VCC5V": 5000, "VCC_12_4": 12000}
    board = import_easyeda_to_board_ir(BOARDS / "l2_50.epro2", explicit_voltage_mv=ratings)
    check(board)
    assert board.copper == l2.copper and board.drills == l2.drills
    assert len(board.voltage_domains.domains) == 4
    unrated = [n.net_id for n in board.nets if n.name not in ratings]
    assert [e.affected_ids for e in board.preflight_audit if e.code == "UNRATED"] == [unrated]
    for domain in board.voltage_domains.domains:
        for nid in domain.net_ids:
            net = board.nets[nid - 1]
            mv = ratings.get(net.name)
            assert (domain.name == "UNRATED") == (mv is None)
            assert domain.nominal_voltage_mv == domain.min_voltage_mv == domain.max_voltage_mv == (mv or 0)
            assert net.is_ground == (mv == 0)
            assert net.is_power == bool(mv)
    assert build_l2_50_contract(board).voltage_domains == board.voltage_domains


def test_easyeda_selv_keeps_explicit_rails_and_signal_flags():
    board = import_easyeda_to_board_ir(
        BOARDS / "l2_50.epro2",
        voltage_regime="SELV_NO_BARRIER",
        selv_max_voltage_mv=12000,
        explicit_voltage_mv={"GND": 0, "VCC5V": 5000, "VCC_12_4": 12000},
    )
    check(board)
    assert board.voltage_domains.voltage_regime == "SELV_NO_BARRIER"
    domains = {d.name: d for d in board.voltage_domains.domains}
    assert set(domains) == {"0 mV", "5000 mV", "12000 mV", "SELV_12000mV"}
    envelope = domains["SELV_12000mV"]
    assert not envelope.is_mains_or_hv and envelope.min_voltage_mv == 0
    assert envelope.max_voltage_mv == envelope.nominal_voltage_mv == 12000
    assert domains["12000 mV"].min_voltage_mv == 12000
    assert not any(e.code == "UNRATED" for e in board.preflight_audit)
    assert envelope.net_ids == [n.net_id for n in board.nets if not n.is_ground and not n.is_power]


@pytest.mark.parametrize("mv", [0, -1, 60001, True, 3.5, "5000"])
def test_invalid_selv_envelope(mv):
    with pytest.raises(ValueError, match="selv_max_voltage_mv"):
        build_domains([], [], voltage_regime="SELV_NO_BARRIER", selv_max_voltage_mv=mv)


@pytest.mark.parametrize(
    "ratings, limit",
    [
        ({"A": 325_000}, 5_000),
        ({"A": -5_001}, 5_000),
        ({"A": -30_001, "B": 30_000}, 40_000),
        ({"A": -20_001}, 40_000),  # B uses the full 0..40 V envelope.
    ],
)
def test_selv_rejects_explicit_voltage_or_span(ratings, limit):
    nets = [ir.NetSpec(net_id=1, name="A"), ir.NetSpec(net_id=2, name="B")]
    with pytest.raises(ValueError, match="SELV_NO_BARRIER"):
        build_domains(nets, [], ratings, voltage_regime="SELV_NO_BARRIER", selv_max_voltage_mv=limit)


@pytest.fixture
def ratings_board(tmp_path):
    path = tmp_path / "ratings.kicad_pcb"
    path.write_text('(kicad_pcb(net 1 "A")(net 2 "B")(gr_rect(start 0 0)(end 1 1)(layer "Edge.Cuts")))')
    return path


@pytest.fixture
def barrier():
    return ir.GalvanicBarrierSpec(
        barrier_id=1,
        domain_a_id=1,
        domain_b_id=2,
        min_clearance_nm=100000,
        min_creepage_nm=200000,
        min_dti_nm=50000,
        working_voltage_peak_mv=24000,
    )


@pytest.mark.parametrize(
    "regime, with_barrier, changes",
    [
        ("SELV_NO_BARRIER", True, {"name": "UNRATED"}),
        ("SELV_NO_BARRIER", True, {}),
        ("SELV_NO_BARRIER", False, {"name": "UNRATED"}),
        ("SELV_NO_BARRIER", False, {"is_mains_or_hv": True}),
        ("SELV_NO_BARRIER", False, {"max_voltage_mv": 60_001}),
        ("SELV_NO_BARRIER", False, {"nominal_voltage_mv": -60_001}),
        ("SELV_NO_BARRIER", False, {"min_voltage_mv": -30_001}),
        ("BARRIER_RATED", False, {}),
        ("BARRIER_RATED", True, {"name": "UNRATED"}),
    ],
)
def test_direct_voltage_domain_contradictions(ratings_board, barrier, regime, with_barrier, changes):
    nets = [ir.NetSpec(net_id=1, name="A"), ir.NetSpec(net_id=2, name="B")]
    a, b = build_domains(nets, [], {"A": 0, "B": 30_000}).domains
    mapping = ir.VoltageDomainMap(
        domains=[a.model_copy(update=changes), b],
        galvanic_barriers=[barrier] if with_barrier else [],
        voltage_regime=regime,
    )
    with pytest.raises(ValueError, match=regime):
        import_kicad_pcb_to_board_ir(ratings_board, voltage_domains=mapping)


def test_selv_accepts_exact_span_limit(ratings_board):
    board = import_kicad_pcb_to_board_ir(
        ratings_board,
        explicit_voltage_mv={"A": -20_000},
        voltage_regime="SELV_NO_BARRIER",
        selv_max_voltage_mv=40_000,
    )
    assert import_kicad_pcb_to_board_ir(ratings_board, voltage_domains=board.voltage_domains) == board


def test_kicad_selv_and_barrier_declarations(ratings_board, barrier):
    board = import_kicad_pcb_to_board_ir(ratings_board, voltage_regime="SELV_NO_BARRIER")
    assert board.voltage_domains.voltage_regime == "SELV_NO_BARRIER"
    (domain,) = board.voltage_domains.domains
    assert domain.name == "SELV_5000mV" and domain.net_ids == [1, 2]
    assert not any(e.code == "UNRATED" for e in board.preflight_audit)
    partial = import_kicad_pcb_to_board_ir(
        ratings_board, explicit_voltage_mv={"A": 0}, galvanic_barriers=[barrier]
    )
    assert partial.voltage_domains.voltage_regime == "UNSPECIFIED"
    assert any(e.code == "UNRATED" for e in partial.preflight_audit)
    rated = import_kicad_pcb_to_board_ir(
        ratings_board, explicit_voltage_mv={"A": 0, "B": 24000}, galvanic_barriers=[barrier]
    )
    assert rated.voltage_domains.voltage_regime == "BARRIER_RATED"
    assert rated.voltage_domains.galvanic_barriers == [barrier]
    override = rated.voltage_domains.model_copy(update={"voltage_regime": "UNSPECIFIED"})
    assert import_kicad_pcb_to_board_ir(ratings_board, voltage_domains=override) == rated
    assert override.voltage_regime == "UNSPECIFIED"
    with pytest.raises(ValueError, match="conflicts"):
        import_kicad_pcb_to_board_ir(
            ratings_board, voltage_regime="SELV_NO_BARRIER", galvanic_barriers=[barrier]
        )
    with pytest.raises(ValueError, match="BARRIER_RATED"):
        import_kicad_pcb_to_board_ir(ratings_board, voltage_regime="BARRIER_RATED")
    with pytest.raises(ValueError, match="voltage_regime"):
        import_kicad_pcb_to_board_ir(ratings_board, voltage_regime="TYPO")


def test_kicad_ratings_group_by_value_and_preserve_explicit_zero(tmp_path):
    path = tmp_path / "ratings.kicad_pcb"
    names = ["GND", "VCC5V", "VCC_12_4", "+12V", "+5V", "+3V3", "ref", "signal"]
    declarations = "".join(f'(net {i} "{name}")' for i, name in enumerate(names, 1))
    path.write_text(f'(kicad_pcb {declarations}(gr_rect(start 0 0)(end 10 10)(layer "Edge.Cuts")))')
    unknown = import_kicad_pcb_to_board_ir(path)
    assert [d.name for d in unknown.voltage_domains.domains] == ["UNRATED"]
    ratings = {"GND": -500, "VCC5V": -500, "ref": 0, "signal": 50}
    board = import_kicad_pcb_to_board_ir(path, explicit_voltage_mv=ratings)
    assert {d.name: d.net_ids for d in board.voltage_domains.domains} == {
        "-500 mV": [1, 2],
        "UNRATED": [3, 4, 5, 6],
        "0 mV": [7],
        "50 mV": [8],
    }
    assert [net.name for net in board.nets if net.is_ground] == ["ref"]
    assert [net.name for net in board.nets if net.is_power] == ["GND", "VCC5V", "signal"]
    assert [e.affected_ids for e in board.preflight_audit if e.code == "UNRATED"] == [[3, 4, 5, 6]]
    rated = import_kicad_pcb_to_board_ir(path, explicit_voltage_mv=dict.fromkeys(names, 0))
    assert not any(e.code == "UNRATED" for e in rated.preflight_audit)
    override = import_kicad_pcb_to_board_ir(path, voltage_domains=rated.voltage_domains)
    assert override == rated
    with pytest.raises(ValueError, match="integer millivolts"):
        import_kicad_pcb_to_board_ir(path, explicit_voltage_mv={"GND": False})
    with pytest.raises(ValueError, match="only one"):
        import_kicad_pcb_to_board_ir(path, voltage_domains=rated.voltage_domains, explicit_voltage_mv={})


@pytest.mark.parametrize(
    "ratings, message",
    [
        ([("GND", 0)], "mapping"),
        ({"": 0}, "non-empty net name"),
        ({1: 0}, "non-empty net name"),
        ({"unknown": 1.5}, "integer millivolts"),
        ({"GND": 0, "VCC_5V": 5000}, "VCC_5V"),
    ],
)
def test_invalid_voltage_declarations(tmp_path, ratings, message):
    path = tmp_path / "nets.kicad_pcb"
    path.write_text('(kicad_pcb(net 1 "GND")(net 2 "VCC5V")(gr_rect(start 0 0)(end 1 1)(layer "Edge.Cuts")))')
    with pytest.raises(ValueError, match=message):
        import_kicad_pcb_to_board_ir(path, explicit_voltage_mv=ratings)


def test_gerber_voltage_options_do_not_create_nets(tmp_path):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"
    (tmp_path / "board.gtl").write_text(header + "X100000Y100000D03*\nM02*\n")
    (tmp_path / "board.gko").write_text(
        header + "X0Y0D02*\nX200000Y0D01*\nX200000Y200000D01*\nX0Y200000D01*\nX0Y0D01*\nM02*\n"
    )
    empty = ir.VoltageDomainMap()
    with pytest.raises(ValueError, match="Unknown net names.*GND"):
        import_gerber_dir_to_board_ir(tmp_path, explicit_voltage_mv={"GND": 0})
    default = import_gerber_dir_to_board_ir(tmp_path, explicit_voltage_mv=None)
    by_name = import_gerber_dir_to_board_ir(tmp_path, explicit_voltage_mv={})
    by_id = import_gerber_dir_to_board_ir(tmp_path, voltage_domains=empty)
    assert default == by_name == by_id and by_id.voltage_domains == empty
    selv = import_gerber_dir_to_board_ir(
        tmp_path, voltage_regime="SELV_NO_BARRIER", selv_max_voltage_mv=60000
    )
    assert selv.voltage_domains == ir.VoltageDomainMap(voltage_regime="SELV_NO_BARRIER")
    assert not selv.nets and all(c.net_id == 0 for c in selv.copper)
    assert not by_id.nets and all(c.net_id == 0 for c in by_id.copper)
    with pytest.raises(ValueError, match="only one"):
        import_gerber_dir_to_board_ir(tmp_path, voltage_domains=empty, explicit_voltage_mv={})


def test_invalid_library_path_on_complete_board(tmp_path):
    for path in ("", tmp_path, tmp_path / "absent.zip"):
        with pytest.raises(AssumptionViolation, match="Missing footprint library archive:"):
            import_easyeda_to_board_ir(BOARDS / "l2_50.epro2", library_zip=path)


@pytest.fixture
def mainboard_without_crossing(tmp_path):
    """Isolate library binding from the original file's rejected crossing teardrop."""
    source = BOARDS / "mainboard4/Main_Board_4.epcb"
    lines = source.read_bytes().splitlines(keepends=True)
    (crossing,) = [line for line in lines if line.startswith(b'["TEARDROP","e9565",')]
    path = tmp_path / "without-e9565.epcb"
    path.write_bytes(b"".join(line for line in lines if line != crossing))
    return path


def test_mainboard_crossing_rejected():
    with pytest.raises(AssumptionViolation, match="TEARDROP e9565.*area") as exc:
        import_easyeda_to_board_ir(
            BOARDS / "mainboard4/Main_Board_4.epcb", library_zip=BOARDS / "mainboard4/orig_faithful.zip"
        )
    assert exc.value.hypothesis_id == HypothesisId.H01


@pytest.mark.parametrize("payload", [b"not a zip", b"\xff", b"[invalid json"])
def test_corrupt_footprint_library(tmp_path, payload, mainboard_without_crossing):
    library = tmp_path / "bad.zip"
    if payload == b"not a zip":
        library.write_bytes(payload)
    else:
        with ZipFile(library, "w") as archive:
            archive.writestr("data.epru", payload)
    with pytest.raises(AssumptionViolation, match="Invalid footprint library archive:.*bad.zip"):
        import_easyeda_to_board_ir(mainboard_without_crossing, library_zip=library)


def test_missing_footprints_require_explicit_library(tmp_path, mainboard_without_crossing):
    source = mainboard_without_crossing
    companion = tmp_path / "orig_faithful.zip"
    companion.write_bytes((BOARDS / "mainboard4/orig_faithful.zip").read_bytes())
    # The real companion file exists alongside the source. It must not be auto-discovered.
    with pytest.raises(AssumptionViolation, match="Missing footprint"):
        import_easyeda_to_board_ir(source)
    renamed = tmp_path / "layout.epcb"
    renamed.write_bytes(source.read_bytes())
    library = tmp_path / "library.zip"
    library.write_bytes(companion.read_bytes())
    board = import_easyeda_to_board_ir(renamed, library_zip=str(library))
    check(board)
    assert sum(e.code == "LIBRARY_FOOTPRINT" for e in board.preflight_audit) == 114
    (entry,) = [e for e in board.preflight_audit if e.code == "EXTERNAL_FOOTPRINTS"]
    assert library.name in entry.detail and sha256(library.read_bytes()).hexdigest() in entry.detail


def test_l2_contract_and_source_ids(l2):
    spec = json.loads(SPEC.read_text())
    board = build_l2_50_contract(l2)
    vias = [d for d in board.drills if d.kind == "via"]
    assert len(vias) == len({d.source_id for d in vias}) == 963
    assert board.drills == l2.drills
    assert not l2.contract.terminals
    terms = {t.terminal_group_id: t for t in board.contract.terminals}
    assert len(terms) == len(board.contract.expected_net_pins) == 8
    assert len(board.contract.dc_rails) == 2
    for rail in board.contract.dc_rails:
        ref = spec["rails"][rail.rail_id]
        actual = {v.source_id for v in vias if v.net_id == rail.supply_net_id}
        assert actual == set(ref["keep_via_ids"] + ref["delete_via_ids"])
        assert len(actual) == {"VCC5V": 21, "VCC_12_4": 18}[rail.rail_id]
        assert rail.load_current_ua == 1000000
        assert rail.source_voltage_mv == {"VCC5V": 5000, "VCC_12_4": 12000}[rail.rail_id]
        for tid, key in zip(
            rail.source_terminals + rail.load_terminals + rail.return_terminals,
            ["source_pin", "load_pin", "return_source_pin", "return_load_pin"],
            strict=True,
        ):
            t = terms[tid]
            c = board.components[t.component_id - 1]
            assert c.refdes == ref[key]["refdes"]
            assert any(
                p.pin_number == ref[key]["pin"]
                and p.logical_pin_group_id == t.logical_pin_group_id
                and p.net_id == t.net_id
                for p in c.pads
            )
    ir.validate_board_ir_integrity(board)
    print("L2-50 with contract", sha256(ir.dumps_canonical_board_ir(board)).hexdigest())
    wrong = board.model_copy(update={"components": [c for c in board.components if c.refdes != "H3"]})
    with pytest.raises(AssumptionViolation):
        build_l2_50_contract(wrong)


def _flash_check(pads, archive, ext, limit):
    (name,) = [n for n in archive.namelist() if n.endswith(ext)]
    film = gn.GerberFile.from_string(archive.read(name).decode())
    flashes = [(o.x * MM, o.y * MM) for o in film.objects if hasattr(o, "x")]
    errors = [min(dist(xy(p.center), f) for f in flashes) for p in pads]
    print(ext, len(errors), "max nearest flash nm", max(errors))
    assert max(errors) < limit


def test_l2_geometry_against_fab(l2):
    with ZipFile(ART) as z:
        (nested,) = [n for n in z.namelist() if n.endswith("_Gerber.zip")]
        with ZipFile(BytesIO(z.read(nested))) as gerber:
            _flash_check([p for c in l2.components for p in c.pads], gerber, ".GTL", 150)
    assert len(l2.nets) == 35
    assert Counter(o.kind for o in l2.copper) == {"track": 103, "pour": 25, "fill": 76}
    outline_poly = Polygon(list(map(xy, l2.outline.outer_ring)))
    x, y, u, v = outline_poly.bounds
    assert abs(u - x - 85 * MM) < 5 and abs(v - y - 100 * MM) < 5
    pours = [
        Polygon(list(map(xy, o.polygon)), [list(map(xy, r)) for r in o.holes])
        for o in l2.copper
        if o.kind == "pour"
    ]
    assert all(p.is_valid and outline_poly.buffer(50000).covers(p) for p in pours)
    assert max(p.area for p in pours) > 1000 * MM**2


@pytest.mark.parametrize(
    "file,vias,pads",
    [
        ("col42_b12_l2_25_oled.epro2", 682, 400),
        ("l2_21.epro2", 86, 66),
        ("l2_26.epro2", 150, 203),
        ("l2_46.epro2", 60, 125),
        ("l3_93.epro2", 26, 250),
        ("mainboard4/orig_faithful.zip", 274, 554),
    ],
)
def test_corpus(file, vias, pads):
    b = import_easyeda_to_board_ir(BOARDS / file)
    check(b)
    assert sum(d.kind == "via" for d in b.drills) == vias
    assert sum(len(c.pads) for c in b.components) == pads
    assert len(b.outline.outer_ring) >= 4 and b.copper
    codes = Counter(e.code for e in b.preflight_audit)
    if file == "l3_93.epro2":
        assert codes["S133"] == 1 and codes["STALE_POURED"] == 2
        assert [layer_spec.thickness_nm for layer_spec in b.stackup.layers] == [35560, 1528880, 35560]
        assert (b.stackup.layers[1].er_ppm, b.stackup.layers[1].tan_delta_ppm) == (4800000, 20000)
        assert codes["ASSUMED_DIELECTRIC"] == 1
        assert not any(c.kind == "pour" for c in b.copper)


def test_mainboard_library_geometry_without_crossing(mainboard_without_crossing):
    b = import_easyeda_to_board_ir(
        mainboard_without_crossing, library_zip=BOARDS / "mainboard4/orig_faithful.zip"
    )
    check(b)
    assert sum(d.kind == "via" for d in b.drills) == 271
    assert sum(len(c.pads) for c in b.components) == 556
    assert len(b.outline.outer_ring) >= 4 and b.copper
    codes = Counter(e.code for e in b.preflight_audit)
    assert codes["LIBRARY_FOOTPRINT"] == 114
    assert any(
        e.code == "EXTERNAL_FOOTPRINTS" and e.category == "out_of_magnitude_fixed" for e in b.preflight_audit
    )
    assert len(b.stackup.layers) == 7
    d10 = next(c for c in b.components if c.refdes == "D10")
    assert {p.pin_number: b.nets[p.net_id - 1].name for p in d10.pads} == {"1": "$2N2596", "2": "KEY_1"}
    pads = [p for c in b.components if c.side == "bottom" for p in c.pads]
    assert len(pads) == 265
    with ZipFile(BOARDS / "mainboard4/Gerber_Main_Board_4_2026-12-21.zip") as z:
        _flash_check(pads, z, ".GBL", 10)


def test_nested_project_and_flat_export(l2, tmp_path):
    path = tmp_path / "project.zip"
    with ZipFile(path, "w") as z:
        z.write(BOARDS / "l2_50.epro2", "board/layout.epro2")
    b = import_easyeda_to_board_ir(
        path,
        board_id=l2.board_id,
        voltage_domains=l2.voltage_domains,
        contract=build_l2_50_contract(l2).contract,
    )
    assert b.contract == build_l2_50_contract(l2).contract
    assert b.drills == l2.drills
    out = tmp_path / "view.epcb"
    out.write_text(export_board_ir_to_easyeda(b))
    flat = import_easyeda_to_board_ir(out)
    assert [d.center for d in flat.drills if d.kind == "via"] == [
        d.center for d in b.drills if d.kind == "via"
    ]
    assert len(flat.copper) == len(b.copper)
    assert len(flat.drills) == len(b.drills)

    def slots(board):
        return {
            xy(d.center): Polygon(list(map(xy, d.slot_outline))) for d in board.drills if d.kind == "slot_pth"
        }

    restored = slots(flat)
    assert len(restored) == 8
    for center, slot in slots(b).items():
        assert restored[center].hausdorff_distance(slot) <= 2
    with pytest.raises(AssumptionViolation):
        import_easyeda_to_board_ir(path, voltage_domains=ir.VoltageDomainMap())


def test_h01_dummy_orphan_texture(tmp_path):
    rows = [
        ("DOCHEAD", "", {"docType": "PCB"}),
        ("POLY", "outline", {"path": ["R", 0, 400, 400, 400, 0, 0], "layerId": 11}),
        ("POURED", '["POURED","gone"]', {"pourFill": []}),
    ]
    for i, d in enumerate((0.1, 2)):
        rows.append(
            (
                "PAD",
                str(i),
                dict(
                    num=str(i),
                    netName="",
                    layerId=1,
                    centerX=50 + i * 100,
                    centerY=200,
                    defaultPad=dict(padType="RECT", width=30, height=30),
                    hole=dict(width=d, height=d),
                ),
            )
        )
    path = tmp_path / "sample.epcb2"
    path.write_text(
        "".join(
            json.dumps(dict(type=t, id=s, ticket=i)) + "||" + json.dumps(b) + "|\n"
            for i, (t, s, b) in enumerate(rows)
        )
    )
    b = import_easyeda_to_board_ir(path)
    assert {e.code for e in b.preflight_audit} >= {"STALE_POURED", "DUMMY_SMD_DRILL", "UNCONNECTED_PAD"}
    assert len(b.drills) == 1 and b.drills[0].drill_diameter_nm == 50800
    assert fix_count(b) == 2


def test_s154_and_normal_stack():
    log = []
    s = stack(
        log,
        [
            ("F.Cu", True, 889, None, None),
            ("core", False, 38862, 4400000, 20000),
            ("B.Cu", True, 889, None, None),
        ],
    )
    assert [layer_spec.thickness_nm for layer_spec in s.layers] == [35000, 1530000, 35000]
    assert [layer_spec.z_bottom_nm for layer_spec in s.layers] == [1565000, 35000, 0]
    assert (
        stack(
            log,
            [
                (
                    layer_spec.name,
                    layer_spec.kind == "copper",
                    layer_spec.thickness_nm,
                    layer_spec.er_ppm,
                    layer_spec.tan_delta_ppm,
                )
                for layer_spec in s.layers
            ],
        )
        == s
    )
    assert [e.code for e in log] == ["S154"]


def test_outline_and_aux_origin():
    log = []
    pts = [point(0, 0), point(0, 10 * MM), point(10 * MM, 10 * MM), point(10 * MM, 0)]
    edge = outline([pts + [point(50000, 0)]], log)
    assert log[-1].code == "OUTLINE_SNAP"
    with pytest.raises(AssumptionViolation):
        outline([pts + [point(50001, 0)]], log)
    marks = [(MM, MM), (2 * MM, 4 * MM), (8 * MM, 3 * MM)]
    shifted = [(x - 2 * MM, y + 11 * MM) for x, y in marks]
    assert _alignment(marks, marks, edge, log) == (0, 0)
    assert _alignment(shifted, marks, edge, log) == (2 * MM, -11 * MM)
    assert log[-1].code == "AUX_ORIGIN"
    with pytest.raises(AssumptionViolation):
        _alignment(shifted, [(9, 9)], edge, log)


def assert_artwork_only(board):
    assert not board.nets and board.copper
    assert all(o.net_id == 0 for o in [*board.copper, *board.drills])
    assert any(e.code == "ARTWORK_ONLY" for e in board.preflight_audit)
    assert not any(e.code == "PROBE_NETLIST" for e in board.preflight_audit)


def test_real_gerber_dir(tmp_path, l2):
    with ZipFile(ART) as z:
        with ZipFile(BytesIO(z.read(next(n for n in z.namelist() if n.endswith("_Gerber.zip"))))) as g:
            for n in g.namelist():
                (tmp_path / Path(n).name).write_bytes(g.read(n))
    board = import_gerber_dir_to_board_ir(tmp_path, board_id="l2_50_fab")
    check(board)
    assert Counter(d.kind for d in board.drills) == {"via": 963, "slot_pth": 8, "pth_pad": 45}
    assert_artwork_only(board)
    assert len(board.outline.analytic_arcs) == 4
    assert len(board.copper) > 4000
    assert any(
        e.code == "DUPLICATE_DRILLS" and e.category == "out_of_magnitude_fixed" and "963" in e.detail
        for e in board.preflight_audit
    )

    def via_centers(b):
        return sorted(xy(d.center) for d in b.drills if d.kind == "via")

    assert max(dist(a, b) for a, b in zip(via_centers(l2), via_centers(board), strict=True)) < 100


def test_readings_independent_csv():
    readings = parse_padne_readings(PILOT / "replay/readings.txt")
    refs = {}
    for filename in ("reserved", "fit", "excluded"):
        with (PILOT / f"data/{filename}.csv").open() as f:
            for r in csv.DictReader(f):
                refs[r["fabricator"], r["positive"], r["negative"]] = r
    assert len(refs) == 74
    assert set(readings) == {"aisler", "eurocircuits"}
    for fab, rows in readings.items():
        assert len(rows) == 37
        for row in rows:
            ref = refs.pop((fab, row["tp_pos"], row["tp_neg"]))
            assert float(ref["measured_V"]) == row["measured_v"]
            assert (ref["reason"] == "via calibration") == row["via_cal"]
            assert (ref["reason"] == "resistor chain") == row["is_resistor_chain"]
            if ref["source_pad"]:
                assert ref["source_pad"] == f"J4.{row['port']}"
    assert not refs


@pytest.mark.parametrize("fab", ["aisler", "eurocircuits"])
def test_padne_contract(fab):
    b = build_atx_padne_board_ir(PILOT.parent, fabricator=fab, include_all_ports=True)
    check(b)
    assert (len(b.components), len(b.drills), len(b.copper)) == (114, 342, 519)
    assert sum(d.kind == "via" for d in b.drills) == 314
    assert sum(len(o.holes) for o in b.copper) == 32
    assert [layer_spec.thickness_nm for layer_spec in b.stackup.layers] == [35000, 1530000, 35000]
    assert b.stackup.plating_thickness_nm == 25000
    assert len(b.contract.dc_rails) == 14
    assert all(r.supply_net_id == r.return_net_id == 1 for r in b.contract.dc_rails)
    terms = {t.terminal_group_id: t.name for t in b.contract.terminals}
    actual = []
    for r in b.contract.dc_rails:
        assert r.load_current_ua == 1000000
        assert terms[r.source_terminals[0]] == r.rail_id
        assert terms[r.return_terminals[0]] == terms[r.load_terminals[0]] == "J1.2"
        for pair in r.sense_pairs:
            actual.append((r.rail_id, terms[pair.pos_terminal_group_id], terms[pair.neg_terminal_group_id]))
    expected = [
        (f"J4.{r['port']}", r["tp_pos"] + ".1", r["tp_neg"] + ".1")
        for r in parse_padne_readings(PILOT / "replay/readings.txt")[fab]
        if not r["is_resistor_chain"]
    ]
    assert len(actual) == 28
    assert sorted(actual) == sorted(expected)


def test_native_padne():
    b = build_atx_padne_board_ir(PILOT)
    (rail,) = b.contract.dc_rails
    assert rail.rail_id == "J4.12"
    assert [p.label for p in rail.sense_pairs] == ["TP10-TP9", "TP12-TP11"]
    with pytest.raises(ValueError):
        build_atx_padne_board_ir(PILOT, port=15)


@pytest.mark.parametrize("version", ["20211014", "20221018", "20240108", "20241229", "20260301"])
def test_kicad_variants(tmp_path, version):
    path = tmp_path / "sample.kicad_pcb"
    net = '"SIG"' if version.startswith("2026") else '1 "SIG"'
    path.write_text(f"""(kicad_pcb (version {version})
    (net {net})
    (gr_rect (start 0 0)(end 20 20)(layer "Edge.Cuts"))
    (gr_poly (pts (xy 1 1)(xy 2 1)(xy 2 2))(layer "Edge.Cuts"))
    (footprint "R" (layer "B.Cu")(at 10 10 90)(fp_text reference "R7")
      (pad "1" smd rect (at 1 0 90)(size 2 1)(layers "B.Cu")(net {net})))
    (arc (start 4 4)(mid 5 3)(end 6 4)(width .2)(layer "F.Cu")(net {net}))
    (segment (start 6 4)(end 7 4)(width .2)(layer "F.Cu")(net {net}))
    (via (at 7 4)(size .6)(drill .3)(layers "F.Cu" "B.Cu")(net {net}))
    (zone (net {net})(layer "B.Cu")(filled_polygon (pts (xy 2 3)(xy 4 5)(xy 6 3)))))""")
    b = import_kicad_pcb_to_board_ir(path)
    check(b)
    assert len(b.outline.cutouts) == 1
    assert b.components[0].pads[0].center == point(10 * MM, -9 * MM)
    assert [p.kind for p in b.copper] == ["arc", "track", "pour"]
    assert all(o.net_id == 1 for o in [*b.copper, *b.drills])


def test_project_log_revisions_and_mil_cache(tmp_path):
    def record(t, sid, ticket, obj):
        return json.dumps(dict(type=t, id=sid, ticket=ticket)) + "||" + json.dumps(obj) + "|\n"

    parent = [100, 100, "L", 200, 100, 200, 200, 100, 200, 100, 100]
    cache = {"pourFill": [{"fill": True, "path": [parent]}]}
    via = dict(centerX=140, centerY=140, netName="X", viaDiameter=20, holeDiameter=10)
    payload = record("DOCHEAD", "", 0, {"docType": "PCB"})
    payload += record("BOARD", "board", 1, dict(path=[["R", 0, 300, 300, 300, 0, 0]]))
    payload += record("VIA", "old", 2, via) + record("VIA", "old", 5, None) + record("VIA", "old", 3, via)
    payload += record("VIA", "a", 5, via) + record("VIA", "a", 4, dict(via, centerY=10))
    payload += record("POUR", "p", 8, dict(path=[parent], netName="X", layerId=1))
    payload += record("POURED", '["POURED","p"]', 9, cache)
    file = tmp_path / "log.epcb2"
    file.write_text(payload)
    b = import_easyeda_to_board_ir(file)
    (drill,) = b.drills
    assert drill.source_id == "a" and drill.center == point(3556000, 3556000)
    (pour,) = b.copper
    assert pour.polygon[0] == point(2540000, 2540000)
    assert pour.kind == "pour"


@pytest.mark.parametrize("plating", ["PTH", "NPTH"])
def test_offset_drill_file(tmp_path, plating):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"
    (tmp_path / "sample-F_Cu.gbr").write_text(
        header + "X100000Y100000D03*\nX300000Y500000D03*\nX700000Y800000D03*\nM02*\n"
    )
    (tmp_path / "sample-Edge_Cuts.gbr").write_text(
        header + "X0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\nX0Y1000000D01*\nX0Y0D01*\nM02*\n"
    )
    (tmp_path / f"sample-{plating}.drl").write_text(
        "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\nX21.0Y21.0\nX23.0Y25.0\nX27.0Y28.0\nM30\n"
    )
    b = import_gerber_dir_to_board_ir(tmp_path)
    assert [xy(d.center) for d in b.drills] == [(MM, MM), (3 * MM, 5 * MM), (7 * MM, 8 * MM)]
    assert all(d.kind == ("npth" if plating == "NPTH" else "pth_pad") for d in b.drills)
    assert fix_count(b) == 1
    assert any(e.code == "AUX_ORIGIN" for e in b.preflight_audit)


def test_fixture_receipts():
    """Verify the exact CAD and witness bytes against this worktree's pinned manifest."""
    manifest = Path(__file__).resolve().parents[2] / "pcb-data/manifest.json"
    digests = {row["relpath"]: row["sha256"] for row in json.loads(manifest.read_bytes())["entries"]}
    inputs = [
        BOARDS / "l2_50.epro2",
        BOARDS / "col42_b12_l2_25_oled.epro2",
        BOARDS / "l2_21.epro2",
        BOARDS / "l2_26.epro2",
        BOARDS / "l2_46.epro2",
        BOARDS / "l3_93.epro2",
        BOARDS / "mainboard4/Main_Board_4.epcb",
        BOARDS / "mainboard4/orig_faithful.zip",
        BOARDS / "mainboard4/Gerber_Main_Board_4_2026-12-21.zip",
        RING,
        IFA,
        *(
            project(n)
            for n in (*CASES, "L2-27", "L2-29", "L3-73", "L3-80", "L3-83", "L4-125", "L6-150", "L6-151")
        ),
        *(
            p
            for name in ("buck_dcdc/buck_dcdc.kicad_pcb", "mhz_inverter/MHz_Inverter_Design_2.kicad_pcb")
            if (p := DATA / "hardware_benchmarks/kitherm/examples" / name).is_file()
        ),
        *(
            p
            for name in ("stub_short", "differential", "filter")
            for p in sorted((DATA / "hardware_benchmarks/gerber2ems/examples" / name / "fab").glob("*"))
            if p.suffix.lower() in {".json", ".gbr", ".drl"}
        ),
        SPEC,
        ART,
        PILOT / "design/test_set_1/test_set_1.kicad_pcb",
        PILOT / "protocol/padne-v1.json",
        PILOT / "replay/readings.txt",
        PILOT / "data/fit.csv",
        PILOT / "data/excluded.csv",
        PILOT / "data/reserved.csv",
    ]
    for path in inputs:
        digest = sha256(path.read_bytes()).hexdigest()
        print(path, digest)
        assert digests[str(path.relative_to(DATA))] == digest


def poly(o):
    return Polygon(list(map(xy, o.polygon)), [list(map(xy, h)) for h in o.holes])


def test_padne_physical_probe_contacts():
    b = build_atx_padne_board_ir(PILOT, include_all_ports=True)
    # Check geometry independently of contact inference. No pads or vias in this index.
    metal = [
        (o, poly(o) if o.polygon else LineString([xy(o.start), xy(o.end)]).buffer(o.width_nm / 2))
        for o in b.copper
    ]
    assert Counter(o.kind for o in b.copper) == {"track": 465, "region": 24, "pour": 30}
    probes = {c.refdes: c.pads[0] for c in b.components if c.refdes.startswith("TP")}
    contacts = {}
    for name, pad in probes.items():
        assert pad.shape == "circle"
        disk = Point(*xy(pad.center)).buffer(pad.width_nm / 2)
        contacts[name] = [o for o, geom in metal if o.layer_id in pad.layer_ids and geom.intersects(disk)]
    assert len(contacts) == 67 and all(contacts.values())
    assert all(any(o.net_id == probes[name].net_id for o in items) for name, items in contacts.items())
    sense = {t.name.split(".")[0] for t in b.contract.terminals if t.role.startswith("sense")}
    assert len(sense) == 51 and all(probes[name].net_id == 1 for name in sense)
    for name in ("TP9", "TP10", "TP11", "TP12"):
        assert name in sense and any(o.kind == "track" and o.net_id == 1 for o in contacts[name])
    print("Contact", len(contacts), "pure-copper sense", len(sense))


def test_resistor_chain_opt_in():
    with pytest.raises(ValueError, match="include_resistor_chains"):
        build_atx_padne_board_ir(PILOT, port=17)
    b = build_atx_padne_board_ir(PILOT, include_all_ports=True, include_resistor_chains=True)
    assert len(b.contract.dc_rails) == 19
    chains = [r for r in b.contract.dc_rails if r.supply_net_id != r.return_net_id]
    assert {r.rail_id for r in chains} == {f"J4.{p}" for p in range(17, 22)}
    assert sum(len(r.sense_pairs) for r in chains) == 9


def test_hwuring():
    b = import_kicad_pcb_to_board_ir(RING)
    check(b)
    assert len(b.copper) == 4
    shapes = [poly(o) for o in b.copper if o.layer_id == 1]
    assert len(shapes) == 3 and all(s.is_valid for s in shapes)
    (ring,) = [s for s in shapes if s.interiors]
    assert not ring.covers(Point(135 * MM, -95 * MM))
    assert ring.covers(Point(150.71 * MM, -95 * MM))
    assert ring.area / MM**2 == pytest.approx(2 * 3.14159265 * 15.71 * 3, rel=0.001)
    assert len([o for o in b.copper if o.layer_id == 3 and o.kind == "pour"]) == 1


def test_ifa():
    b = import_kicad_pcb_to_board_ir(IFA)
    check(b)
    (radiator,) = [o for o in b.copper if o.kind == "region"]
    shape = poly(radiator)
    assert radiator.component_id == 1 and radiator.layer_id == 1
    assert shape.is_valid and len(shape.interiors) == 1
    assert shape.bounds == (88150000, -50250000, 102550000, -44850000)
    assert shape.contains(Point(100 * MM, -50 * MM))
    assert not shape.contains(Point(102100000, -50 * MM))
    assert radiator.net_id == 0 and any(e.code == "GRAPHIC_MULTI_NET" for e in b.preflight_audit)


def kicad(tmp_path, body):
    path = tmp_path / "fixture.kicad_pcb"
    path.write_text(
        f'(kicad_pcb (net 1 "A")(net 2 "B")(gr_rect (start 0 0)(end 40 40)(layer "Edge.Cuts")) {body})'
    )
    return import_kicad_pcb_to_board_ir(path)


@pytest.mark.parametrize("clockwise", [False, True])
def test_preflight_circle_uses_two_directed_arcs(clockwise):
    start, opposite = point(MM, 0), point(-MM, 0)
    y = -MM if clockwise else MM
    first = ir.ArcSegmentNm(start=start, mid=point(0, y), end=opposite)
    second = ir.ArcSegmentNm(start=opposite, mid=point(0, -y), end=start)
    expected = arc_points(first, sagitta_nm=2_000)[:-1] + arc_points(second, sagitta_nm=2_000)
    assert circular(start, start, (0, 0), clockwise) == expected


@pytest.mark.parametrize(
    "end,clockwise,tolerance_nm",
    [
        pytest.param(point(9_999_900, 0), False, 100, id="radially-quantized-full-circle"),
        pytest.param(point(9_999_900, 100), True, 100, id="near-full-clockwise"),
        pytest.param(
            point(10 * MM * cos(radians(359.9999)), 10 * MM * sin(radians(359.9999))),
            False,
            2,
            id="359.9999-degrees",
        ),
    ],
)
def test_circular_preserves_large_sweep_radius(end, clockwise, tolerance_nm):
    start, center = point(10 * MM, 0), (0.0, 0.0)
    points = circular(start, end, center, clockwise)
    assert points[0] == start and points[-1] == end
    assert (points[1].y_nm < 0) == clockwise
    assert min(p.x_nm for p in points) <= -10 * MM + tolerance_nm
    assert max(abs(dist(xy(p), center) - 10 * MM) for p in points) <= tolerance_nm


def test_easyeda_sub_nm_sagitta_returns_chord():
    start, end = point(0, 0), point(100_000, 0)
    assert _arc(start, end, 0.002) == [start, end]


def test_gerber_one_nm_arc_returns_chord():
    start, end = point(10_000_000, 0), point(10_000_000, 1)
    assert circular(start, end, (0.0, 0.0), False) == [start, end]


@pytest.mark.parametrize(
    "start,end",
    [
        pytest.param(point(0, 0), point(0, 10_000_000), id="zero-radius"),
        pytest.param(point(1, 0), point(10_000_000, 10_000_000), id="one-nm-radius"),
        pytest.param(point(10_000_000, 0), point(20_000_000, 1), id="mismatched-radii"),
    ],
)
def test_gerber_invalid_arc_radii_reject_chord(start, end):
    with pytest.raises(AssumptionViolation) as exc:
        circular(start, end, (0.0, 0.0), False)
    assert exc.value.hypothesis_id == HypothesisId.H01


def test_sample_arc_rejects_explicit_collinear_points():
    with pytest.raises(AssumptionViolation, match="non-collinear") as exc:
        sample_arc(point(0, 0), point(50_000, 0), point(100_000, 0))
    assert exc.value.hypothesis_id == HypothesisId.H01


def test_kicad_arc_preserves_off_center_control_point(tmp_path):
    board = kicad(
        tmp_path,
        """
        (gr_arc (start 5 10)(mid 7 6)(end 15 10)(layer "Edge.Cuts"))
        (gr_line (start 15 10)(end 5 10)(layer "Edge.Cuts"))
    """,
    )
    (arc,) = board.outline.analytic_arcs
    (ring,) = board.outline.cutouts
    assert arc.mid == point(7 * MM, -6 * MM)
    assert set(ring) == set(arc_points(arc, sagitta_nm=2_000))


@pytest.mark.parametrize("prefix", ["fp", "gr"])
def test_copper_graphics_and_edges(tmp_path, prefix):
    graphics = """
    (XX_line (start 0 0)(end 3 0)(width .3)(layer "F.Cu"))
    (XX_arc (start 3 0)(mid 4 1)(end 5 0)(width .3)(layer "F.Cu"))
    (XX_rect (start 5 0)(end 7 1)(width .1)(fill solid)(layer "F.Cu"))
    (XX_circle (center 8 1)(end 9 1)(width .2)(fill none)(layer "F.Cu"))
    (XX_poly (pts (xy 10 1)(xy 11 1)(xy 10 2))(fill yes)(net 2)(layer "F.Cu"))
    (XX_rect (start 4 4)(end 5 6)(layer "Edge.Cuts"))
    (XX_circle (center 8 8)(end 9 8)(layer "Edge.Cuts"))
    """.replace("XX", prefix)
    if prefix == "fp":
        graphics = f'(footprint "X"(layer "F.Cu")(at 20 20 90)(pad "1" smd rect (at 0 0 90)(layers "F.Cu")(size 1 1)(net 1)){graphics})'
    else:
        graphics += '(segment (start 0 0)(end 0 3)(width .2)(layer "F.Cu")(net 1))'
    b = kicad(tmp_path, graphics + '(segment (start 0 0)(end 20 20)(width .4)(layer "B.Cu")(net 2))')
    assert [o.net_id for o in b.copper[:5]] == [1, 1, 1, 1, 2]
    assert [o.kind for o in b.copper[:5]] == ["track", "arc", "region", "region", "region"]
    assert len(b.outline.cutouts) == 2
    if prefix == "fp":
        assert b.copper[0].end == point(20 * MM, -17 * MM)
        assert b.copper[1].mid == point(21 * MM, -16 * MM)
        assert poly(b.copper[4]).bounds == (21 * MM, -10 * MM, 22 * MM, -9 * MM)
        assert any(
            Polygon(list(map(xy, r))).bounds == (24 * MM, -16 * MM, 26 * MM, -15 * MM)
            for r in b.outline.cutouts
        )


def test_optional_kicad_stack_npth_and_vias(tmp_path):
    b = kicad(
        tmp_path,
        """(setup (via_drill .25)(stackup (layer "F.Cu"(type "copper"))(layer "D"(type "core"))(layer "B.Cu"(type "copper"))))
    (footprint "X" (at 8 9 90)(layer "F.Cu")
     (pad "" np_thru_hole oval (at 1 0)(size 2 1)(drill oval 2 1)(layers "*.Mask"))
     (pad "" np_thru_hole circle (at 2 0)(size 1 1)(drill 1)(layers "*.Mask")))
    (via (at 6 7)(size .6)(layers "B.Cu" "F.Cu")(net 1))""",
    )
    assert not b.components[0].pads
    assert [d.kind for d in b.drills] == ["slot_npth", "npth", "via"]
    assert b.drills[0].slot_outline and b.drills[0].center == point(8 * MM, -8 * MM)
    assert all(d.pad_id is None for d in b.drills)
    via = b.drills[-1]
    assert (via.start_layer_id, via.end_layer_id, via.drill_diameter_nm) == (1, 3, 250000)
    assert sum(layer.thickness_nm for layer in b.stackup.layers) == 1600000


def test_zone_mask_filter_and_retraced_islands(tmp_path):
    b = kicad(
        tmp_path,
        """(zone (layers "B.Mask" "F.Mask")(keepout (vias not_allowed))(polygon (pts (xy 1 1)(xy 2 1)(xy 1 2))))
    (zone (layers "B.Mask" "F.Cu")(keepout (vias not_allowed))(polygon (pts (xy 1 1)(xy 2 1)(xy 1 2))))
    (zone (layers "F.Cu" "B.Mask")(net 1)(filled_polygon (layer "B.Mask")(pts (xy 1 1)(xy 2 1)(xy 1 2)))
    (filled_polygon (layer "F.Cu")(pts (xy 1 1)(xy 1 2)(xy 2 2)(xy 2 1)(xy 1 1)
    (xy 5 1)(xy 5 2)(xy 6 2)(xy 6 1)(xy 5 1)(xy 1 1))))""",
    )
    assert len(b.keepouts) == 1 and b.keepouts[0].layer_ids == [1]
    assert len(b.copper) == 2 and all(poly(o).area == MM**2 and o.layer_id == 1 for o in b.copper)


def test_gerber_vector_rotation_and_clear_order():
    (pr,) = VectorLine(gn.MM, 1, 1, 0, 0, 10, 10).to_graphic_primitives((0, 0), 0, unit=gn.MM)
    shape = _shape(pr)
    assert (
        shape.hausdorff_distance(LineString([(0, 0), (10 * MM, 10 * MM)]).buffer(0.5 * MM, cap_style="flat"))
        < 0.001
    )
    clear = [gp.Rectangle(i, 0, 1, 4, 0, polarity_dark=False) for i in (-1, 0, 1)]
    film = _compose(list(enumerate([gp.Rectangle(0, 0, 6, 4, 0), *clear, gp.Rectangle(0, 0, 1, 1, 0)])))
    assert film.area == 13 * MM**2 and film.contains(Point(0, 0))


def test_mainboard_gerber():
    b = import_gerber_dir_to_board_ir(BOARDS / "mainboard4/Gerber_Main_Board_4_2026-12-21.zip")
    check(b)
    assert len(b.stackup.layers) == 7
    assert_artwork_only(b)
    assert Counter(o.layer_id for o in b.copper) == {1: 1190, 3: 282, 5: 182, 7: 1309}
    assert Counter(d.kind for d in b.drills) == {"via": 271, "pth_pad": 7, "slot_pth": 20}
    assert all(d.pad_diameter_nm > 0 for d in b.drills if d.kind == "via")
    assert (
        len(
            [
                row
                for row in map(json.loads, export_board_ir_to_easyeda(b).splitlines())
                if row[0] == "PAD" and row[9][0] == "SLOT"
            ]
        )
        == 20
    )


def test_inner_film_names():
    for name in ("main1", "pin2", "main1.gbr", "pin2.ger", "test-main1_Cu.gbr"):
        assert _role(name, b"") is None
    for name in ("sample-In2_Cu.ger", "sample-In2.Cu.gbr", "In2.ger", "InnerLayer2.G2"):
        assert _role(name, b"") == 2
    for name in ("L1.gbr", "L4.gbr", "board-L4.ger", "Silk_L1.gbr", "Mask_L2.gbr"):
        assert _role(name, b"") is None
    for (
        token
    ) in "silk mask paste assy assembly fab mech doc user drill dwg overlay legend keepout courtyard".split():
        assert _role(f"board-{token}_L2.gbr", b"") is None
        assert _role(f"board-{token}-In2_Cu.ger", b"") is None


def test_registration_tolerance_and_missing_via(tmp_path):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"
    (tmp_path / "board.gtl").write_text(
        header + "".join(f"X{x * 100000}Y100000D03*\n" for x in range(1, 6)) + "M02*\n"
    )
    (tmp_path / "board.gko").write_text(
        header + "X0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\nX0Y1000000D01*\nX0Y0D01*\nM02*\n"
    )
    path = tmp_path / "via.drl"
    data = "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\nX1.001Y1.0\nX2.01Y1.0\nX3.025Y1.0\nX4.0Y1.0\nX5.0Y1.0\nM30\n"
    path.write_text(data)
    b = import_gerber_dir_to_board_ir(tmp_path)
    assert len(b.drills) == 5 and all(d.pad_diameter_nm == 600000 for d in b.drills)
    path.write_text(data.replace("3.025", "3.026"))
    with pytest.raises(AssumptionViolation, match="matching flash"):
        import_gerber_dir_to_board_ir(tmp_path)


@pytest.mark.parametrize("name", CASES)
def test_real_easyeda_layer_and_cache_cases(name):
    if name == "L3-52":
        with pytest.raises(AssumptionViolation, match="Disconnected board outlines"):
            import_easyeda_to_board_ir(project(name))
        return
    b = import_easyeda_to_board_ir(project(name))
    check(b)
    assert len(b.stackup.layers) == 2 * CASES[name] - 1
    counts = Counter(o.layer_id for o in b.copper if o.kind == "track")
    assert all(counts[layer.layer_id] for layer in b.stackup.layers if layer.kind == "copper")
    codes = Counter(e.code for e in b.preflight_audit)
    if name == "L1-20":
        assert counts[3] >= 711 and counts[5] >= 499
    if name == "L3-56":
        assert codes["NON_PAD_LINK"] == 753 and codes["STALE_PAD_NET"] == 4
        assert sum(bool(d.component_id) and d.kind == "via" for d in b.drills) == 4
    if name == "L3-66":
        assert codes["REBOUND_PAD_NET"] == 2 and codes["STALE_PAD_NET"] == 0
        assert sum(bool(d.component_id) and d.kind == "via" for d in b.drills) == 13
        ir1 = next(c for c in b.components if c.refdes == "IR1")
        assert {p.pin_number: b.nets[p.net_id - 1].name for p in ir1.pads} == {"1": "$1N94", "2": "BAT_3.7V"}
    if name == "L3-94":
        pours = [poly(o) for o in b.copper if o.kind == "pour"]
        assert len(pours) == 13
        assert all(50 * MM < p.centroid.x < 150 * MM for p in pours)


def test_substrate_order():
    rows = [
        ("LAYER_PHYS", str(i), dict(layerId=i, zIndex=z, thickness=w), 0)
        for i, z, w in [
            (1, 4, 1.4),
            (15, 6, 1.4),
            (16, 8, 1.4),
            (2, 10, 1.4),
            (364, 7, 20),
            (362, 9, 30),
            (363, 5, 10),
        ]
    ]
    spec, ids = _layers(rows, [])
    assert ids == [1, 15, 16, 2]
    assert [layer.thickness_nm for layer in spec.layers if layer.kind == "dielectric"] == [
        254000,
        508000,
        762000,
    ]


def test_pin_zero_and_override(tmp_path):
    path = tmp_path / "zero.epcb"
    rows = [
        ["DOCTYPE", "PCB", "1.8"],
        ["NET", "GND"],
        ["NET", "COM"],
        ["POLY", "edge", 0, "", 11, 1, ["R", 0, 100, 100, 100, 0, 0]],
        ["PAD", "p", 0, "GND", 1, 0, 20, 40, 0, None, ["RECT", 20, 20], [], 0, 0, 0, 1],
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    override = ir.VoltageDomainMap(
        domains=[
            ir.VoltageDomainSpec(
                domain_id=i,
                name=str(i),
                net_ids=[i],
                min_voltage_mv=v,
                max_voltage_mv=v,
                nominal_voltage_mv=v,
            )
            for i, v in [(1, 5000), (2, 0)]
        ]
    )
    b = import_easyeda_to_board_ir(path, voltage_domains=override)
    assert [(n.is_power, n.is_ground) for n in b.nets] == [(True, False), (False, True)]
    assert b.components[0].pads[0].pin_number == "0"


def test_ambiguous_pad_link_not_discarded(tmp_path):
    path = tmp_path / "stale.epcb"
    rows = [
        ["DOCTYPE", "FOOTPRINT", "1.8"],
        ["HEAD", {"uuid": "f"}],
        ["PAD", "p", 0, "", 1, "1", 20, 40, 0, None, ["RECT", 20, 20], [], 0, 0, 0, 1],
        ["DOCTYPE", "PCB", "1.8"],
        ["POLY", "edge", 0, "", 11, 1, ["R", 0, 100, 100, 100, 0, 0]],
        ["COMPONENT", "c", 0, 1, 10, 10, 0, {"Footprint": "f"}],
        ["PAD_NET", "c", "1", "A", "old"],
        ["PAD_NET", "c", "1", "B", "other"],
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    with pytest.raises(AssumptionViolation, match="Unresolved PAD_NET"):
        import_easyeda_to_board_ir(path)


def test_missing_via_drill_no_default(tmp_path):
    with pytest.raises(AssumptionViolation, match="no drill diameter"):
        kicad(tmp_path, '(via (at 1 2)(size 0.7)(layers "F.Cu" "B.Cu")(net 1))')


def test_zone_area_tolerance_and_large_loss(tmp_path):
    # The small reversed loop at the corner changes area by 1 nm².
    b = kicad(
        tmp_path,
        """(zone (layer "F.Cu")(net 1)(filled_polygon (pts
        (xy 1 1)(xy 1 2)(xy 2 2)(xy 2 1)(xy 1 1)
        (xy .999999 1)(xy .999999 .999999)(xy 1 .999999)(xy 1 1))))""",
    )
    assert poly(b.copper[0]).area == MM**2
    with pytest.raises(AssumptionViolation, match="Ambiguous"):
        kicad(
            tmp_path,
            """(zone (layer "F.Cu")(net 1)(filled_polygon (pts
        (xy 1 1)(xy 1 2)(xy 2 2)(xy 2 1)(xy 1 1)
        (xy .5 1)(xy .5 .5)(xy 1 .5)(xy 1 1))))""",
        )


def test_slot_only_registration_export(tmp_path):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"
    (tmp_path / "sample.gtl").write_text(header + "X100000Y100000D03*\nX300000Y500000D03*\nM02*\n")
    (tmp_path / "sample.gko").write_text(
        header + "X0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\nX0Y1000000D01*\nX0Y0D01*\nM02*\n"
    )
    (tmp_path / "PTH.drl").write_text(
        "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\nX20.5Y21.0G85X21.5Y21.0\nX23.0Y24.5G85X23.0Y25.5\nM30\n"
    )
    board = import_gerber_dir_to_board_ir(tmp_path)
    assert [xy(o.center) for o in board.drills] == [(MM, MM), (3 * MM, 5 * MM)]
    path = tmp_path / "slots.epcb"
    path.write_text(export_board_ir_to_easyeda(board))
    restored = import_easyeda_to_board_ir(path)
    for before, after in zip(board.drills, restored.drills, strict=True):
        assert before.kind == after.kind == "slot_pth"
        assert (
            Polygon(list(map(xy, before.slot_outline))).hausdorff_distance(
                Polygon(list(map(xy, after.slot_outline)))
            )
            < 2
        )


def test_kicad10_inline_nets_forward_refs_and_domains(tmp_path):
    path = tmp_path / "inline.kicad_pcb"
    items = [
        '(segment(start 1 1)(end 2 1)(width 0.2)(layer "F.Cu")(net 7))',
        '(via(at 2 1)(size .6)(drill .3)(layers "F.Cu" "B.Cu")(net "Z"))',
        '(arc(start 1 2)(mid 2 3)(end 3 2)(width .3)(layer "F.Cu")(net "7"))',
        '(gr_arc(start 2 2)(mid 3 3)(end 4 2)(stroke(width .2))(layer "F.Cu")(net "Z"))',
        """(footprint "test"(layer "F.Cu")(at 4 4)
        (pad "1" smd rect(at 0 0)(size 1 1)(layers "F.Cu")(net 7 "Z"))
        (pad "" smd rect(at 0 0)(size 1 1)(layers "F.Paste"))
        (fp_poly(pts(xy 0 0)(xy 1 0)(xy 1 1))(fill solid)(layer "F.Cu")(net "Z")))""",
        """(zone(layer "B.Cu")(net "A")(polygon(pts(xy 1 1)(xy 8 1)(xy 8 8)))
        (filled_polygon(layer "B.Cu")(pts(xy 1 1)(xy 7 1)(xy 7 7))))""",
    ]
    for rows in (items, items[::-1], ['(net 7 "Z")', *items]):
        path.write_text(
            '(kicad_pcb(version 20260206)(gr_rect(start 0 0)(end 10 10)(layer "Edge.Cuts"))'
            + "".join(rows)
            + ")"
        )
        b = import_kicad_pcb_to_board_ir(path, explicit_voltage_mv={"A": 0, "Z": 3300})
        assert [(n.name, n.net_id) for n in b.nets] == [("7", 1), ("A", 2), ("Z", 3)]
        assert b.nets[2].is_power and b.nets[1].is_ground
        assert b.drills[0].net_id == b.components[0].pads[0].net_id == 3
        assert Counter((p.kind, p.net_id) for p in b.copper) == Counter(
            [("track", 3), ("arc", 1), ("arc", 3), ("region", 3), ("pour", 2)]
        )
        assert any(e.code == "STENCIL_APERTURE" for e in b.preflight_audit)
    with pytest.raises(AssumptionViolation, match="VoltageDomainMap"):
        import_kicad_pcb_to_board_ir(path, voltage_domains=ir.VoltageDomainMap(domains=[]))


def test_kicad10_bridged_holes_and_custom_anchor(tmp_path):
    b = kicad(
        tmp_path,
        """(footprint "X"(at 3 3)(layer "F.Cu")
    (pad "1" smd custom(at 0 0)(size 2 2)(layers "F.Cu")(net "A")
    (options(anchor rect))(primitives
    (gr_rect(start 1 0)(end 2 1)(fill yes))
    (gr_poly(pts(xy -1 0)(xy -2 0)(xy -2 1)(xy -1 1))(fill yes)))))
    (zone(layer "B.Cu")(net "A")(filled_polygon(pts
    (xy 0 0)(xy 1 1)(xy 2 1)(xy 2 2)(xy 1 2)(xy 1 1)(xy 0 0)
    (xy 10 0)(xy 8 1)(xy 9 1)(xy 9 2)(xy 8 2)(xy 8 1)(xy 10 0)
    (xy 10 10)(xy 0 10))))""",
    )
    assert len(b.copper[0].holes) == 2 and poly(b.copper[0]).area == 98 * MM**2
    assert Polygon([xy(p) for p in b.components[0].pads[0].polygon]).area == 6 * MM**2


def test_aux_origin_full_population_and_outlier(tmp_path):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"
    (tmp_path / "board.gtl").write_text(
        header + "".join(f"X{x * 100000}Y2100000D03*\n" for x in range(11, 15)) + "M02*\n"
    )
    (tmp_path / "board.gko").write_text(
        header
        + "X1000000Y2000000D02*\nX2000000Y2000000D01*\nX2000000Y3000000D01*\nX1000000Y3000000D01*\nX1000000Y2000000D01*\nM02*\n"
    )
    file = tmp_path / "board-PTH.drl"
    text = (
        "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\n" + "".join(f"X{x}.0Y1.0\n" for x in range(1, 6)) + "M30\n"
    )
    file.write_text(text)
    options = dict(
        fab_process_calibration=ir.FabProcessCalibration(trace_overetch_per_edge_nm=123),
        thermal_boundary=ir.ThermalBoundarySpec(ambient_temp_mk=312000),
    )
    b = import_gerber_dir_to_board_ir(tmp_path, **options)
    assert [xy(d.center) for d in b.drills] == [(x * MM, 21 * MM) for x in range(11, 16)]
    assert [e.code for e in b.preflight_audit if e.category == "out_of_magnitude_fixed"] == [
        "EXCELLON_AUX_ORIGIN_ALIGNED"
    ]
    for importer, path in (
        (import_gerber_dir_to_board_ir, tmp_path),
        (import_easyeda_to_board_ir, BOARDS / "l2_50.epro2"),
        (import_kicad_pcb_to_board_ir, IFA),
    ):
        base = importer(path)
        calibrated = importer(path, **options)
        assert base.model_copy(update=options) == calibrated
        assert ir.dumps_canonical_board_ir(base) != ir.dumps_canonical_board_ir(calibrated)
    for wrong in (text.replace("X5.0", "X11.0"), text.replace("X4.0", "X6.0")):
        file.write_text(wrong)
        with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
            import_gerber_dir_to_board_ir(tmp_path)


@pytest.mark.parametrize("name,count", [("stub_short", 1), ("filter", 99)])
def test_real_aux_origin_stacks(name, count):
    fab = DATA / "hardware_benchmarks" / "gerber2ems" / "examples" / name / "fab"
    if not fab.is_dir():
        pytest.skip("Gerber fixture not mounted")
    b = import_gerber_dir_to_board_ir(fab)
    assert len(b.drills) == count
    assert all(d.pad_diameter_nm >= d.drill_diameter_nm for d in b.drills)
    assert [e.code for e in b.preflight_audit if e.category == "out_of_magnitude_fixed"] == [
        "EXCELLON_AUX_ORIGIN_ALIGNED"
    ]


def _write_drill_stack(folder, rings, pads, plated, unplated=()):
    header = "%FSLAX45Y45*%\n%MOMM*%\n%ADD10C,0.6*%\nD10*\n"

    def coord(p):
        return f"X{p[0] * 100000}Y{p[1] * 100000}"

    edges = "".join(
        coord(ring[0]) + "D02*\n" + "".join(coord(p) + "D01*\n" for p in [*ring[1:], ring[0]])
        for ring in rings
    )
    (folder / "board.gko").write_text(header + edges + "M02*\n")
    (folder / "board.gtl").write_text(header + "".join(coord(p) + "D03*\n" for p in pads) + "M02*\n")
    for label, hits in (("PTH", plated), ("NPTH", unplated)):
        if hits:
            (folder / f"board-{label}.drl").write_text(
                "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\n"
                + "".join(f"X{x:.3f}Y{y:.3f}\n" for x, y in hits)
                + "M30\n"
            )


def test_aux_origin_uses_l_shaped_outline(tmp_path):
    # The original point is in the bounding box, in the missing arm of the L.
    ring = [(-5, -5), (10, -5), (10, 0), (0, 0), (0, 10), (-5, 10)]
    _write_drill_stack(tmp_path, [ring], [(-2, -2)], [(3, 3)])
    board = import_gerber_dir_to_board_ir(tmp_path)
    assert [xy(d.center) for d in board.drills] == [(-2 * MM, -2 * MM)]
    assert fix_count(board) == 1
    assert any(e.code == "EXCELLON_AUX_ORIGIN_ALIGNED" for e in board.preflight_audit)


def test_aux_origin_falls_back_to_flash_vote(tmp_path):
    ring = [(10, 20), (20, 20), (20, 30), (10, 30)]
    # Artwork is translated by (11,21), while its lower corner is (10,20).
    pads = [(12, 22), (13, 25), (17, 24)]
    _write_drill_stack(tmp_path, [ring], pads, [(1, 1), (2, 4), (6, 3)])
    board = import_gerber_dir_to_board_ir(tmp_path)
    assert [xy(d.center) for d in board.drills] == [(x * MM, y * MM) for x, y in pads]
    assert fix_count(board) == 1
    assert [e.code for e in board.preflight_audit if "ORIGIN" in e.code] == ["AUX_ORIGIN"]


def test_unplated_drill_in_cutout_rejected_after_registration(tmp_path):
    outer = [(0, 0), (10, 0), (10, 10), (0, 10)]
    cutout = [(4, 4), (6, 4), (6, 6), (4, 6)]
    _write_drill_stack(tmp_path, [outer, cutout], [(2, 2)], [(2, 2)], [(5, 5)])
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        import_gerber_dir_to_board_ir(tmp_path)


def _easyeda_log(rows):
    return "".join(
        json.dumps({"type": kind, "id": sid, "ticket": i}) + "||" + json.dumps(body) + "|\n"
        for i, (kind, sid, body) in enumerate(rows)
    )


def test_easyeda_placed_geometry_and_assembly_sidecars(tmp_path):
    fp = "a" * 32
    via = dict(centerX=5, centerY=10, holeDiameter=4, viaDiameter=8)
    line = dict(layerId=1, startX=1, startY=1, endX=10, endY=5, width=2, netName="local")
    rect = ["R", 0, 20, 15, 20, 0]
    rows = [
        ("DOCHEAD", "", dict(docType="FOOTPRINT", uuid=fp)),
        ("VIA", "v", dict(via, netName="local")),
        ("VIA", "contact", via),
        ("VIA", "named", dict(via, centerX=80, netName="direct")),
        (
            "PAD",
            "p",
            dict(
                layerId=1,
                num="EPAD",
                netName="local",
                centerX=5,
                centerY=10,
                defaultPad=dict(padType="RECT", width=20, height=22, radius=2.5),
            ),
        ),
        ("FILL", "f", dict(layerId=1, path=rect, netName="local")),
        ("POLY", "s", dict(layerId=1, path=rect, width=1, netName="local")),
        ("LINE", "l", line),
        ("ARC", "a", dict(line, angle=90)),
        ("FILL", "mask", dict(layerId=5, path=rect)),
        ("POLY", "cut", dict(layerId=11, path=["R", 50, 30, 30, 10, 0])),
        ("DOCHEAD", "", dict(docType="PCB")),
        ("BOARD", "edge", dict(path=["R", 0, 400, 400, 400, 0])),
        (
            "COMPONENT",
            "c",
            dict(x=100, y=100, angle=90, layerId=2, attrs={"Designator": "U1", "Footprint": fp}),
        ),
        ("FILL", "slot", dict(layerId=12, path=["R", 200, 250, 100, 20, 45])),
        *[
            ("FOOTPRINT_NET", json.dumps(["FOOTPRINT_NET", "c", "c" + child]), {"net": "board"})
            for child in "vpfsla"
        ],
    ]
    path = tmp_path / "package.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("Native_Project/project.epru", _easyeda_log(rows))
        archive.writestr(
            "Assembly/BOM_PCB_01_EN.csv",
            'Designator,Manufacturer Part,Supplier Part,Value\n"U1,U2",IC123,C333,buffer\n',
        )
        archive.writestr(
            "Assembly/Connectivity_EN.csv",
            "Board,Net,Component-Pin\nPCB_01,schematic,U1-EPAD\nPCB_01,schematic,U1-EPAD\n",
        )
    b = import_easyeda_to_board_ir(path)
    check(b)
    (c,) = b.components
    (pad,) = c.pads
    assert (c.part_id, c.has_soldermask_opening, c.is_tht) == ("IC123", True, False)
    assert pad.corner_radius_nm == 6350 and pad.is_thermal_pad
    assert c.thermal_pad_group_id == pad.logical_pin_group_id
    assert pad.layer_ids == [3] and pad.center == point(110 * 25400, 105 * 25400)
    names = {n.net_id: n.name for n in b.nets}
    assert names[pad.net_id] == "board" and "local" not in names.values()
    assert len(b.copper) == 7 and all(o.net_id == pad.net_id and o.layer_id == 3 for o in b.copper)
    vias = [d for d in b.drills if d.kind == "via"]
    assert [names[d.net_id] for d in vias] == ["board", "board", "direct"]
    assert all(d.component_id == c.component_id for d in vias)
    assert vias[0].center == vias[1].center == pad.center
    (link,) = b.contract.expected_net_pins
    assert names[link.net_id] == "schematic" and link.logical_pin_group_id == pad.logical_pin_group_id
    assert [s.width_nm for s in b.outline.milled_slots] == [254000, pytest.approx(508000, abs=1)]
    flat = tmp_path / "flat.epcb"
    flat.write_text(export_board_ir_to_easyeda(b))
    restored = import_easyeda_to_board_ir(flat)
    assert restored.components[0].pads[0].corner_radius_nm == pad.corner_radius_nm


def test_easyeda_rule_and_region_flags(tmp_path):
    rect = ["R", 0, 20, 15, 20, 0]
    rows = [
        ("DOCHEAD", "", dict(docType="PCB")),
        ("BOARD", "edge", dict(path=["R", 0, 400, 400, 400, 0])),
        ("LAYER", '["LAYER",15]', dict(use=True)),
        ("LAYER", '["LAYER",16]', dict(use=True)),
        ("RULE", '["RULE","SOLDER","Common"]', dict(ruleState="DEFAULT", ruleContext={"padTopExpan": 2})),
        (
            "PAD",
            "p",
            dict(
                layerId=1,
                num="1",
                netName="SIG",
                centerX=5,
                centerY=10,
                defaultPad=dict(padType="RECT", width=20, height=22),
            ),
        ),
        *[
            ("REGION", f"r{i}", dict(layerId=12, path=rect, prohibitType=flags))
            for i, flags in enumerate(
                [[], ["COMPONENT"], ["TRACK", "VIA", "PAD", "FILL", "PLANE", "COMPONENT"], ["COPPER"]]
            )
        ],
    ]
    path = tmp_path / "region.epru"
    path.write_text(_easyeda_log(rows))
    b = import_easyeda_to_board_ir(path)
    assert b.components[0].has_soldermask_opening
    assert b.contract.expected_net_pins == [ir.NetPinLink(net_id=1, component_id=1, logical_pin_group_id=1)]
    assert all(k.layer_ids == [1, 3, 5, 7] for k in b.keepouts)
    assert [k.prohibited_primitives for k in b.keepouts] == [
        ["tracks", "vias", "pads", "copperpour"],
        ["footprints"],
        ["tracks", "vias", "pads", "copperpour", "footprints"],
        ["copperpour"],
    ]
    assert b.keepouts[1].kind == "mechanical_keepout"


def _easyeda_shape(path, kind, layer, shape):
    rows = [
        ("DOCHEAD", "", dict(docType="PCB")),
        ("BOARD", "edge", dict(path=["R", 0, 400, 400, 400, 0])),
        (kind, "shape", dict(layerId=layer, path=shape)),
    ]
    path.write_text(_easyeda_log(rows))
    return import_easyeda_to_board_ir(path)


@pytest.mark.parametrize("kind,layer", [("FILL", 1), ("TEARDROP", 2), ("FILL", 12)])
def test_repair_requires_area_invariance(tmp_path, kind, layer):
    path = tmp_path / "repair.epru"
    # Equal lobes cancel to zero signed area. Unequal ones have nonzero signed area.
    for x in (10, 15):
        with pytest.raises(AssumptionViolation, match="area") as exc:
            _easyeda_shape(path, kind, layer, [0, 0, "L", x, 10, 0, 10, 10, 0, 0, 0])
        assert exc.value.hypothesis_id == HypothesisId.H01

    code = "SLOT_REPAIR" if layer == 12 else "SELF_INTERSECTION"
    collapsed = _easyeda_shape(path, kind, layer, [5, 5, "L", 10, 10, 5, 5])
    assert not collapsed.copper and not collapsed.outline.milled_slots and not collapsed.drills
    assert any(e.code == code and e.category == "out_of_magnitude_fixed" for e in collapsed.preflight_audit)

    spike = [0, 0, "L", 10, 0, 10, 10, 5, 10, 5, 12, 5, 10, 0, 10, 0, 0]
    board = _easyeda_shape(path, kind, layer, spike)
    check(board)
    (item,) = board.outline.milled_slots if layer == 12 else board.copper
    assert Polygon(list(map(xy, item.polygon))).equals(box(0, 0, 254000, 254000))
    assert any(e.code == code and e.category == "out_of_magnitude_fixed" for e in board.preflight_audit)
    if layer != 12:
        assert item.is_teardrop == (kind == "TEARDROP")


def test_outline_certification_guard(tmp_path):
    board = kicad(tmp_path, "")
    bridge = [point(*v) for v in [(0, 0), (2, 0), (4, 0), (6, 0), (4, 2), (4, 0), (2, 0), (0, 2)]]
    broken = board.model_copy(update={"outline": ir.BoardOutline(outer_ring=bridge)})
    with pytest.raises(AssumptionViolation, match="board outline"):
        certify(broken)


def test_missing_core_keeps_other_z_intervals():
    rows = [
        ("LAYER_PHYS", str(i), dict(layerId=i, zIndex=z, thickness=t, permittivity=3.7, lossTangent=0.013), 0)
        for i, z, t in [(1, 4, 1), (15, 6, 1), (16, 8, 1), (2, 10, 1), (364, 9, 20), (363, 5, 10)]
    ]
    log = []
    spec, _ = _layers(rows, log)
    cores = [layer for layer in spec.layers if layer.kind == "dielectric"]
    assert [c.thickness_nm for c in cores] == [254000, 736400, 508000]
    assert cores[-1].er_ppm == 3700000 and cores[-1].tan_delta_ppm == 13000
    assert [e.affected_ids for e in log if e.code == "ASSUMED_DIELECTRIC"] == [[4]]


@pytest.mark.parametrize("name,counts", [("L3-73", [429, 217, 513]), ("L3-83", [127, 16])])
def test_easyeda_project_scope(name, counts):
    path = project(name)
    with pytest.raises(AssumptionViolation, match="Expected one PCB"):
        import_easyeda_to_board_ir(path)
    result = import_easyeda_project_to_board_irs(path)
    assert len({b.board_id for b in result}) == len(counts)
    assert [len(b.contract.expected_net_pins) for b in result] == counts
    for b in result:
        check(b)
        assert not any(e.code == "UNRESOLVED_CONNECTIVITY" for e in b.preflight_audit)


@pytest.mark.parametrize("name", ["L6-151", "L4-125", "L2-29", "L6-150", "L2-27", "L3-80"])
def test_easyeda_corpus_geometry(name, tmp_path):
    if name == "L2-27":
        with pytest.raises(AssumptionViolation, match="Disconnected board outlines"):
            import_easyeda_to_board_ir(project(name))
        return
    b = import_easyeda_to_board_ir(project(name))
    check(b)
    assert Polygon(list(map(xy, b.outline.outer_ring))).is_valid
    if name == "L6-151":
        vias = [d for d in b.drills if d.kind == "via" and d.component_id]
        assert len(vias) == len({d.source_id for d in vias}) == 162
        assert all(d.net_id and d.via_template_id for d in vias)
        assert len(b.outline.milled_slots) == 33 and len(b.contract.expected_net_pins) == 2011
        assert any(k.layer_ids == [1, 3, 5, 7] for k in b.keepouts)
        assert all(Polygon(list(map(xy, k.polygon))).is_valid for k in b.keepouts)
        assert any(e.code == "SLOT_CLIPPED" and "ie29941" in e.detail for e in b.preflight_audit)
        edge = Polygon(list(map(xy, b.outline.outer_ring)))
        assert all(edge.covers(Polygon(list(map(xy, s.polygon)))) for s in b.outline.milled_slots)
        flat = tmp_path / "l6.epcb"
        flat.write_text(export_board_ir_to_easyeda(b))
        restored = import_easyeda_to_board_ir(flat)
        assert len(restored.drills) == len(b.drills)
        assert restored.outline.milled_slots == b.outline.milled_slots
    elif name == "L3-80":
        assert not any(c.source_id == "ie243" for c in b.copper)
        assert any(
            "collapsed TEARDROP ie243" in e.detail and e.category == "out_of_magnitude_fixed"
            for e in b.preflight_audit
        )
    elif name == "L4-125":
        assert len(b.contract.expected_net_pins) == 246
        assert any(e.code == "STROKED_PROFILE" for e in b.preflight_audit)
    elif name == "L2-29":
        assert {
            o.source_id: b.nets[o.net_id - 1].name
            for o in b.copper
            if o.source_id.startswith("e161/") and o.net_id
        } == {"e161/e3": "$2N134", "e161/e4": "OUT_B+"}
    elif name == "L6-150":
        # Cross-check radius against the fab macro diameter (mm), independently of the importer.
        with ZipFile(project(name)) as archive:
            raw = archive.read(next(n for n in archive.namelist() if n.endswith("_Gerber.zip")))
            with ZipFile(BytesIO(raw)) as gerber:
                assert b"RoundRect,0.0675X" in gerber.read("Gerber_TopLayer.GTL")
        assert {p.corner_radius_nm for c in b.components for p in c.pads if p.shape == "roundrect"} == {33750}
        assert sum(e.code == "SELF_INTERSECTION" for e in b.preflight_audit) == 3
        assert all(poly(o).is_valid for o in b.copper if o.polygon)
        assert not any(e.code == "GRID_INTERSECTION" for e in b.preflight_audit)


def test_kicad_keepout_individual_flags(tmp_path):
    flags = ("tracks", "vias", "pads", "copperpour", "footprints")

    def rule(denied):
        values = "".join(f"({f} {'not_allowed' if f == denied else 'allowed'})" for f in flags)
        return f'(zone (layers "*.Cu")(keepout {values})(polygon(pts(xy 1 1)(xy 2 1)(xy 2 2))))'

    b = kicad(tmp_path, "".join(rule(key) for key in (*flags, None)))
    assert [k.prohibited_primitives for k in b.keepouts] == [[f] for f in flags]
    assert b.keepouts[-1].kind == "mechanical_keepout"


@pytest.mark.parametrize(
    "path,pours", [("mhz_inverter/MHz_Inverter_Design_2.kicad_pcb", 0), ("buck_dcdc/buck_dcdc.kicad_pcb", 6)]
)
def test_kitherm_rule_areas(path, pours):
    source = DATA / "hardware_benchmarks/kitherm/examples" / path
    if not source.exists():
        pytest.skip("KiTherm fixture not mounted")
    b = import_kicad_pcb_to_board_ir(source)
    check(b)
    assert sum(bool(c.body_outline) for c in b.components) >= 50
    assert sum(k.owner_component_id is not None for k in b.keepouts) == (0 if pours else 4)
    assert Counter(tuple(k.prohibited_primitives) for k in b.keepouts) == Counter(
        {
            ("copperpour",): pours,
            ("tracks", "vias", "pads", "copperpour"): 4,
        }
    )


def test_kicad_metadata_shapes_and_peg(tmp_path):
    b = kicad(
        tmp_path,
        """
    (footprint "QFN" (at 10 10 90)(layer "B.Cu")(property "Reference" "U1")(property "Value" "IC42")
      (fp_rect(start 0 0)(end 3 4)(layer "B.CrtYd"))
      (fp_rect(start 0 0)(end 1 1)(layer "B.Fab"))
      (pad "1" smd roundrect (at 0 0)(size 1.23 2)(roundrect_rratio 0.125)(layers "B.Cu" "B.Mask")(pinfunction "EPAD")(net 1))
      (pad "1" smd trapezoid (at 2 0 90)(size 2 1)(rect_delta 0 0.4)(layers "B.Cu")(net 1))
      (pad "" np_thru_hole oval (at 3 0 45)(drill oval 1.2 0.6)(size 1.2 0.6)(layers "*.Cu" "*.Mask")))
    (footprint "Other" (at 20 20)(layer "F.Cu")(property "LCSC" "C123")
      (fp_line(start 0 0)(end 2 0)(layer "F.Fab"))
      (fp_line(start 1 0)(end 2 0)(layer "F.Fab"))
      (fp_line(start 2 0)(end 2 1)(layer "F.Fab"))
      (fp_line(start 2 1)(end 0 0)(layer "F.Fab"))
      (pad "2" smd rect (at 0 0)(size 1 2)(layers "F.Cu" "F.Mask")(property pad_prop_heatsink)))
    (footprint "J" (at 20 10)(layer "F.Cu")(property "Datasheet" "spec.pdf")
      (pad "1" thru_hole oval (at 0 0)(size 3 2)(drill oval 2 1)(layers "*.Cu")(net 2)))
    """,
    )
    u, c, j = b.components
    assert [u.part_id, c.part_id, j.part_id] == ["IC42", "C123", "spec.pdf"]
    assert Polygon(list(map(xy, u.body_outline))).equals(box(10 * MM, -10 * MM, 11 * MM, -9 * MM))
    assert Polygon(list(map(xy, c.body_outline))).equals(
        Polygon([(20 * MM, -20 * MM), (22 * MM, -20 * MM), (22 * MM, -21 * MM)])
    )
    assert c.pads[0].is_thermal_pad and c.thermal_pad_group_id == c.pads[0].logical_pin_group_id
    assert u.has_soldermask_opening and c.has_soldermask_opening and not j.has_soldermask_opening
    assert not u.is_tht and j.is_tht
    assert u.pads[0].is_thermal_pad and u.pads[0].corner_radius_nm == 153750
    trap = u.pads[1]
    assert trap.shape == "polygon" and len(trap.polygon) == 4
    assert Polygon(list(map(xy, trap.polygon))).area == 2 * MM**2
    assert len(set(y for x, y in map(xy, trap.polygon))) == 4
    assert [link.net_id for link in b.contract.expected_net_pins] == [1, 2]
    (slot,) = b.outline.milled_slots
    assert slot.width_nm == 600000 and slot.polygon == b.drills[0].slot_outline and not slot.plated
    assert any(e.code == "ASSUMED_DIELECTRIC" for e in b.preflight_audit)


def test_kicad_prunes_only_unused_rings(tmp_path):
    b = kicad(
        tmp_path,
        """
    (layers (0 "F.Cu" signal)(1 "In1.Cu" signal)(2 "In2.Cu" signal)(31 "B.Cu" signal))
    (footprint "X"(at 5 5)(layer "F.Cu")
      (pad "1" thru_hole circle(at 0 0)(size 1 1)(drill .4)(layers "In1.Cu" "F.Cu" "In2.Cu" "B.Cu")(remove_unused_layers)(keep_end_layers)(net 1))
      (pad "2" thru_hole circle(at 3 0)(size 1 1)(drill .4)(layers "*.Cu")(remove_unused_layers yes)(keep_end_layers no)(net 1))
      (pad "3" thru_hole circle(at 6 0)(size 1 1)(drill .4)(layers "*.Cu")(remove_unused_layers no)(net 1)))
    (segment(start 5 5)(end 8 5)(width .2)(layer "In2.Cu")(net 1))
    (segment(start 5 5)(end 8 5)(width .2)(layer "In1.Cu")(net 2))
    (segment(start 20 5)(end 24 5)(width .2)(layer "In1.Cu")(net 1))
    """,
    )
    assert [p.layer_ids for p in b.components[0].pads] == [[1, 5, 7], [5], [1, 3, 5, 7]]
    assert all((d.start_layer_id, d.end_layer_id) == (1, 7) for d in b.drills)


@pytest.mark.parametrize("example", ["differential", "stub_short"])
def test_gerber2ems_measured_stack(example):
    path = DATA / "hardware_benchmarks/gerber2ems/examples" / example / "fab"
    if not path.is_dir():
        pytest.skip("Gerber2EMS fixture not mounted")
    b = import_gerber_dir_to_board_ir(path)
    check(b)
    dielectrics = [layer for layer in b.stackup.layers if layer.kind == "dielectric"]
    assert (dielectrics[0].thickness_nm, dielectrics[0].er_ppm, dielectrics[0].tan_delta_ppm) == (
        120000,
        4180000,
        20000,
    )
    assert len(dielectrics) == 3
    codes = Counter(e.code for e in b.preflight_audit)
    assert codes["STACKUP_JSON"] == 1
    if example == "differential":
        assert [layer.thickness_nm for layer in dielectrics] == [120000, 1200000, 120000]
        assert codes["ASSUMED_DIELECTRIC"] == 0
    else:
        assert codes["ASSUMED_DIELECTRIC"] == 2 and codes["ASSUMED_STACKUP"] == 1


def test_gerber_roles_plating_and_layer_specific_flashes(tmp_path):
    for name in ("c.gp2", "c.gl2", "L2.gbr", "X-L2_Cu.ger", "c.L2"):
        assert _role(name, b"") == 2
    assert _role("x.gtl", b"%TF.FileFunction,Soldermask,Top*%") is None
    assert _role("x.gbl", b"%TF.FileFunction,Copper,L2,Inr*%") == 1
    assert _role("x.gbl", b"%TF.FileFunction,Profile,NP*%") == "edge"
    _write_drill_stack(tmp_path, [[(0, 0), (10, 0), (10, 10), (0, 10)]], [(1, 1), (2, 2)], [(1, 1)], [(2, 2)])
    for label, kind in (("NPTH", "PLATED"), ("PTH", "NON_PLATED")):
        path = tmp_path / f"board-{label}.drl"
        path.write_text(path.read_text().replace("T01C", f";TYPE={kind}\nT01C"))
    top = tmp_path / "board.gtl"
    (tmp_path / "wrong.gtl").write_text(
        "%TF.FileFunction,Copper,L2,Bot*%\n" + top.read_text().replace("0.6", "0.4")
    )
    b = import_gerber_dir_to_board_ir(tmp_path)
    check(b)
    assert {o.layer_id for o in b.copper} == {1, 3}
    assert {d.center.x_nm: d.kind for d in b.drills} == {MM: "npth", 2 * MM: "pth_pad"}
    assert next(d for d in b.drills if d.kind == "pth_pad").pad_diameter_nm == 600000


def test_profile_priority_and_empty_profile_rejection(tmp_path):
    _write_drill_stack(tmp_path, [[(0, 0), (10, 0), (10, 10), (0, 10)]], [(1, 1)], [])
    gko = tmp_path / "board.gko"
    raw = gko.read_text()
    gm1 = tmp_path / "board.gm1"
    gm1.write_text(raw.replace("X1000000", "X3000000"))
    (tmp_path / "board.gme").write_text(raw.replace("X1000000", "X2000000"))
    assert _role("board.GME", b"") is None
    b = import_gerber_dir_to_board_ir(tmp_path)
    assert max(p.x_nm for p in b.outline.outer_ring) == 10 * MM
    gko.write_text(raw.split("X0Y0D02")[0] + "M02*\n")
    b = import_gerber_dir_to_board_ir(tmp_path)
    assert max(p.x_nm for p in b.outline.outer_ring) == 30 * MM
    gm1.unlink()
    with pytest.raises(AssumptionViolation, match="outline"):
        import_gerber_dir_to_board_ir(tmp_path)


@pytest.mark.parametrize("hit", [(-0.15, 2), (-0.01, 2), (4.01, 5)])
def test_unplated_center_must_be_in_material(tmp_path, hit):
    outer = [(0, 0), (10, 0), (10, 10), (0, 10)]
    cutout = [(4, 4), (6, 4), (6, 6), (4, 6)]
    _write_drill_stack(tmp_path, [outer, cutout], [(1, 1)], [(1, 1)], [hit])
    with pytest.raises(CandidateViolation, match="outside board"):
        import_gerber_dir_to_board_ir(tmp_path)


@pytest.mark.parametrize("plating", ["PTH", "NPTH"])
def test_slot_registration_checks_route(tmp_path, plating):
    _write_drill_stack(tmp_path, [[(0, 0), (10, 0), (10, 10), (0, 10)]], [(1, 1)], [])
    (tmp_path / f"{plating}.drl").write_text(
        "M48\nMETRIC,LZ,000.000\nT01C0.3\n%\nT01\nX-0.5Y1.0G85X2.5Y1.0\nM30\n"
    )
    with pytest.raises(CandidateViolation, match="Slot .*outside board"):
        import_gerber_dir_to_board_ir(tmp_path)


def test_castellation_requires_flash_for_every_edge_bore(tmp_path):
    interior = [(i, 1) for i in range(1, 6)]
    hits = [*interior, (0, 2)]
    ring = [(0, 0), (10, 0), (10, 10), (0, 10)]
    _write_drill_stack(tmp_path, [ring], interior, hits)
    with pytest.raises(CandidateViolation, match="edge flash"):
        import_gerber_dir_to_board_ir(tmp_path)
    (tmp_path / "board-PTH.drl").rename(tmp_path / "via.drl")
    with pytest.raises(AssumptionViolation, match="matching flash"):
        import_gerber_dir_to_board_ir(tmp_path)
    _write_drill_stack(tmp_path, [ring], hits, [])
    board = import_gerber_dir_to_board_ir(tmp_path)
    assert len(board.drills) == len(hits)
    assert all(d.kind == "via" and d.pad_diameter_nm == 600000 for d in board.drills)


def test_gerber_ipc_and_probe_sidecars(tmp_path):
    _write_drill_stack(tmp_path, [[(0, 0), (10, 0), (10, 10), (0, 10)]], [(1, 1), (2, 2)], [(2, 2)])
    # Force the bottom layer through the clear-polarity composer.
    (tmp_path / "board.gbl").write_text(
        (tmp_path / "board.gtl").read_text().replace("M02*", "%LPC*%\nX400000Y400000D03*\nM02*")
    )
    (tmp_path / "stackup.json").write_text(
        json.dumps(
            {
                "layers": [
                    {"name": "F.Cu", "type": "copper", "thickness": 0.035},
                    {"name": "core", "type": "core", "thickness": 0.25, "epsilon": 4.2},
                    {"name": "B.Cu", "type": "copper", "thickness": 0.035},
                ]
            }
        )
    )
    (tmp_path / "FlyingProbeTesting.json").write_text(
        json.dumps(
            {
                "lengthUnit": "mm",
                "pins": {
                    "fields": ["PIN_X", "PIN_Y", "LAYER", "NET_NAME"],
                    "rows": [[1, 1, "T", "TOP"], [1, 1, "B", "BOT"]],
                },
            }
        )
    )
    record = f"317{'PWR':<14}   {'U1':<6}-{'2':<4} D0300PA00X+002000Y+002000X0600Y0600R000 S0"
    (tmp_path / "net.d356").write_text(f"P  UNITS CUST 1\n{record}\n999\n")
    b = import_gerber_dir_to_board_ir(tmp_path)
    check(b)
    assert_artwork_only(b)
    assert b.stackup.layers[1].thickness_nm == 250000
    assert any(e.code == "STACKUP_JSON" for e in b.preflight_audit)
    assert {o.layer_id for o in b.copper} == {1, 3} and len(b.drills) == 1


def test_easyeda_free_mask_artwork_matches_face_and_position(tmp_path):
    rows = [
        ("DOCHEAD", "", {"docType": "PCB"}),
        ("BOARD", "edge", {"path": ["R", 0, 200, 200, 200, 0]}),
        ("FILL", "opening", {"layerId": 6, "path": ["R", 40, 60, 20, 20, 0]}),
    ]
    for i, (layer, x) in enumerate([(1, 50), (2, 50), (2, 110)]):
        rows.append(
            (
                "PAD",
                str(i),
                dict(
                    layerId=layer,
                    centerX=x,
                    centerY=50,
                    num="1",
                    defaultPad=dict(padType="RECT", width=20, height=20),
                ),
            )
        )
    file = tmp_path / "masks.epru"
    file.write_text(_easyeda_log(rows))
    b = import_easyeda_to_board_ir(file)
    assert [c.has_soldermask_opening for c in b.components] == [False, True, False]


@pytest.mark.parametrize(
    "material,er,loss", [("RO4350B", "3.66", None), ("FR4", "4.4", 20000), ("RO4350B", "4.1", None)]
)
def test_kicad_thin_core_is_not_an_easyeda_template(tmp_path, material, er, loss):
    board = kicad(
        tmp_path,
        f"""
        (setup (stackup
          (layer "F.Cu" (type "copper") (thickness 0.035))
          (layer "dielectric 1" (type "core") (material "{material}") (thickness 0.32) (epsilon_r {er}))
          (layer "B.Cu" (type "copper") (thickness 0.035))))
    """,
    )
    core = board.stackup.layers[1]
    assert (core.thickness_nm, core.er_ppm, core.tan_delta_ppm) == (320000, round(float(er) * MM), loss)
    assert not any(e.code == "S133" for e in board.preflight_audit)
    if loss is None:
        assert any(e.code == "UNKNOWN_LOSS_TANGENT" and e.affected_ids == [2] for e in board.preflight_audit)


@pytest.mark.parametrize(
    "material,er,loss,cu",
    [
        ("FR4", 3_799_999, None, 35_000),
        ("FR-4", 5_000_001, None, 35_000),
        ("RO4350B", None, None, 35_000),
        ("FR4", 4_400_000, 3700, 35_000),
        ("FR4", 4_400_000, 20_000, 800_000),
    ],
)
def test_s133_rejects_non_template_properties(material, er, loss, cu):
    log = []
    result = stack(
        log,
        [
            ("F.Cu", True, cu, None, None),
            (material, False, 320000, er, loss),
            ("B.Cu", True, cu, None, None),
        ],
    )
    assert result.layers[1].thickness_nm == 320000
    assert result.layers[1].tan_delta_ppm == loss
    assert not any(e.code == "S133" for e in log)


def test_layer12_slot_clipping_and_single_export(tmp_path):
    path = tmp_path / "slots.epru"
    for x in (-30, -20):
        with pytest.raises(AssumptionViolation, match="outside board"):
            _easyeda_shape(path, "FILL", 12, ["R", x, 50, 20, 40, 0])
    board = _easyeda_shape(path, "FILL", 12, ["R", -15, 50, 20, 40, 0])
    (slot,) = board.outline.milled_slots
    (drill,) = board.drills
    assert slot.width_nm == drill.drill_diameter_nm == 5 * 25400
    assert xy(drill.center) == (63500, 30 * 25400)
    assert Polygon(list(map(xy, slot.polygon))).equals(box(0, 10 * 25400, 5 * 25400, 50 * 25400))
    out = tmp_path / "flat.epcb"
    out.write_text(export_board_ir_to_easyeda(board))
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r[0], r[4]) for r in rows if r[0] in ("POLY", "FILL")] == [("POLY", 11), ("FILL", 12)]
    flat = import_easyeda_to_board_ir(out)
    assert flat.outline.milled_slots == [slot] and not flat.outline.cutouts
    assert len(flat.drills) == 1 and flat.drills[0].center == drill.center


def test_certify_rejects_invalid_keepout_and_body_outline(tmp_path):
    board = kicad(
        tmp_path,
        """
        (footprint "X" (at 10 10) (layer "F.Cu") (property "Reference" "U1"))
        (zone (layer "F.Cu")(keepout (vias not_allowed))
          (polygon (pts(xy 0 0)(xy 10 0)(xy 10 10)(xy 0 10))))
    """,
    )
    bow = [point(0, 0), point(3, 3), point(0, 3), point(3, 0)]
    ko = board.keepouts[0].model_copy(update={"polygon": bow})
    with pytest.raises(AssumptionViolation, match="keepout"):
        certify(board.model_copy(update={"keepouts": [ko]}))
    body = board.components[0].model_copy(update={"body_outline": [point(i, 0) for i in range(3)]})
    with pytest.raises(AssumptionViolation, match="body_outline"):
        certify(board.model_copy(update={"components": [body]}))


def test_easyeda_courtyard_and_bottom_polygon_mask(tmp_path):
    rect = ["R", 0, 20, 20, 20, 0]
    fp = "a" * 32
    rows = [
        ("DOCHEAD", "", dict(docType="FOOTPRINT", uuid=fp)),
        ("POLY", "bad", dict(layerId=48, path=[0, 0, "L", 5, 5, 0, 0])),
        ("POLY", "good", dict(layerId=48, path=rect)),
        ("REGION", "keep", dict(layerId=6, path=rect)),
        (
            "PAD",
            "p",
            dict(
                layerId=1,
                num="1",
                centerX=10,
                centerY=10,
                netName="N",
                defaultPad=dict(padType="POLYGON", path=rect),
            ),
        ),
        ("DOCHEAD", "", dict(docType="PCB")),
        ("BOARD", "edge", dict(path=["R", 0, 200, 200, 200, 0])),
        ("COMPONENT", "c", dict(x=100, y=100, layerId=2, attrs={"Footprint": fp})),
    ]
    path = tmp_path / "courtyard.epru"
    for expansion, opened in [(-10, False), (-2, True)]:
        path.write_text(
            _easyeda_log(
                [
                    *rows,
                    (
                        "RULE",
                        '["RULE","SOLDER","Common"]',
                        dict(ruleState="DEFAULT", ruleContext={"padTopExpan": 1, "padBotExpan": expansion}),
                    ),
                ]
            )
        )
        board = import_easyeda_to_board_ir(path)
        (comp,) = board.components
        assert len(comp.body_outline) == 4 and comp.body_outline[0] != comp.body_outline[-1]
        assert comp.has_soldermask_opening is opened
        assert any(e.code == "DEGENERATE_COURTYARD" for e in board.preflight_audit)


def test_legacy_easyeda_preserves_non_fr4_material(tmp_path):
    rows = [
        ["DOCTYPE", "PCB", "1.8"],
        ["BOARD", ["R", 0, 100, 100, 100, 0]],
        ["LAYER_PHYS", 1, None, 1.4, None, None, 1],
        ["LAYER_PHYS", 361, "RO4350B", 12.6, None, None, 1],
        ["LAYER_PHYS", 2, None, 1.4, None, None, 1],
    ]
    path = tmp_path / "rogers.epcb"
    path.write_text("\n".join(map(json.dumps, rows)))
    b = import_easyeda_to_board_ir(path)
    core = b.stackup.layers[1]
    assert (core.name, core.thickness_nm, core.tan_delta_ppm) == ("RO4350B", 320040, None)
    assert not any(e.code == "S133" for e in b.preflight_audit)


def test_fabrication_body_precedes_audited_courtyard():
    from preflight_library.kicad_gerber_importer import _body_outline

    fab = box(0, 0, 9_900_000, 6_500_000)
    courtyard = box(0, 0, 11_100_000, 7_000_000)
    log = []
    lines = {"F.Fab": [fab.exterior], "F.CrtYd": [courtyard.exterior]}
    assert Polygon(map(xy, _body_outline(lines, False, log, 7))).equals(fab)
    assert not log
    lines.pop("F.Fab")
    assert Polygon(map(xy, _body_outline(lines, False, log, 7))).equals(courtyard)
    assert [(row.code, row.affected_ids) for row in log] == [("COURTYARD_FALLBACK", [7])]


def test_kicad_fab_joined_body_and_tab():
    from preflight_library.kicad_gerber_importer import _body_outline

    lines = {
        "F.Fab": [
            box(0, 0, 6_220_000, 6_500_000).exterior,
            box(6_220_000, 1_000_000, 7_220_000, 5_500_000).exterior,
        ],
        "F.CrtYd": [box(-MM, -MM, 9 * MM, 8 * MM).exterior],
    }
    body = Polygon(map(xy, _body_outline(lines, False)))
    assert body.bounds == (0, 0, 7_220_000, 6_500_000)
    assert body.area == 6_220_000 * 6_500_000 + 1_000_000 * 4_500_000
