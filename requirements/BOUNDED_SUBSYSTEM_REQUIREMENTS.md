# Bounded-Subsystem Design Requirements Specification (Locked v1)

**Project:** Blank Slate PCB Simulator (`blank-slate-pcb-simulator`)
**Status:** Founder-Aligned & Locked (`decisions/ADR-001..008.md`) — Ready for Milestone 1
**Platforms:** Both Linux x86-64 (`ovh-pcb`) and Mac ARM64 (Colima) inside self-contained `--network none` Docker containers.

---

## Executive Plain-English Summary

1. **What this document defines:** Every design requirement for the pure, task-agnostic PCB physics simulator and pre-flight board/parts library, organized into **6 strictly acyclic bounded subsystems (`B1`–`B6`)** across **2 planes** (Offline Pre-Flight & Library → Online Stateless Physics Core).
2. **What is explicitly OUTSIDE this repo (`ADR-001`):** Specific RL task types, agent tool restrictions, 60-second episode checkpoints, episode retries/ledgers, reward/shaping formulas (`H-14`), external buyer QC, commercial licensing gates, and classical-optimizer vetoes belong to the external RL Environment / Verifier layer that calls our clean simulator API.
3. **Why this is cleaner:** Because we control both sides (curated boards + internal verified parts library AND our simulator), messy CAD/model cleanup happens once in Pre-Flight (`B1`), while the online engine (`B2`–`B6`) accepts **one Strict Canonical JSON Full `BoardIR`** (`ADR-002`, Option 2) and outputs one sealed `FactsBundle` (with decomposed error bars and optional visual renders).
4. **Full complexity commitment (`ADR-05`):** Supports the entire 152-board gamut — **both Tier A and Tier B**, including dense **1,000–2,000+ via** boards — using established industry best practices (`Ansys SIwave`, `Palace`/`Elmer`/`openEMS`, `JEDEC 2R`/`DELPHI`/`Icepak`/`Flotherm`).
5. **Two isolated switches (`ADR-05`):** `fidelity_mode` (`2d_only | 2d_plus_3d_roi | full_3d`, deterministic cropped 3D) and `error_bar_gating` metadata hook (default smooth continuous training signal; external scorer can flip on later with zero simulator blast radius).

---

## Architectural Topology: 2 Planes, 6 Strictly Acyclic Bounded Subsystems

```text
PLANE 1: OFFLINE PRE-FLIGHT & VERIFIED PARTS LIBRARY (pcb-data/)
┌────────────────────────────────────────────────────────────────────────┐
│ B1: Pre-Flight Importer & Verified Parts Library (preflight_library)  │
│     EasyEDA Pro + KiCad/Gerber -> Human-Texture vs Corruption Review  │
│     + Unified Upfront Verified Parts Library (Official + Unofficial)  │
│     -> Clean Canonical BoardIR JSON + VerifiedPartClosure             │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
PLANE 2: ONLINE HERMETIC STATELESS PHYSICS CORE (Self-Contained Docker)
┌───────────────────────────────────▼────────────────────────────────────┐
│ B6: Hermetic Execution Supervisor & Fact Publisher (supervisor)       │
│     Single <300-LOC stateless runner over warm JSONL Docker pipes     │
│     External OS kill switches, complete ID accounting, dual-arch      │
│                                                                        │
│   B2: Geometry Compiler & Physical Lowerer (geometry_compiler)        │
│       Strict Full BoardIR JSON -> Clipper2 + 1nm CW-Complex H1 Witness│
│       -> ExactFabView + PhysicalTopologyGraph + SolverGeometryViews   │
│                         │                                              │
│          ┌──────────────┴──────────────┐                               │
│          ▼                             ▼                               │
│   B3: Buildability, Connectivity   B4: Passive EM & Thermal Field      │
│       & Safety Checker                 Extractor (DC/Th/PDN/SI/RF)     │
│       (Exact metal, fixed terms,       (SIwave DC, Icepak Thermal      │
│        explicit HV + 2.5D slots)        Territories, TEM SI, 3D EM)    │
│                                        │                               │
│                                        ▼                               │
│                                    B5: Coupled Operating-Point &       │
│                                        Circuit/Thermal Simulator       │
│                                        (skrf, ngspice, IBISCHK, 2R)    │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ Sealed FactsBundle + Error Bars
                                    │ + Optional Visual Renders
                                    ▼
                 External RL Environment / Verifier / CLI Caller
```

