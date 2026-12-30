# PROGRESS.md — Milestone Ledger

## Milestone 0 — Blueprint & Founder Alignment (COMPLETE — `bc0f333`)
- [x] Forensic harvest (`audit/evidence/01..05`), 5 blind cross-model reviews, Obstacle-Abduction Audit (5/5 closed), locked `decisions/ADR-001..008.md`, `PRODUCT.md`, `AGENTS.md`, `architecture/{macro_map.md,assumptions.yaml}`.

## Milestone 1 — `L2-50` Vertical Slice + `pcb-data/` Salvage & Parts Library (COMPLETE — `431f28f`)
- [x] Wave 0 frozen passive `schemas/`, `scripts/ci_checks.py` (acyclic imports, hard doc caps, Git churn, ledger), dual-arch `--network none` Docker.
- [x] Wave 1 parallel `GPT-6.3 Astra` builders + isolated Gemini adversarial audits (`B1`–`B4[dc-2d]` + `B6`), `425`-file `pcb-data/` salvage, `9/9` dual-arch acceptance (`L2-50`, `EX-10601`, `B12`, `atx/padne` 74 Kelvin rows).

## Milestone 2 — Full Multiphysics (`Thermal + 3D PDN/SI/RF + Electrothermal Picard`) & Expanded Parts Library (COMPLETE)

### Wave 0 — Locked `ADR-009`, Frozen M2 Schemas & Dual-Arch Multiphysics Docker (`2bdec34`)
- [x] Locked `decisions/ADR-009.md` (parallel thermal + 3D ROI, additive integer `FabProcessCalibration` + `ThermalBoundarySpec` + JEDEC 2R banning `R_theta_JA`, expanded parts library, `1,200 s` Linux VPS cap).
- [x] Froze additive M2 contracts across `schemas/` (zero floats in `BoardIR`, explicit `FidelityMode` per-domain switches, `CoupledIterationState`, `PhysicsMetrics`).
- [x] Built & self-tested dual-arch `--network none` `blank-slate-pcb-sim:m2` (`Clipper2 2.0.1`, `Gmsh 4.13.1`, `Elmer 9.0`, `Palace 0.20`, `openEMS 0.0.35 + nf2ff`, `ngspice 44.2`, `IBISCHK7 V7.2.1`, `scikit-rf 2.3.0`, `pdftotext 25.03.0`).
  - Final ARM64 digest: `sha256:f5afd5cc516c89257b5c60d3f3b40afd407ee4e930022020c110df2ef4e69db2`
  - Final x86-64 digest: `sha256:7a1f33262fd4942d4850318067b207d988713bbc7225f84b26051ce10a033efb`

### Wave 1 & Wave 2 — Parallel Disjoint Builders + Isolated Gemini Adversarial Audits (`ADR-008`)
All linked worktree branches audited `APPROVE` by isolated read-only Gemini reviewers, merged conflict-free to `main`, and worktrees/branches removed (`0` leftover worktrees):
- [x] `B1` Importers & Parts (`c2baeae`): KiCad 10 (`67/67` KiTherm), aux-origin Gerber (`EXCELLON_AUX_ORIGIN_ALIGNED`), `ADR-009` pass-through, behavioral `ngspice`/`IBISCHK`/`Method B2` (LGA/module support).
- [x] `B5` Operating-Point Simulator (`29cad40`): `src/operating_sim/{_common,thermal_coupling,pdn_skrf,circuit_cosim,simulator}.py` (`101/101` tests, 20 Watchdog thermal defenses, `CV-THERMAL-RUNAWAY`, `R_theta_JA` banned, direct `scikit-rf` PDN).
- [x] `B4-Thermal` (`f72a4a4`): `src/field_extractor/{thermal_2d,thermal_elmer_3d}.py` (`42/42` live Docker tests, conformal Elmer 3D residuals `<= 2.28e-11`, anisotropic copper + thermal territories + forced convection + emissivity + transient).
- [x] `B4-EM-3D` (`cfaba35`): `src/field_extractor/{roi_crop,si_2d_tem,pdn_palace_3d,rf_openems_3d}.py` (exact `2*h` CBCPW, 5-stage adaptive Palace 3D `< 1%`, openEMS + nf2ff + DC-shorted shunt antennas).
- [x] Wave 2A `B4` Dispatcher & Calibrated DC (`26f4600`): `FabProcessCalibration` + copper `rho(T)` in `dc_2d.py`, 5-domain multiphysics dispatcher & Palace `r_dc_ohm > 0` handoff in `extractor.py`.
- [x] Wave 2B `B6` Multiphysics Supervisor (`bc90a3f`): `runner.py` (`261 LOC < 300`), external `B4 <-> B5` damped Picard loop, closed-world accounting, `1,200 s` / `6 GiB` container enforcement, `_FAST_REJECT_B64_LIMIT=2_500_000`.

