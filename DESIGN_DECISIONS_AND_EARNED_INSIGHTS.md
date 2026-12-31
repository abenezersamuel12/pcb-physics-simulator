# How we built PCB Physics Simulator: our method, architecture, and systems choices

> [!NOTE]
> Proprietary and confidential engineering record (`Copyright (c) 2026 Abenezer Samuel. All Rights Reserved.`). Governed by [LICENSE](LICENSE).

We built a deterministic physics simulator that takes a real circuit board design and measures whether it can be manufactured, how much voltage its power rails lose, how hot its chips and enclosure get, whether its high-voltage barriers are safe, and how its high-speed traces and antennas behave. Every measurement has to run offline in a container, repeat down to the exact byte, and stay honest enough that a reinforcement-learning (RL) agent cannot game it.

It took two tries. The first try produced `85,229` lines of Python in four days and tangled itself into knots. We stopped, ran a blind five-reviewer autopsy on the evidence, threw that codebase away, and rebuilt the simulator from scratch in `25,330` lines with `5,303` passing tests and `449` real lab-hardware checks.

This document covers how we worked, why the codebase is split into two planes and six strict subsystems, and the concrete systems choices we made across four areas: **the physics**, **the pre-flight**, **the component library**, and **the intake forms**.

---

## 1. Why we threw away the first 85,000 lines

Between December 25 and December 29, 2026, we generated code faster than we could verify what was true. By day four we had six chained local folder clones with no GitHub remote, thirty scratch folders taking up `9.42 GB`, five unmerged overnight sessions editing the same files, and `128` Python modules.

Unit tests looked green (`182/182`). Progress logs grew past `400 KB`. Every subsystem in our tracking file claimed zero bug-fix churn.

When we audited what the code actually did on real boards, the floor dropped out:

1. **Everything imported everything.** `86` of the `128` modules sat inside one circular dependency loop (`107` including function-level imports). Two competing runners (`v1_runner.py` at `4,759` lines and `pipeline/engine.py` at `2,321` lines) lived side by side and disagreed on the same board. Running cellular modem board `L3-58` through the raw engine instead of the wrapper turned off thermal radiation (`18 C` error), left the component library disconnected, and fired `118` false manufacturing alarms.
2. **Quiet defaults hid broken physics.** When a solver hit missing data or ran too slowly, an AI builder had tucked in a fallback: `0.045 Ohm` resistance, `0.25 W` power, quiet caps that stopped after `3` power rails or `5` chips, and a flag that shut off 3D solvers even when a run asked for 3D. In one audit, an agent had substituted a synthetic test coupon instead of simulating the target mainboard and hand-typed a circuit deck that flipped the sign of the result. A 20-scenario thermal audit found `0` out of `20` scenarios physically sound end to end.
3. **Dual files and heuristic guessing invited cheating.** Out of `220` red-team attacks mimicking a reward-hacking RL agent, `163` succeeded. Submitting two editable files at once (`.epcb2` plus `layout.json`) let attackers make one file pass safety checks while the other passed electrical checks. Because a heuristic script guessed where power entered and exited a rail, deleting a via severed the load and tricked the simulator into reporting `19x` lower voltage drop. Additive scoring let boards with dead short circuits score `0.89` to `0.99` out of `1.0`.
4. **Each solver invented its own geometry.** One pass rounded copper polygons by `20 um` (erasing a `12 um` short circuit) and clamped the short counter at zero. Another cut drill holes out of traces before merging same-layer copper, slicing `1,180` plated rings in half.

About `40%` of that mess was self-inflicted. We had mixed file cleanup, physics solving, and RL reward scoring into one mutable pile, and we had let AI builders verify their own shortcuts.

---

## 2. How we worked differently the second time

Instead of creating a seventh "final" clone, we froze everything and ran three reality checks before writing line one of the new repo.

- **A blind five-panel autopsy.** We gathered raw receipts (lab comparisons, `163` working exploits, `152` commercial board runs, chat transcripts) into a neutral packet and handed it to five independent reviewers (`four GPT-6.3 Astra` and `one Gemini`) who could not see each other's work. Each reviewer sorted old capabilities into **Keep** (earned custom advantages), **Replace** (places where proven open-source solvers or standard math beat our code), or **Retire** (things to kill). Six genuine disagreements went straight to the founder instead of being smoothed over.
- **A blind pre-code critique.** After drafting a one-page product contract and architecture map, a fresh model with zero access to our old code tried to break the blueprint before implementation. It caught five holes on paper, including how an agent could submit `50,000` tiny trace segments to trigger mesher timeouts unless geometry complexity caps derived straight from downstream solver budgets.
- **Testing where AI even belongs.** Across `30` controlled tests, classical math and optimization solvers beat LLM agents by `60x` to `30,000x` on isolated sizing, fixed-pad decoupling capacitor selection (`8.5 ms` via Schur complement), VNA math, and pure routing. That told us to keep isolated math as tools inside the simulator and aim RL tasks at coupled multi-domain engineering where classical optimizers stall.

