# Panelist B — Principal EDA & Computational Physics Architect

## Executive recommendation

**Build a physics engine for prequalified PCB environments. Make the environment factory responsible for establishing what the engine can credibly measure.**

Controlling both sides changes the architecture fundamentally. You can eliminate much of the complexity accumulated over the last four days without sacrificing physical realism.

My three strongest recommendations are:

1. **Standardize on one canonical physical board representation.** EasyEDA, KiCad and Gerber become offline import and export formats.
2. **Compile the component library, operating conditions and measurement definitions into each environment.** Eliminate runtime component discovery, datasheet interpretation and electrical intent inference.
3. **Qualify individual physical observables for grading.** A simulator completing successfully is insufficient evidence that it can distinguish two competing designs.

The most consequential example is `EX-10601`. Deleting 16 of 18 vias on a power rail apparently improved its resistance from 18.53 to 0.97 mΩ. The simulator had silently moved the measurement endpoints to adjacent header pins.

A more accurate finite-element solver would have produced a more accurate answer to the wrong question.

The factory must freeze the electrical question. The simulator must measure the submitted board against it. [04, L35]

---

## 1. Replace-with-best-practice audit

### 1.1 CAD representation and geometry engine

**KEEP:** Canonical physical lowering, physical copper union, grouped pads, explicit bore geometry and separate solver views.

These are among the strongest engineering discoveries of the last four days.

On MainBoard4, unioning copper before cutting drills recovered all 1,180 plated annuli. Restoring centerlines and treating pads and vias as connected regions recovered all three tested SI networks. The sealed holdout improved from 11/31 to 19/31 boards returning `status=ok`. [02, L21–28, L45]

**REPLACE:**

| Existing approach | Recommended replacement |
|---|---|
| EasyEDA drawing records as simulation primitives | Canonical physical geometry IR |
| Floating-point polygon operations for every purpose | Clipper2 integer polygon Booleans for material operations, with bounded coordinates |
| Repeated exhaustive geometry comparisons | Shapely 2.1.1 `STRtree` spatial indexing |
| Exact centerline endpoint matching | Physical contact graph with pad and via regions |
| Global snapping and polygon simplification | Exact geometric predicates and locally bounded approximation |
| Repeated CAD parsing in each solver | One immutable board compilation with derived views |

Use integer nanometres for geometry storage. Preserve analytic arcs until a particular operation requires tessellation. Explicitly bound chord error against the smallest physical feature being evaluated.

The exact-lattice topology experiment caught 23/23 destructive mutations against the conventional prober's 0/23. Retain this as an independent topology verifier. The 8 nm sliver that escaped a 10 nm grid also demonstrates why indiscriminate snapping is dangerous. [03, L106]

**RETIRE:** Online CAD repair, CRDT cache reconciliation, outline guessing, package recognition by reference designator and independent geometry interpretation inside each solver.

A 20 µm simplification erased three of four 12 µm shorts. Global all-layer imprinting increased face count by a median 73.35×. [03, L39, L46]

Geometry simplification belongs downstream of electrical and manufacturing verification, with an explicit record of what changed.

### 1.2 DFM, electrical isolation and creepage

**KEEP:** Versioned manufacturing profiles, layer-specific keepouts, physical pad groups and explicit safety policies.

**REPLACE:**

- Obtain minimum trace widths, drill tolerances, annular rings, mask dams and clearances from a versioned fabrication rule deck.
- Use KiCad's pinned DRC implementation as an independent offline cross-check where its rule semantics match the task.
- Use IPC-2152 as a current-carrying and temperature-rise screening reference.
- Define insulation requirements under the applicable IEC 60664-1 or product-specific IEC 62368-1 rules.
- Assign voltage domains, galvanic barriers and permitted connections explicitly during authoring.

The last item eliminates an entire class of failures. Renaming `L` and `N` to `AC_L` and `AC_N` increased detected high-voltage violations from 8 to 17 without changing any copper. [04, L37]

**Clearance and creepage require different algorithms.**

Clearance measures the shortest qualifying path through air. Creepage measures the shortest qualifying path along an insulating surface.