### Expanded `pcb-data/` & Offline Verified Parts Library (`c51cf2a`)
- [x] Portable `pcb-data/manifest.json` (`1,339` files, `383 MB`, `0` `/Users/` host paths) including KiTherm (`AN50019`), `gerber2ems`, `atx/padne`, `L4-110`, and raw component assets.
- [x] Rebuilt `pcb-data/parts_library/` live inside `--network none` ARM64 Docker: **`116 VERIFIED / 12 INCONCLUSIVE / 2 FAILED`** (`130` parts: `74` SPICE, `9` IBIS, `23` Touchstone, `10` datasheets; `DLW21SN900SQ2L` & corrupt `1N4148W_CD4148_Diodes` honestly `FAILED`; `0` skipped; `0` `/Users/` paths).

### Integration Fixes, Honest Adversarial Churn & Hygiene Polish
- **Pre-merge adversarial rounds (honest disclosure):** Every Wave 1/2 branch underwent 1–3 isolated adversarial review rounds before merge (catching anti-laundering bypasses, Gerber cutouts, real IBIS/SPICE wiring, drill slivers, hollow-bore masking, 5-stage adaptive Palace ladder, thermal crop shields, RF shunt/port-2 checks, Picard refdes/TCR bugs, and `/work/` path normalization).
- **Post-merge fixes (all audited `APPROVE` under `ADR-008`):**
  - `762f133`: Validated `raw_models/` Docker bind-mount + authoritative `PCB_DATA_DIR=/parts_data` containment (`operating_sim/_common.py`, `supervisor/worker_pool.py`), plus `c1` receipt transparency & monotonic parts assertions.
  - `ac1840c`: Fail-loud `_symmetrize_zero_row_sum`, edge-wise tie contraction (`_contract_laplacian`), and skew-symmetric `_edge_flux` residual refinement in `dc_2d.py` — resolved Linux x86-64 `J4.2` KCL marginality on `AR=1.05e6` `1 nm` boundary slivers and cut `L2-50` KCL residuals `45–125×` (`<= 6.37e-12`).
  - `e852136`: Portable `ADA_VALIDATE_LEDGER` path in `scripts/ci_checks.py`, real `tests/unit/` probe paths in `architecture/assumptions.yaml`, and ADR-009 witness bounds (`test_m2_1`, `test_m2_6`).

### Dual-Architecture Acceptance Gate (`17/17 PASSED` on BOTH ARM64 & Linux x86-64)
- [x] **Mac ARM64 (`Colima`, `--network none` Docker):** `17/17 PASSED` (`9/9` M1 + `8/8` M2), `0` orphaned containers.
- [x] **Linux x86-64 (`ovh-pcb`, `--network none` Docker):** `17/17 PASSED` (`9/9` M1 + `8/8` M2), `0` orphaned containers.
- [x] **Cross-Arch Parity:** Exact bit-for-bit JSON match on `M2-2` (KiTherm AN50019), `M2-4` (2D TEM SI), `M2-7` (Parts Library); `0.007–0.012%` on `L2-50` DC; identical `atx/padne` out-of-sample calibration (`6.11%` Aisler, `11.43% -> 8.61%` Eurocircuits, `+17.65% / +6.38%` overetch); `0.008%` Elmer 3D; `0.0017%` Picard hot R; `0.045%` Palace L / `0.000%` attached PDN Z_peak; `0.00000000` 3-run cold replay drift per arch; `2,379`-via `L4-110` `59.55 s` ARM64 / `227.21 s` x86-64.
- [x] **Unit Suite & CI:** `3,946 passed, 25 skipped` (host-unavailable native container solvers), `ruff` 0 errors, `ci_checks.py` `errors: []`, `validate_ledger.py` OK, Git churn `<= 2/5` across all 6 decisions.

## Next Up — Milestone 3 (Awaiting Founder Direction)
- [ ] Full 152-board corpus preflight & multiphysics sweep (incl. `2,028`-via `B13`, `L6-151` `23.81 MB > 16 MiB` BoardIR cap, `L6-150` `CV-SCHEMA`) + remaining hardware rows (`TI AN-1520`, `gerber2ems` VNA curves, `AN50019` molded copper-slug model).
- [ ] Deferred M3 items: `UNRATED` `0 mV` insulation verdict policy (P-2), `B3` outline `analytic_arcs` (P-3), simultaneous multi-rail `2 J1·J2` cross-terms & large-board BoardIR limit (P-6), `error_bar_gating` policy evaluation, and remaining `12 INCONCLUSIVE / 2 FAILED` parts disposition.