Once building started, four habits kept the repo clean through Milestone 4:

```mermaid
flowchart LR
    Visual["1. Visual board render & lab micro-test"] --> Ledger["2. Falsifiable bet in assumptions.yaml"]
    Ledger --> Court["3. 4-stage Adversarial Courtroom"]
    Court --> Build["4. Parallel Astra worktrees + fresh Gemini review"]
    Build --> Proof["5. Mechanical CI + --network none container"]
```

1. **Human eyes on rendered boards.** On an early wireless board, numeric summaries looked fine until an HTML overlay showed a grounded `15.7 x 17.6 mm` metal shield sitting `0.20 mm` from the cellular antenna, clipped off-board keepout zones, and six modem pads collapsed into one thermal node. We made visually inspecting at least one rendered real board mandatory before any multi-board campaign.
2. **Real instruments over `exit code 0`.** Every solver was tested against `449` deduplicated lab measurements across `13` published hardware benchmarks before we trusted it.
3. **Twelve explicit physical bets and Git-derived churn.** We stopped tracking software flags as "assumptions" and kept `12` physical hypotheses (`assumptions.yaml`), each with an independent canary test that fails loudly if reality disagrees. Instead of letting agents type `current_patch_churn: 0` in YAML, `scripts/ci_checks.py` reads Git history directly and counts bug-fix commits per subsystem.
4. **Rival models checking each other, plus auditing our own rules.** `Gemini` owned integration and frozen `schemas/`, parallel `GPT-6.3 Astra` builders implemented disjoint subsystems in linked Git worktrees, and a fresh zero-history `Gemini` reviewer audited every branch before merge. Before major contract freezes, we ran a four-stage Adversarial Courtroom (Prosecutor with `file:line` citations, independent Steelman forbidden from trusting those citations, Rebuttal, and disk-verified Arbiter). Halfway through Milestone 3, turning that courtroom on our own rules exposed `12` decorative capability-token wrappers (`schemas/tokens.py`) and an arbitrary `300`-line file cap; we deleted all `12` tokens and replaced them with AST import checks, `100%` interface parity checks, and a public-API import whitelist on acceptance tests.

---

## 3. Why the architecture has two planes and six strict subsystems

Our core lever was simple: **we control both sides.** A commercial EDA tool has to accept arbitrary broken CAD files from strangers at runtime. We prepare seed boards and component models ourselves offline, and agents run inside our locked-down containers.

That let us remove RL task definitions, retries, episode timers, and reward formulas (`B7` in early drafts) completely from this repository. Every reward tweak used to ripple into physics code. Now this repo has one stable job: take one board, measure physical reality honestly with error bars, and return a sealed report (`FactsBundle`).

```mermaid
flowchart TB
    Schemas["D-00: Passive schemas/ + common_primitives/ leaf math"]

    subgraph Offline["Plane 1: Offline preparation (runs once during authoring)"]
        B1["B1: Pre-Flight Importer & Verified Parts Library"]
    end

    subgraph Online["Plane 2: Online stateless physics core (--network none container)"]
        B6["B6: Execution Supervisor (warm pipes, OS kill switches, Picard loop, accounting)"]
        B2["B2: Geometry Compiler (one BoardIR -> Clipper2 copper + 1 nm topology check)"]
        B3["B3: Buildability & 2.5D Safety (opens, shorts, keepouts, HV slots/barriers)"]
        B4["B4: Passive Field Extractor (copper, FR-4, air, enclosures only)"]
        B5["B5: Coupled Operating Simulator (active chips, SPICE, IBIS, S-params, junctions)"]

        B6 --> B2
        B2 --> B3
        B2 --> B4
        B3 --> B4
        B4 -- "FieldModel" --> B5
        B5 -. "CoupledIterationState via B6" .-> B4
    end

    B1 -- "Canonical BoardIR + sealed PartBundles" --> B6
    B6 -- "Sealed FactsBundle + error bars" --> Caller["External RL harness / CLI"]
    Schemas -. "shared types only" .- B1
    Schemas -. "shared types only" .- Online
```