For flat boards with milled slots, use a cached visibility graph and Dijkstra's shortest-path algorithm around qualifying cutouts. Apply the applicable standard's groove-width rules before crediting the slot.

BP-5A demonstrated the difference directly:

| Method | Measured path |
|---|---:|
| Euclidean distance | 3.200 mm |
| Surface geodesic | 6.4626 mm |
| Cached geodesic computation | 0.816 ms |

Use maximum-inscribed-circle geometry to check straight slots at width thresholds, supplemented by local-width checks for variable grooves. Negative buffering failed at exact threshold widths. [03, L38]

**RETIRE:** Net-name-based safety classification, unrestricted morphological sliver detection and simplified geometry as the source of manufacturing truth.

These checks support bounded layout verification. Product safety certification remains outside scope.

### 1.3 Component, SPICE, IBIS and S-parameter models

#### SPICE

**KEEP:** ngspice 44.2 and offline behavioral qualification.

**REPLACE:** Runtime model matching with a precompiled, pin-ordered subcircuit library.

Every approved model should include its complete dependency closure, declared operating range, supported analyses and tested fixtures.

The evidence is unusually decisive:

- 74/107 models passed behavioral qualification.
- 13/107 passed syntax alone.
- All five evaluated TI switching-buck models failed or timed out.
- A generated model passed five DC corners and subsequently failed actual buck startup because its protection logic lacked startup blanking.

[02, L69–74] [03, L104]

Require polarity, DC operating point, load-step, startup, protection and temperature tests where applicable.

For unsupported switching converters, use an independently qualified averaged model when the task concerns slow regulation or efficiency. Switching ripple, transient protection and EMI require appropriately qualified switching models.

**RETIRE:** Fuzzy model matching, syntax-only promotion, automatic substitute decks and guessed pin ordering.

#### IBIS

**REPLACE** bespoke syntax qualification with the IBIS Open Forum's version-compatible **IBISCHK** parser, followed by independent electrical checks.

Compile an endpoint for a specific combination of:

`part × physical pin × model selector × supply × direction × corner`

Respect the power-clamp voltage reference, normally `Vcc − Vpin`. Preserve package parasitics and `C_comp`.

BP-4B showed that a load-line-derived resistance plus `C_comp` improved waveform RMS error by 5.7–6.1× over chord-resistance extraction. [03, L37]

That makes it a useful bounded approximation. Accurate overshoot, clamping and nonlinear switching still require validated V–I and V–t behavior.

#### Touchstone and broadband networks

**REPLACE** the custom parser and compulsory rational-fitting path with **scikit-rf 2.3.0**, supported by Touchstone 1.0/2.0 regression fixtures.

Use:

- Native sampled-frequency networks for frequency-domain analysis.
- Direct bilinear S-to-Y conversion with conditioning checks.
- Per-port reference impedances.
- Kurokawa power-wave normalization for complex reference impedances.
- Passivity, reciprocity and causality checks appropriate to the network type.

BP-4A found that converting S→Z→Y produced 74.87% error at 1 GHz and infinity at 10 GHz on a series capacitor. Direct bilinear conversion achieved error below \(5.56\times10^{-16}\). [03, L36]

**RETIRE:** Mandatory use of `vector_fit.py`.

Its two configurations failed 22/24 and 24/24 genuine Murata networks. [02, L81]

For transient studies, qualify an offline rational approximation using an established implementation such as scikit-rf `VectorFitting`. Check stability, withheld-frequency error, intersample passivity, delay and the DC limit. An unresolved fit remains unavailable for transient grading.

### 1.4 DC voltage drop and current distribution

**KEEP:** The 2D conducting-sheet FEM using scikit-fem and SciPy sparse solvers.

Of the existing physics engines, this is one of the strongest candidates for routine grading.

The measured Padne benchmark produced:

| Evidence | Result |
|---|---:|
| Kelvin measurements | 74 |
| Correct voltage polarity | 74/74 |
| Median relative error | 5.79% |
| Out-of-fit median relative error | 6.27% |
| 2D versus 3D comparison across six boards | −2.6% to +8.95% |

