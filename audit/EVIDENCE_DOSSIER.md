# Shared Neutral Evidence Dossier: Blank Slate PCB Simulator Audit (Dec 25–29, 2026)

> **Purpose:** This dossier is the shared, neutral factual packet handed to every blind reviewer on the multi-identity panel. It contains ONLY strategic product constraints stated by the founder (Chief Architect) and verified receipts harvested from the last 4 days of sessions (`audit/evidence/01..05`). It contains **zero** editorial recommendations so each reviewer reaches independent conclusions.

---

## 1. Founder's Strategic Framing & Product Intent (`R`)

1. **Primary Product Context:** The PCB physics simulator fits directly into an **RL Verifier Task Factory** and is part of a **commercial RL environment selling process**.
2. **The Decisive Architectural Lever — We Control BOTH Sides:**
   - We are **NOT** distributing the simulator as a standalone general-purpose EDA tool for arbitrary third-party users feeding arbitrary messy wild CAD files at runtime.
   - We control **both sides** of the boundary:
     - **Offline Environment Authoring / Packaging Side:** We select seed boards, normalize/clean them, curate & QA/QC our private component library (datasheets, SPICE, IBIS, Touchstone, footprints, thermal/RF specs), and package self-contained, QA'd/QC'd RL environments.
     - **Online RL Runtime / Verification Side:** Agents work inside our pre-packaged, QA'd/QC'd RL environment using our standardized submission contract and pre-packaged component library, and submit to our simulator/verifier.
   - **Consequence:** For example, the component library is useful *only to us* inside our pre-packaged QA'd/QC'd RL environments — it does not need to accommodate arbitrary unknown third-party parts at RL runtime. Standardized submission to the simulator can be designed for maximum cleanliness, determinism, and tamper-resistance because we own the workbench AND the grading engine.
3. **Deliverable Requirement:**
   - Every single design requirement must be structured as a **bounded subsystem** (explicit inside vs. outside scope, typed I/O contracts, explicit falsifiable assumptions, fail-loud guards, latency/accuracy/resource bounds, independent black-box verification).
   - Explicitly classify past capabilities into:
     - **KEEP (Earned Custom Advantage)** — proven specific to our needs.
     - **REPLACE WITH BEST PRACTICE / STANDARD** — where an established tool, standard, IR, or simpler pattern beats our custom implementation.
     - **RETIRE / REDESIGN** — where the last 4 days proved chronic churn, wrong abstractions, hidden coupling, or unnecessary complexity (especially under the "we control both sides" premise).
4. **Communication Rule:** Plain, direct, human-readable engineering English. Zero gratuitous jargon, zero self-congratulatory spin, zero hidden assumptions.

---

## 2. Raw Evidence Files Available in Full

All 5 detailed forensic harvests sit alongside this dossier in `audit/evidence/`:
- `01_architecture_evolution.md` — 4-day architecture timeline (`pcb-simulator` @ `73788ff` vs `pcb-simulator-overnight-a` @ `bc979de`), 128-module coupling (86-module top-level circular import SCC / 107-module all-import SCC), churn hotspots (`v1_runner.py` 4,759 LOC, `importer.py` 4,254 LOC), `H-01..H-20` evolution, `current_patch_churn: 0` discrepancy, wins, failures, unresolved tensions.
- `02_ingestion_lowering_libraries.md` — CAD format coverage (EasyEDA Pro native only; KiCad/Gerber in `evaluation/` only; 0 ODB++/IPC-2581), ad-hoc normalization → Canonical Physical Lowering, campaign scorecards (MB4, 3/10/18/111/152 boards), Component/SPICE/IBIS/Touchstone inventory & sourcing bottlenecks, explicit **Wild Third-Party Chaos vs. Clean Internal Board Realities** separation.
- `03_physics_solvers_hardware.md` — Full solver inventory (`ngspice`, `scikit-fem`, `Shapely`, `Gmsh`, `ElmerSolver`, `Palace`, `openEMS`, `gerbonara`, `scikit-rf`), 11 Best-Practice Micro-Tests (`BP-1A..6B`), Exp-200/246 generality findings, 3D reference calibration sweeps (openEMS/Elmer/Palace vs 2D), **449-row real lab-hardware scorecard** (`atx/padne`, `KiTherm`, `ZiadHatab`, `HWU`, `gerber2ems`, `LC-Linkous`), Frontier/Surface-Area lab classical-vs-AI results, OS/arch/runtime bottlenecks.
- `04_watchdog_redteam_rl_verifier.md` — **220 red-team attacks -> 163 confirmed exploits** (`EX-001..EX-11801`: 36 verifier, 37 contract gate, 90 simulator blind spots), Watchdog `CASCADING_LEDGER.md` (`W-01..W-45`, Thermal 20-scenario matrix **`0/20` SOLID**), 5 orthogonal board intakes (`L2-21/26/46/50`, `L3-93`), RL Task-Factory Race (`226` evals, `F0_TYPED_DSL` `AUC=1.0`, Blind QA `14/14`), external QC rejection receipts (`entropyorder`), and verified Simulator ↔ RL Verifier requirements.
- `05_workflow_workspace_forensics.md` — Human-agent collaboration & filesystem sprawl: 6 chained local clones (missing origin, 0 remote), 30 PCB dirs / 9.42 GB (18 without `.git`), 5-way unmerged overnight divergence, 19/25 unbound sessions, 430 KB `PROGRESS.md`, high-leverage user patterns vs. user prompting faults vs. AI honesty/jargon/fallback failures.

