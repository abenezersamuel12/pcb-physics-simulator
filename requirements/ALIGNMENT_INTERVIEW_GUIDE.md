# Founder Alignment Interview Guide — Complete Assumptions & 25-Decision Checklist

**Purpose:** Surface every hidden product, technical, physics, commercial, and workflow assumption before writing a single line of code, and resolve all 25 load-bearing decisions across 6 structured rounds.

---

## Part A: Every Assumption Currently Baked Into the Spec

### A1. Implicit Product, Business & Commercial Assumptions (Not Yet Explicitly Confirmed!)
- **`P-A1` (Customer Delivery):** You sell packaged RL environments (or hosted grading access) to frontier AI labs / RL training teams — NOT an interactive CAD tool for human EEs.
- **`P-A2` (Closed Part Menu at Runtime):** Inside any single RL task, the agent only picks from our pre-packaged, QA'd component menu (`PartBundle`), never importing arbitrary new parts from Digikey/LCSC mid-episode.
- **`P-A3` (Real Boards, Not Synthetic Toys):** Tasks must come from real commercial circuit boards (de-identified), because synthetic toy circuits are trivialized `60x–30,435x` by classical SciPy/CP-SAT optimizers.
- **`P-A4` (External Buyer QC Standard):** Buyers will audit our environments the way `entropyorder` did — checking pin-level netlists, real physics coupling, zero credit for unrouted boards, deterministic container replay, and IP/de-identification cleanliness.
- **`P-A5` (Zero-License Open Solver Stack):** Grading must run headless inside `--network none` containers at RL scale using zero-license open solvers (`ngspice`, `scikit-fem`, `scikit-rf`, `Clipper2`, `Gmsh`, `ElmerSolver`, `Palace`, `openEMS`) — NOT commercial FlexLM tools (Ansys/Cadence/Altium).
- **`P-A6` (Agent Edits via Code/SDK, Not Mouse Clicks):** RL agents edit designs programmatically (Python SDK / structured JSON or CBOR) and inspect optional rendered previews + manufacturing-only DRC, rather than driving a desktop GUI with mouse clicks.
- **`P-A7` (2-Minute Inner Loop vs. 30-Minute Certification):** RL rollouts need fast grading (`<= 2 min`, ideally seconds via 3-gate short-circuit), while heavy 3D verification (`<= 30 min`) is acceptable for final certification or escalated boards.
- **`P-A8` (Single Canonical Repo + Local/OVH Compute):** Development stays in one Git repo (`blank-slate-pcb-simulator`) running across your local Mac (Colima) and/or `ovh-pcb` x86-64 Linux, with raw/private OEM data stored outside Git in `~/PCB-Data/`.

### A2. Explicit Architecture & Physics Assumptions (`architecture/assumptions.yaml`, `H-01..H-14`)
- **`H-01` (Offline Cleanup):** All messy CAD/BOM/stackup repair happens offline in `B1`; the online simulator rejects bad inputs and never auto-repairs copper.
- **`H-02` (Closed Verified Library):** Every graded component parameter comes from a pre-compiled `PartBundle` with verified behavioral tests and cleared usage rights.
- **`H-03` (Per-Observable Qualification):** We only grade a physical quantity on board regimes where `meaningful_difference > 2 * E_total` and rankings hold across `±20%` part tolerances.
- **`H-04` (Single Typed Submission):** One integer-nanometre, integer-ID design object replaces `.epcb2 + layout.json` without starving agents of legitimate PCB design freedom.
- **`H-05` (Integer Copper + `1 nm` Topology Witness):** Exact integer-nm copper Booleans (pre-subtraction PTH checks + gap-drift cap) plus an independent `1 nm` CW-complex check keep fab geometry and solver geometry identical.
- **`H-06` (2D First, 3D Escalation):** Fast 2D solvers handle routine grading, escalating to bounded 3D only when dimensional error could flip rankings (checked via stratified shadow 3D sampling).
- **`H-07` (Separated Facts & Scoring + Closed Ledger):** Measuring one board (`FactsBundle`) is completely separate from scoring (`<50 ms` stdlib), and zero episodes are ever dropped as `reward=None`.
- **`H-08` (Explicit Voltage Domains & 2.5D Insulation):** Authored voltage zones + 2.5D surface/slot-wall creepage + solid DTI + floating-metal bridging cover layout safety (not full 3D enclosure certification).
- **`H-09` (Budgeted Gmsh 2D DC + Hollow Barrels):** Locally refined Gmsh 2D + `barrel_only=True` fixes GEOS CDT hangs without losing DC accuracy on dense-via boards.
- **`H-10` (Pinned 3D Solver Configs):** Locked seeds/winding/threads (`nt=1`), `div J_s=0` clipped Palace ports, conformal Elmer (`Umfpack`/`SPQR`), and `>=7.36`-cell PML openEMS make 3D repeatable and non-divergent.
- **`H-11` (Frequency-Domain Networks First):** Direct `scikit-rf` frequency-domain Touchstone + bilinear `S→Y` + Kurokawa SVD + behavioral `ngspice`/IBISCHK eliminate broken broadband vector fitting.
- **`H-12` (Directional Thermal + Pad Coupling):** Directional 2D FV + distributed pad-group `R_JC_bot`/`R_JB` (banning `R_theta_JA`) + material emissivity + residual-gated Picard fix the `0/20` thermal failures for validated cooling regimes.
- **`H-13` (External Cgroup/Process Supervision):** External process-group/cgroup limits over warm `--network none` Docker JSONL pipes kill native C/C++ hangs cleanly.
- **`H-14` (Hard Gates Before Bonus Points):** Every fatal buildability, safety, `J_max` fusing, thermal runaway, complexity, and missing-metric defect is hard-gated before performance bonuses apply.