[03, L60–62, L74]

**REPLACE:**

- Unbounded GEOS constrained triangulation with a budgeted, locally refined Gmsh 2D meshing path, subject to benchmark qualification.
- Single selected terminal pads with full source and load pad groups.
- Uniform via assumptions with finished-bore diameter, plating thickness and explicit conductive barrel links.
- Repeated sparse factorizations with reusable factorizations for unchanged matrices and multiple right-hand sides.

GEOS triangulation accounted for 25/30 DC timeouts in the 111-board sweep. The alternative mesher needs an explicit comparison on those failed cases before adoption. [03, L115]

**KEEP WITH LIMITS:** Distant macro-via grouping and resistance-weighted convergence. Reported macro-via differences were below 0.2% against explicit modeling on the tested comparisons. [03, L61]

Require current conservation, source-versus-load power balance, integrated Joule loss and refinement convergence. Preserve individual via currents and local current concentrations.

**RETIRE:** Universal fabrication calibration corrections.

The aggregate fit concealed substantial family-specific regressions. Some actual annular-ring breakout cases still exhibited 54–65% error. [03, L51, L74]

### 1.5 Thermal and electrothermal

**My strongest physics objection concerns thermal grading.** The evidence supports a useful thermal screening engine. It does not yet establish a general-purpose junction-temperature verifier.

The watchdog found **0/20 thermal scenarios solid end to end**. [04, L54–55]

**KEEP:** Layered finite-volume conduction, Elmer 3D conduction, explicit heat-source mapping and temperature-dependent electrical resistance.

**REPLACE:**

| Existing shortcut | Better method |
|---|---|
| Isotropic copper fraction per grid cell | Directional in-plane conductance with resolved traces and spokes |
| One heat pad per device | Distributed heat injection across physical pad groups |
| Datasheet θJA added to a simulated board | Validated compact package network or appropriately qualified bottom-case thermal path |
| Fixed two-step electrothermal iteration | Residual-controlled damped Picard or Newton iteration |
| Uniform emissivity | Material-specific surface emissivity |
| Fixed transient window and timestep | Adaptive integration resolving the actual load waveform |
| Repeated uncached sparse factorization | Reusable sparse factorization or preconditioned conjugate gradients |

The micro-tests provide unusually practical implementation guidance.

| Test | Finding |
|---|---|
| BP-3A | Adding θJA caused +10.62 to +24.2 K error |
| BP-3B | Homogeneous orthotropic stretching missed copper-clad PCB results by 4.70–23.14× |
| BP-3C | Cached `MMD_AT_PLUS_A` factorization reduced 20 solves from 59.53 to 2.266 s |
| BP-3C | Jacobi-preconditioned CG achieved 2.286 s using 9.4 MB |
| BP-3D | Cold-matrix radiation sensitivity was wrong by 100.56% |
| E151/E169 | Fixed coupling iterations missed by 5.152 K, reduced to 0.0107 K with residual gating |

[03, L31–35, L49]

Use cached numeric factors only while matrix coefficients remain unchanged. For nonlinear radiation sensitivities, use the tangent Jacobian transpose at the operating point.

**RETIRE:** Solo-device fallback, missing passive dissipation, arbitrary IC-count truncation and silent thermal defaults.

The physical accuracy boundary is important:

- Six cold-plate boards achieved 8.83% median error against measurements.
- Two other commercial boards exhibited 2D hotspot temperatures 7.24 K and 35.80 K below 3D calculations.
- Still-air results were substantially less accurate than cold-plate results.

[03, L63–64, L75–79]

Qualify each thermal environment separately. A board mounted to a known cold plate is a considerably easier commercial verification problem than a sealed enclosure with uncertain internal airflow.

### 1.6 PDN and power integrity

**KEEP:** Candidate-derived DC resistance, network analysis, ngspice, Touchstone capacitor models and Schur-complement reduction.

**REPLACE** analytical loop-inductance and plane-capacitance estimates as grading authorities with:

