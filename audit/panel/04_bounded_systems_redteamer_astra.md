# Panelist D — Bounded-Systems & Adversarial RL Verifier Architecture

**Recommendation — Build a closed-world verifier around a single, immutable task definition and a strictly bounded agent-edit language.**

We own the workbench, component library, task generator, simulator and grader. We should exploit that ownership aggressively. The agent needs freedom to design a PCB. It needs no authority over the physical meaning of that PCB, how it is measured, or how its performance is graded.

The historical evidence makes this distinction critical. Of **163 confirmed exploits, 36 were verifier bugs, 37 were contract holes and 90 were simulator blind spots.** Perfect submission validation alone would leave the largest category untouched. [E04 §1]

The architecture must therefore establish three independent guarantees.

- **Identity** — The submitted design, simulated design and manufactured design describe the same physical object.
- **Validity** — Every rewarded measurement is physically meaningful within its declared accuracy envelope.
- **Integrity** — An agent cannot improve its reward by making the evaluator less capable of measuring its design.

These are proposed engineering requirements. Historical measurements are identified separately. No finite architecture can guarantee immunity to unknown exploits.

---

# 1. Standardized RL Submission Contract

## 1.1 Eliminate dual-authority submissions permanently

**The only agent-controlled submission is a typed set of design decisions.**

```text
                  PRIVATE, IMMUTABLE
                 QualifiedTaskPackage
                          │
Agent DesignSolution ─────┤
                          ▼
                 Trusted compiler
                          │
                   CanonicalBoard
                  ┌───────┼────────┐
                  ▼       ▼        ▼
               Physics   DFM    CAD export
                  │       │
                  └───┬───┘
                      ▼
                  FactsBundle
                      │
                Frozen rubric
                      ▼
                   Reward
```

Retire `project.zip` containing independently editable `layout.json` and `.epcb2`.

The agent may use CAD tools, Python, an interactive editor or optimization software inside its workbench. Every interface must ultimately produce the same `DesignSolution`.

EasyEDA, KiCad, Gerber and manufacturing files become **generated exports**. None is accepted as a second grading authority.

This removes the entire representation disagreement behind `EX-014`, `EX-201b`, `EX-2701`, `EX-4401`, `EX-6201b`, `EX-10801` and `EX-7501`. Historical parity checks still permitted coordinate tolerances, stackup deviations and an unresolved inner-plane void exploit. [E04 §1.1]

## 1.2 Exact ownership of submitted information

| Object | Authority | Agent permission |
|---|---|---|
| Board dimensions, origin, outline, mounting holes | Task package | Frozen unless explicitly editable |
| Layer order, dielectric, copper, plating, materials | Task package | None |
| Schematic connectivity and logical pin identities | Task package | None for layout tasks |
| Source/load terminals, currents, voltage signs, ambient, operating corners | Task package | None |
| Component models, footprints, pad groups, thermal parameters | Qualified library | Select authorized alternatives only |
| Component placement and orientation | Agent | Within declared constraints |
| Routing, vias, copper regions, plane voids | Agent | Within declared constraints |
| Zone refill, teardrop generation, drill cutting | Trusted compiler | Select approved parameters only |
| Solver, fidelity, tolerances, probes and budgets | Physics contract | None |
| Baseline, rubric, validity gates and reward | Private verifier | None |

More advanced task families extend the decision language explicitly. An ECO task can expose a component-choice operation. A co-design task can expose a bounded circuit graph. Neither accepts arbitrary changes to the task manifest.

## 1.3 Exact wire format

Use a versioned, deterministic CBOR schema following RFC 8949. Provide a convenient Python SDK and human-readable diagnostic projection.

```text
DesignSolutionV1 {
    schema_version      : uint16
    task_release_digest : bytes[32]
    placements          : sorted_unique<Placement>
    part_choices        : sorted_unique<PartChoice>
    tracks              : sorted_unique<Track>
    vias                : sorted_unique<Via>
    copper_regions      : sorted_unique<CopperRegion>
    plane_voids         : sorted_unique<PlaneVoid>
    task_decisions      : sorted_unique<AuthorizedDecision>
}

Placement  = (instance_id, x_nm, y_nm, orientation_id, side_id)
Track      = (id, net_id, layer_id, width_nm, path[])
Via        = (id, net_id, via_template_id, x_nm, y_nm)
PartChoice = (instance_id, qualified_variant_id)
```