### Universal Laws Binding ALL 6 Subsystems
1. **Strictly Acyclic Package Graph:** Each subsystem (`B1`–`B6`) is an isolated package sharing ONLY passive `schemas/`. Zero sibling imports, zero eager `__init__.py` re-exports, zero function-local cycles — rejected by CI. *(Electrothermal iteration is driven externally by `B6` passing `CoupledIterationState` between `B4` and `B5`.)*
2. **Closed-World Accounting:** Every run reconciles `Expected_IDs == Verified_IDs ∪ Failed_IDs ∪ Held_IDs ∪ Contract_Excluded_IDs` (pairwise disjoint). Zero silent truncation (`max_rails=3`, `max_ic_thermal=5`), zero `except: pass`, and zero `status="ok"` with held required metrics.
3. **Disjoint Typed Error Namespaces:**
   * `AssumptionViolation (H-01..H-12)`: Simulator or world-simplification breach.
   * `CandidateViolation (CV-*)`: Input/board fault (`CV-SCHEMA`, `CV-COMPLEXITY`, `CV-OPEN`, `CV-SHORT`, `CV-DFM`, `CV-ISOLATION`, `CV-THERMAL-RUNAWAY`).
   * `InfraViolation (IV-*)`: Host/worker outage, OS kill-switch hit, or replay hash drift (`IV-OUTAGE`, `IV-REPLAY-DRIFT`, `IV-ACCOUNTING`).
4. **Bit-Exact Determinism Per Certified Platform:** Pinned container digests, seeds, single-threaded meshing, canonical polygon winding, and sorted JSON output produce identical bytes across repeated cold runs on Linux x86-64 and Mac ARM64 (timestamps stored in separate telemetry).
5. **Decomposed Error Bars on Every Physical Metric:** Every physical value emits `(E_numerical, E_model, E_dimensional, E_input)` and `E_total` so external scorers can default to smooth continuous rewards while flipping on error-bar gating (`error_bar_gating`) cleanly later.

---

## Bounded Subsystem Requirements (`B1` through `B6`)

---

### B1: Pre-Flight Board Importer & Verified Parts Library (`preflight_library`, Plane 1)