1. Palace magnetostatic extraction of the mutual inductance matrix.
2. Palace electrostatic extraction of the Maxwell capacitance matrix.
3. Correct terminal-pair reduction under the declared return and termination conditions.
4. Frequency-dependent network assembly with dielectric loss, capacitor ESR/ESL, mounting geometry and bias-dependent capacitance.
5. Adaptive frequency refinement around resonances.

The observed analytical errors invalidate a universal correction factor.

| Rail | Analytical inductance | Palace reference |
|---|---:|---:|
| `col_b57 3.3V` | 26.02 nH | 1.47 nH |
| `col_b57 +5V` | 40.00 nH | 2.88 nH |
| `col_b05 VCC` | 1.12 nH | 6.44 nH |

Capacitance was underestimated by 2–11×. Inductance errors occurred in both directions. [03, L65–68]

**The biggest commercial optimization is offline network extraction.**

Where the geometry and ports are fixed, extract the passive multiport once. Apply component substitutions and terminate the remaining network through Schur complements.

The existing fixed-site decap benchmark evaluated 126 combinations in 8.5 ms. [03, L96]

Invalidate cached extraction whenever the agent modifies relevant copper, vias, ports, return paths or material properties.

**RETIRE:** Euclidean mounting fallback, fixed inductance-per-millimetre assumptions, Maxwell self-capacitance as differential capacitance and coarse frequency sweeps. One coarse reimport missed 80.23% of an antiresonance. [03, L50]

### 1.7 Signal integrity and transmission lines

**KEEP:** The 2D quasi-TEM scikit-fem solver, RLGC extraction, physical route graphs and transmission-line network composition.

**REPLACE:** Geometry-specific hand formulas as the primary authority with cached numerical cross-section solutions.

Extract coupled resistance, inductance, conductance and capacitance matrices. Include both differential conductors, actual reference planes, neighboring conductors and dielectric losses.

Use scikit-rf to cascade validated sections and multiports. Use appropriately qualified IBIS endpoints for waveform studies.

The grounded coplanar waveguide formula demonstrates why this matters. A single `4h` versus `2h` error caused 2.12–29.57% impedance error. Correcting it reduced error to 0.07–0.89% against numerical cross sections. [03, L84]

The measured straight-line benchmark is encouraging:

| ZiadHatab measured line | Transmission magnitude MAE |
|---|---:|
| 10 mm | 0.088 dB |
| 15 mm | 0.110 dB |
| 50 mm | 0.223 dB |

The uncorrected 3D openEMS launch produced 0.917 dB error and +32.9% delay error on its comparison. [03, L81]

Apply appropriate IEEE 370 or multiline TRL fixture removal and match reference planes.

**RETIRE:** Automatic microstrip assumptions, ignored coplanar copper, arbitrary AC-return selection and hardcoded data rates.

Escalate poorly characterized launches, plane discontinuities, strongly coupled discontinuities and grounded stubs to validated multiport models or 3D analysis.

### 1.8 Three-dimensional EM and RF

**KEEP:** Established external field solvers.

| Tool | Responsibility |
|---|---|
| Gmsh 4.13.1 | Geometry preparation and meshing |
| ElmerSolver 26.1 | Volume DC and thermal conduction |
| AWS Palace 0.20 | Electrostatic, magnetostatic and selected driven FEM |
| openEMS 0.0.35 | Full-wave time-domain electromagnetic simulation |
| CSXCAD / nf2ff | Electromagnetic geometry and far-field processing |

**RETIRE:** The custom single-frequency Yee solver and unverified GPU path from production grading.

#### Meshing and solver qualification

Adopt the BP-1C reproducibility settings:

- Canonical polygon ordering with `shapely.normalize`.
- Gmsh `RandomFactor=1e-9`.
- `RandomSeed=1`.
- `NumThreads=1`.

These settings eliminated the observed 0.124–0.268% inductance drift on the tested fixture. [03, L29]

Use conformal interfaces and explicit connectivity checks. The tested Elmer mortar interface created 83 false pairings across a 5 µm air gap. [03, L47]

For difficult Elmer meshes, qualify UMFPACK or SPQR. The shipped build lacked SuperLU, MUMPS and Netgen optimization.

#### Palace