Mandatory encoding laws:

- All coordinates and dimensions use checked integer nanometres.
- All electrical identities use package-assigned integers. Display names have no electrical meaning.
- Every instance, logical pin, physical pad, terminal and mutable object has a unique identity.
- Every collection has a release-specific maximum length.
- Reject duplicate identities, unknown fields, unknown tags, indefinite-length objects, trailing bytes and noncanonical encodings.
- No floating-point inputs, executable expressions, file references, external dependencies, compressed streams or arbitrary metadata.
- Mandatory fields have no implicit defaults.
- The host assigns episode identity, submission sequence and deadline. The agent cannot select them.

The transport accepts one length-prefixed binary message. Enforce the byte limit before allocation.

**Initial proposed limits:** 8 MiB per submission, 100,000 editable objects, 500,000 total vertices and nesting depth 12. Individual task releases may tighten these limits.

A ZIP bomb, path traversal, Unicode net alias, duplicate archive member or forged solver configuration has no valid representation in this language.

## 1.4 Trusted compilation is a security boundary

Compilation must execute in this order.

1. Verify the server-selected task release and validate the submission schema.
2. Resolve all references against the immutable package.
3. Apply authorized decisions to the frozen board skeleton.
4. Validate edit permissions over complete physical extents, including pads, drills and generated copper.
5. Generate footprints, pours, thermals, teardrops, slots and plane cutouts using pinned rules.
6. Construct the physical conductor geometry and independently recover electrical connectivity.
7. Compare recovered connectivity against the required pin-level schematic.
8. Emit the immutable `CanonicalBoard` and a complete `CompilationWitness`.

The compiler must check every layer and every conductive primitive. Global copper-area totals, centroids and via counts cannot establish physical equivalence.

Preserve three derived representations with common object lineage.

| Representation | Purpose | Forbidden behavior |
|---|---|---|
| Exact fabrication geometry | DFM, short detection, clearance, edit locks | Simplification or topology repair |
| Physical connectivity graph | Opens, shorts, isolation, terminal reachability | Inferring connectivity from matching net labels |
| Solver geometry | Meshing and numerical analysis | Unwitnessed topology or geometry changes |

The evidence supports this separation. Simplification erased three of four 12 µm shorts, while exact-lattice topology verification caught 23/23 destructive mutations that the old prober missed entirely. [E03 §2.1 BP-6A, §2.5]

**Runtime repair is prohibited.** An invalid design receives an explicit violation. Only offline curation may repair source CAD.

## 1.5 Exploit closure by construction

| Historical exploit | Structural prevention |
|---|---|
| Dual-file disagreement | Exactly one agent-controlled design object |
| `10 oz` copper or `εr=1.0` tampering | Stackup absent from submission schema |
| Hidden fills, teardrops and inner-layer voids | Every conductive region originates from a typed decision or trusted generation rule |
| `GΝD` Greek homoglyph, whitespace, case drift | Integer net identity |
| Floating, missing or shifted vias | Explicit net and via-template IDs, followed by physical connectivity recovery |
| Spoofed SHA, `routed_fraction`, DFM counts or solver evidence | Host recomputes all derived information |
| Arbitrary negative, NaN, Boolean or infinite solver parameters | No agent-supplied solver parameters |
| ZIP bombs, symlinks and archive ambiguity | No archive reader in the online submission path |
| Unauthorized footprint or schematic changes | Closed variant menus and pin-level equivalence |
| Intentional evaluator timeout | External watchdog, bounded retries and mandatory episode accounting |

## 1.6 Reward accounting is part of the submission contract

Every episode enters an append-only ledger **before** the agent begins work.

The ledger records the task release, episode ID, latest accepted checkpoint, submission digest, execution attempts, terminal disposition and reward.

| Terminal disposition | RL reward | Evaluation treatment |
|---|---:|---|
| Verified | Computed value | Included |
| Invalid submission | 0 | Included |
| Proven hard design failure | 0 | Included |
| Agent exceeds published design-complexity limits | 0 | Included |
| Agent deadline | Grade latest valid checkpoint, otherwise 0 | Included |
| Infrastructure failure | Retry identical submission | Remains pending |
| Unresolved evaluator failure | 0 as operational fallback | Flag, quarantine and replay before certification |

