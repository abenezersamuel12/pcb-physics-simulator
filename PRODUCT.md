# PRODUCT.md — Locked Day-1 Product Contract

**Product:** A task-agnostic, deterministic PCB physics simulator and pre-flight board/parts library built to produce trustworthy R&D training signal inside self-contained Docker environments (Linux x86-64 `ovh-pcb` + Mac ARM64 Colima).

## Core Architectural Lever & Clean Scope Split
- **We control both sides:** We curate our boards and verified parts library offline, and agents run inside our self-contained Docker environments.
- **INSIDE `blank-slate-pcb-simulator`:**
  1. **Pre-Flight Board Prep & Upfront Verified Parts Library (`B1`):** Dual offline CAD importers (`EasyEDA Pro` + `KiCad/Gerber`) preserving realistic human texture while fixing obvious out-of-magnitude corruption, plus one upfront behavioral-verified parts library (official + unofficial R&D sources) stored in `pcb-data/`.
  2. **Pure Stateless Physics & Buildability Engine (`B2`–`B6`):** Takes **one** Strict Canonical JSON `BoardIR` (whole-number nanometres, integer IDs, no patch/delta layer yet) + verified parts + operating conditions → outputs exact `BuildFacts` + `PhysicsMetrics` + error bars + visual renders under external OS kill switches.
- **OUTSIDE `blank-slate-pcb-simulator` (External RL Environment / Verifier Layer):**
  - Specific RL task types, agent tool restrictions, 60-second episode checkpoints, episode retries/ledgers, reward/shaping formulas (`H-14`), external buyer QC, licensing clearance, and classical-optimizer vetoes.

## Locked Engineering Commitments
1. **Zero-license open-source solver stack** (`ngspice`, `scikit-fem`, `scikit-rf`, `Clipper2`, `Gmsh`, `ElmerSolver`, `Palace`, `openEMS`, `IBISCHK`).
2. **Full 152-board complexity (Tier A + Tier B):** Support 2L–6L+ boards including dense **1,000–2,000+ via** designs (no artificial tier cap).
3. **Industry best practices baked in:** Hollow-barrel 8–16-sided vias & adaptive local DC meshing (SIwave); locked 3D convergence/ports/PML (Palace/Elmer/openEMS); JEDEC 2R/DELPHI + anisotropic copper + Thermal Territories + convective BCs (Icepak/Flotherm, no CFD airflow in V1).
4. **Two isolated, flippable policy switches:** `fidelity_mode` (`2d_only | 2d_plus_3d_roi | full_3d`, deterministic cropped 3D) and `error_bar_gating` metadata hook (default smooth continuous reward; external scorer can flip on later).
5. **Single-folder data layout:** Large datasets & private models live right inside `pcb-data/` (`.gitignore`d binaries + committed SHA-256 `pcb-data/manifest.json`). All 6 older repo clones are frozen as read-only archives.
6. **Zero silent fallbacks or substitutions:** Missing data, disconnected probes, or solver errors always fail loud.

## Status
All Day-1 founder decisions are **LOCKED** (`decisions/ADR-001..008.md`). Ready for Milestone 1 (`L2-50` vertical slice + Upfront Verified Parts Library + selective `pcb-data/` salvage).
