# 1-Page Macro Architecture Map — Blank Slate PCB Simulator

## 1. System Intent (`R`)
* **Primary Outcome:** A pure, task-agnostic, deterministic PCB physics simulator + pre-flight board/parts library producing trustworthy R&D training signal across our full 152-board gamut (2L–6L+, up to 2,000+ vias) inside self-contained Docker environments (Linux x86-64 `ovh-pcb` + Mac ARM64 Colima).
* **Explicit Scope Boundary:** RL task definitions, agent tool limits, 60-second episode checkpoints, retries, and reward/shaping formulas live **outside** this repository and call our pure simulator API.
* **Hard Operating Laws:** Zero silent fallbacks, zero dual-authority files, external OS kill switches (`--network none`), bit-exact replay per certified platform, decomposed error bars on every measurement, and isolated policy switches (`fidelity_mode`, `error_bar_gating` hook).
* **Permanent Scoreboard:** `tests/intent_witnesses/` (starting with `L2-50` severed-via controls + 449-row real lab-hardware corpus + red-team physical failure fixtures).

## 2. Macro Topology (6 Strictly Acyclic Bounded Subsystems across 2 Planes)

```mermaid
flowchart LR
    Raw["Offline Raw EasyEDA / KiCad / Gerber + Official & Unofficial Models"] --> B1["B1: Pre-Flight Importer & Verified Parts Library (D-01)"]
    B1 -- "Clean BoardIR + VerifiedPartClosure (H-01, H-02)" --> B6["B6: Hermetic Execution Supervisor (D-06)"]
    Caller["External RL Harness / CLI (Strict Full BoardIR JSON)"] --> B6
    B6 -- "StrictBoardIRToken (H-04)" --> B2["B2: Geometry Compiler & Physical Lowerer (D-02)"]
    B2 -- "ExactFabView + PhysicalTopologyGraph (H-05)" --> B3["B3: Buildability, Connectivity & Safety (D-03)"]
    B2 -- "SolverGeometryViews + Topology (H-05)" --> B4["B4: Passive EM & Thermal Field Extractor (D-04)"]
    B4 -- "FieldModel + ErrorBounds (H-03, H-06)" --> B5["B5: Coupled Operating-Point Simulator (D-05)"]
    B5 -. "CoupledIterationState (via B6)" .-> B4
    B3 -- "BuildFacts" --> B6
    B5 -- "PhysicsMetrics" --> B6
    B6 -- "Sealed FactsBundle + Renders" --> Ext["External RL Verifier / Scorer (Outside Repo)"]
```

## 3. Multi-Dimensional Subsystem Contracts ($G_A \subseteq A_B$)

| Producer -> Consumer | Wire Schema / Boundary Type | Quality / Accuracy Floor | p99 Target Budget | Max Cost / Run | Governing Bet |
| :--- | :--- | :--- | ---: | ---: | :--- |
| `Raw -> B1` | `schemas/board_ir.v1` + `part_bundle.v1` (`VerifiedPartClosure`) | Human texture kept; out-of-magnitude fixed; 100% behavioral part test | `600,000 ms` (offline) | `$0.50` | `H-01@v1`, `H-02@v1` |
| `Caller/B6 -> B2` | `schemas/board_ir.v1` (`StrictBoardIRToken`) | Strict Canonical JSON, integer nm, `0` floats, `0` runtime repair | `200 ms` (decode) | `$0.001` | `H-04@v1` |
| `B2 -> B3/B4` | `schemas/canonical_board.v1` (`CanonicalMetalBoard`) | `0` topology delta, `100%` `M0–M6` invariance, `23/23` `H_1` catch | `8,000 ms` | `$0.01` | `H-05@v1` |
| `B3 -> B6` | `schemas/build_facts.v1` (`VerifiedBuildFacts`) | `0` FN on shorts/opens/severed terminals/2.5D slots/DTI/THT | `8,000 ms` | `$0.01` | `H-08@v1` (local) |
| `B4 -> B5` | `schemas/field_model.v1` (`QualifiedFieldModel`) | KCL `<=1e-7`, thermal `<=1e-6`, calibrated DC/SI/3D + error bars | `60,000 ms` (2D) | `$0.05` | `H-03@v1`, `H-06@v1` |
| `B5 -> B6` | `schemas/physics_metrics.v1` (`CoupledMetrics`) | Picard `<=1e-3 K`, JEDEC 2R/DELPHI, `0` `R_theta_JA` / phantom current | `30,000 ms` (2D) | `$0.03` | `H-11@v1` (local) |
| `B6 -> External` | `schemas/facts_bundle.v1` (`SealedFactsBundle`) | `100%` ID accounting, OS kill switches, deterministic per platform | `120,000 ms` (2D) | `$0.10` | `H-07@v1`, `H-12@v1` |

## 4. Active Macro World-Simplifications (`6 / 7` Cap)
* **`H-01@v1` (Pre-Flight Texture vs. Corruption Split):** Pre-Flight fixes out-of-magnitude CAD/BOM/stackup corruption while preserving realistic human texture; online engine never auto-repairs.
* **`H-02@v1` (Unified Upfront Verified Parts Library):** One upfront verification effort (official + unofficial R&D sources) qualifies datasheets, `ngspice`, `IBISCHK`, and `scikit-rf` frequency networks before simulation.
* **`H-03@v1` (Decomposed Error Bars + Isolated Gating Switch):** Every measurement reports `E_total`; smooth continuous rewards stay default with a clean zero-blast-radius switch for error-bar gating in external scorers.
* **`H-04@v1` (Full Canonical JSON `BoardIR` Authority):** Single integer-nm, integer-ID Canonical JSON file (no dual `.epcb2`/`layout.json`, no premature patch layer) keeps the simulator pure and stateless.
* **`H-05@v1` (Three-View Integer-nm Copper Lowering):** Clipper2 integer metal + pre-subtraction PTH checks + `1 nm` CW-complex witness keeps fab DFM and solver views topology-identical.
* **`H-06@v1` (Isolated 2D/3D Switch + Deterministic Cropped 3D ROI):** Proven 2D + deterministic cropped 3D ROI controlled by one isolated per-domain switch (`fidelity_mode`), scalable to 2,000+ vias.
