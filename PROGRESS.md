# PROGRESS.md — Milestone Ledger

## Milestone 0 — Blueprint & Founder Alignment (COMPLETE — `bc0f333`)
- [x] Forensic harvest (`audit/evidence/01..05`), 5 blind cross-model reviews, Obstacle-Abduction Audit (5/5 closed), locked `decisions/ADR-001..008.md`, `PRODUCT.md`, `AGENTS.md`, `architecture/{macro_map.md,assumptions.yaml}`.

## Milestone 1 — `L2-50` Vertical Slice + `pcb-data/` Salvage & Parts Library (COMPLETE — `431f28f`)
- [x] Wave 0 frozen passive `schemas/`, `scripts/ci_checks.py` (acyclic imports, Git churn, ledger), dual-arch `--network none` Docker.
- [x] Wave 1 parallel `GPT-6.3 Astra` builders + isolated Gemini adversarial audits (`B1`–`B4[dc-2d]` + `B6`), `425`-file `pcb-data/` salvage, `9/9` dual-arch acceptance (`L2-50`, `EX-10601`, `B12`, `atx/padne` 74 Kelvin rows).

## Milestone 2 — Full Multiphysics (`Thermal + 3D PDN/SI/RF + Electrothermal Picard`) & Expanded Parts Library (COMPLETE — `e852136`)
- [x] Locked `decisions/ADR-009.md`, froze additive M2 contracts, built dual-arch `--network none` `blank-slate-pcb-sim:m2` (`Clipper2 2.0.1`, `Gmsh 4.13.1`, `Elmer 9.0`, `Palace 0.20`, `openEMS 0.0.35 + nf2ff`, `ngspice 44.2`, `IBISCHK7 V7.2.1`, `scikit-rf 2.3.0`).
- [x] Parallel disjoint `GPT-6.3 Astra` builders + isolated Gemini adversarial approvals across `B1`, `B5`, `B4-Thermal`, `B4-EM-3D`, `B4` Dispatcher, and `B6` Multiphysics Supervisor; `17/17` dual-arch acceptance passed (`3,946 passed, 25 skipped`).

## Milestone 3 — Real Hardware Bench Validation, `ADR-010`, 100% Visual Parts Moat & Constraint-Flip Meta-Audit (`CF-01`..`CF-18`) (COMPLETE — `a9a5b45`)

### Phase 1 — `ADR-010` Physics, Real Bench Hardware, Visual PDF Parts Moat & Modal Bilinear PDN
- [x] Locked `decisions/ADR-010.md`: explicit `VoltageRegime` (`SELV_NO_BARRIER` / `HV_BARRIER`, `UNRATED` rejected), exact `B3` `analytic_arcs` edge clearances, simultaneous multi-rail `2 J1·J2` thermal cross-terms, `M x M` multi-port Palace 3D PDN with exact 1D edge coverage & simultaneous foil splitting (`e42879d`), and `256 MiB` streaming `BoardIR` boundary.
- [x] **100% Visual PDF Parts Library Moat:** Replaced brittle `pdftotext` extraction with `method_b2_hybrid_vision` across `2,345` OEM PDFs, verified `814` IBIS dual `R_on` endpoints, verified official Murata `DLW21SN900SQ2L` SPICE CM choke (`Z_cm@100 MHz = 96.249 Ω`) while quarantining non-passive `.s4p` (`1` quarantined asset), expanded catalog to **`2,457` parts (`2,217 VERIFIED / 154 FAILED / 86 INCONCLUSIVE / 0 SKIPPED`)** with zero host `/Users/` paths (`70f6c82`).
- [x] **Wave 2.7 Adaptive Modal `bilinear_s_to_y` (`7312189`):** Fixed ARM64 OpenBLAS `np.linalg.solve` symmetry drift on ill-conditioned Murata `GRM21BR61A106KE19.s2p` (`cond(I+S)=2.65e4`) via adaptive port/Hadamard modal transform + 106-bit double-double verification + phase-aligned SVD rank-lifting (`2.91e-16` max error in live Docker PDN, `0/315` vendor `.s2p` failures, fuzz-verified across 1,000 complex cases against 100-digit Decimal).

