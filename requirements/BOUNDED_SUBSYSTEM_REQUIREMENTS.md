# Bounded-Subsystem Design Requirements Specification

**Project:** Blank Slate PCB Simulator (`blank-slate-pcb-simulator`)
**Synthesized From:** 4-day forensic audit (Dec 25–29, 2026) + 5 blind cross-model panelists (`4 × GPT-6.3 Astra` + `1 × Gemini`)
**Status:** Draft Requirements for Chief Architect Review (Zero Implementation Code Written)

---

## Executive Plain-English Summary

1. **What this document defines:** Every single requirement for the new PCB simulator and RL verifier, organized strictly into **7 self-contained, bounded subsystems** across **3 trust planes** (Offline Authoring -> Online Hermetic Physics -> Pure Scoring), with zero circular dependencies.
2. **Why this structure matters:** Over the last 4 days, mixing wild-CAD repair, dual orchestration spines, 86-module circular imports, and dual-file submissions (`.epcb2` + `layout.json`) caused 163 confirmed reward-hacking exploits, 0/20 solid end-to-end thermal scenarios, and unmergeable branches. Because **we control both sides** (the pre-packaged QA'd/QC'd RL environment + component library AND the simulator/verifier), we move all messy CAD/vendor curation offline and lock the online simulator behind a single, un-hackable typed design contract.
3. **What evidence backs it:** 449 deduplicated real lab-hardware measurements (13 corpora), 220 red-team attacks (163 confirmed), 45 Watchdog cascading blind spots, 14 empirical solver micro-tests (`BP-1A..6B`), 246 generality experiments, 226 RL task-factory evaluations, and 30 surface-area classical-vs-AI benchmarks.
4. **What remains unverified:** Every proposed latency/memory envelope and new subsystem contract is a **design target to qualify**, not yet built or measured. Two hardware domains remain public data deserts (pulsed transient IR/thermocouple with full CAD; dense 4L/6L via-array Kelvin DC with full CAD).
5. **What decisions need your call:** 6 explicit open trade-offs (certified hard-zero vs. RL shaping score, V1 grading domains, wire format JSON vs. CBOR / full-state vs. delta, OEM licensing hosting vs. clean-room models, latency classes, classical-baseline veto) listed in [KEEP_REPLACE_RETIRE_AUDIT.md](../audit/KEEP_REPLACE_RETIRE_AUDIT.md#part-2-open-panelist-disagreements--founder-decision-queue).

---

## Architectural Topology: 3 Trust Planes, 7 Bounded Subsystems (Strictly Acyclic)

```text
PLANE 1: OFFLINE AUTHORING & COMMERCIAL QA/QC (Messy world stays here)
┌────────────────────────────────────────────────────────────────────────┐
│ B1: Offline Environment & Component Compiler (env-compiler)           │
│     EasyEDA/KiCad/Gerber -> Curated Seed + PartBundle + Typed DSL     │
│     + 12-Gate Release Qualification -> Signed QualifiedTaskPackage    │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Immutable, content-addressed
                                    │ QualifiedTaskPackage (Public + Private)
PLANE 2: ONLINE HERMETIC PHYSICS CORE (Deterministic, Zero Guessing)
┌───────────────────────────────────▼────────────────────────────────────┐
│ B6: Hermetic Execution Supervisor & Episode Ledger (supervisor)        │
│     Orchestrates B2 -> B3 -> B4 <-> B5 via warm Docker JSONL pipes     │
│     Enforces budgets, retries, exact accounting, append-only ledger    │
│                                                                        │
│   B2: Trusted Candidate Compiler & Physical Lowerer (candidate-comp)   │
│       Typed DesignSolution + TaskPackage -> CanonicalBoard + Witness   │
│                         │                                              │
│          ┌──────────────┴──────────────┐                               │
│          ▼                             ▼                               │
│   B3: Buildability, Connectivity   B4: Passive EM & Thermal Field      │
│       & Safety Verifier                Extractor (DC/Th/PDN/SI/RF)     │
│       (Exact raw metal, DFM,           (2D FEM/FV/TEM + 3D Elmer/      │
│        geodesic creepage, locks)        Palace/openEMS + Error Bounds) │
│                                        │                               │
│                                        ▼                               │
│                                    B5: Coupled Operating-Point &       │
│                                        Circuit/Thermal Simulator       │
│                                        (ngspice, IBIS, skrf, Picard)   │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Authenticated FactsBundle
                                    │ (Zero missing keys, 3-part Error)
PLANE 3: PURE VERIFICATION & ANTI-GAMING SCORING (Zero Solvers / Zero CAD)
┌───────────────────────────────────▼────────────────────────────────────┐
│ B7: Pure Deterministic Verifier & Anti-Gaming Scorer (verifier)        │
│     (FactsBundle + FrozenRubric) -> ScoreReceipt (<50 ms, pure stdlib) │
└────────────────────────────────────────────────────────────────────────┘
```

### Universal Laws Binding ALL 7 Subsystems (Non-Negotiable)
1. **Strictly Acyclic Package Graph:** Each subsystem (`B1`–`B7`) is an isolated Python package sharing ONLY passive schema definitions (`schemas/`). Zero sibling imports, zero eager `__init__.py` re-exports, zero function-local import cycles — mechanically rejected by CI. *(Electrothermal iteration is driven externally by `B6` passing immutable temperature state snapshots between `B4` and `B5`.)*
2. **Closed-World Accounting:** Every subsystem reconciles `Expected_IDs == Verified_IDs ∪ Failed_IDs ∪ Held_IDs ∪ Contract_Excluded_IDs` (pairwise disjoint). Silent truncation (`max_rails=3`, `max_ic_thermal=5`), silent `except: pass`, and `status="ok"` with missing required metrics are hard errors.
3. **Disjoint Typed Error Namespaces (Zero Blame Conflation):** Keep simulator/world-assumption breaches strictly separated from agent design faults and host infrastructure faults:
   * `AssumptionViolation (H-01..H-14)`: Simulator or world-simplification breach (triggers architectural alarm, never silently blamed on the agent).
   * `CandidateViolation (CV-*)`: Agent design/submission fault (`CV-SCHEMA`, `CV-TAMPER`, `CV-COMPLEXITY`, `CV-OPEN`, `CV-SHORT`, `CV-DFM`, `CV-ISOLATION`, `CV-THERMAL-RUNAWAY`) -> `0` retries, deterministic `0.0` score.
   * `InfraViolation (IV-*)`: Host/container outage, worker health-check failure, canary crash, or replay hash drift (`IV-OUTAGE`, `IV-REPLAY-DRIFT`, `IV-ACCOUNTING`) -> bounded identical-input retry, then `EVALUATOR_FAILURE` quarantine.
4. **Bit-Exact Determinism on Certified Worker Profile:** Pinned container image digest, CPU architecture, thread count, seeds, normalized polygon winding, and canonical serialization. Timestamps/wall-clock live in separate telemetry, never inside deterministic fact bytes.
5. **Two-Sided Conservative Error-Envelope Gating:** Every graded physical metric exposes `E_total = E_numerical + E_model + E_dimensional + E_input`. Earning performance credit requires `meaningful_difference > 2 * E_total` and `100%` corner rank stability; passing any safety, hard-limit, or non-regression gate requires worst-case `observed ± E_total` to lie strictly inside the limit.

---

## Bounded Subsystem Requirements (`B1` through `B7`)

---

### B1: Offline Environment & Component Compiler (`env-compiler`, Plane 1)

* **Single Responsibility:** Ingest raw real-world boards, schematics, BOMs, datasheets, and vendor models offline; clean, normalize, qualify, license-check, and compile them into an immutable, content-addressed `QualifiedTaskPackage` split physically into a **Public Workbench Pack** (agent-visible seed, authorized edit space, nominal `operating_cases`, `VoltageDomainMap`, target specs, `PartBundle` public views) and a **Private Grading Pack** (hidden test corners, rubric weights & `min_metric_coupling` qualification receipts, baseline facts, reference solution).
* **Explicitly Out of Scope:** Online candidate grading, runtime CAD repair, agent runtime execution, reward computation on agent rollouts.
* **Typed Inputs / Outputs:**
  * *Inputs:* Raw CAD sources (EasyEDA Pro `.epro2`/`.epcb2`, KiCad `.kicad_pcb`/`.kicad_sch`, Gerber/Excellon), BOM CSV, raw vendor PDFs/SPICE/IBIS/Touchstone stored in `~/PCB-Data/private-oem/`, typed task author specification (`F0_TYPED_DSL`), board-family split registry.
  * *Outputs:* Signed, content-addressed `QualifiedTaskPackage` (`canonical_seed`, `schematic_and_terminal_contract`, `authorized_design_space`, `material_and_stackup_contract`, `operating_cases`, `qualified_component_closure` of `PartBundle`s, `required_observable_manifest`, `accuracy_and_resource_profiles`, `public_workbench_manifest`, `private_baseline_and_rubric`, `qualification_receipt`).
* **Key Functional Requirements:**
  1. **Offline-Only Messy CAD Absorption:** All EasyEDA quirks (`ambiguous_cache` orphan pours, `<50 µm` dummy SMD drills, `S133`/`S154`/`S155` stackup traps, `quad_segs=48` circles, stroked borders, BOM contradictions) and KiCad/Gerber aux-origin drill alignment are resolved and human/QA-verified **once offline**, or the seed board is quarantined before packaging.
  2. **Pre-Compiled, Behavioral-Qualified Component Library (`PartBundle`):** Every admitted part specifies exact MPN, package, multi-pad logical pin groups (`resolve_pad_group()`), 3D mechanical/shield height envelope, polarity, operating limits, thermal paths (`r_theta_jc_bot`, `r_theta_jb` — never relying on bare `R_theta_JA`), RF keepout/ground polarity, and non-forgeable provenance tier (`vendor_verified`, `datasheet_extracted`, `bounded_family_prior` [screening-only], `explicit_hold`).
     * Datasheet extraction uses **Method B2** (text page-router + multimodal vision) with mandatory package-specific verification (preventing `TLV757P` cover-vs-SOT23 and wrong-category PDF swaps).
     * SPICE models require transitive `.subckt` closure, `$CDNENCSTART`/`.control`/`shell` security scan, and **behavioral `ngspice 44.2` fixtures** (polarity, DC op, startup, load-step, protection — never syntax-only promotion).
     * IBIS files pass official **IBISCHK** + electrical V-I/V-t checks and compile explicit `(part, pin, model_selector, Vcc, direction, corner)` endpoints with `[POWER Clamp]` `Vcc - Vpin` handling.
     * Touchstone `.sNp` files pass `scikit-rf 2.3.0` ingestion, UTF-8 comment hygiene, per-port reference impedance, Kurokawa passivity check, and explicit frequency validity bands.
     * **Rights Gate:** Every asset carries an explicit redistribution/deployment rights tag (`redistributable`, `hosted_internal_only`, `restricted`). Zero un-cleared OEM blobs may enter a shipped customer container.
  3. **Typed Task Authoring (`F0_TYPED_DSL`) & Independent Blind QA:** Every task is authored in typed DSL (never freeform prose), de-identified across all artifacts (`memorization_score <= 0.25`), assigned to a family-locked split (`dev/screen/confirm/holdout` via SHA-256 + title + IC Jaccard `>= 0.60`), and passes an isolated blind red-team critique-and-revise gate (`>= 3.0/5.0` on leakage, shortcut resistance, fairness).
  4. **12-Gate Commercial Release Qualification:** A package transitions `DRAFT -> CURATED -> QUALIFIED -> SEALED -> RELEASED` only after passing end-to-end in the exact shipped container:
     1. Reference geometry & pin-level schematic verification.
     2. 5 mandatory controls: `oracle == 1.0`, `alt_symmetric == 1.0` (180° flip + split traces + $S_k \wr S_2$ passive swap), `noop == 0.0`, `tamper == 0.0`, `drc_clean_electrical_fail < 1.0`.
     3. `>= 24` randomized semantics-preserving equivalence rewrites.
     4. Replay of all applicable historical exploits (`EX-001..EX-11801`).
     5. Candidate-sensitivity proof (every rewarded observable moves monotonically on a targeted mutant).
     6. 3-corner (`±20%`) ranking stability & `meaningful_difference > 2 * E_total`.
     7. Zero budget-cap hits in qualification.
     8. Three cold executions with byte-identical artifacts.
     9. Public-image isolation & zero-leakage scan (no private rubric, answer key, or unauthorized OEM blobs).
     10. Blind Red-Team QA (`>= 3.0/5.0`).
     11. Frontier difficulty calibration (`5–45%` pass band, `<10%` infra friction) + classical-baseline non-triviality check (pending Founder Decision #6).
     12. Immutable release receipt & family-split lock.
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/qualified_task_package.v1` + `schemas/part_bundle.v1`.
  * *Quality Floor:* `0` false-green releases; `100%` control/equivalence pass; `0` un-cleared OEM assets in public packs.
  * *Latency / Resource:* `<= 10 min` packaging per task (`4 CPU / 8 GiB`, excluding separate qualification/calibration solves).
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-01` (offline curation resolves wild CAD before packaging), `H-02` (every graded part parameter has verified provenance & target-matched rights: `rights_tag == redistributable` for public/shipped packs; `provenance_tier in {vendor_verified, datasheet_extracted}` for graded observables), `H-03` (observable-specific qualification). Emits `AssumptionViolation(H-01..H-03)` on any unverified provenance stamp, rights mismatch, or failed release control.
* **Black-Box Verification:** Replay the 3 external-QC-rejected `entropyorder` failure modes (decoupled sim, missing pin-level netlist, 84 unrouted nets scoring `0.57`) and the 6 quarantined `rd_factory` tasks — all must fail release qualification loudly.

---

### B2: Trusted Candidate Compiler & Physical Lowerer (`candidate-compiler`, Plane 2)

* **Single Responsibility:** Decode the single agent-controlled submission (`DesignSolution` / `DesignDelta`), verify edit permissions against the frozen `QualifiedTaskPackage`, execute **Canonical Physical Lowering** from typed design primitives to physical metal, independently verify physical topology, and emit an immutable `CanonicalBoard` + `CompilationWitness`.
* **Explicitly Out of Scope:** Wild CAD dialect parsing, runtime CAD auto-repair, guessing net roles or stackups, physics solving, scoring.
* **Standardized RL Submission Contract (Eliminating Split-Brain Forever):**
  * **Single Authority:** Agents edit inside the workbench (Python SDK, visual HTML/CAD preview, optional local manufacturing-only DRC) and submit ONE length-prefixed, canonical typed payload (exact wire encoding CBOR vs. canonical JSON + full-state vs. delta per Founder Decision #2).
  * **Strict Primitive Types:** Checked **integer nanometres** (`x_nm`, `y_nm`, `width_nm`, `rotation_mdeg`); **package-assigned integer IDs** for every component instance, logical pin, physical pad, net, layer, and via template. Zero floating-point inputs, zero display-name electrical semantics (kills Greek `'GΝD'` homoglyphs), zero archives/ZIPs/symlinks, zero agent-supplied stackup/material/solver/operating fields, zero implicit defaults.
  * **Generated Exports Only:** EasyEDA, KiCad, Gerber, and HTML visual previews are one-way *generated exports* from `CanonicalBoard` — never accepted as a second grading authority.
  * **Hard Size & Solver-Derived Complexity Caps (Pre-Allocation):** Global ceiling `<= 8 MiB` wire payload, `<= 100,000` editable objects, `<= 500,000` total vertices, nesting depth `<= 12` — **tightened automatically per task to stay strictly inside active `B4` solver budgets** (e.g., `<= 4,500` effective OCC verts whenever `pdn-3d` is active). Exceeding task complexity limits fails loud in Gate 1/2 as `CV-COMPLEXITY` (zero retries, score `0.0`), preventing complexity-weaponization attacks against Gate 3 solvers.
* **Canonical Physical Lowering & 3-View Output:**
  * Preserves analytic arcs inside `ExactFabView` (for exact arc/circle clearances in `B3`), OR applies a single declared `< 0.1 µm` pre-Clipper2 chord tolerance witnessed explicitly in `B3` margins.
  * Checks **cross-net plated-barrel dead shorts BEFORE drill subtraction** using solid conductive discs of radius `r_drill_outer` with closed-set (`distance == 0`) contact (preventing a zero-antipad PTH from collapsing to a 0-area ring or `1 nm` gap).
  * Performs **exact integer polygon Booleans (Clipper2)** for per-`(layer, net)` copper union *before* subtracting plated/non-plated drills and slots (preserving `100%` of plated annuli as proven on MB4's `1,180/1,180` rings).
  * Resolves logical `PortAndTerminalSpecs` (`(component_id, logical_pin_group_id)`) dynamically onto actual moved pad coordinates on `CanonicalBoard` (bounded by `authorized_design_space`).
  * Emits **three strictly separated views** sharing immutable object lineage:
    1. `ExactFabView`: Unmodified exact copper, drills, slots, pads, keepouts, 3D component envelopes (zero simplification, zero repair — sole input to `B3`).
    2. `PhysicalTopologyGraph`: Independently reconstructed 3D conductor components (including per-component physical attachment flags) via pad/via supernodes, plated THT barrel bridging, and **Exact-Lattice 2.5D CW-Complex + `H_1` Topology Witness (`1 nm` resolution)** — passed to `B3`, `B4`, and `B5`, catching `23/23` destructive mutations.
    3. `SolverGeometryViews`: Bounded, witnessed geometry projections (2D sheets, 3D bore-preserving solids, two-zone displacement-bounded RF-ROI de-chording) carrying an exact `GeometryApproximationWitness` (`shorts_delta` signed — never `max(0, ...)` clamped; `0` shorts/opens delta; bounded area/width drift **AND `max_inter_conductor_gap_delta_nm`** across all solver views to prevent differential/coupling gap distortion).
  * **Zero Runtime Repair:** Any invalid geometry, out-of-bounds edit, or unauthorized footprint/stackup change emits `CandidateViolation` (`CV-SCHEMA`/`CV-TAMPER`/`CV-COMPLEXITY`) — never silently patched.
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/design_solution.v1 -> schemas/canonical_board.v1 + compilation_witness.v1`.
  * *Quality Floor:* `0` unauthorized topology deltas; `100%` invariance under harmless collinear splits/redraws (`M0–M6` metamorphic suite); `100%` catch rate on exact-lattice mutation suite (`23/23`).
  * *Latency / Resource:* Decode & permission check `<= 200 ms / 256 MiB`; physical lowering & topology witness `<= 5–8 s / 2 GiB / 2 CPU`.
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-04` (closed typed decision grammar covers authorized task edits), `H-05` (exact-nm Clipper2 + pre-subtraction PTH check + `1 nm` CW-complex + `max_inter_conductor_gap_delta_nm` preserve physical metal without sliver/gap distortion). Emits `CV-TAMPER`/`CV-SCHEMA`/`CV-COMPLEXITY` for candidate faults and `AssumptionViolation(H-04/H-05)` on internal witness discrepancies.
* **Black-Box Verification:** Metamorphic `M0–M6` clean-4L suite (off-center trace landing, dual USB-C ties, multi-drop T-junctions, arcs), `23/23` exact-lattice destructive mutations, `12 µm` sliver short preservation (`BP-6A`), plus independent geometry reconstruction cross-check (defeating Pre-Mortem Attack #1: compiler split-brain).

---

### B3: Buildability, Connectivity & Safety Verifier (`buildability`, Plane 2)

* **Single Responsibility:** Verify physical manufacturability (DFM), exact pin-level schematic connectivity, fixed terminal-group reachability, mechanical/3D body clearances, manufacturer RF exclusion floors, and IEC electrical clearance/creepage on `ExactFabView` + `PhysicalTopologyGraph` — with zero physics guessing and zero reward math.
* **Explicitly Out of Scope:** Field/circuit solving, CAD simplification, net-name regex guessing, reward weights.
* **Typed Inputs / Outputs:**
  * *Inputs:* `CanonicalBoard` (`ExactFabView` + `PhysicalTopologyGraph`), `FabRuleDeck` (from `TaskPackage`), `SchematicAndTerminalContract`, `VoltageDomainMap` (explicitly authored in `B1` — never inferred from net names!), `ExclusionVolumeSpecs`.
  * *Outputs:* `BuildFacts` (structured per-rule pass/fail/counts, exact offending object IDs, connected-component map per required source/load/return terminal group, signed clearance/creepage margins).
* **Key Functional Requirements:**
  1. **Pin-Level Connectivity, Symmetry Quotients & Fixed Terminal Reachability:** Independently compare `PhysicalTopologyGraph` against `SchematicAndTerminalContract` at the logical-pin & pad-group level (`resolve_pad_group()`), respecting declared **`pin_equivalence_classes` ($S_2$, e.g., non-polarized 2-pin MLCC/resistor 180° flips)** and **`instance_equivalence_groups` ($S_k$, identical parallel passives)** so `alt_symmetric` passes cleanly. Verify **every** required source, load, and return terminal group is physically connected to its assigned pins before any solver runs (permanently closing `EX-10601` via-deletion probe collapse and `EX-003` unrouted-net cheating).
  2. **Explicit Voltage Domains, 2.5D Insulation Graph, Solid DTI & Floating-Metal Bridging (`BP-5A`):** Consume explicit authored `VoltageDomainMap` and galvanic barrier specs (permanently retiring `_MAINS_NET_RE`). Separate **solid Distance Through Insulation (`DTI`)** across dielectric layers from **2.5D surface-and-wall creepage and routed air clearance** connecting Top, Bottom, and exposed inner-layer edges across every milled slot and board outline (validated via `maximum_inscribed_circle`, never GEOS negative-buffering). Enforce **IEC floating-metal bridging**: every unassigned copper pour, shield, or mechanical conductor inside an isolation barrier subtracts its projected span from clearance/creepage.
  3. **Complete Fabrication & Mechanical DFM (`STRtree` indexed):** Enforce versioned `FabRuleDeck` (min trace width, trace/pad/pour clearance, board-edge clearance, drill-to-drill spacing, plated annular ring, soldermask dam, floating copper stubs, wired NC pins, cross-side THT-pin vs. opposite-side component body collision `W-04`, exact self-launch exclusion exemption `W-18`, fail-safe denylist never allowing allowlist suppression of shorts/HV `EX-4105`).
  4. **Manufacturer RF Exclusion Volume Floor:** Enforce sourced antenna/crystal keepout zones as permanent independent design constraints regardless of whether 3D EM runs (`H-03@v2`), respecting ceramic patch ground-plane polarity (`W-16`).
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/build_facts.v1`.
  * *Quality Floor:* `0` false negatives on shorts, opens, severed terminals, rotated/MultiPolygon slots, or wired NC pins; `< 1 µm` geometric agreement with analytic fixtures.
  * *Latency / Resource:* `<= 3–8 s / 2 GiB / 2 CPU` (spatial-indexed `STRtree`, bounded query work).
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-08` (authored voltage domains, symmetry classes, 2.5D surface-and-wall graph, DTI separation, and floating-metal bridging capture layout-level DFM/insulation rules without net-name regexes; full 3D enclosure safety certification remains out of scope). Emits `CV-OPEN`/`CV-SHORT`/`CV-DFM`/`CV-ISOLATION` for candidate defects and `AssumptionViolation(H-08)` on missing voltage domains or unvalidated slot grooves.
* **Black-Box Verification:** `L2-50` severed-via control (`EX-10601`), `L2-21` bare `L`/`N` HV + rotated 35° slot (`EX-5801`, `BP-5A`), `12 µm` sliver short (`BP-6A`), cross-side THT collision (`W-04`), wired NC pin (`EX-004c`), floating stub (`EX-010b`), ceramic patch polarity (`W-16`).

---

### B4: Passive Electromagnetic & Thermal Field Extractor (`field-extractor`, Plane 2)

* **Single Responsibility:** Extract passive physical models (DC conductance, thermal conductance networks, 2D transmission-line RLGC, 3D static M/C matrices, 3D full-wave S-parameters/patterns) from `CanonicalBoard.SolverGeometryViews` and `MaterialState` strictly for the observables, ports, and fidelity profiles declared in the `FrozenPhysicsContract`.
* **Explicitly Out of Scope:** Active nonlinear device behavior (`B5`), guessing terminals or stackups, heuristic solver downgrades, reward scoring (`B7`), custom unvalidated FDTD/VectorFit hacks.
* **Typed Inputs / Outputs:**
  * *Inputs:* `CanonicalBoard` (`SolverGeometryViews` + `PhysicalTopologyGraph`), `MaterialState`, optional `CoupledIterationState` (`schemas/coupled_state.v1`: `temperature_field`, `device_power_map`, `spatial_joule_heat_map`, `iteration_idx`, `max_iterations`, `damping_alpha`, `residual_K` passed via `B6`), resolved `PortAndTerminalSpecs` (dynamically bound by `B2` to logical `(component_id, logical_pin_group_id)`), `ExtractionPlan` (explicit solver ID, fidelity profile, tolerances, budgets).
  * *Outputs:* `FieldModel` (conductance/M/C/RLGC/S-parameter matrices or spatial thermal fields) + `ExtractionDiagnostics` (mesh stats, solver residuals, conservation checks, `GeometryApproximationWitness`, decomposed uncertainty `(E_numerical, E_dimensional)`).
* **Sub-Engine Standards & Hardware-Backed Invariants:**
  1. **DC Conduction (`dc-2d` / `dc-3d`):**
     * *2D Primary:* `scikit-fem 12.0.2` P1 conducting-sheet FEM with **budgeted, locally refined Gmsh 2D meshing** (replacing hanging GEOS CDT which caused `25/30` DC timeouts), full source/load pad groups (`dc.load_ties`), finished-bore plating thickness with **`barrel_only=True` default** (proven on 74 Kelvin `atx/padne` rows to cut `-19..-38%` bias), reusable sparse factorizations, optional bounded far-field macro-via reduction (`<0.2%` error), and Q1 variational bounds. Reports per-via current & local `J_max` (IPC-2152 screening).
     * *3D Reference:* `Gmsh 4.13.1` (`shapely.normalize`, `RandomFactor=1e-9`, `RandomSeed=1`, `NumThreads=1` — `BP-1C`) + `ElmerSolver 26.1` (`Umfpack`/`SPQR`/`CHOLMOD`, driven copper only excluding `J ≡ 0` passive islands) + independent 3D `scikit-fem` cross-check.
     * *Conservation Gate:* Normalized KCL & integrated Joule power residual `<= 1e-7`; zero global fab calibration hacks (`E076`/`E190`).
  2. **Thermal Conduction (`thermal-2d` / `thermal-3d`):**
     * *2D Primary:* Directional in-plane layered finite-volume conduction (eliminating `W-31` `160–320×` isotropic Cu smearing across parallel traces), distributed heat injection across physical pad groups (`resolve_pad_group()`), material-specific surface emissivity (`Cu=0.15 / FR4=0.90` proven on `TI AN-1520`), cached `MMD_AT_PLUS_A` factorization or `jacobi_cg` (`26.3×` speedup, `BP-3C`), tangent `J^T` radiation sensitivity (`BP-3D`), and `<5 ms` Lee–Song–Au–Moran spreading trigger (banning Muzychka stretch `BP-3B`).
     * *3D Reference:* `Gmsh 4.13.1` conformal meshes (banning broken `Elmer` Mortar BC `E042–E043`) + `ElmerSolver 26.1` (`Umfpack`/`SPQR` for sliver resilience `BP-3E`) multi-IC pad-flux conduction (`HEAT_BALANCE_TOL <= 1e-6`).
     * *Strict Qualification Rule:* Thermal grading is **regime-gated** (e.g., cold-plate vs. still-air qualified separately) and never claims 2D validity where 2D→3D discrepancy exceeds `E_dimensional` (`+7.2..+35.8 K` observed on commercial boards).
  3. **PDN / PI Extraction (`pdn-3d` / `pdn-cached-multiport`):**
     * Primary grading authority is **AWS Palace `0.20.0`** 3D magnetostatic `M` + electrostatic `C` (retiring analytical `L`/`C` estimates which erred `3.8×–19×` in both directions and `2×–11×` low on `C`), with `div J_s = 0` clipped ports (`BP-1A`), `nt=1` OpenMP thread per MPI rank (`BP-1B`), symmetric outer-foil ports, exact terminal-pair differential reduction (never Maxwell `C[0,0]`), and explicit convergence + local field checks (`rc=0` + energy parity alone are **banned** as acceptance criteria!).
     * **Fixed-Port Offline Multiport Cache:** When a task locks board copper and only changes component values/choices, pre-extract the passive multiport once in `B1` and pass to `B5` for `8.5 ms` Schur-complement evaluation (invalidated automatically if any copper/via/material changes).
  4. **Signal Integrity (`si-2d`):**
     * Primary grading authority is **cached 2D quasi-TEM `scikit-fem` RLGC cross-sections** (retiring hand-coded microstrip/CBCPW formulas as primary authority after the `+29.6%` `4*h` bug `route.py:449`; verified to `0.088–0.223 dB` `|S21|` MAE on 0.1–14 GHz `ZiadHatab` mTRL). Must include differential companions, actual nearest reference plane(s) (`min` not `max` on dual stripline), neighboring coplanar copper, dielectric loss, and plane-discontinuity detection (escalating discontinuities/stubs rather than pretending 1D uniformity).
  5. **3D RF / Full-Wave EM (`rf-3d`):**
     * Primary grading authority is **`openEMS 0.0.35` + `CSXCAD` + `nf2ff`** (retiring custom Yee FDTD `rf.py` & unverified CuPy path). Requires two-zone displacement-bounded `rf_roi` de-chording (`<= 2%` `|ΔZ0/Z0|`), symmetric dual-Yee H-probe with `>= 7.36`-cell PML clearance (`BP-2A`), deterministic fixed-step stopping (replacing wall-clock `endCriteria` polling), loss-aware passivity (`||S||_2 <= 1 + tol`), reciprocity checks, and explicit support for DC-shorted shunt feeds (`TI SWRA117D` / grounded stubs — lifting the blanket `shorted through port` block).
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/field_model.v1 + extraction_diagnostics.v1`.
  * *Quality Floor:* Hardware-calibrated within declared regime bounds (DC `<= 10%` median on qualified families; uniform SI `<= 0.3 dB` `|S21|` MAE; blind patch RF `<= 3.5%` `f_res`; KCL/Joule `<= 1e-7`, thermal energy `<= 1e-6`, `Palace` residual + local field gates).
  * *Latency / Resource:* Fast 2D path `<= 60 s / 3 GiB / 2 CPU`; 3D Elmer `<= 120 s / 8 GiB / 1.2M tets`; 3D Palace `<= 120 s / 8 GiB / 6,000 OCC verts`; 3D openEMS `<= 300 s / 8 GiB / 1.2M cells`.
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-06` (2D sheet/FV/TEM models remain valid only inside their declared dimensional error envelope), `H-09` (budgeted Gmsh 2D DC + `barrel_only=True`), `H-10` (pinned deterministic 3D Elmer/Palace/openEMS configurations). Emits `AssumptionViolation(H-06/H-09/H-10)` on solver divergence/port overhang/drift and `CV-COMPLEXITY` or `IV-OUTAGE` on budget/worker faults.
* **Black-Box Verification:** Full 449-row real lab-hardware benchmark suite (`atx/padne`, `KiTherm`, `ZiadHatab`, `HWU`, `gerber2ems`, `LC-Linkous`), plus `BP-1A..5A` micro-tests (Palace `0.15 mm` overhang divergence trap, Gmsh byte-exact hash, openEMS PML clearance, `4*h` GCPW regression).

---

### B5: Coupled Operating-Point & Circuit/Thermal Simulator (`operating-sim`, Plane 2)

* **Single Responsibility:** Combine passive `FieldModel` (`B4`) with pre-qualified `PartBundle` models (`B1`) and fixed `OperatingCases` to compute board-level operating points, PDN impedance sweeps, SI waveforms, and coupled electrothermal junction temperatures — with zero CAD parsing and zero heuristic defaults.
* **Explicitly Out of Scope:** CAD geometry, meshing, field extraction (`B4`), model scraping/qualification (`B1`), scoring (`B7`).
* **Typed Inputs / Outputs:**
  * *Inputs:* `FieldModel`, `PhysicalTopologyGraph` (with per-component physical attachment flags from `B2` to enforce zero current/heat on disconnected passives/ICs), `QualifiedComponentClosure` (`PartBundle[]`), `OperatingCases` (fixed currents, bipolar/signed voltages, ambient temperature, boundary conditions, load waveforms), previous `CoupledIterationState` (`schemas/coupled_state.v1`, if coupled).
  * *Outputs:* `PhysicsMetrics` (typed values + SI units + per-metric `(E_numerical, E_model, E_dimensional, E_input)` + conservation/convergence residuals) + updated `CoupledIterationState`.
* **Key Functional Requirements:**
  1. **Native Frequency-Domain Networks (`scikit-rf 2.3.0`):** Assemble PDN and SI cascades directly in the frequency domain using sampled Touchstone networks, **direct bilinear `S→Y`** (`<= 5.56e-16` error on singular series caps, `BP-4A`), per-port reference impedances, **Kurokawa power-wave SVD**, adaptive frequency refinement around antiresonances (preventing `80.23%` coarse-grid miss `E130`), MLCC DC-bias derating (`E126`), and connected-cap-only topology (`E125`/`E176` — cut decaps carry `0 A`). **Retires broken custom `vector_fit.py` (`22–24/24` failure).**
  2. **Qualified SPICE & IBIS Co-Simulation (`ngspice 44.2`):** Run pre-qualified `.subckt` closures (behavioral-verified in `B1`) and IBISCHK-compiled endpoints (using `Vcc - Vpin` power clamps + `50 Ω` load-line `R_on + C_comp` for bounded fast SI `BP-4B`, escalating to full V-I/V-t when overshoot/clamping is graded). Support signed bipolar rails (`-12 V`, fixing `L3-93` positive-only crash) and explicit averaged vs. switching SMPS model qualification.
  3. **Coupled Electrothermal, Package Boundary & Runaway Law:** **Permanently ban board-coupled `R_theta_JA`** (all `len(devices) >= 1`, closing `EX-200`, `EX-5301`, `W-01`, `W-40`). Couple board pad temperatures via `r_theta_jc_bot` / `r_theta_jb` or qualified compact thermal networks across all dissipating active AND passive devices (`R/L/FB/LED`, removing `max_ic_thermal=5` truncation and solo-device fallback). Drive DC-to-thermal (`R(T)`) coupling via **residual-gated damped Picard/Newton** over `CoupledIterationState` (closing `-5.15 K -> 0.01 K`, `E169`) inside a bounded iteration budget (`max_iterations * (t_B4_iter + t_B5_iter) <= 100 s` using cached factorizations), and resolve actual transient pulse waveforms via adaptive integration (`W-38`). Whenever thermal energy balance holds (`<= 1e-6`) but `T_max` diverges monotonically past the declared physical ceiling (e.g., `> 300 °C`, true `dP/dT > G_th` runaway), emit **`CV-THERMAL-RUNAWAY`** (`HARD_DESIGN_FAILURE`, score `0.0`) rather than `EVALUATOR_FAILURE`.
  4. **Fast Fixed-Port Schur Engine:** When `B4` supplies a fixed-port passive multiport, evaluate component/decap substitutions via Schur complement (`~8.5 ms` per 126 combos) for fast RL loops.
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/physics_metrics.v1 + temperature_state.v1`.
  * *Quality Floor:* Coupled power/energy balance `<= 1e-6`, Picard residual `<= 1e-3 K`, zero `NaN`/`Inf`/`bool`/phantom current on cut components, `100%` adherence to `PartBundle` operating limits (never silently substituting `10 K/W`, `0.25 W`, `0.045 Ω`, or `398.15 K`).
  * *Latency / Resource:* Fast coupled path `<= 30 s / 3 GiB / 2 CPU` (`< 50 ms` Schur fixed-port).
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-11` (direct frequency-domain `scikit-rf` + behaviorally qualified `ngspice`/IBISCHK endpoints), `H-12` (directional 2D FV + pad-group `R_JC_bot`/`R_JB` + residual-gated Picard within validated thermal regimes). Emits `CV-THERMAL-RUNAWAY` on physical runaway and `AssumptionViolation(H-11/H-12)` on conservation/model-envelope breaches.
* **Black-Box Verification:** Cut-decap zero-current witness (`E125`), `0 Ω` short no-crash witness (`E094`), singular `1 pF` series-cap `S→Y` witness (`BP-4A`), IBIS `Vcc-Vpin` overshoot witness (`BP-4B`), coupled multi-IC crosstalk witness (`EX-200`, `W-40`), bipolar `-12 V` rail witness (`L3-93`), residual-gated Picard witness (`E169`).

---

### B6: Hermetic Execution Supervisor & Episode Ledger (`supervisor`, Plane 2)

* **Single Responsibility:** Single manifest-driven runtime coordinator (`< 300` LOC core — retiring dual `v1_runner.py` + `pipeline/engine.py`). Manages hermetic container pools, 3-gate short-circuit execution (`B2 -> B3 -> B4 <-> B5`), external resource enforcement, deterministic temp paths, host-controlled checkpointing, complete input-to-output accounting, and the append-only **Episode Ledger**.
* **Explicitly Out of Scope:** Any physics formula, CAD parsing, default parameter invention, rubric weights, or reward computation (`B7`).
* **Typed Inputs / Outputs:**
  * *Inputs:* `RunRequest` (host-assigned `episode_id`, `task_release_digest`, `DesignSolution`, `latency_class`), `QualifiedTaskPackage`.
  * *Outputs:* Authenticated `FactsBundle` (combining `CompilationWitness`, `BuildFacts`, `ExtractionDiagnostics`, `PhysicsMetrics`, and complete ID accounting) + immutable `EpisodeLedgerRecord`.
* **Key Functional Requirements:**
  1. **Hermetic Isolation & Warm Pipe IPC:** Run Agent Workbench, Physics Core (`B2–B5`), and Pure Verifier (`B7`) in separate security contexts (`--network none --cap-drop ALL --security-opt no-new-privileges`, unprivileged UID, read-only container images, zero host repo mounts, zero Docker-in-Docker, `sys.path.append()` only). Use persistent warm worker containers with bounded JSONL pipe IPC (`~0.254 ms` median) and disposable per-solve subprocesses.
  2. **3-Gate Short-Circuit & External Watchdogs:**
     * *Gate 1 (`<= 0.2 s`):* `B2` decode, schema, limits, edit permissions.
     * *Gate 2 (`<= 8 s`):* `B2` physical lowering + `B3` buildability, connectivity, fixed terminal reachability, DFM/creepage. (Short-circuit expensive `B4/B5` solves if mandatory connectivity fails, while explicitly marking skipped physics as `SKIPPED_BY_GATE2_FAILURE` — never silent!).
     * *Gate 3 (`<= 120 s` fast / `<= 1,800 s` reference 3D):* `B4 <-> B5` physics under external process-group (`os.killpg`) + cgroup wall-clock, memory, CPU, PID, and scratch-disk caps.
  3. **Deterministic Paths & Complete Accounting:** Hash all per-net/per-case temp paths via SHA-256 (killing `V_OUT+`/`V_OUT-` `FileExistsError`, `T-SOL-05`). Reconcile `Expected_IDs == Verified ∪ Failed ∪ Held ∪ Contract_Excluded` before emitting `FactsBundle`.
  4. **Append-Only Episode Ledger & Zero `reward=None` Bias (`BP-6B`):** Register every episode *before* agent start. Capture host-controlled `60 s` workbench checkpoints so timeouts grade latest valid work. On infrastructure failures, allow up to 2 identical-input retries (never letting the agent redesign on retry). Never drop failed episodes (`reward=None` inflated `15% -> 46.8%` in `BP-6B`); distinguish `VERIFIED`, `INVALID_SUBMISSION`, `HARD_DESIGN_FAILURE`, `COMPLEXITY_LIMIT`, `INFRA_RETRY`, and `EVALUATOR_FAILURE` (quarantine & replay before certification).
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/facts_bundle.v1 + episode_ledger_record.v1`.
  * *Quality Floor:* `0` orphaned containers/processes, `0` dropped episodes, `0` missing expected keys, byte-identical `FactsBundle` across 3 cold runs on certified profile.
  * *Latency / Resource:* Orchestration overhead `< 50 ms`; total fast-path cap `<= 120 s / 4 CPU / 8 GiB`; reference 3D cap `<= 1,800 s / 4 CPU / 8 GiB`.
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-07` (fact-vs-rubric separation + closed append-only episode ledger), `H-13` (external process/cgroup watchdogs cleanly terminate native C/C++ hangs without pool corruption). Separates `CV-COMPLEXITY` (zero retries, score `0.0`) from `IV-OUTAGE`/`IV-REPLAY-DRIFT`/`IV-ACCOUNTING` (bounded identical-input retries, then `EVALUATOR_FAILURE` quarantine).
* **Black-Box Verification:** Forced native-hang timeout test, forced solver-unavailable test (must report `EVALUATOR_FAILURE`, never candidate gain or `None` drop), 3-run cold byte-identical replay, `V_OUT+`/`V_OUT-` path collision test, container escape/network-egress denial test.

---

### B7: Pure Deterministic Verifier & Anti-Gaming Scorer (`verifier`, Plane 3)

* **Single Responsibility:** Consume an authenticated `FactsBundle` (`B6`) and a `FrozenRubric` (`B1`), verify trust/completeness/uncertainty eligibility, and compute a deterministic `ScoreReceipt` with complete deduction lineage — in pure Python stdlib with zero solver, CAD, or network dependencies.
* **Explicitly Out of Scope:** CAD parsing, geometry computation, meshing, physics solving, file discovery, network I/O, mutating rubrics based on candidate submissions.
* **Typed Inputs / Outputs:**
  * *Inputs:* Authenticated `FactsBundle` (host-signed digest), `FrozenRubric` (expected observable manifest, baseline facts, hard-gate rules, weights, direction/target bands, uncertainty thresholds, non-regression locks).
  * *Outputs:* `ScoreReceipt` (`certified_score` in `[0.0, 1.0]`, optional versioned `rl_shaping_reward`, `disposition`, per-gate breakdown, per-observable deductions, `tier2_regressions`, `provenance_receipt`).
* **Key Functional Requirements:**
  1. **Zero-Trust Input Hygiene:** Reject `bool` masquerading as float/int (`EX-1404`), `NaN`/`±Inf` (`EX-1405`), stringified numbers (`EX-1406`), negative physical counts, duplicate observable keys, missing required keys, unauthenticated origins, or `task_release_digest` mismatches.
  2. **Two-Sided Uncertainty, Completeness & Coupling Gate:** Hard-zero `certified_score` if *any* required observable is in `Held_IDs`, `Failed_IDs`, or `CV-COMPLEXITY` (preventing partial credit when a candidate makes one domain unmeasurable). Reject any observable from earning performance credit unless `status == VERIFIED`, `meaningful_difference > 2 * E_total`, and its offline `FrozenRubric.min_metric_coupling >= 0.15` (computed in `B1` Gate 5). For every safety, hard-limit, and non-regression gate, enforce **two-sided worst-case gating** (`observed ± E_total` strictly inside the threshold). Whenever Thermal is gated off (e.g., V1 Tier-1 tasks), hard-gate per-via/trace current density `J_max` (IPC-2152) in `B7` so agents cannot fuse a minimum-size via while winning DC IR.
  3. **Anti-Gaming Monotonicity & Scoring Law:**
     * Enforce symmetric `target_band` scoring for impedance/resonance targets (`|Z0 - Z_target|`, killing `EX-001` `10 Ω -> 1.00`), explicit direction locks (`lower_is_better` vs `higher_is_better` vs `target_band`), repair-task no-op rescaling `(score - start) / (1 - start)` with `noop == 0.0`, and explicit `tier2_regressions` tracking (`EX-013`).
     * Hard-gate mandatory connectivity, buildability, safety, `J_max` fusing, thermal runaway (`CV-THERMAL-RUNAWAY`), complexity breach (`CV-COMPLEXITY`), and tamper violations so a catastrophic failure can NEVER achieve commercial passing reward via additive masking (`EX-003/011/012/026`). *(Exact choice between strict hard-zero `certified_score` + separate `rl_shaping_reward` vs. unified `log_grad_0p30_cap` awaits Founder Decision #1.)*
  4. **Instant Historical Replay:** Replay any historical archive of `FactsBundle` JSONs against updated rubric candidates in `< 50 ms` per board with zero FEM reruns.
* **4D Contract (Proposed Admission Targets):**
  * *Schema:* `schemas/score_receipt.v1`.
  * *Quality Floor:* `0/10,000` adversarial combo hard-fault hacks exceeding gate cap; `100%` control compliance (`oracle==1.0`, `alt_symmetric==1.0`, `noop==0.0`, `tamper==0.0`); `100%` monotonicity on verified board rankings.
  * *Latency / Resource:* `<= 50 ms / 128 MiB / 1 CPU` (pure stdlib).
* **Falsifiable Assumptions & Fail-Loud Guards:** `H-14` (all grading-relevant failure modes are represented in `FactsBundle` keys and gated before additive performance terms, audited upstream from raw `DesignSolution` end-to-end). Emits `AssumptionViolation(H-14)` on schema/rubric/manifest/reward-bound breaches and `CV-*` receipts on candidate disqualifications.
* **Black-Box Verification:** Full `35/35` red-team exploit witness suite + `10,000`-episode automated adversarial fuzz suite (`NaN`/`-Inf`/`bool`/strings/multi-domain combos/`EX-10601`), verifying `0` hard-fault reward hacks and rank preservation on reference boards.

---

## Mandatory First End-to-End Acceptance Milestone (`v0` Gate)

Unanimously recommended independently by both **Panelist A** (Forensic Skeptic) and **Panelist B** (Principal EDA Architect): **do NOT build all 5 physics domains at once.**

Build the minimal vertical spine (`B1 -> B2 -> B3 -> B4[dc-2d] -> B6 -> B7`) and prove it on the **`L2-50` severed-via end-to-end replay** inside the shipped `--network none` container before adding Thermal, PDN, SI, or 3D RF:

| Control Case | Mandatory Verifier Outcome |
|---|---|
| 1. Known-good intact `L2-50` | Exact fixed terminals, reproducible DC resistance (`0.00000000` drift across 3 cold runs), `oracle == 1.0` |
| 2. Harmless collinear trace split / redraw | Physically equivalent DC resistance within declared `E_numerical`, `alt_symmetric == 1.0` |
| 3. Repair-task no-op submission | `0.0000` improvement credit |
| 4. `EX-10601` (16/18 rail vias deleted) | Explicit disconnected-path failure (`CV-OPEN`), `0.0` performance credit (never `19.1×` fake gain) |
| 5. Forced solver unavailable / timeout | Explicit `IV-OUTAGE -> EVALUATOR_FAILURE` in Episode Ledger (never `reward=None` drop, never candidate win) |
| 6. Attempted stackup/contract tamper | Rejected at `B2` schema decode (`CV-TAMPER`/`CV-SCHEMA`), `0.0` credit |

**Stop-Expansion Rule:** Whenever a broken board wins, a required measurement disappears, or a ranking reverses within declared uncertainty, freeze new domain expansion and ratchet the failure into `tests/intent_witnesses/` first.