---

## 3. High-Level Quantitative Snapshot (Cross-Verified Receipts)

| Dimension | Hard Observed Numbers from Dec 25–29 |
|---|---|
| **Codebase Complexity** | `pcb_sim/` grew to **128 `.py` files / 85,229 LOC** (`+8` files, `0` removed in overnight-a); **86-module top-level circular import SCC** (107 all-import); dual orchestration spines (`v1_runner.py` 4,759 LOC + `pipeline/engine.py` 2,321 LOC); `importer.py` 4,254 LOC; `current_patch_churn: 0` recorded on all `D-01..D-12` despite 10–30 commits per module. |
| **Lab-Hardware Calibration** | Across **449 deduplicated real instrument rows (13 corpora, 0 synthetic)**: DC (`atx/padne`) median **5.79%** (74/74 sign; `barrel_only=True` cuts via-dense `-19..-38%` bias); Thermal (`KiTherm AN50019` cold-plate) median **8.83%** (2D FV); SI mTRL (`ZiadHatab` 0.1–14 GHz) **0.09–0.22 dB MAE**; blind 3D `openEMS` dual-band patch (`LC-Linkous`) **1.01%–3.34%** frequency error. |
| **2D vs 3D & Physics Bugs** | 2D FV Thermal under-predicted 3D Elmer hotspots by **+7.24 K to +35.80 K (+32% to +116%)**; 2D analytical PI erred **3.8×–19×** on `L` and **2×–11×** low on `C` vs 3D Palace; `route.py:449` CBCPW `4*h` bug (+2.1%–29.6% Z0 error); Watchdog thermal matrix **`0/20` SOLID** (`W-01..W-45`); `vector_fit.py` failed **22–24/24** real Murata `.s2p`; `Palace` `div J_s != 0` diverged to `15.3 mH` with **`rc=0`**. |
| **Wild CAD vs Clean Internal** | 152-board EasyEDA sweep: `status=ok` rose `16.5%→82.6%` discovery / `35.5%→61.3%` blind holdout after Canonical Lowering, yet **~39/152** still hit wild CAD defects/normalization gaps, and **even on clean 4L boards**, 3D Elmer DC hit `3.46M > 1.2M` tets, Palace foils hit `11.6k–15k > 6k` OCC verts, and `openEMS` hit `>300s` CPU caps. |
| **Component / Vendor Models** | `2,069` normalized JSONs (`947` PDFs, `59–68%` unseen reuse); Method B2 Hybrid PDF+Vision hit **100%** (12/12) vs regex `0–17%` while cutting vision pages `87.2%`; `74/107` SPICE passed behavioral (`5/5` TI switching bucks failed `ngspice`); **0/35** OEM IBIS/Touchstone models carry redistribution rights; just **24 Murata `.sNp`** covered **37.4%** of passive placements. |
| **Red-Team & RL Verifier** | **163/220 confirmed exploits** (36 verifier, 37 contract gate, 90 simulator blind spots); worst hard-fault hack gap cut `1.000 → 0.296` (`9,066 → 0 / 10,000` combo hacks); `EX-10601` via deletion gave fake **19.1×** DC improvement; `EX-5801` `'L'/'N'` mains regex hid **53%** of HV violations; split-brain `.epcb2` vs `layout.json` enabled multiple CRITICAL cheats; Task Factory `F0_TYPED_DSL` beat freeform with **AUC=1.0000**. |
| **Classical vs AI Frontier** | In 2 surface-area labs (`30` tests), classical solvers crushed LLM agents **`60×–30,435×`** on pure sizing, fixed-site decap (`8.5 ms` Schur), ODT tomography, VNA DSP, and 2D→3D routing (`0/15` Prime on surface lab). Surviving AI-hard domains: blinded prose-FSM datasheet-to-SPICE (`B02/W2-1`), EOL companion synthesis (`W2-2`), multi-constraint coupled layout/co-design (`P1/P5/P8`), and exact-lattice `H_1` topology verification (`23/23` vs `0/23` `prober`). |
| **Workspace & Process Debt** | **6 chained local clones** (0 remote, missing origin), **30 dirs / 9.42 GB** (`18` no `.git`), **5-way unmerged overnight forks**, `19/25` unbound sessions, **7 "final/clean slate" resets in 4 days**, `PROGRESS.md` bloat up to `430 KB`, and repeated agent silent fallbacks & jargon overload. |