Require divergence-free current excitation, valid terminal coverage, convergence of every right-hand side, mesh stability and independent local field checks.

BP-1A is the critical example:

| Excitation | Result |
|---|---:|
| Port overhanging copper by 0.15 mm | 15.305 mH |
| Properly clipped port | 1.580 nH |

The invalid run returned success status and passed an energy agreement check. [03, L27]

Solver exit status and internally consistent energy estimates cannot establish physical validity.

#### openEMS

Require valid staggered magnetic probes, finite incident power, absorbing-boundary clearance, mesh convergence, adequate physical simulation time, reciprocity where applicable and loss-aware energy balance.

The calibration sweep recorded six passing completed vertical launches and six failed coplanar launches on the earlier build. BP-2A established that the proposed symmetric probe fix depended on sufficient boundary clearance. [03, L30, L56–58]

Preserve manufacturer antenna keepouts as independent design constraints.

A keepout violation establishes noncompliance with a design requirement. Establishing measurable RF degradation requires an RF comparison with appropriate feed, counterpoise, dielectric, shield and enclosure conditions.

### 1.9 Orchestration and container IPC

**KEEP:** Process-group termination, cgroup resource leases, immutable evidence, pinned images and offline execution.

**REPLACE:** Both existing orchestration paths with a single manifest-driven executor.

The previous architecture reached an 86-module top-level circular dependency and a 107-module cycle including local imports. The two main execution paths accumulated overlapping responsibilities. [01, L35–49]

Use:

- Persistent, isolated worker containers.
- Bounded JSON Lines requests over pipes.
- Read-only, content-addressed large numerical artifacts.
- Disposable solver subprocesses.
- Per-domain and per-board wall-clock deadlines.
- Separate solver and scoring environments.
- No nested Docker or host repository mounts.

Warm Docker pipe IPC measured **0.254 ms median and 0.326 ms p95**. There is little justification for introducing a distributed service framework at this scale. [03, L122]

Start Palace with one OpenMP thread per MPI rank. Four ranks with four threads each were 4.43–5.73× slower than four single-threaded ranks in BP-1B. [03, L28]

Pin the grading architecture and solver image. Qualify additional platforms independently.

---

## 2. Clean-slate architecture — seven macro boxes

The architecture should enforce the separation between authoring, physical measurement and reward calculation through process and import boundaries.

```text
 OFFLINE AUTHORING
 ┌───────────────────────────────────────────────┐
 │ 1. Environment and component compiler        │
 └──────────────────────┬────────────────────────┘
                        │ Immutable environment
 ONLINE PHYSICS         ▼
 ┌───────────────────────────────────────────────┐
 │ 6. Execution supervisor                      │
 │                                               │
 │  2. Candidate compiler                        │
 │              ↓                                │
 │  3. Buildability and connectivity             │
 │              ↓                                │
 │  4. Passive field extraction                  │
 │              ↓                                │
 │  5. Operating-point and waveform simulation   │
 └──────────────────────┬────────────────────────┘
                        │ Immutable FactsBundle
 PURE SCORING           ▼
 ┌───────────────────────────────────────────────┐
 │ 7. Deterministic verifier                     │
 └───────────────────────────────────────────────┘
```

The following envelopes are **proposed admission limits**, subject to qualification on production hardware. They are not demonstrated universal runtimes.