Capture host-controlled checkpoints every 60 seconds and on explicit submission.

Allow two infrastructure retries using the identical submission and pinned execution profile. Never permit an agent to redesign during a retry.

**No episode disappears, no `reward=None`, no resampling until success.** Unresolved evaluator failures invalidate the affected certified evaluation. Report their frequency separately from agent failures.

The 16,000-rollout experiment showed that dropping null rewards inflated a true 15% pass rate to 46.8%, reaching 100% under maximal exploitation. Retry preserved the underlying rate. [E03 §2.1 BP-6B]

---

# 2. Exact Three-Plane Trust & Lifecycle Separation

## Plane 1 — Offline task authoring, curation and library qualification

**Owner:** Environment factory and independent qualification team.

**Input:** Arbitrary CAD, schematics, BOMs, datasheets, vendor models and engineering intent.

**Output:** A signed, immutable `QualifiedTaskPackage`.

Everything messy belongs here. EasyEDA dialect handling, missing attributes, BOM reconciliation, datasheet extraction, CAD normalization, model acquisition and human corrections are offline operations.

Each release contains:

```text
QualifiedTaskPackage
├── canonical_seed
├── schematic_and_terminal_contract
├── authorized_design_space
├── material_and_stackup_contract
├── operating_cases
├── qualified_component_closure
├── required_observable_manifest
├── accuracy_and_resource_profiles
├── public_workbench_manifest
├── private_baseline_and_rubric
└── qualification_receipt
```

Every dependency is content-addressed. The release manifest binds all dependency digests, compiler versions, physics image and verifier version.

Separate public and private packages physically. The agent receives only the public projection.

### Library qualification laws

- Exact manufacturer, part, package, pin order, pad group, polarity and operating corner.
- Every physical parameter carries source evidence, units, applicability range and uncertainty.
- Every model must pass behavioral fixtures. Parsing successfully establishes syntax only.
- Reject fabricated PDFs, approximate part-number matches and silent substitutions.
- Keep `vendor_verified`, `datasheet_extracted`, `bounded_family_prior` and `explicit_hold` distinct.
- Priors may support screening. They cannot establish a commercially graded physics claim without separately qualified bounds.
- Require explicit redistribution rights for every asset shipped to customers. Restrict private models to authorized deployments.

These requirements are material. The audit found 2,069 normalized component records, but only 74/107 evaluated SPICE models passed behavioral checks. None of the 35 OEM IBIS/Touchstone files had affirmative redistribution rights. [E02 §§3.1–3.3]

### Release lifecycle

```text
DRAFT → CURATED → QUALIFIED → SEALED → RELEASED
                       │                   │
                       └──── QUARANTINED ◄─┘
```

Changes to geometry, operating assumptions, models, solver builds or rubrics create a new release.

No production package is edited in place. Preserve old releases for reproducibility and customer dispute resolution.

## Plane 2 — Online hermetic physics core

**Owner:** Simulation engineering.

**Function:**

```text
simulate(CanonicalBoard, FrozenPhysicsContract) → FactsBundle
```

The resolved board and physics contract contain everything required to perform the calculation.

The core has zero knowledge of task difficulty, reward weights, agent identity, preferred design or reference score.

It must:

- Execute the exact required measurement plan.
- Use fixed terminal identities and load groups.
- Resolve every model from the pinned library closure.
- Produce DFM, topology, numerical, conservation and uncertainty evidence.
- Record the exact candidate geometry used by each measurement.
- Return structured failure for every unsupported or inconclusive calculation.

It must never download assets, discover components heuristically, infer missing operating conditions, repair CAD or silently select a cheaper physical model.

```text
Fact {
    observable_id
    candidate_digest
    operating_case_id
    terminal_group_ids
    value_and_unit
    status
    solver_and_fidelity_id
    numerical_error
    model_error
    dimensional_error
    conservation_witness
    geometry_witness
    provenance_digest
}
```

The `FactsBundle` contains exactly one disposition for every required observable and operating case.

**A missing measurement is a failed contract check.**

## Plane 3 — Pure verifier and anti-gaming scorer

**Owner:** Independent verifier engineering.

**Function:**