### Phase 2 — Adversarial Courtroom & Constraint-Flip Meta-Audit Execution (`CF-01`..`CF-18`)
Executed a full 4-stage Adversarial Courtroom (`STATUS: VERIFIED_RULING_COMPLETE`) and shipped all 18 verified rulings via disjoint linked-worktree waves, each audited `APPROVE` by fresh isolated Gemini reviewers under `ADR-008` (`0` leftover worktrees):
- [x] **Wave A1 (`324e0c6`):** Added pure acyclic leaf package `src/common_primitives/{outline,pads,bilinear}.py` (`ALLOWED_PACKAGE_DEPS["common_primitives"] = {"schemas"}`, leaf-purity & escaping-relative-import CI guards) + additive schema fields (`network_disabled`, `orphan_processes_detected`, `requested_fidelity_mode`, `executed_fidelity_mode`, `copper_loss_error_bounds`, `max_via_current_density_error_bounds`, nullable `gmsh_*`).
- [x] **Wave B1 — 5 Disjoint Subsystems (`e544aec`, `6202fc7`, `5b03957`, `584511d`, `6e7df26`):**
  - `B1` (`e544aec`): Wired `common_primitives.{bilinear,outline}`, dropped `PreFlightBoardToken`, typed EasyEDA signatures, public `Terminals`.
  - `B2` (`6202fc7`): Wired `common_primitives`, dropped `StrictBoardIRToken`/`CanonicalMetalBoard`, `compile_board_bytes` primary boundary, `require_dc_witness=True` default.
  - `B3` (`6e7df26`): Deleted verbatim duplicate `src/buildability/outline.py`, wired `common_primitives.{outline,pads}`, dropped `VerifiedBuildFacts`, wired `FabRuleDeck.min_slot_groove_width_nm` into `dfm_checker.py` with opposite-wall + circumscribed circular-cutter morphological reachability (leaving IEC `GROOVE_X_NM` untouched).
  - `B4` (`5b03957`): Wired `common_primitives.pads`, unconditional `rail.max_ir_drop_mv` enforcement, `0 mV` Kelvin guard, DC error-bound propagation, honest `requested_fidelity_mode` vs `executed_fidelity_mode` (`H-06` fail-loud on 3D override), `H-11` thermal guards, nullable `gmsh_*`.
  - `B5` (`584511d`): Wired `common_primitives.{bilinear,pads}`, mirrored `0 mV` Kelvin guard in `circuit_cosim.py`, emitted `executed_fidelity_mode` on all metrics, deterministic stubbed `ngspice` test.
- [x] **Wave B2 — `B6` Supervisor (`b5359e7`):** Eliminated all cross-package & intra-supervisor `_private` imports, retired decorative tokens & `<300 LOC` cap, wired real `network_disabled` & `orphan_processes_detected`, 64 KiB streaming base64 (`0o600` temp file, TOCTOU-safe workspace containment, `256 MiB` cap), strict `H-03` enforcement over verified metrics, structured `IV-TIMEOUT`/`IV-CONTAINER`/`IV-OUTAGE` + `H-12` fail-loud guards, `RuntimeTelemetry.stage_wall_ms`, CLI diagnostic subprocess isolation (`--timeout`, `"--"` option guard, `BaseException` reap).
- [x] **Wave C1 — Schemas & Intent Witnesses (`c67d791`):** Killed all 12 decorative tokens in `schemas/tokens.py` & dead schema fields (preserving all 6 live `DatasheetSpec` fields across `2,457/2,457` sealed bundles), achieved 100% signature/type parity across all 7 Protocols (13 methods) in `schemas/interfaces.py`, purified `tests/intent_witnesses/*.py` (zero internal/solver/`HypothesisId` imports, added permanent pure-DC `max_ir_drop_mv` + powered collapse + `0 mV` Kelvin witness).
- [x] **Wave C2 — CI, Docker, Ledger, Hooks & Manifest (`a9a5b45`):**
  - Synced `architecture/assumptions.yaml` (`D-00`..`D-06`, guarded `D-05 -> D-04` Picard cycle at 40 iters, removed hardcoded `current_patch_churn: 0`, real `schemas/` `boundary_type`s, `1,200 s` budgets), `architecture/macro_map.md`, `decisions/{ADR-002,ADR-008}.md`.
  - Split `requirements.lock` into hash-pinned `requirements.{runtime,dev,nodeps}.lock`; cleaned `Dockerfile` (`m1`/`m2` stripped of docs/CI so doc updates never bust runtime image digests; added dedicated `--network=none` `ci` stage; `.dockerignore` whitelists `!pcb-data/manifest.json`).
  - Added tracked executable `.githooks/pre-commit` (with linked-worktree `.venv` resolution via `--git-common-dir`, active via `core.hooksPath=.githooks`).
  - Reconciled `pcb-data/manifest.json` (`4,915` raw files / `1.94 GB` cleanly partitioned into `2,352` active curated `entries` + `2,563` uncurated `staging_entries`, restoring all 28 nested `README.md` files with exact `1,139`-input `parts_pipeline` baseline parity).
  - Upgraded `scripts/ci_checks.py` with word-boundary remediation churn gate + retouch telemetry, cross-package/intra-supervisor `_private` import ban + `scripts/` scan, `check_interface_parity()`, `check_witness_imports()` AST whitelist, embedded full ledger validator + disk resolution, structural doc-drift checks (hard caps on `PROGRESS.md`/`ADR-*.md` removed), and 2-layer `check_data_manifest(--verify-sha256)`.