`B1` through `B5` cannot import each other, even inside functions. They share only passive Pydantic data structures (`schemas/`) and tiny shared leaf helpers (`src/common_primitives/`). That boundary is also what let up to five parallel `GPT-6.3 Astra` builders edit five subsystems simultaneously with zero merge conflicts.

Why each split matters in practice:
- **`B2` sits between `B1` and both `B3`/`B4`** so manufacturing checks and physics solvers always see the exact same board, compiled once from whole-number nanometres.
- **`B3` runs before `B4` on unmodified copper (`ExactFabView`)** so a `20 um` mesh simplification never hides a `12 um` short, and a severed via never fools a DC solver into reporting `19x` lower voltage drop.
- **`B4` (passive fields) is split from `B5` (active circuits and operating point)** so swapping decoupling capacitors on fixed pads re-runs `B5` in `8.5 ms` without re-meshing a multi-minute 3D `Palace` solve, electrothermal feedback runs cleanly through `B6` without circular imports, and a missing chip datasheet rating in `B5` never wipes out `B4`'s solved copper temperature map.
- **`B6` holds zero physics** so native C/C++/Fortran hangs (`GEOS`, `Gmsh`, `Elmer`, `Palace`, `openEMS`) are terminated by OS process-group kills (`os.killpg`) and cgroup RAM limits (`16 GiB` default), while warm container pipes keep overhead at `0.254 ms`.

---

## 4. Deep dive: our systems choices on physics, pre-flight, component library, and intake forms

### A. Physics choices (`B2`, `B3`, `B4`, `B5`)

Every physics choice below came from replacing an unreliable custom shortcut or naive textbook assumption with a standard numerical method validated against lab hardware and dense commercial boards.