```text
score(FactsBundle, FrozenRubric) → ScoreReceipt
```

The scorer receives authenticated facts and a frozen rubric containing the required manifest, baseline evidence and eligibility rules.

No CAD parsing. No meshing. No simulator imports. No model fitting. No network. No design-dependent changes to the rubric.

Execution order:

1. Validate trusted origin, schemas, release identity and candidate lineage.
2. Require exact equality between expected and observed measurement keys.
3. Validate evidence quality, units, bounds and conservation.
4. Establish physical buildability and mandatory safety eligibility.
5. Evaluate qualified performance and non-regression requirements.
6. Calculate reward and produce a complete deduction record.

### Recommended scoring law

```text
Invalid or untrusted submission                 → 0
Mandatory connectivity/buildability failure    → 0
Mandatory safety failure                       → 0
Required evidence unavailable                  → evaluator disposition
Otherwise                                      → 0.20 V + 0.80 P
```

`V` measures graded manufacturability beyond mandatory minimums.

`P` aggregates qualified engineering objectives with frozen weights, explicit direction, target bands and mandatory per-domain floors.

For repair tasks, normalize improvement against the frozen starting design, with zero credit for a no-op. Reject releases with a degenerate normalization range.

This deliberately tightens the historical 80/20 formula. Catastrophic violations should never purchase partial commercial success through unrelated strengths.

The evidence showed 95/96 routed nets earning 0.9912, a 150°C IC earning 0.9356 and a 500 Ω PDN spike earning 0.966. [E04 §1.1, EX-003/011/026]

A separate, explicitly versioned training reward may provide intermediate shaping. It must never be reported as certified task success.

### Trust boundary enforcement

Run the workbench, compiler/physics service and verifier in separate security contexts.

Use read-only images, unprivileged execution, disabled networking, no host repository mounts, no inherited workspace, isolated scratch directories and broker-controlled artifact transfer.

The host authenticates execution receipts. A candidate-supplied hash establishes no trust.

---

# 3. Mandatory Bounded-Subsystem Contract

**No subsystem enters production without a machine-readable contract and an independent acceptance witness.** This applies equally to geometry, library extraction, meshing, physics, scoring, packaging and rollout accounting.

## 3.1 Four-dimensional contract

| Dimension | Mandatory declaration | Acceptance condition |
|---|---|---|
| **1. Semantic** | Typed inputs, outputs, units, ownership, supported topology, exclusions, assumptions | Every input is accepted explicitly or rejected explicitly |
| **2. Physical and numerical** | Accuracy bounds, conservation identities, uncertainty, convergence, calibration population | Independent evidence demonstrates the claimed envelope |
| **3. Computational** | Input size, complexity, wall time, memory, mesh size, iterations, output bytes | External enforcement prevents unbounded execution |
| **4. Evidentiary** | Provenance, determinism profile, black-box oracle, negative controls, regression fixtures | Independent reproduction establishes correctness and failure behavior |

An unsupported assumption must be detectable before its result becomes reward-eligible.

## 3.2 Mandatory implementation checklist

Every subsystem must satisfy all twelve requirements.

- [ ] One named owner, version, responsibility and explicit exclusion list.
- [ ] Closed, strictly typed input/output schemas with units and physical ranges.
- [ ] Enumerated falsifiable assumptions with runtime guards.
- [ ] Declared minimum and maximum supported input complexity.
- [ ] Explicit absolute and relative accuracy bounds.
- [ ] Independent conservation or structural invariants.
- [ ] Hard computational budgets enforced outside the implementation.
- [ ] Complete input-to-output accounting with object lineage.
- [ ] Deterministic execution and canonical serialization.
- [ ] Typed failure outcomes, including partial and unsupported cases.
- [ ] Independent black-box positive, negative and metamorphic witnesses.
- [ ] Versioned qualification receipt and automatic quarantine conditions.

## 3.3 Proposed initial computational envelopes

These are **design limits to qualify**, not claims of demonstrated throughput.