| Box | Single responsibility and typed contract | Explicitly outside scope | Minimum acceptance | Proposed envelope |
|---|---|---|---|---|
| **1. Environment compiler** | `Seed + PartEvidence[] + TaskSpec + QARecord → TaskPack + PartBundle + Rubric` | Online inference, solver execution policy | Every required input sourced, licensed and qualified | 10 min per pack, 4 CPU, 8 GiB, excluding separate qualification solves |
| **2. Candidate compiler** | `DesignDelta + TaskPack + PartGeometry → BoardIR + ChangeSet` | CAD repair, guessed intent, scoring | Exact edit authorization and equivalent physical topology under harmless rewrites | 0.2 s intake + 5 s geometry, 2 CPU, 3 GiB |
| **3. Buildability** | `BoardIR + NetIntent + RuleDeck → BuildFacts` | Performance prediction and reward | All required connections and safety checks accounted for | 3 s, 2 CPU, 3 GiB |
| **4. Passive extraction** | `BoardIR + MaterialState + PortSet + MeshPlan → FieldModel + Diagnostics` | Active device behavior and task semantics | Topology, conservation and refinement within assigned error | 60 s fast path, 2 CPU, 3 GiB |
| **5. Operating physics** | `FieldModel + PartBundle + Scenario → Metrics + State + Residuals` | CAD interpretation and grading | Complete requested metrics, power balance and coupled convergence | 30 s fast path, 2 CPU, 3 GiB |
| **6. Execution supervisor** | `RunRequest + StudyPlan + WorkerReceipts[] → FactsBundle` | Physics formulas, invented defaults and rubric logic | Exact required metric coverage, provenance and resource enforcement | 120 s fast or 1,800 s reference, 4 CPU, 8 GiB total |
| **7. Pure verifier** | `FactsBundle + FrozenRubric → Grade` | Solvers, CAD, filesystem discovery and networking | Deterministic replay, bounded rewards and verified controls | <50 ms, 1 CPU, 256 MiB |

The 3D reference path shares the supervisor's larger resource envelope.

### Zero circular imports

Enforce the architecture mechanically:

- Each box is an independently executable package.
- All share passive, generated record definitions containing no execution logic.
- Workers never import sibling workers.
- The execution supervisor communicates through typed requests and responses.
- The scorer depends only on its record schema and standard-library functions.
- CI rejects every circular dependency, including function-local imports and eager package exports.
- Each worker must start successfully without sibling source directories.

Electrothermal feedback remains possible. The supervisor repeatedly invokes passive extraction and operating simulation with updated immutable temperature states until convergence or a declared iteration limit.

Numerical iteration does not require circular software dependencies.

Cross-board comparison remains a separate downstream consumer of completed facts.

---

## 3. Standardized submission and component library

### 3.1 Choose canonical geometry IR as the submission authority

| Format | Recommended role |
|---|---|
| EasyEDA Pro | Offline sourcing of the existing board corpus |
| KiCad | Offline editing, reference generation and independent DRC |
| Gerber/Excellon | Manufacturing geometry comparison |
| IPC-2581 / ODB++ | Future interchange adapters if commercial demand warrants them |
| **Canonical BoardIR** | **Sole physical authority for simulation and grading** |

A full KiCad migration would remove some EasyEDA-specific problems but retain editor state, dialect evolution, refill semantics and competing representations.

KiCad's measured refill cost was 2–8 seconds. The existing evaluation adapter also dropped every drill on two auxiliary-origin manufacturing examples. Restoring one missing via moved a simulated resonance from 3.665 GHz to the measured 2.455 GHz. [03, L83] [04, L100]

### 3.2 Let agents submit typed design changes

A conceptual submission could be as small as:

```json
{
  "schema": "DesignDelta.v1",
  "base_revision": "board-017-r3",
  "edits": [
    {
      "op": "MovePart",
      "part": "C34",
      "x_nm": 18200000,
      "y_nm": 7400000,
      "rotation_mdeg": 90000
    },
    {
      "op": "ChoosePart",
      "part": "C34",
      "option": "approved_cap_02"
    }
  ]
}
```

Support routing, via placement, polygon zones, cutouts, permitted circuit changes and replacement operations through equally explicit types.

The grader reconstructs the board from the trusted environment and submitted operations.

The agent cannot supply material properties, operating conditions, simulation results, model files, authoritative connectivity or cached copper fills.

This eliminates the `.epcb2` versus `layout.json` disagreement responsible for multiple confirmed exploits. [04, L27]

### 3.3 Preserve physical realism in the canonical board

The authoritative representation must retain:

- Analytic trace geometry, widths and layer assignments.
- Physical pads grouped by logical pin.
- Finished drill geometry, plating, slots and layer spans.
- Copper zones, voids, thermal reliefs and plane splits.
- Stackup thickness, conductivity, dielectric properties and losses.
- Package position, orientation, height and mechanical envelope.
- Electrical contacts, intentional ties and actual connected islands.
- Thermal contacts, package heat paths and antenna exclusion volumes.