### Local ARM64 Certification (`22/22 PASSED`, `0` Orphaned Containers — Linux `ovh-pcb` Skipped per User Directive)
- [x] **Local ARM64 Docker Targets Built & Verified (`Colima`, `--network none`):**
  - `:m3` / `:m2`: `sha256:48dee9dc7b8b0928f4c72d6b4606c7d6a6354023a0a1db66b21241cf2bffab5f`
  - `:m1`: `sha256:d45bafa3aaac852637b888b3e52d99316b6b3245137eb9924c531c35d34dc216`
  - `:ci`: `sha256:11450348f59835a8ed18bda6f054233bb0144f45c46212bc8edcbabbb0166605` (in-container `--network=none` `ruff` + `ci_checks.py` green!)
- [x] **Acceptance Suite (`22/22 PASSED`):**
  - M1 (`9/9`): `C1`–`C6`, `atx/padne` 74 Kelvin rows, `parts-query` CLI (`0.00000000` 3-run cold replay drift).
  - M2 (`8/8`): `atx/padne` held-out calibration (`19.93% -> 7.40%` Eurocircuits), KiTherm `AN50019`, Elmer 3D + Picard + runaway, 2D TEM SI, Palace 3D PDN (`S->Y = 2.91e-16`), openEMS 3D RF + shunt IFA, `2,457`-part library, cold multiphysics replay + `L4-110` (`16.14 s`).
  - M3 (`5/5`): `TI AN-1520` & `LM1117 TO-252` real thermal benches, `hwu-ring` VNA (`5.42%`/`6.01%`) & `gerber2ems` RF benches, `ADR-010` + `CF-06` + `C5` `M x M` PDN anti-cheat (`0.4701 > 0.4645 > 0.4496 Ω`), 152-board corpus (`L6-151` `23.69 MB` preflight, `24 MiB` streaming `4.79 s`, `L4-120` `95.34 s`, `L6-150` `19.17 s`), visual PDF parts moat + 3-run cold replay (`0.00000000` drift).
- [x] **Host Unit Suite & CI:** `4,861 passed, 28 skipped, 0 failed`; `ruff` clean; `ci_checks.py --require-git --verify-sha256` clean; `validate_ledger.py` OK.

## Remaining Unverified & Next Milestone Candidates
- [ ] `L6-151` (`77,253` primitives / `106,000` polygon holes) live B2 compilation memory reduction below `8 GiB` RAM + full 152-board automated sweep.
- [ ] `ti_ifa` live 3D openEMS FDTD RF solve & `AN50019` molded copper-slug package modeling.
- [ ] Live multi-pin SPICE package-pinout binding across split bundles & disposition of remaining `154 FAILED / 86 INCONCLUSIVE` parts.
- [ ] External RL reward-scorer integration using read-only `ErrorBarGatingHook` & optional Linux x86-64 release parity check if requested later.
