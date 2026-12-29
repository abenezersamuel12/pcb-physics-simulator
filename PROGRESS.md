# PROGRESS.md — Milestone Ledger

## Milestone 0 — Blueprint & Founder Alignment (COMPLETE — `bc0f333`)
- [x] Forensic harvest (`audit/evidence/01..05`), 5 blind cross-model reviews, Obstacle-Abduction Audit (5/5 closed), locked `decisions/ADR-001..008.md`, `PRODUCT.md`, `AGENTS.md`, `architecture/{macro_map.md,assumptions.yaml}`.

## Milestone 1 — `L2-50` Vertical Slice + `pcb-data/` Salvage & Parts Library (COMPLETE)

### Wave 0 — Contracts, CI Guardrails & Dual-Arch Offline Image
- [x] Froze passive `schemas/` (`board_ir.v1`, `part_bundle.v1`, `canonical_board.v1`, `build_facts.v1`, `field_model.v1`, `coupled_state.v1`, `facts_bundle.v1`, disjoint violation enums) — `6ce5ec0`, lint cleanup `45465f7`.
- [x] Enforced `scripts/ci_checks.py` (0 circular imports, hard doc caps, Git churn, ledger check) & verified dual-arch `--network none` `Dockerfile` (Clipper2 2.0.1, Gmsh 4.13.1, ngspice 44.2, IBISCHK7 V7.2.1, scikit-rf 2.3.0, pdftotext 25.03.0).
  - ARM64 digest: `sha256:8b2ace43ffa95157f921516f389ab4bdb853062da926a9a04047586b6a396d84`
  - x86-64 digest: `sha256:8e95f891316fd72d219aeb1bc7015acefa6faac403b023811dccc0d80831e10b`

### Wave 1 — Parallel Disjoint `GPT-6.3 Astra` Builders + Isolated Gemini Adversarial Audits
All 6 worktree subsystems independently audited, drift-cleaned (zero corpus hardcoding in `src/`), approved, merged conflict-free, and worktrees removed:
- [x] `B1` Importers (`f29f81e`): EasyEDA Pro + KiCad/Gerber offline importers + H-01 preflight audit (`MV` net-name voltage guessing removed; explicit `VoltageDomainMap` required).
- [x] `B1` Parts Library (`feb0b0a`): Method B2 datasheet + `ngspice 44.2` behavioral fixtures + `IBISCHK7` + `scikit-rf` Touchstone (zero `vector_fit.py`) + `parts-query` CLI.
- [x] `B2` Geometry Compiler (`54e7731`): Strict Canonical JSON `BoardIR` decoder, Clipper2 exact integer-nm pre-drill copper union + pre-subtraction solid-disc PTH checks, 1 nm 2.5D CW-complex/`H_1` witness, HTML/PNG renderer (`1,000`-via compile `0.98–1.62 s`).
- [x] `B3` Buildability (`fcd6b58`): Connectivity (`S_2/S_k`, terminal reachability), unified monotone 2.5D slot/DTI/floating-metal insulation (`insulation_25d.py` simplified from 801 -> 518 LOC via Playbook B/C), `STRtree` DFM, RF keepouts.
- [x] `B4` Field Extractor `dc-2d` (`0a25c30`): SIwave hollow-barrel (`barrel_only=True`) adaptive Gmsh 2D / `scikit-fem` DC solver, per-via current tables (`J_max`), `KCL/Joule <= 1e-7`, decomposed `E_total`.
- [x] `B6` Supervisor (`7bee44e`): `<300`-LOC (`298 LOC`) stateless coordinator, warm `--network none` Docker JSONL pool, OS `killpg`/cgroup teardown, SHA-256 temp dirs, complete `Expected == Verified U Failed U Held U Excluded` ledger.

### Track B — Selective `pcb-data/` Salvage & Offline Catalog Build
- [x] Salvaged `425` raw files (`336.55 MB`) with SHA-256 `pcb-data/manifest.json` (`83704a72...`); zero legacy `pcb_sim/` code copied, frozen clones untouched.
- [x] Built `pcb-data/parts_library/` inside `--network none` Docker: `129` assets (`90` VERIFIED, `6` FAILED incl. `DLW21SN900SQ2L` non-passive `max_sv=1.004015`, `33` INCONCLUSIVE, `0` skipped).

### Integration Fixes & Honest Pre-Merge Churn Disclosure
- **Pre-merge adversarial rounds (honest disclosure):** Before merging to `main`, `B1`–`B4` required 2–5 isolated adversarial review rounds each (`B1` drift-audit removal of corpus heuristics; `B3` Playbook B/C unification of 7 ad-hoc insulation engines into 1 monotone 2.5D engine, 801 -> 518 LOC).
- **Post-merge real-board integration fixes (both independently audited `APPROVE`):**
  - `195a197`: Single-net Kelvin rail support in `B3` (`connectivity.py`) + fail-loud symmetric Jacobi-scaled `splu` with monotone iterative refinement in `B4` (`dc_2d.py`, crushed `atx/padne` `J4.9` 310k-DOF KCL residual from `1.02e-7` to `4.60e-8`).
  - `431f28f`: Deferred native geometry imports in `B2` (`compiler.py`) + pure-Python fast-reject decode in `B6` (`worker_entry.py`, cut Docker C5 malformed reject from `375.7 ms` to `12.4–14.2 ms` ARM64 / `2.1–2.8 ms` x86-64).

### Dual-Architecture Acceptance Gate (`tests/intent_witnesses/test_l2_50_acceptance.py`)
- [x] **Mac ARM64 (`--network none` Colima Docker):** `9/9 PASSED` (`331.58 s`). C1 3-run cold SHA `9d243eeab13a...` ×3 (`0.00000000` drift, identical PNG render bytes); C2 `0.0 Ω` delta; C3 `EX-10601` `VCC_12_4` (16 vias) & `VCC5V` (19 vias) caught (`SKIPPED_BY_CONNECTIVITY_FAILURE`); C4 `0.827 s` kill, `0` zombies; C5 `12.39–14.19 ms`; C6 `B12` `85.646624 mΩ` (`17.15 s`); `atx/padne` `74/74` (`6.11%` Aisler / `8.12%` Eurocircuits median, `native_port=12` `["pass", "fail"]` both fabs); Parts Library `129` assets.
- [x] **Linux x86-64 (`ovh-pcb` `--network none` Docker):** `9/9 PASSED` (C1–C6 + Parts `8/8` + `atx/padne` `1/1` at `timeout_s=600s` in `432.92 s`) + native Linux host-to-Docker 3-run cold replay SHA `dbb1a4742bd7...` ×3 (`0.00000000` drift). Cross-arch parity: `L2-50` `0.007–0.012%` (>20× inside `E_numerical`), `B12` `0.75 nΩ`, `atx/padne` identical `6.11%` / `8.12%` medians and `native_port=12` decisions.
- [x] **Unit Suite & CI:** `3,602 passed` (`48.91 s`), `ruff` 0 errors, `ci_checks.py` `errors: []`, `validate_ledger.py` OK.

## Next Up — Milestone 2 (Awaiting Founder Prioritization)
- [ ] `B5` (`src/operating_sim/`): JEDEC 2R/DELPHI thermal territories, electrothermal coupling, 20 Watchdog scenarios, KiTherm + TI AN-1520 hardware checks.
- [ ] `B4` 3D/HF solvers: Deterministic cropped 3D ROI (`fidelity_mode`), Palace 3D PDN, Elmer conformal EM/thermal, openEMS SI/RF, remaining 375/449 hardware rows + 152-board corpus (`B13` 2,028 vias).
