# Isolated Obstacle-Abduction Audit of Blank-Slate Spec (Pre-Code)

*Run strictly blind over `PRODUCT.md`, `architecture/macro_map.md`, `architecture/assumptions.yaml`, and `requirements/BOUNDED_SUBSYSTEM_REQUIREMENTS.md` (zero access to `audit/` or transcripts). All 5 findings below were resolved directly in the blank-slate requirements and ledger before handing off to the Chief Architect.*

1. **Finding 1 (`B2 -> B4 -> B6 -> B7` Complexity-Weaponization, Two-Sided Error Gating & Error-Namespace Collision):**
   - Split disjoint error namespaces: `AssumptionViolation (H-*)` (world/simulator assumptions), `CandidateViolation (CV-*)` (agent design defects/complexity/tamper), `InfraViolation (IV-*)` (worker crash/replay drift).
   - Derived `B2` per-task object/vertex caps from active `B4` solver caps (failing loud as `CV-COMPLEXITY` in Gate 1/2 with zero retries).
   - Required `B7` to hard-zero `certified_score` on any required `Held_ID`/`Failed_ID`/`CV-COMPLEXITY`, and enforced two-sided `E_total` gating (`observed ± E_total` strictly inside safety/non-regression limits).
2. **Finding 2 (`B4 <-> B5 <-> B6` Electrothermal Contract, Latency & Runaway Classification):**
   - Replaced bare `TemperatureState` with typed `CoupledIterationState` (`schemas/coupled_state.v1`: `temperature_field`, `device_power_map`, `spatial_joule_heat_map`, `iteration_idx`, `max_iterations`, `damping_alpha`, `residual_K`) and bounded total iteration wall time (`<= 100 s` inside cached subprocess).
   - Added `CV-THERMAL-RUNAWAY` (`HARD_DESIGN_FAILURE`, score `0.0`) when energy balance holds (`<= 1e-6`) but `T_max` diverges monotonically past physical ceiling.
3. **Finding 3 (Three Self-Blinding Sensors in `assumptions.yaml` — `H-06`, `H-14`, `H-02`):**
   - `H-06`: Upgraded from Top-K-only 3D check to stratified shadow 3D sampling across full 2D score distribution (Top-K + mid-tier + baseline + geometric-novelty outliers).
   - `H-14`: Added upstream raw-`DesignSolution` end-to-end physical mutation canary (`B2 -> B7`) and hard-gated via/trace `J_max` fusing whenever Thermal is gated off.
   - `H-02`: Tightened canary to `rights_tag == redistributable` for public/shipped packs and `provenance_tier in {vendor_verified, datasheet_extracted}` for commercially graded observables.
4. **Finding 4 (`B1/B2/B3/B4/B5` Pin Symmetry, Movable Ports, Topology Passage & Public Operating Contract):**
   - Added `pin_equivalence_classes` ($S_2$) & `instance_equivalence_groups` ($S_k$) to `SchematicAndTerminalContract`.
   - Bound `PortAndTerminalSpecs` logically to `(component_id, logical_pin_group_id)` dynamically resolved on `CanonicalBoard` by `B2`, and routed `PhysicalTopologyGraph` through `B2 -> B4 -> B5`.
   - Moved nominal `operating_cases`, `VoltageDomainMap`, and target specs to Public Workbench Pack (keeping hidden corners, weights, and reference solution private), and placed `min_metric_coupling` inside `FrozenRubric` (computed offline in `B1` Gate 5).
5. **Finding 5 (`B3` 2.5D Insulation / DTI / Floating-Metal Bridging & `B2` Cross-Net PTH / Gap Drift):**
   - Upgraded `B3` (`H-08`) to a 2.5D surface-and-wall graph across Top/Bottom/exposed slot & outline edges, separated solid `DTI` from air clearance routed around FR4, and enforced IEC floating-metal bridging.
   - Resolved `B2` (`H-05`) Clipper2/arc boundary explicitly, mandated pre-subtraction solid-disc closed-set (`distance == 0`) cross-net PTH short checks, and added `max_inter_conductor_gap_delta_nm` to `GeometryApproximationWitness`.