U49 on MainBoard4 illustrates why this matters. It contains 49 physical pads representing 41 logical pins, with nine physical pads numbered `41`. [02, L51]

The IR must preserve that relationship directly.

### 3.4 Precompile the component library

Each approved part should produce a versioned, immutable `PartBundle` containing:

| Record | Required contents |
|---|---|
| Identity | Exact MPN, package, revision, approved substitutions |
| Geometry | Footprint, pin groups, layer contacts, orientation and envelope |
| Electrical | Pin roles, polarity, operating limits, tolerance corners |
| SPICE | Qualified dependency closure and behavioral fixtures |
| IBIS | Selected endpoint, supply, direction, corners and package parasitics |
| Networks | Qualified Touchstone data, reference impedances and validity bands |
| Thermal | Power behavior, heat paths, thermal capacity and junction limits |
| RF | Dielectric properties, ground requirements, keepouts and feeds |
| Provenance | Source digest, evidence location, uncertainty and usage rights |

**Curate according to placement coverage.**

The 24 Murata networks covered 37.4% of eligible passive placements despite covering only 7.4% of distinct eligible parts. Two capacitors alone covered 1,617 placements. [02, L80]

This is a strong argument for deliberate library selection.

The hybrid PDF extraction method also deserves retention. It recovered the tested fields on 12/12 sampled PDFs while reducing vision processing by 87.2%. Its outputs still require package-specific review. A separate audit uncovered 227 wrong-category PDFs and 730 overstated provenance labels. [02, L67] [04, L71]

**Internal ownership does not resolve OEM licensing.**

None of the 35 inspected OEM IBIS and Touchstone files carried an affirmative redistribution grant. Eleven were restricted and 24 had unspecified redistribution rights. [02, L86]

Private execution, commercial use and distribution of derived models require separate rights checks. Where permission is unavailable, qualify an independently developed permitted model or exclude that capability.

---

## 4. What should qualify for commercial grading?

Establish an observable-specific qualification system.

| Observable | Initial recommendation |
|---|---|
| Pin-level connectivity | Hard eligibility gate |
| Manufacturing geometry | Hard eligibility gate under declared fab rules |
| Qualified insulation geometry | Hard eligibility gate within supported configurations |
| DC voltage drop | Grade within experimentally qualified board families |
| Uniform transmission-line impedance | Grade within qualified stackups and geometries |
| Antenna keepout compliance | Grade as a design rule |
| Thermal junction temperature | Conditional on validated package and cooling regime |
| PDN antiresonance | Conditional on qualified extraction and component networks |
| RF resonance and efficiency | Dedicated reference studies with controlled fixtures |
| Full-system EMI, enclosure airflow, fatigue | Exclude until separately implemented and qualified |

### Numerical acceptance

Every physical metric should expose at least three uncertainty components:

\[
E_{\mathrm{total}}
\leq E_{\mathrm{numerical}}
+ E_{\mathrm{model}}
+ E_{\mathrm{dimensional}}
\]

Use conservative bounds unless the dependence between errors is established.

Following the factory's existing R-08 criterion, a meaningful candidate improvement must exceed twice the maximum per-design error and maintain its ranking across the prescribed component corners. [04, L120]

For example, a predicted 3 K thermal improvement cannot support a ranking when the relevant modeling discrepancy is 15 K.

### Verifier behavior

Preserve buildability-first scoring and independent safety gates.

Distinguish four outcomes:

| Outcome | Treatment |
|---|---|
| Verified design failure | Apply the declared failure or reward penalty |
| Unsupported physics | Inconclusive, no performance credit |
| Evaluator crash or timeout | Retry the same submission within budget, then quarantine |
| Verified measurement | Apply the frozen rubric |

Never silently discard unresolved episodes. BP-6B showed that dropping null rewards inflated an underlying 15% pass rate to 46.8%. [03, L40]

The factory should retain every submitted episode in its accounting and report evaluator failures separately.

### Release controls

Require the packaged environment to pass:

1. Known-good reference.
2. Electrically equivalent geometric rewrite.
3. Repair-task no-op.
4. Unauthorized material or geometry tampering.
5. Manufacturable but electrically incorrect candidate.
6. Missing required metric and forced solver timeout.
7. Destructive via removal, severed capacitor and deleted isolation slot.

These controls need to exercise the shipped container and actual submission interface.

The finding that six previously generated tasks were quarantined despite more than 100 passing unit tests demonstrates why this distinction is essential. [04, L105]

---

## 5. Honest computational and physical walls

### Dense three-dimensional meshing

Canonical geometry cannot remove the underlying computational cost of resolving thin copper, narrow gaps and hundreds of plated barrels.

MainBoard4 makes the limit concrete.

| Study | Observed result |
|---|---|
| 3D coupled heat | Solved at 1.12 million tetrahedra |
| 3D DC | Required 3.46 million against a 1.2 million cap |
| Palace PI | 11,621–14,955 vertices against a 6,000 cap |
| openEMS RF | 1.10 million cells exceeded 300 seconds |

[02, L38]

Use bounded regions of interest only when expanding the region or varying its boundary conditions establishes a sufficiently small error. An earlier thermal crop missed the full-board peak by 10.693 K. [03, L49]

### Three-dimensional references can also be wrong

Palace and openEMS disagreed by more than 0.32 in complex reflection coefficient on a patch comparison.

A measured antenna benchmark showed resonance shifting from 6.000 to 1.524 GHz solely from feed-cable length. [03, L59, L89]

Higher dimensionality cannot compensate for an incorrect excitation, missing fixture or poorly characterized material.

### Hardware coverage remains incomplete

The 449 deduplicated physical measurement rows are valuable evidence. They still leave two particularly consequential gaps:

- Pulsed transient thermal measurements with complete CAD.
- Dense four- and six-layer via-array Kelvin measurements with complete CAD.

[03, L72–74]

Until suitable measurements become available, claims in these regimes should identify themselves as model-based comparisons.

### RL throughput and task quality

Some physically sophisticated tasks are commercially weak RL tasks.

The existing experiments showed classical optimization outperforming agents by 60–30,435× on several sizing, component selection and signal-processing problems. [03, L94–102]

Favor tasks requiring coupled reasoning across circuit function, manufacturing, component choices, layout and physical consequences.

Use classical optimization as a mandatory competitive baseline.

---

## 6. Final architectural judgment

The most valuable assets from the last four days are:

- Canonical physical lowering.
- Numerical DC and transmission-line kernels.
- Physical connectivity and topology verification.
- Component qualification infrastructure.
- Hardware calibration datasets.
- Red-team regression cases.
- Typed environment contracts.
- Established external field solver integrations.

The greatest liabilities are runtime intent inference, competing board representations, duplicated execution paths, custom numerical methods without independent qualification and automatic progression from successful computation to engineering approval.

**My recommended first acceptance case is the L2-50 severed-via experiment.**

The clean-slate architecture must produce an unchanged valid measurement on the intact board, reject the severed measurement path, preserve endpoint identity and return an equivalent grade after a harmless collinear trace split.

That single experiment tests physical representation, connectivity, measurement integrity, deterministic execution and reward correctness.

If the architecture fails that experiment, expanding solver coverage would be premature.

---

### Evidence references

All five requested files were read in full. Line citations refer to the following workspace documents.

- [D — Shared evidence dossier](audit/EVIDENCE_DOSSIER.md)
- [01 — Architecture evolution](audit/evidence/01_architecture_evolution.md)
- [02 — CAD ingestion, lowering and component libraries](audit/evidence/02_ingestion_lowering_libraries.md)
- [03 — Physics solvers, micro-tests and hardware benchmarks](audit/evidence/03_physics_solvers_hardware.md)
- [04 — Watchdog, red team and RL verifier](audit/evidence/04_watchdog_redteam_rl_verifier.md)

*Independent review only. No other reviewers were consulted and no new experiments were run. The proposed architecture and resource envelopes require qualification. The workspace rejected write approval, so the report is delivered here rather than saved to disk.*