---

## Part B: 25 Decisions Across 6 Interview Rounds

### Round 1 — Product, Business Model & Buyer Reality (D01–D05)
- `D01` Delivery & buyer model (hosted grading API vs shipped buyer containers vs benchmark license)
- `D02` Initial sellable task families (`P1` layout, `P2` repair, `P3` ECO, `P4` bring-up, `P5` schematic+layout co-design, `P8` waivers, `B02` datasheet-to-SPICE)
- `D03` Buyer QC bar & classical-solver non-triviality veto (`10 s` optimizer check, `5–45%` pass rate, de-identification)
- `D04` OEM vendor model licensing (`0/35` redistributable: hosted-only vs clean-room behavioral models vs commercial license purchase)
- `D05` V1 target board envelope (layer count, part/via count, board classes: power/IoT/MCU/mixed-signal/mains-HV/RF)

### Round 2 — Agent Workbench & Standardized Submission Contract (D06–D10)
- `D06` Agent authoring interface (Python SDK over canonical IR vs KiCad/EasyEDA files vs both)
- `D07` Wire format & state model (Canonical JSON vs CBOR; full-state `DesignSolution` vs incremental `DesignDelta`)
- `D08` Local tools inside agent sandbox (manufacturing-only DRC, visual layer PNG/HTML renders, zero physics/rubric leak)
- `D09` Agent design freedom vs trusted compiler automation (free pours/widths/vias vs template vias & compiler-refilled zones; fixed vs editable schematic/BOM)
- `D10` Timeout, checkpointing & retry semantics (60 s auto-checkpoint grading latest valid work vs explicit-submit only; 2 identical-input infra retries)

### Round 3 — Physics Scope, Accuracy Bar & 2D-vs-3D Trade-Offs (D11–D15)
- `D11` V1 commercial launch domains (Tier-1 proven first vs holding launch for Thermal/3D PDN/3D RF)
- `D12` Thermal strategy after `0/20` Watchdog audit (validated cold-plate/known-BC tasks first vs full general still-air/enclosure rebuild)
- `D13` Runtime classes & 2D-vs-3D discrepancy policy (`online_rl_fast <= 120 s` vs `reference_3d_cert <= 30 min`; escalate vs widen error bar vs exclude family)
- `D14` PDN & RF boundaries (offline fixed-port Palace + `8.5 ms` Schur vs live online 3D Palace; keepout rules vs live `openEMS` + shunt-fed IFA support)
- `D15` Hardware ground truth & the 2 public data deserts (stay 100% public corpora + explicit disclaimers vs fabricate/measure custom coupons)

### Round 4 — Scoring, Anti-Gaming & RL Training Dynamics (D16–D19)
- `D16` Certified score vs RL shaping reward (dual outputs vs strict hard-zero everywhere vs unified `log_grad_0p30_cap`)
- `D17` Hard-zero vs graded `V` boundary (which DFM/connectivity/fusing violations are instant `0.0` vs graded manufacturability)
- `D18` Uncertainty overlap handling (`Δ <= 2 * E_total` -> `0` credit vs escalate vs disqualify metric)
- `D19` Legal-but-huge geometry policy (charge `CV-COMPLEXITY = 0.0` with 0 retries when candidate exceeds solver vertex/tet cap)

### Round 5 — Offline Environment Factory & Component Library Strategy (D20–D22)
- `D20` Offline seed CAD strategy (EasyEDA Pro 167-board corpus vs KiCad pivot vs dual offline importers into one IR)
- `D21` Component library philosophy (small golden curated set ~50–150 rock-solid parts vs broad 2,000+ LCSC catalog)
- `D22` Legacy asset migration & retiring old clones (what gets salvaged into `~/PCB-Data/` and what gets frozen/archived)

### Round 6 — Compute Infra, Certification Target & Working Style (D23–D25)
- `D23` Certified grading worker architecture (`x86_64` Linux / `ovh-pcb` only vs local Apple Silicon ARM64 vs both qualified)
- `D24` Private Git remote & external storage paths (`origin` host, `~/PCB-Data/`, `~/PCB-Runs/`, `~/PCB-Worktrees/`)
- `D25` Multi-agent build governance for Milestone 1+ (Orchestrator + `GPT-6.3 Astra` coder/reviewer roles, max 2 builders + 1 integration owner, visual inspection gate)