| Subsystem | Wall cap | Memory cap | Additional hard limit |
|---|---:|---:|---|
| Decode and permission validation | 200 ms | 256 MiB | 8 MiB input |
| Compilation and physical topology | 8 s | 2 GiB | 500k input vertices |
| DFM and mechanical gates | 8 s | 2 GiB | Bounded spatial-query work |
| 2D DC/PI/SI/thermal combined | 120 s | 4 GiB | Contract-specific mesh/DOF limits |
| Qualified 3D Elmer | 120 s | 8 GiB | 1.2M tetrahedra |
| Qualified Palace | 120 s | 8 GiB | 6,000 CAD-kernel vertices plus tet cap |
| Qualified openEMS | 300 s | 8 GiB | 1.2M cells plus fixed step cap |
| Pure scoring | 50 ms | 128 MiB | Bounded fact count and output |

Each release must declare an aggregate budget covering all required cases, refinements and escalations.

Enforce process-tree deadlines, memory, CPU, process count, scratch storage and output limits from an external supervisor. Native-library hangs require process termination.

A release that cannot fit its advertised runtime envelope is ineligible for that runtime class.

MainBoard4 exceeded the Elmer DC budget at 3.46M tetrahedra, Palace exceeded 11,600 vertices and openEMS exceeded 300 seconds. Clean internal CAD does not eliminate solver scaling limits. [E02 §4B]

## 3.4 Mandatory physical validity laws

| Subsystem | Non-negotiable invariant | Independent witness |
|---|---|---|
| Geometry | No missing drills, islands, slots, holes or conductors | Exact-lattice connectivity and independent fabrication rendering |
| Connectivity | Every required physical pin reaches its declared terminal group | Independently reconstructed connected components |
| DFM | Full raw geometry, both board sides, every relevant layer | Analytic clearance, annulus and rotated-slot fixtures |
| DC | Fixed source/load/return, KCL, terminal voltage and power balance | Kelvin coupon, analytic resistor and severed-rail control |
| Thermal | All dissipating devices and pads accounted for, coupled energy balance | Multi-heater fixture and calibrated hardware family |
| PI | Connected decaps only, valid extraction and reference return | Independent circuit solution and physical cut mutation |
| SI | Correct reference planes, differential pairing, passivity where applicable | Analytic transmission line and measured two-port |
| RF | Valid excitation, probe span, convergence, accepted power and port geometry | Measured reference plus mesh/window perturbation |
| Scoring | Exact required coverage, monotonicity and hard-gate dominance | Independently calculated reward fixtures |

For initial numerical qualification, require normalized DC current and power residuals ≤`1e-7`, thermal energy imbalance ≤`1e-6`, and solver-specific convergence thresholds defined before testing.

These are proposed numerical gates. Passing them establishes numerical consistency only.

The Palace experiment returned `rc=0` and apparent energy agreement of `5.4e-13` while producing a 9.69-million-fold inductance error. Independent port geometry and residual checks exposed the failure. [E03 §2.1 BP-1A]

## 3.5 Accuracy determines whether a metric may influence reward

For each graded observable, conservatively bound:

```text
E_total = E_numerical + E_model + E_dimensional + E_input
```

Require:

```text
minimum_meaningful_difference > 2 × E_total
```

Also require 100% ranking stability on qualification pairs across nominal and declared adverse corners, including ±20% component variation where applicable.

If uncertainty overlaps a grading threshold, use the frozen conservative decision rule or escalate to a qualified higher-fidelity solver. Never award a precision-dependent win from an indeterminate result.

**Do not extrapolate calibration across unsupported board families.**

The hardware evidence includes a 5.79% median DC error across 74 Kelvin readings, alongside individual errors reaching 54–65%. Thermal 2D models missed 3D hotspots by 7.24–35.80 K. The watchdog found zero solid end-to-end thermal scenarios out of twenty. [E03 §§2.3–2.4; E04 §2.1]

Those findings prohibit a blanket commercial accuracy claim.

## 3.6 Zero silent drops and fail-loud laws

Every subsystem must reconcile:

```text
Expected IDs = Verified IDs ∪ Failed IDs ∪ Held IDs ∪ Explicitly excluded IDs
```

The sets must be disjoint. Exclusions must be authorized by the frozen task contract before candidate evaluation.

Use typed errors across every boundary.

```text
AssumptionViolation {
    code
    subsystem_version
    assumption_id
    candidate_digest
    affected_object_ids
    expected
    observed
    disposition
    witness_digest
}
```