* **Single Responsibility:** Import real commercial and lab-hardware boards from **EasyEDA Pro** (`.epro2`/`.epcb2`) and **KiCad/Gerber** (`.kicad_pcb` + Gerber/Excellon) into clean Strict Canonical JSON `BoardIR` (plus one-way export `BoardIR → EasyEDA` for viewing/fab), and build **one unified, upfront behaviorally verified Parts Library** stored inside `blank-slate-pcb-simulator/pcb-data/` (`ADR-003`, `ADR-004`).
* **Explicitly Out of Scope:** Online simulation, runtime CAD repair, RL task prompts, reward formulas, commercial OEM licensing clearance during R&D.
* **Key Functional Requirements:**
  1. **Pre-Flight "Human Texture vs. Out-of-Magnitude Corruption" Review (`H-01`):** Do NOT apply a blind deterministic washer that erases human quirks. Pre-Flight audits each incoming board and splits anomalies into:
     * *Keep as Human Texture:* Small realistic human mistakes/quirks that leave the board physically runnable (ingested intact and flagged for visibility).
     * *Fix in Pre-Flight (Out-of-Magnitude Corruption):* Obvious data corruption no engineer ever intended — missing BOM part numbers, `0.32 mm` default template or `39.37×` mm-as-mil stackups (`B9`, `L4-121`), fake `1–3 µm` EasyEDA SMD dummy drills (`l4_113`), stale orphan CRDT pour caches, KiCad aux-origin drill misalignment (`gerber2ems`), or unclosed stroked borders — repaired once with a printed change log before saving clean `BoardIR`.
  2. **Dual Offline Importers (`ADR-003` Option 1):** Both `EasyEDA Pro → BoardIR` and `KiCad/Gerber → BoardIR` feed the exact same production simulator so all 167 commercial boards AND all 449 real lab-hardware calibration rows exercise the identical physics core.
  3. **Unified Upfront Verified Parts Library (`H-02`, `ADR-004`):** Single upfront intelligence + verification effort using **both official and unofficial R&D sources freely** (Bordodynov, KiCad, LTSpice, Murata, JLCPCB PDFs, etc.), stored inside `pcb-data/` (`.gitignore`d binaries + committed SHA-256 `pcb-data/manifest.json`) with provenance tags preserved for future licensing review:
     * *Datasheets:* Method B2 hybrid text page-router + multimodal vision with package-specific validation (stopping cover-vs-SOT23 and wrong-category PDF swaps).
     * *SPICE:* Transitive `.subckt` closure, security scan (`$CDNENCSTART`/`.control`/`shell`), and **behavioral `ngspice 44.2` fixtures** (polarity, DC op, startup, load-step — never syntax-only promotion).
     * *IBIS:* Official **IBISCHK** + electrical V-I/V-t checks compiling `(part, pin, selector, Vcc, direction, corner)` endpoints with `[POWER Clamp]` `Vcc - Vpin` fix and `50 Ω` load-line `R_on + C_comp`.
     * *Touchstone (`.sNp`):* `scikit-rf 2.3.0` ingestion, UTF-8 comment hygiene, per-port reference impedance, Kurokawa passivity check, and explicit frequency validity bands (retiring broken `vector_fit.py`).
     * *Package Mechanics & Thermal:* Multi-pad logical pin groups (`resolve_pad_group()`), 3D height/shield envelopes, JEDEC 2-Resistor (`R_JC_bot`/`R_JB`) or DELPHI thermal networks, RF keepout/ground polarity.
     * *Query Tooling:* Expose clean CLI/Python query helpers over `pcb-data/` so external agent workbenches can browse verified parts cleanly.
  4. **Explicit Pre-Flight Safety Declarations (`H-08`):** Require explicit `VoltageDomainMap`, galvanic isolation barriers, and `SchematicAndTerminalContract` (including $S_2/S_k$ symmetry classes) on every prepared board.
* **4D Contract:** Schema `schemas/board_ir.v1 + part_bundle.v1`; `100%` behavioral fixture pass on admitted parts; offline target `<= 10 min/board` (`4 CPU / 8 GiB`).

---

### B2: Candidate Geometry Compiler & Physical Lowerer (`geometry_compiler`, Plane 2)