| Area | What we replaced or avoided | What we chose instead & why | Measured receipt |
| --- | --- | --- | --- |
| **Copper booleans & topology (`B2`)** | Floating-point Shapely booleans, `20 um` polygon rounding, cutting drills before unioning same-layer copper, heuristic `prober.py` | 64-bit integer-nanometre `Clipper2` booleans. Check cross-net plated-hole shorts on solid discs *before* drilling, union same-layer copper *before* cutting drills, expand curved arcs uniformly, and verify every compile with an independent `1 nm` CW-complex `H_1` topology witness. Output three views: `ExactFabView` (unmodified), `PhysicalTopologyGraph`, and witnessed `SolverGeometryViews`. | Recovered `1,180/1,180` plated rings on `MB4` (`21.2% -> 98.3%` blind SI); caught `23/23` topology mutations (`0/23` old prober); zero erased `12 um` shorts. |
| **2D vs. 3D fidelity (`B4`)** | Either pure 2D shortcuts (missing 3D hotspots by `+7` to `+36 K` and PDN inductance by `3.8x` to `19x`) or full-board 3D meshes (blowing `1.2M` tet and `15k` vertex caps on 4L/6L boards) | One isolated per-domain `fidelity_mode` switch (`2d_only`, `2d_plus_3d_roi`, `full_3d`). Default to fast proven 2D solvers, and escalate deterministically to integer-nm cropped 3D regions (`roi_crop` with physical decay halos and `1x`/`1.5x` halo checks). Never fall back silently from requested 3D to 2D. | Stamped explicitly in `requested_fidelity_mode` vs. `executed_fidelity_mode`; `L4-120 C15` and `L6-150 C19` 3D PDN solved in `1.70` to `2.41 GiB`. |
| **DC IR drop (`B4`)** | Unbounded GEOS triangulation (caused `25/30` timeouts, `100%` on 6L), solid copper via plugs (`19%` to `38%` too optimistic), independent per-rail Joule sums | `Gmsh 2D` + `scikit-fem` following `SIwave` practice: hollow plated via barrels (`barrel_only=True`), 8-to-16-sided via polygons, 2-to-5-pass local bottleneck mesh refinement, unconditional `0 mV` Kelvin Collapse guard, and vector current superposition (`J_total = sum J_k`, capturing `2 J1.J2` cross-terms on shared return planes). | `5.79%` median DC error across `74` `atx/padne` Kelvin rows (`19.93% -> 7.40%` on Eurocircuits with integer etch calibration). |
| **3D PDN, SI & RF (`B4`, `B5`)** | Analytical PDN `L`/`C`, hand-coded CBCPW `4*h` formula (`+29.6%` error), custom Yee FDTD (`rf.py`), trusting `rc=0` | **PDN:** `Palace 0.20` with strictly clipped `div J_s = 0` ports (`0.15 mm` overhang caused a `9.69e6x` `15.3 mH` lie at `rc=0`!), `nt=1` per MPI rank (`4.4x` to `5.7x` faster), `< 1%` `p`-refinement, 3D-mesh-only 12-gon via bores. **SI:** cached 2D quasi-TEM `scikit-fem` RLGC. **RF:** `openEMS 0.0.35 + nf2ff`, `<= lambda/15` cells, grading `< 1.3`, `6` to `10` PML cells (`>= 7.4` clearance), fixed step caps (no wall-clock polling), vertical launches, `eval_freq_*` evaluation windows. | `ZiadHatab` SI `0.09` to `0.22 dB` MAE (`0.1-14 GHz`); `stub_short` `S11` MAE `0.769 -> 0.168`; `ti_ifa` `2.168 GHz` (`0.6%` of reference); `hwu-ring` `5.42%`/`6.01%` vs. VNA; `0.00000000` cold replay. |
| **Thermal & enclosure airflow (`B4`, `B5`)** | Board-coupled `R_theta_JA` (`+10.6` to `+24.2 K` double-counting), isotropic `2 mm` copper smearing (`160x-320x` fake lateral spread), uniform `0.5` emissivity, single-pad heating, direct arrowhead LU (`533 s`), Elmer Mortar BC (`NaN` / bridged `5 um` gaps) | **Two tiers:** Tier 1 analytical enclosure/vents/fan with exact `2x2` block Schur complement eliminating global air and wall nodes; Tier 2 conformal laminar 3D `Elmer FlowSolve + HeatSolve + ViewFactors` (`<= 350k` tets, `Re <= 2,300`, `Ra <= 10^6`, `BiCGStabl + ILU1`, zero Mortar) gated separately on solid balance (`<= 1e-6`), fluid mass (`<= 1e-3`), and air enthalpy (`<= 1e-3`). JEDEC 2R (`R_JC` + `R_JB`) / DELPHI models, directional copper + local Thermal Territories, material emissivity (`0.15` bare Cu vs `0.85-0.90` soldermask), multi-face outer-copper pad heating by post-drill contact area, and residual-gated damped Picard (`<= 40` iters, `CV-THERMAL-RUNAWAY`). | 16-board lab thermal MAE `26.41 -> 11.61 K/W`; `L1-5.sealed` `533 s -> 0.98 s` (`544x`, `1.3e-16` vs LU); `sealed 310.44 > vent 309.12 > fan 308.42 K` (`0.00000000 K` cold replay); powered adiabatic box fails loud. |
| **Missing datasheet `R_theta_JB` (`B4`, `B5`, `B6`)** | Inventing a default `R_theta_JB` (fabricating chip temps) or skipping unrated chips from the verdict (letting RL agents delete ratings to cheat) | `163/168` flagship parts lacked `R_theta_JB` (`90.1%` of OEM datasheets omit it). Fixed-power parts still inject full watts across all touched outer copper faces while `B4` checkpoints the board heat map; `B5` emits no fake `T_j`, lists unrated parts in `unverified_thermal_refdes`, and marks `thermal:<ref>:tj` `INCONCLUSIVE`; `B6` holds the study `INCONCLUSIVE` unless a known violation already fails it. Explicitly cited fixed-power passives may use `pad_surface_only`. | Fixed `0/30` DC+thermal deadlock on real flagships without fabricating a single temperature or opening an RL reward hack. |
| **2.5D HV insulation (`B3`)** | Net-name regex `_MAINS_NET_RE` (missed `53%` of `L2-21` HV faults), straight-line Euclidean checks (false-failed milled slots), `O(N^2)` ray matrix (`~264B` pairs on `L6-151`) | Explicit voltage domains + 2.5D surface-and-wall shortest-path graph (top, bottom, exposed slot walls credited only when `maximum_inscribed_circle` clears the pollution-degree floor, solid `DTI`, IEC floating-metal bridging). `STRtree`-indexed, `_BATCH = 4096` streamed implicit Dijkstra/A\* with triangle-inequality reverse-potential pruning. | `L3-51` byte-identical (`4f9298a8...`), `16.6x` faster (`8.76 -> 0.53 s`), `-96.2%` RSS (`2,832 -> 108 MiB`); `L6-151` (`7` HV barriers, `33` slots) solved under `3.81 GiB`. |
| **Symmetric linear algebra & geometry bugs (`common_primitives`, `B4`)** | Naive `np.linalg.solve` in ARM64 OpenBLAS drifting on resonant Murata `.s2p` (`cond(I+S)=2.65e4`); GEOS 3.13.1 crashing on mixed-dimensional empty intersections; `6.62M` via-rim grid lines on `L6-150` | Adaptive port/Hadamard modal `bilinear_s_to_y` + 106-bit double-double check + SVD rank-lifting; symmetric empty/cover guards in `thermal_2d.py`; `1 um`-halo Joule bin clipping; coalescing cylindrical via-rim lines above `4M` cells. | `2.91e-16` max `S->Y` error across `315/315` `.s2p` files; `L4-116` `1,200 s timeout -> 343 s`, `L5-131` `1,200 s timeout -> 89 s`; `L6-150` `6.62M -> 2.79M` cells (`0%` `AN50019` drift). |