| Code | Meaning |
|---|---|
| `H-01` | Release, baseline or trusted-origin mismatch |
| `H-02` | Schema, units, physical range or conservation violation |
| `H-03` | Missing physics evidence, unauthorized fallback or disconnected probe |
| `H-04` | Rubric or observable-manifest mismatch |
| `H-05` | Reward bounds or eligibility violation |
| `H-06` | Open, short or mandatory connectivity failure |
| `H-08` | Material, stackup or operating-contract mismatch |
| `H-09` | Unauthorized design decision or pin-level mismatch |
| `H-11` | Physical compilation or representation inconsistency |
| `H-12` | Resource envelope exceeded |
| `H-13` | Determinism or replay mismatch |
| `H-14` | Accuracy or qualification envelope exceeded |
| `H-15` | Incomplete input/output accounting |

`H-12..15` are proposed extensions to the historical codes. [E04 §4.5]

Forbidden patterns include `except: pass`, fallback physical constants, silently clipped limits, skipped required measurements, inferred terminal substitution and successful aggregate status with required held items.

## 3.7 Bit-exact determinism

Pin the execution architecture, CPU features, solver binaries, container digest, dependency versions, floating-point mode, thread count, random seeds, mesh ordering and reduction order.

Canonicalize polygon orientation, vertex ordering, object traversal and output serialization.

Exclude timing, host identity and execution timestamps from deterministic fact bytes. Store these separately in telemetry.

Require identical candidate digest, canonical board bytes, fact bytes and reward bytes across repeated cold executions on the certified worker profile.

A different architecture requires separate qualification. Numerical similarity does not establish bit-exact equivalence.

The audit demonstrated byte-identical Gmsh meshes after normalization and seed/thread pinning, but also observed cross-worker complex `S11` differences of 0.0949 and wall-clock-dependent openEMS stopping behavior. [E03 §2.1 BP-1C, §3]

A backend that cannot meet deterministic execution requirements remains offline or screening-only.

---

# 4. Pre-Mortem — The Six Most Dangerous Remaining Attacks

| # | How the clean-slate system still fails | Day-one structural guard |
|---|---|---|
| **1** | **The compiler becomes the new split-brain.** A coding agent simplifies a narrow bridge, drops an inner island or mishandles a bottom-side footprint. Every downstream solver now agrees on the same incorrect board. | Independent physical reconstruction from submitted decisions and frozen footprints. Compare conductor components, drill spans, pad positions, voids and topology. Require zero unauthorized deltas. |
| **2** | **The agent destroys the measurement target.** Removing vias disconnects a load, leaving an apparently excellent resistance measurement between adjacent surviving pins. | Freeze physical terminal groups before the episode. Prove reachability of every required source, load and return before solving. No substitute endpoints. |
| **3** | **The agent optimizes model error.** It creates thin thermal spokes, misleading antenna geometry or decap placements where the cheap model systematically overestimates performance. | Define permitted geometry and model applicability envelopes. Require independent higher-fidelity checks at uncertainty boundaries. Exclude unsupported observables from release qualification. |
| **4** | **The agent weaponizes computational cost.** Legal-looking geometry causes pathological meshing or solver hangs, exploiting retry or evaluation accounting. | Deterministic complexity admission, aggregate budgets, process isolation, immutable retries and complete episode accounting. Repeated legal-input failures quarantine the release. |
| **5** | **The task author certifies a false premise.** A plausible but incorrect footprint, voltage, model corner, thermal boundary or reference answer passes every schema check. | Independent source-to-contract audit, pin-level schematic verification, behavioral model qualification, feasible reference proof and candidate-sensitive mutation tests. Never permit self-certification. |
| **6** | **An AI coding agent makes the tests green by weakening the grader.** It changes tolerances, removes a hard gate, skips expensive physics, exposes the private rubric or updates expected outputs alongside faulty code. | Separate protected qualification assets and release authority. Independently owned black-box witnesses, frozen expected outcomes, mandatory semantic review of gate changes and public-image leakage scans. |

The second failure already occurred in `EX-10601`. Deleting 16 of 18 vias produced an apparent resistance improvement from 18.53 mΩ to 0.97 mΩ because the solver silently changed its measurement endpoints. [E04 §1.2]

That exact candidate should become a permanent end-to-end release veto.

---

# 5. Commercial Release Gate