* **Single Responsibility:** Decode **ONE Strict Canonical JSON `BoardIR`** (Option 2 — full board state only, no `apply_delta` layer), execute exact integer-nanometre **Canonical Physical Lowering**, independently verify physical topology, emit 3 separated geometry views (`CanonicalBoard`), and generate optional clean PNG/HTML visual layer renders.
* **Explicitly Out of Scope:** Wild CAD dialect parsing, runtime CAD auto-repair, guessing net roles or stackups, physics solving, scoring.
* **Key Functional Requirements:**
  1. **Strict Canonical JSON Full `BoardIR` Input (`H-04`, `ADR-002`):**
     * Whole-number nanometres (`x_nm`, `y_nm`, `width_nm`, `rotation_mdeg`), sorted keys, **floats rejected**, package-assigned integer IDs for components/pins/pads/nets/layers/via-templates (eliminating dual-file `.epcb2`/`layout.json` split-brain and Unicode `'GΝD'` homoglyphs).
     * Includes explicit `VoltageDomainMap` (supporting both Pre-Flight and agent-submitted circuit additions `H-08`).
     * Pre-allocation size & solver-derived complexity caps (`<= 16 MiB` global ceiling, tightened per active solver profile so oversized complexity bombs fail fast in Gate 1/2 as `CV-COMPLEXITY`).
  2. **Integer-Nanometre Physical Lowering (`H-05`):**
     * Preserve analytic arcs in `ExactFabView` (or witness a declared `< 0.1 µm` pre-Clipper2 chord margin in `B3`).
     * Check **cross-net plated-barrel dead shorts BEFORE drill subtraction** using solid conductive discs of radius `r_drill_outer` with closed-set (`distance == 0`) contact.
     * Perform **Clipper2 integer-nm per-`(layer, net)` copper union** *before* cutting drills/slots (preserving `100%` of plated annuli as proven on MB4's `1,180/1,180` rings).
     * Resolve logical `PortAndTerminalSpecs` (`(component_id, logical_pin_group_id)`) dynamically onto actual pad coordinates.
  3. **Three Separated Output Views + Independent `1 nm` Topology Witness:**
     * `ExactFabView`: Unmodified exact fab geometry (zero simplification, zero repair — sole input to `B3`).
     * `PhysicalTopologyGraph`: Independently reconstructed 3D conductor connectivity via pad/via supernodes, THT barrel bridging, per-component attachment flags, and **Exact-Lattice 2.5D CW-Complex + `H_1` Topology Witness (`1 nm` grid)** (`23/23` mutation catch) — passed to `B3`, `B4`, and `B5`.
     * `SolverGeometryViews`: Bounded, witnessed geometry projections (8–16 sided via polygons for DC/3D, two-zone displacement-bounded `rf_roi` de-chording) carrying `GeometryApproximationWitness` (signed `shorts_delta`, `0` shorts/opens delta, bounded area/width AND **`max_inter_conductor_gap_delta_nm`**).
  4. **Visual Board Inspector Export:** Render clean layered PNG/HTML views highlighting the exact metal, pads, keepouts, shields, and probes entering each solver (supporting the founder's mandatory visual spot-check rule).
* **4D Contract:** Schema `schemas/canonical_board.v1`; `0` unauthorized topology delta; `100%` `M0–M6` invariance; decode `<= 200 ms`, lowering `<= 8 s` (`2 CPU / 2 GiB`).

---

### B3: Buildability, Connectivity & Safety Checker (`buildability`, Plane 2)

* **Single Responsibility:** Verify pin-level connectivity, fixed terminal-group reachability, fabrication DFM, cross-side mechanical collisions, RF keepout floors, and 2.5D IEC clearance/creepage on unmodified `ExactFabView` + `PhysicalTopologyGraph` → `BuildFacts`.
* **Explicitly Out of Scope:** Field/circuit solving, CAD simplification, net-name regex guessing, reward math.
* **Key Functional Requirements:**
  1. **Pin-Level Connectivity, Symmetry ($S_2/S_k$) & Fixed Terminal Reachability:** Independently compare `PhysicalTopologyGraph` against `SchematicAndTerminalContract` via `resolve_pad_group()`, respecting `pin_equivalence_classes` ($S_2$) and `instance_equivalence_groups` ($S_k$). Verify every required source/load/return terminal group is physically connected before any solver runs (permanently killing `EX-10601` via-deletion probe collapse).
  2. **Explicit Voltage Domains & 2.5D IEC Insulation (`H-08`, `BP-5A`):** Consume explicit `VoltageDomainMap` from Pre-Flight + agent intake (zero net-name regexes). Separate **solid Distance Through Insulation (`DTI`)** across dielectric layers from **2.5D surface-and-wall creepage and routed air clearance** across Top, Bottom, and exposed inner edges at milled slots/board outlines (`maximum_inscribed_circle` groove check, never GEOS negative-buffering), and enforce **IEC floating-metal bridging** for unassigned copper/shields inside isolation gaps.
  3. **Indexed Fabrication & Mechanical DFM (`STRtree`):** Versioned `FabRuleDeck` (trace width, clearance, edge spacing, drill spacing, annular ring, mask dam, floating copper stubs, wired NC pins, cross-side THT-pin vs. opposite-side body collision `W-04`, self-launch exclusion exemption `W-18`, fail-safe denylist never suppressing shorts/HV).
  4. **RF Exclusion Volume Floors:** Enforce sourced antenna/crystal keepouts independently of 3D EM runs, respecting ceramic patch ground-plane polarity (`W-16`).
* **4D Contract:** Schema `schemas/build_facts.v1`; `0` false negatives on shorts/opens/severed terminals/2.5D slots/DTI/THT collisions; `< 1 µm` geometric accuracy; target `<= 8 s` (`2 CPU / 2 GiB`).

---

### B4: Passive EM & Thermal Field Extractor (`field_extractor`, Plane 2)

* **Single Responsibility:** Extract passive physical fields/networks (DC conductance, thermal conductance, 2D TEM RLGC, 3D static M/C, 3D full-wave S-parameters/patterns) from `CanonicalBoard` (`SolverGeometryViews` + `PhysicalTopologyGraph`) under explicit industry best practices and an isolated per-domain **`fidelity_mode` switch** (`ADR-005`, `ADR-006`).
* **Explicitly Out of Scope:** Active nonlinear device behavior (`B5`), guessing terminals/stackups, silent downgrades, reward math.
* **Key Functional Requirements:**
  1. **Isolated `fidelity_mode` Switch & Deterministic Cropped 3D ROI (`H-06`):**
     * Per-domain switch: `2d_only | 2d_plus_3d_roi | full_3d`, stamped explicitly in every `FactsBundle`.
     * **Deterministic 3D ROI rules:** (a) pure integer-nm crop box = target pad-group/net bounding box + fixed physical halo (automatically expanded deterministically to capture coupled heaters/conductors within physical decay length, clipped to board outline); (b) deterministic mathematical trigger (never wall-clock speed); (c) pinned solver determinism below.
  2. **Dense-Via DC Conduction (`H-09` — Ansys SIwave Best Practice, 1,000–2,000+ Vias):**
     * **Hollow plated via barrels (`barrel_only=True`)** with **8-to-16 sided via polygons** (never 192-gons!), full source/load pad groups (`dc.load_ties`), and **adaptive local mesh refinement** (2–5 passes in `Gmsh 2D` / `scikit-fem` refining around high current-density necks/via arrays, replacing hanging GEOS CDT which caused `25/30` timeouts), plus bounded far-field via grouping (`< 0.2%` error).
     * Report per-via current tables (catching edge-via current hogging & IPC-2152 `J_max`), enforce `KCL/Joule <= 1e-7`, and export the exact spatial $I^2R$ heat map to Thermal via `CoupledIterationState`.
     * Optional 3D `ElmerSolver` DC (`Umfpack`/`SPQR`, driven copper only excluding `J ≡ 0` islands) + independent 3D `scikit-fem` check.
  3. **PCB Thermal Field (`H-11` — Ansys Icepak / Flotherm Best Practice):**
     * **Anisotropic layer conductivity** (separate directional in-plane $k_x, k_y$ trace conductance so heat never jumps across air gaps `160–320×`, plus series through-plane $k_z$) paired with **Thermal Territories** (localized fine sub-grids + explicit via barrels directly under hot pads/arrays; coarse grids + smeared distant via blocks elsewhere).
     * Material-specific surface emissivity (`0.85–0.90` soldermask/FR4 vs `0.15` bare Cu), tangent `J^T` radiation sensitivity (`BP-3D`), cached `MMD_AT_PLUS_A` / `jacobi_cg` (`26.3×` speedup, `BP-3C`), and explicit convective BCs (cold-plate fixed `T` or standard Churchill-Chu / McAdams natural convection; CFD airflow explicitly out of V1 scope).
     * 3D `ElmerSolver` conformal multi-IC pad-flux conduction (`HEAT_BALANCE_TOL <= 1e-6`, zero Mortar).
  4. **PDN / PI (`Palace`) & Uniform SI (`scikit-fem` 2D TEM):**
     * *PDN:* `AWS Palace 0.20` 3D `M` & `C` extraction with `p`-refinement, `div J_s=0` clipped ports (`BP-1A`), `nt=1` per MPI rank (`BP-1B`), symmetric outer-foil ports, exact terminal-pair differential reduction (never Maxwell `C[0,0]`), plus offline fixed-port multiport caching when copper is locked.
     * *SI:* Cached 2D quasi-TEM `scikit-fem` RLGC cross-sections (retiring broken `4*h` CBCPW hand formula), differential companions, nearest ref plane (`min`), coplanar copper, dielectric loss, and plane-discontinuity flagging.
  5. **3D RF (`openEMS 0.0.35` + `CSXCAD` + `nf2ff` — Retiring Custom Yee `rf.py`):**
     * Max Yee cell `<= λ/15–20`, smooth grading `< 1.3`, `6–10` CPML cells (`>= 7.4` cells / `λ/4` clearance, `BP-2A`), two-zone `rf_roi` de-chording (`|ΔZ0/Z0| <= 2%`), symmetric dual-Yee H-probe, fixed step cap (never wall-clock polling), loss-aware passivity/reciprocity, and support for DC-shorted shunt feeds (`TI SWRA117D` / grounded stubs).
  6. **Universal 3D Convergence & Determinism Gate (`H-10`):** Canonical winding (`shapely.normalize`), `Gmsh` `RandomFactor=1e-9, RandomSeed=1, NumThreads=1`, mesh convergence checks (`< 1%` target shift), and independent local residual/field checks — **`rc = 0` is NEVER accepted alone!**
* **4D Contract:** Schema `schemas/field_model.v1 + extraction_diagnostics.v1`; hardware-calibrated within declared `E_total` (`atx/padne` DC, `ZiadHatab` SI, `KiTherm` thermal, `LC-Linkous` RF); target 2D `<= 60 s / 3 GiB`, bounded 3D per active resource cap (`Elmer 1.2M tets`, `Palace 6k OCC verts`, `openEMS 1.2M cells` — dynamically scalable inside cropped ROIs for 2,000-via boards).

---

### B5: Coupled Operating-Point & Circuit/Thermal Simulator (`operating_sim`, Plane 2)

* **Single Responsibility:** Couple `FieldModel` (`B4`) + `PhysicalTopologyGraph` (`B2`) with verified `PartBundle` models (`B1`) and `OperatingCases` to compute operating points, PDN impedance, SI waveforms, and coupled electrothermal junction temperatures (`ADR-004`, `ADR-006`).
* **Explicitly Out of Scope:** CAD parsing, meshing, field extraction (`B4`), runtime model scraping, reward math.
* **Key Functional Requirements:**
  1. **Direct Frequency-Domain Networks (`scikit-rf 2.3.0`, `H-02`):** Assemble Touchstone passives directly in frequency space with bilinear `S→Y` (`<= 5.56e-16` on singular series caps, `BP-4A`), per-port reference impedances, Kurokawa power-wave SVD, adaptive antiresonance refinement, MLCC DC-bias derating, and physical-attachment enforcement (cut decaps carry `0 A`, `E125`).
  2. **Qualified `ngspice 44.2` & `IBISCHK` Co-Simulation:** Execute pre-verified `.subckt` closures and IBIS endpoints (`Vcc - Vpin` power clamps + `50 Ω` load-line `R_on + C_comp`, escalating to full V-I/V-t when overshoot/clamping is requested), supporting signed bipolar rails (`-12 V`, `L3-93`).
  3. **JEDEC 2-Resistor / DELPHI Thermal Coupling (`H-11`):** Permanently ban board-coupled `R_theta_JA` and Muzychka stretch. Couple every active AND passive dissipator via distributed pad-group `R_JC_bot` / `R_JB` (or DELPHI CTM) over `CoupledIterationState` (`schemas/coupled_state.v1`: `temperature_field`, `device_power_map`, `spatial_joule_heat_map`, `iteration_idx`, `max_iterations`, `damping_alpha`, `residual_K`) using residual-gated damped Picard/Newton (`<= 1e-3 K`, `<= 1e-6` energy balance) + adaptive transient integration. Emit **`CV-THERMAL-RUNAWAY`** when energy balance holds but `T_max` diverges past physical ceiling (`dP/dT > G_th`).
  4. **Fast Fixed-Port Schur Engine:** Evaluate fixed-port component/decap sweeps via Schur complement (`~8.5 ms` / 126 combos).
* **4D Contract:** Schema `schemas/physics_metrics.v1 + coupled_state.v1`; `0` `R_theta_JA`/phantom-current bugs; Picard `<= 1e-3 K`; target `<= 30 s` (`2 CPU / 3 GiB`).

---

### B6: Hermetic Execution Supervisor & Fact Publisher (`supervisor`, Plane 2)

* **Single Responsibility:** Single stateless, manifest-driven execution coordinator (`< 300` LOC core, retiring dual `v1_runner.py` + `pipeline/engine.py`) running on **both Linux x86-64 (`ovh-pcb`) and Mac ARM64 (Colima)** inside self-contained `--network none` Docker containers, emitting one authenticated, self-contained `FactsBundle` (`ADR-001`, `ADR-007`).
* **Explicitly Out of Scope:** Any physics formula, CAD parsing, default invention, RL episode ledgers, 60-second checkpoints, or task reward scoring (all live in external RL harnesses).
* **Key Functional Requirements:**
  1. **Warm Container Pool & External OS Kill Switches (`H-12`):** Run worker containers with `--network none --cap-drop ALL --security-opt no-new-privileges`, warm persistent JSONL pipe IPC (`~0.254 ms`), disposable per-solve subprocesses, and external OS process-group (`os.killpg`) + cgroup memory/CPU/wall-clock/PID limits that cleanly kill hung C/C++ solvers (`GEOS`, `Gmsh`, `Elmer`, `Palace`, `openEMS`) with zero zombie processes.
  2. **Deterministic Pipeline Execution & Complete Accounting (`H-07`):** Execute `B2 → B3 → B4 ↔ B5`, short-circuiting expensive physics on disconnected terminals while explicitly tagging skipped observables (`SKIPPED_BY_CONNECTIVITY_FAILURE`), hashing all temp paths with SHA-256 (killing `V_OUT+`/`V_OUT-` collisions), and reconciling `Expected == Verified ∪ Failed ∪ Held ∪ Excluded`.
  3. **Clean External Caller API (`ADR-001`, `ADR-005`):** Provide clean CLI & Python entry points (`simulate`, `buildability`, `render`, `parts-query`) returning `FactsBundle` with explicit `fidelity_mode`, decomposed `E_total` error bars (ready for external `error_bar_gating` toggling), and exact input/container/commit SHA-256 receipts.
* **4D Contract:** Schema `schemas/facts_bundle.v1`; `0` orphaned containers; `100%` ID accounting; 3-run cold byte-identical replay on both Linux x86-64 and Mac ARM64.

---

## Milestone 1 Launch Plan (Two Parallel Disjoint Tracks)

* **Track A (`L2-50` Vertical Slice):** Freeze passive `schemas/` + CI checks → parallel `GPT-6.3 Astra` builders across disjoint boxes (`B1[importer]`, `B2`, `B3`, `B4[dc-2d]`, `B6`) → isolated Gemini Adversarial Reviewer → Orchestrator merge to `main` → pass all 6 controls in [SPEC_L2_50_ACCEPTANCE.md](../tests/intent_witnesses/SPEC_L2_50_ACCEPTANCE.md) on both Mac ARM64 and Linux x86-64.
* **Track B (Selective `pcb-data/` Salvage + Upfront Verified Parts Library):** Smart agent audits the 6 frozen legacy folders, salvages only architecture-aligned datasets/models into `blank-slate-pcb-simulator/pcb-data/` with SHA-256 `manifest.json`, and starts the unified upfront verified parts library (`B1`).