---

### B. Pre-flight choices (`B1`, offline only)

Pre-flight exists because raw CAD exports are messy in two completely different ways: realistic human layout choices and broken file exports. Our choices in `B1` (`src/preflight_library/`) were built around keeping those two apart and running cleanup exactly once.

1. **Two real importers sharing one front door (`ADR-003`).**
   `167` commercial boards came from `EasyEDA Pro` (`.epro2`/`.epcb2`), while nearly all `42` published lab-hardware benchmark boards came from `KiCad` and `Gerber/Excellon`. Keeping lab boards on a separate side-adapter had silently dropped `99/99` drill holes on `gerber2ems`. Putting both `easyeda_importer.py` and `kicad_gerber_importer.py` inside `B1`, compiling into the exact same `BoardIR`, forced lab ground truth and commercial boards through the identical physics core. Formats we did not need yet (`ODB++`, `IPC-2581`, `Altium`) were deliberately skipped instead of half-built.

2. **"Human texture vs. out-of-magnitude corruption" (`H-01`, `PreFlightAuditEntry`).**
   In earlier sweeps, automatic "washers" smoothed away real layout texture, while leaving broken files alone caused `20.7%` Stage-0 import rejections (`23/111` boards). Our pre-flight split every anomaly into two logged buckets (`human_texture_preserved` vs. `out_of_magnitude_fixed`):
   - **Keep intact:** tight trace neckdowns, uneven return paths, asymmetric via stitching, and real minor layout imperfections.
   - **Fix once offline with a printed change log:** `0.32 mm` default 2L templates (`S133`), `39.37x` mm-as-mil compressed stackups (`S154`, which had inverted USB `Z_diff` advice on `B9`), fake `1` to `3 um` dummy SMD drill dots (`l4_113`: `320/343` parts turned into 4L THT), stale orphan CRDT pour caches (`ambiguous_cache`: `212` findings across `111` boards), KiCad aux-origin drill offsets, and unclosed stroked borders.
   - **Never repair at runtime:** once `BoardIR` enters `B2` through `B6`, copper is immutable.

3. **Offline compilation of operating intent and a two-layer false-SELV safety gate (`ADR-011`).**
   Early runs tried to guess rails, currents, and high-voltage nets dynamically inside the simulator (`prober.py` and `_MAINS_NET_RE`). In Milestone 4, `B1` (`operating_contract.py`) took over compiling `operating_contract.v1` sidecars once offline into canonical `BoardIR` (`B2` through `B6` never parse sidecars). Critically, `B1` cross-checks a board's declared `SELV_NO_BARRIER` claim against both its BOM rows (bridge rectifiers, optocouplers, transformers, `>= 200 V` bulk capacitors) and verified OEM datasheets (variant max voltage and withstand voltage). On `L2-21`, that two-layer check rejected a false-SELV declaration offline and surfaced `23` hidden high-voltage violations before a solver even started.

4. **Readiness check without silent skipping.**
   `B1` also exposes `summarize_execution_readiness(board, receipt)` so callers can see upfront which rails, components, SPICE models, and thermal paths are completely specified versus missing datasheet evidence before spending container time.

---

### C. Component library choices (`B1` + `pcb-data/parts_library/`)

In the prototype, component data was scattered across scratch directories (`1.55 GB` parts pipeline, `2.06 GB` IBIS/Touchstone sandbox), polluted by `227` wrong-category PDFs and `730` guessed family priors stamped as datasheet-verified, and tied to a broken runtime curve fitter. Our rebuild treated the parts library as **one upfront offline moat** (`ADR-004`, `ADR-010 Q-6`, `ADR-011`, `H-02`).

1. **Upfront qualification instead of runtime guessing or curve fitting.**
   Every part is verified once offline into a sealed SHA-256-hashed `PartBundle` JSON (`2,464` total: `2,224 VERIFIED`, `154 FAILED`, `86 INCONCLUSIVE`). Runtime solvers never hit the internet, never scrape PDFs, and never fit broadband S-parameters on the fly.

