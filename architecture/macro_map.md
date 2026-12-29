# 1-Page Macro Architecture Map — Blank Slate PCB Simulator

## 1. System Intent (`R`)
* **Primary Outcome:** Deliver QA'd/QC'd commercial PCB reinforcement-learning environments backed by a deterministic, anti-gaming physics simulator and pure verifier — exploiting the fact that **we control both sides** (offline environment/library packaging + online submission/grading).
* **Hard Operating Limits:**
  * Online RL fast path (`online_rl_fast`): `<= 120 s` total (`Gate 1 <= 0.2 s`, `Gate 2 <= 8 s`, `Gate 3 <= 120 s`, `Scoring <= 50 ms`).
  * Reference 3D certification (`reference_3d_cert`): `<= 1,800 s` (`Elmer <= 120 s / 1.2M tets`, `Palace <= 120 s / 6k OCC verts`, `openEMS <= 300 s / 1.2M cells`).
  * Zero silent drops, zero dual-authority submissions, bit-exact replay on certified worker profile, conservative error gating (`meaningful_difference > 2 * E_total`).
* **Permanent Scoreboard:** `tests/intent_witnesses/` (starting with the unanimous `L2-50` severed-via vertical-slice acceptance gate + 449-row real lab-hardware corpus + 163-exploit regression ledger).

## 2. Macro Topology (7 Strictly Acyclic Bounded Subsystems across 3 Planes)

```mermaid
flowchart LR
    Raw["Offline Raw CAD + BOM + Vendor Models"] --> B1["B1: Env & Component Compiler (D-01)"]
    B1 -- "QualifiedTaskPackage (H-01..H-03)" --> B6["B6: Hermetic Supervisor & Ledger (D-06)"]
    Agent["Agent DesignSolution (int nm)"] --> B6
    B6 -- "ClosedDecisionToken (H-04)" --> B2["B2: Candidate Compiler & Lowerer (D-02)"]
    B2 -- "ExactFabView + PhysicalTopologyGraph (H-05)" --> B3["B3: Buildability & Safety (D-03)"]
    B2 -- "SolverGeometryViews + Topology (H-05)" --> B4["B4: Passive Field Extractor (D-04)"]
    B4 -- "FieldModel + ErrorBounds (H-06)" --> B5["B5: Operating-Point Simulator (D-05)"]
    B5 -. "CoupledIterationState (via B6)" .-> B4
    B3 -- "BuildFacts" --> B6
    B5 -- "PhysicsMetrics" --> B6
    B6 -- "AuthenticatedFactsBundle (H-07)" --> B7["B7: Pure Verifier & Scorer (D-07)"]
```

## 3. Multi-Dimensional Subsystem Contracts ($G_A \subseteq A_B$)

| Producer -> Consumer | Wire Schema / Boundary Type | Quality / Accuracy Floor | p99 Latency Cap | Max Cost / Run | Governing Bet |
| :--- | :--- | :--- | ---: | ---: | :--- |
| `B1 -> B6` | `schemas/qualified_task_package.v1` (`QualifiedTaskToken`) | 12-gate commercial QA (`0` leak, `100%` controls) | `600,000 ms` (offline) | `$0.50` | `H-01@v1` |
| `B6 -> B2` | `schemas/design_solution.v1` (`ClosedDecisionToken`) | `0` unauthorized edits, `<= 8 MiB`, `0` floats | `200 ms` (decode) | `$0.001` | `H-04@v1` |
| `B2 -> B3/B4` | `schemas/canonical_board.v1` (`CanonicalMetalBoard`) | `0` topology delta, `23/23` CW-complex catch | `8,000 ms` | `$0.01` | `H-05@v1` |
| `B3 -> B6` | `schemas/build_facts.v1` (`VerifiedBuildFacts`) | `0` FN on shorts/opens/slots/severed terminals | `8,000 ms` | `$0.01` | `H-08@v1` (local) |
| `B4 -> B5` | `schemas/field_model.v1` (`QualifiedFieldModel`) | KCL `<=1e-7`, thermal `<=1e-6`, calibrated `E_total` | `60,000 ms` (2D) | `$0.05` | `H-06@v1` |
| `B5 -> B6` | `schemas/physics_metrics.v1` (`CoupledMetrics`) | Picard `<=1e-3 K`, zero `R_theta_JA` / phantom current | `30,000 ms` (2D) | `$0.03` | `H-11@v1` (local) |
| `B6 -> B7` | `schemas/facts_bundle.v1` (`AuthenticatedFactsBundle`) | `100%` key accounting, `0` dropped episodes | `120,000 ms` (fast) | `$0.10` | `H-07@v1` |
| `B7 -> Caller` | `schemas/score_receipt.v1` (`CertifiedScoreReceipt`) | `0/10,000` combo hacks, pure stdlib replay | `50 ms` | `$0.0001` | `H-14@v1` (local) |

## 4. Active Macro World-Simplifications (`7 / 7` Cap)
* **`H-01@v1` (Offline Absorption):** All messy CAD/BOM/datasheet normalization settles offline in `B1`; online physics never repairs vendor CAD.
* **`H-02@v1` (Pre-Qualified Closed Library):** Online grading uses only `B1`-compiled `PartBundle` closures with verified provenance & rights.
* **`H-03@v1` (Observable-Specific Qualification):** Each graded observable is individually hardware/corner qualified (`Δ > 2 * E_total`).
* **`H-04@v1` (Closed Typed Decision Authority):** Single integer-nm typed submission (`DesignSolution`) is sufficient for authorized agent design freedom without dual CAD files.
* **`H-05@v1` (Three-View Physical Metal Lowering):** Clipper2 integer-nm metal + `1 nm` CW-complex witness separates exact fab DFM from solver geometry with zero silent topology loss.
* **`H-06@v1` (Bounded 2D-Primary + Regime-Gated 3D Escalation):** 2D FEM/FV/TEM + fixed-port multiports cover fast grading; 3D Elmer/Palace/openEMS escalate only inside witnessed budgets.
* **`H-07@v1` (Fact-vs-Rubric Separation & Closed Episode Ledger):** Single-board physical facts decouple completely from `<50 ms` pure scoring, and every scheduled episode is accounted for without `reward=None` filtering.
