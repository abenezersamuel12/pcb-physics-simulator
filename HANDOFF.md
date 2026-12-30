# HANDOFF.md — Milestone 4 Wave 0

1. ADR-011 freezes the passive contracts, worker defaults and solver workspace cleanup.
2. Existing board bytes must stay stable while new thermal, RF and part evidence travels explicitly.
3. The M3 fixture kept its digest. All 2,457 catalog files matched their hashes and decoded.
4. The incremental ARM64 image passed the isolated solver checks. A clean CMake rebuild remains unverified.
5. No scope decision is pending. Preserve the M3 baseline for independent review before merge.

**Branch** `feat/m4-wave0-adr011-contracts-docker` from `523a567801b9b47dba08371f8294e5740199b9dc`.
**Repository** `/Users/abenezersamuel/.gemini/antigravity/scratch/blank-slate-pcb-simulator`.

<!-- begin generated inventory -->
## Current checkout inventory

- 11 decisions (`ADR-001..011`) and 21,180 physical Python lines under `src/`.
- The raw manifest covers 4,915 files (1,936,616,544 bytes), including 2,352 active curated files (1,867,315,241 bytes) and 2,563 staging archive files (69,301,303 bytes).
- Parts catalog lists 2,457 parts (2,217 VERIFIED, 154 FAILED, 86 INCONCLUSIVE).
<!-- end generated inventory -->

## Wave 0 evidence

- H-11@v2 binds D-04 and D-05. The ledger retains seven decisions, 12 active hypotheses
  and six active macro hypotheses. Seven Protocols still expose 13 methods.
- The offline sidecar belongs to B1. Online workers receive canonical BoardIR. The M3
  multiphysics fixture SHA-256 is `9c36da816577b941fb4e6c601896561c5a9f06e20a4ffa7b32f0581eb5bfad95`.
- Mac ARM64 Colima is the sole heavy certification platform. The verifier VM has 10 GiB.
  A 16 GiB worker limit cannot demonstrate 16 GiB available memory on that VM.
- Local `blank-slate-pcb-sim:m4` image ID
  `sha256:ad7b5b3c3b567cbab3d996e53b29de7bcd407f9444cea3ac402bb63196244724`.
  Dependency downloads stalled. The m2 target used cached M3 runtime and openEMS build
  contexts plus FlowSolve.F90 from Elmer `5a8de867068be0568f09af40fb90fee300dfbede`
  compiled with elmerf90 against that runtime. The offline self-test found FlowSolve and ViewFactors.
- Isolated duct, Boussinesq cavity and diffuse-gray plate tests completed in under 30 s each.
  The two-file SPICE probe expanded the include. Changing the manifest recycled the worker,
  changed the receipt and triggered H-02 on the bad child digest.
- Requested suite across host and Colima, counting each test once, VERIFIED.
  requested 394, attempted 394, completed 394, failed 0, skipped 0.
  The host passed 387 and skipped seven live EM cases. Colima passed all seven.
  The separate B5 probe passed all 163 tests. Ruff, repository CI and both ledger checks passed.
- Local receipts in `/private/tmp/m4-wave0-evidence.xcAynW/` include `inputs.log`, `SHA256SUMS`,
  `build-local.log`, `mount.log`, `live.log` and the duct, cavity and radiation meshes, SIFs and outputs.

## Baseline and remaining work

The base commit's HANDOFF.md preserves M3 and CF-01 through CF-18 certification details,
including 22 ARM64 acceptance cases and the historical image IDs. Keep those results separate.
The L6-151 geometry memory profile, combined conjugate thermal validation, real-board EM
replay, catalog migration, B1 compiler and release certification belong to subsequent waves.