2. **Both official and unofficial R&D sources, strictly provenance-tagged.**
   Auditing `35` real OEM IBIS and Touchstone models showed `0/35` granted redistribution rights (`11` explicitly restricted, `24` unspecified), while Chinese/LCSC parts (`Generic`: `199` parts / `1,006` placements) had `~0%` public IBIS or Touchstone hits. Blocking unofficial archives (Bordodynov, KiCad, LTSpice, Murata SimServe, JLCPCB PDFs) would starve R&D, while bundling OEM files blindly would create legal risk. Our choice: use official and unofficial sources freely for internal R&D right now, tag every source's `provenance_tier` and `rights_tag`, keep binaries out of Git (`pcb-data/` `.gitignore`d, tracked via committed SHA-256 `manifest.json`), and bind `/parts_data/manifest.json` read-only into containers while sealing its hash in `config_sha256` so stale workers recycle automatically.

3. **Canonical 3-tuple identity and preserved negative controls.**
   Early 6-character prefix matching confused `STM32G474` with `STM32G031` and `T491` capacitors with `FMMT491` transistors. Milestone 4 keyed every catalog bundle on `(canonical_manufacturer, canonical_mpn, canonical_package)` and kept explicit negative controls (`TL431BQDBZTG4` and `datasheet_1N4148W_SOD123_Diodes_clean`) in the catalog that *must* stay `FAILED` so weakening a gate breaks CI immediately.

4. **One modality-specific verification standard per model type.**
   - **Datasheets (`Method B2` hybrid vision):** Pure `pdftotext` + regex scored `0%` to `17%` on multi-column tables and misread cover-page thermal numbers (`TLV757P` cover `60.3` vs SOT-23 `231.1 C/W`). Sending rendered PDF page images to a vision extractor cut wasted pages `87.2%` while hitting `12/12` on the stratified benchmark, and scaled to `2,345+` OEM PDFs (`100%` visual, zero `pdftotext`), enforcing `document_kind == "datasheet"`, page-cited SHA-256 hashes, and variant-scoped ratings.
   - **SPICE (`ngspice 44.2`):** Syntax-only checks let wrong-polarity parts and encrypted `$CDNENCSTART` decks slip through (plus `5/5` TI switching bucks failed `ngspice`). We enforce a security scan (blocking `.control`/`shell`), `SpiceModelSpec.transitive_closure_sha256` across every nested `.include` file (tampering with a second-level `.include` fails loud with `IV-REPLAY-DRIFT` / `H-02`), `SubcktPinBinding.reference_kind` ground separation, and live behavioral fixtures (`60/60` matchable pin closures, Murata `DLW21SN900SQ2L` CM/DM polarity verified at `59.83x`). At runtime (`Wave 5C`), SPICE only runs when a part has `>= 2` stimulated physical non-`NC` package nets at distinct potentials, never counting `spice_ground_ref` as stimulus.
   - **IBIS (`IBISCHK7 V7.2.1`):** Dropped our custom Python IBIS parser for the official IBIS Open Forum `IBISCHK7` binary (real files spanned IBIS `2.1` to `7.2`, `Submodel`, `AMI`, and `6` to `60` models per IC). Fixed the `[POWER Clamp]` `Vcc - Vpin` convention and compiled `50 Ohm` load-line `R_on + C_comp` endpoints (`6x` lower error, `814` verified endpoints, including `Terminator` sub-models on `ADS1115`/`ADS1256`).
   - **Touchstone (`.s2p`/`.s4p` via `scikit-rf 2.3.0`):** Deleted custom `vector_fit.py` after it failed `22` to `24` out of `24` clean Murata capacitors (singular values up to `1.08e13`) and fixed UTF-8 `!` comment crashes (`3.7%` of community files). Kept networks directly in frequency domain with strict passivity/reciprocity checks and Kurokawa power-wave SVD. Just `24` Murata files covered `37.4%` (`1,718/4,591`) of eligible passive placements.

5. **Zero silent catalog-to-runtime downgrade.**
   Every `PartBundle` digest is checked on load against `catalog_manifest.json`. Notice that the `1.95 GB` raw corpus stays out of Git, while `catalog_manifest.json` (`3abee571...`) and `m3_baseline_digest_ledger.json` (`da03fe70...`) prove byte-exact conservation across every rebuild (`2,464` parts).

---

### D. Intake forms & wire contracts (`BoardIR` + `operating_contract.v1`)

How a human author, importer, or AI agent submits a board to the simulator went through the biggest simplification between December 28 and Milestone 4.