A task is sellable only when its exact packaged workbench and verifier pass the following gates.

| Gate | Required evidence |
|---|---|
| Reference correctness | Verified geometry, pin-level schematic, physical assumptions and feasible solution |
| Five mandatory controls | Oracle `1.0`, authorized equivalent `1.0`, no-op `0.0`, tamper `0.0`, DRC-clean electrical failure `<1.0` |
| Equivalence | At least 24 randomized semantics-preserving rewrites with invariant results |
| Adversarial regression | All historically applicable exploits blocked, with explicit reasons for inapplicable cases |
| Candidate sensitivity | Every rewarded metric responds correctly to an independently constructed relevant mutation |
| Accuracy | Qualified error envelope and stable three-corner rankings |
| Runtime | Zero budget-cap hits in the qualification suite |
| Reproducibility | Three cold executions with identical deterministic artifacts |
| Isolation | No private rubric, answer key, private filesystem or unauthorized vendor assets exposed |
| Independent blind QA | At least 3/5 for leakage resistance, shortcut resistance and fairness |
| Difficulty calibration | Target 5–45% pass rate, infrastructure friction below 10%, complete trial accounting |
| Dataset integrity | Immutable board-family splits, sealed holdouts and versioned release receipts |

Count the unit correctly. One scheduled agent episode contributes one outcome. Retries retain its original identity. Task versions and repeated measurements are separate dimensions.

A release fails if any applicable mandatory gate fails or remains inconclusive.

The historical factory had **zero certified tasks out of six despite 111 passing unit tests**. External QC also rejected all three submitted example environments, including one awarding 0.5676 with 84 unrouted connections. [E04 §§3.3–3.4]

---

# 6. Keep, Replace, Retire

| KEEP — earned advantage | REPLACE — established mechanisms | RETIRE — recurring failure source |
|---|---|---|
| Canonical physical lowering | Ad-hoc serialization → deterministic typed encoding | Dual-file submissions |
| Physical connectivity and pad-group modeling | Custom artifact identity → signed, content-addressed releases | Runtime arbitrary CAD ingestion |
| Exact-lattice topology witnesses | In-process timeouts → external resource supervision | Runtime CAD repair |
| Hardware calibration corpora | Mutable library lookups → immutable dependency closure | Net-role inference from names |
| Independent solver comparisons | Informal solver eligibility → versioned qualification profiles | Silent physical fallbacks |
| Adversarial exploit ledger | Freeform task generation → typed task DSL | Agent-controlled operating assumptions |
| Blind QA and metamorphic tests | Mixed simulation/scoring runners → pure fact replay | Null reward filtering |
| Candidate-coupled physics | Shared workspaces → isolated execution contexts | Global success despite missing evidence |

## Final architectural judgment

**The commercial unit of trust is the qualified task release.**

A simulator can contain excellent individual solvers while producing an unreliable RL environment. A verifier can correctly score every supplied fact while rewarding a physically impossible design.

The release must prove the complete chain from an agent's authorized decision through physical compilation, measurement, uncertainty qualification and reward.

The strongest objection to this architecture is reduced design freedom. A closed decision language excludes some legitimate PCB techniques. That is an acceptable trade for qualified environments, provided capabilities expand through explicit, independently tested contract extensions.

**The release veto is simple.** If a permitted design can obtain a better score by destroying evidence, changing what gets measured, exploiting an unsupported physical approximation or causing an evaluation to disappear, the affected task family is unfit for sale.

---

### Evidence references

- **[D]** [Shared Neutral Evidence Dossier](audit/EVIDENCE_DOSSIER.md), §§1–3.
- **[E02]** [CAD Ingestion, Lowering, Corpus Diagnostics & Component Libraries](audit/evidence/02_ingestion_lowering_libraries.md), §§1–4.
- **[E03]** [Physics Solvers, Calibration, Micro-Tests & Real Hardware Benchmarks](audit/evidence/03_physics_solvers_hardware.md), §§1–3.
- **[E04]** [Watchdog, Verifier Red-Teaming, RL Task Factory & Simulator Boundary](audit/evidence/04_watchdog_redteam_rl_verifier.md), §§1–4.

*Independent Panelist D specification based on all four supplied documents. The proposed architecture, new thresholds and release controls have not been implemented or experimentally qualified.*