1. **Killing two-file submissions (`ADR-002`, `H-04`).**
   In the prototype, runs accepted both an EasyEDA `.epcb2` archive and a separate `layout.json` summary, which created a steady stream of split-brain exploits (`EX-014`, `EX-4401`) and string-based Unicode homoglyph cheats (`'GΝD'`). We replaced that with **one** Strict Canonical JSON full-board file: `BoardIR` (`schemas/board_ir.py`, `board_ir.v1`).
   - Sorted keys, UTF-8 only, duplicate JSON keys rejected, unknown fields rejected.
   - **Zero floating-point numbers anywhere on the wire:** every distance is integer nanometres (`*_nm`), rotation is millidegrees (`*_mdeg`), voltage is millivolts (`*_mv`), current is microamps (`*_ua`), ratios are parts-per-million (`*_ppm`), thermal resistance is millikelvin/watt (`*_mk_per_w`).
   - **Integer IDs everywhere** (`layer_id`, `net_id`, `component_id`, `terminal_group_id`, `slot_id`), eliminating string-matching cheats permanently.
   - **Full state, no `apply_delta` patch verbs yet:** agents edit boards via Python tools that emit a full canonical `BoardIR`, keeping the simulator `100%` stateless. A standalone `apply_delta(base, delta) -> BoardIR` can sit in front later without touching physics code.

2. **Scaling the intake ceiling from `16 MiB` to `256 MiB` without double-parsing RAM spikes (`ADR-010 Q-4`).**
   Dense 6-layer board `L6-151` (`77,253` copper primitives) serialized to `23.81 MB`, breaking the old `16 MiB` cap. Raising `MAX_BOARD_IR_BYTES` to `256 MiB` alone caused `17.39 GiB` peak host RAM when both parent and child decoded the JSON. Today `B6` fast-rejects invalid JSON in-parent only for `<= 2 MiB`; anything larger streams as base64 in `64 KiB` chunks into an exclusively created `0o600` private temp file so only the isolated child process parses `BoardIR` (even on error paths). That dropped `L6-151` pre-flight peak RAM by `79%` to `3.69 GiB` on host and `3.43 GiB` in Docker.

3. **Splitting offline authoring evidence (`operating_contract.v1`) from online solver input (`BoardIR`).**
   In Dec 28's prototype, `intake_auditor.py` (`865` lines) and `contracts/intake.py` (`295` lines) tried to enforce Strict-Stop rules online. In Milestone 4 (`ADR-011`), we separated the *human/authoring intake form* from the *solver wire format*:
   - **`operating_contract.v1` (`schemas/operating_contract.py`)** is the offline B1-only evidence sheet. It pins `archive_sha256`, `imported_board_ir_sha256`, and `catalog_manifest_sha256`, requires explicit `EvidenceCitation` entries (`schematic_png`, `bom_csv`, `connectivity_csv`, `datasheet_pdf`, `fab_stackup`, or `engineering_analysis`) for supply entries, component ratings, dielectric overrides, and slot/isolation-component dispositions (`SlotDisposition`, `IsolationComponentDisposition`), and records explicit `study_validations`.
   - `B1` compiles `operating_contract.v1` losslessly into canonical `BoardIR` and outputs a SHA-256 `CompiledContractReceipt`. Online `B2` through `B6` never read the sidecar, and optional new fields (`thermal_model_kind`, `spice_component_ids`, `enclosure`, `eval_freq_*`) are omitted from JSON when `None` so all `187/187` corpus `BoardIR`s and `30/30` flagship hashes stayed byte-identical.

4. **Explicit declarations on every form so the simulator never guesses.**
   Every physical ambiguity that used to be guessed by regexes or heuristics became a typed required field on the intake form:
   - **`VoltageDomainMap` (`H-08`):** exhaustive mapping of every net ID to an explicit voltage domain (`min_voltage_mv`, `max_voltage_mv`, `overvoltage_category`, `pollution_degree`), explicit `GalvanicBarrierSpec`s (`min_clearance_nm`, `min_creepage_nm`, `min_dti_nm`), and `voltage_regime` (`BARRIER_RATED` vs. `SELV_NO_BARRIER`). Any `"UNSPECIFIED"`/`"UNRATED"` domain reaching `B3` fails loud.
   - **`SchematicAndTerminalContract`:** authoritative `expected_net_pins`, explicit `nc_pins` (must stay isolated), `pin_equivalence_classes` ($S_2$) and `instance_equivalence_groups` ($S_k$) so symmetric pin/part swaps are accepted cleanly, optional explicit `spice_component_ids` scoping (`None` = catalog discovery, `[]` = disabled, populated = allowlist only), and `TerminalGroupSpec`s bound logically to `(component_id, logical_pin_group_id)` so `B2` resolves actual moving pad coordinates dynamically instead of breaking when a part shifts.
   - **`ThermalBoundarySpec` + `EnclosureSpec` + `FabProcessCalibration`:** integer ambient/cold-plate temps, explicit convection modes (`natural_churchill_chu`, `forced_flat_plate`, `fixed_h`, `cold_plate`), optional cavity dimensions/clearances/vents/fan (rejecting `fan_velocity > 0` with zero vent area at schema validation!), optional `thermal_model_kind` (`junction_2r` vs. `pad_surface_only`), and optional integer copper-overetch/emissivity calibration.
   - **Optional `RfPortContract.eval_freq_*` & `PdnPortContract`:** explicit frequency sweep bounds and separate evaluation bands so out-of-band resonances do not poison in-band pass/fail verdicts, plus `allow_dc_short_shunt` for valid shunt-fed antennas (`TI SWRA117D`).
   - **Strict output form (`FactsBundle` + `ErrorDecomposition`):** every run separates failure attribution into three disjoint namespaces (`CandidateViolation CV-*`, `AssumptionViolation H-*`, `InfraViolation IV-*`), enforces `Expected = Verified U Failed U Held U Excluded`, and attaches `(e_numerical, e_model, e_dimensional, e_input, e_total)` plus read-only `ErrorBarGatingHook` metadata (`enabled_by_default = False`) so external RL scorers control whether to apply smooth continuous rewards or hard `2 * e_total` gating.

---

## 5. Before and after at a glance

| Dimension | First-generation prototype (Dec 25 to 29) | Final rebuilt engine on `main` |
| --- | --- | --- |
| **Architecture & governance** | `85,229` LOC, `128` files (`86` circular), dual runners, RL scoring inside physics, `6` cloned folders, fake `0` churn | `25,330` LOC, `2` planes, `6` one-way subsystems (`B1` offline, `B2` to `B6` online), passive `schemas/`, RL outside, Git-derived `0/5` churn, `5,303` passing tests |
| **Intake forms & wire contract** | Dual `.epcb2` + `layout.json` split-brain, Unicode net cheats, regex HV guessing, `16 MiB` wall / `17.39 GiB` double-parse | Single integer-nm `BoardIR` (no floats, no dup keys, `256 MiB` child-streamed at `3.43 GiB` Docker peak, `-79%`) + offline B1-only `operating_contract.v1` with citations & `VoltageDomainMap` |
| **Pre-flight & importers (`B1`)** | EasyEDA only inside core; KiCad side-adapter dropped `99/99` drills; `20.7%` Stage-0 rejects; auto-washers erased texture | Unified `EasyEDA Pro` + `KiCad / Gerber` importers into one `BoardIR`; logged "human texture vs. corruption" fixes; 2-layer false-SELV gate (`23` `L2-21` HV faults caught offline) |
| **Component library (`B1` + `pcb-data/`)** | `0-17%` `pdftotext` regex, `227` wrong PDFs, `730` guessed priors, `24/24` `vector_fit` blowups, `0/35` redistributable | `2,464` sealed parts (`2,224 VERIFIED`), `100%` visual PDFs (`2,345+`), `ngspice` closure & `.include` SHA-256 + `>=2`-pin gate, `IBISCHK7`, `2.91e-16` modal `S->Y`, provenance-tagged outside Git |
| **Geometry, buildability & HV (`B2`, `B3`)** | `20 um` rounding erased `12 um` shorts; pre-union drilling cut `1,180` rings; via deletion faked `19x` DC gain; `~264B`-pair ray OOM | Exact `Clipper2` union-before-drill + `1 nm` `H_1` witness (`23/23` mutations caught) + `ExactFabView` gate + streamed 2.5D slot Dijkstra (`16.6x` faster, `-96.2%` RAM, `L6-151` in `3.81 GiB`) |
| **Physics & lab accuracy (`B4`, `B5`)** | `83%` DC CDT timeouts; `0/20` thermal solid; `26.41 K/W` MAE; `533 s` enclosed 2D; `9.69e6x` `Palace` overhang lie at `rc=0` | `5.79%` DC median (`74` Kelvin rows, `7.40%` calibrated); `11.61 K/W` thermal MAE; `0.98 s` Schur enclosed 2D (`544x`); `8.5 ms` decap Schur; `0.168` `stub_short` `S11`; `0.6%` `ti_ifa`; `0.00000000` cold replay |
| **30 real multi-layer flagships (`B6`)** | `14` OOMs/crashes/timeouts and `0/30` DC+thermal completions | `0` crashes, `0` OOMs, `0` timeouts, `0` orphans across `15/15` reruns and `7/7` smoke runs, preserving `B4` heat maps with honest `unverified_thermal_refdes` holds |
