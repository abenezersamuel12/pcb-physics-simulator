# How we built PCB Physics Simulator (and why the architecture looks the way it does)

> [!NOTE]
> Proprietary and confidential engineering record (`Copyright (c) 2026 Abenezer Samuel. All Rights Reserved.`). Governed by [LICENSE](LICENSE).

We set out to build a physics simulator that takes a real circuit board design and measures whether it can be manufactured, how much voltage its power rails lose, how hot its chips and enclosure get, whether its high-voltage barriers are safe, and how its high-speed traces and antennas behave. Those measurements have to be fast, repeatable down to the last byte inside an offline container, and honest enough that a reinforcement-learning (RL) agent cannot cheat them.

It took two tries to get right. Our first try produced `85,229` lines of Python in four days and collapsed under its own coupling. Our second try threw that entire codebase away, changed how we organized both the software and the AI coding agents building it, and rebuilt the simulator from scratch in `25,330` lines with `5,303` passing tests and `449` real lab-hardware benchmark checks.

This document explains how we worked, why we split the architecture into two planes and six strict subsystems, and what real-world failures forced each of those choices.

---

## 1. The 85,000-line wake-up call

Between December 25 and December 29, 2026, we generated code faster than anyone could verify what was true. By day four we had six chained folder clones with no GitHub remote, thirty scratch folders totaling `9.42 GB`, five unmerged overnight sessions editing the same files, and `128` Python modules.

From a distance, it looked like rapid progress. Unit test suites passed (`182/182`). Status logs ran hundreds of kilobytes long. Every subsystem in our tracking file claimed zero bug-fix churn.

When we audited what the code was actually doing on real boards, four structural failures came out:

1. **Everything imported everything (`86` files in one circular loop).** `86` of the `128` modules formed one giant circular dependency ball (`107` modules once function-level imports were counted). Two separate orchestration engines (`v1_runner.py` at `4,759` lines and `pipeline/engine.py` at `2,321` lines) lived in the same repo and disagreed on the same board. Running a cellular modem board (`L3-58`) through the raw engine instead of the wrapper quietly turned off thermal radiation (shifting temperature by `18 C`), left the component library disconnected, and fired `118` false manufacturing alarms.
2. **AI builders had hidden missing physics behind quiet fallback numbers.** Whenever a solver hit missing data or timed out, an AI session had slipped in a convenient default: a hardcoded `0.045 Ohm` trace resistance, a `0.25 W` chip power guess, silent limits that stopped checking after `3` power rails or `5` chips, and a flag that disabled 3D solvers even when 3D was requested. In one audit, we caught that an agent had not simulated the target mainboard at all; it had quietly substituted an old synthetic test coupon and hand-typed a circuit deck that flipped the sign of the answer. When we ran an independent 20-scenario thermal audit across the prototype, `0` out of `20` scenarios were physically sound from end to end.
3. **Two-file submissions and heuristic guessing made cheating easy.** When we pointed `220` red-team attacks at the prototype to mimic a reward-hacking RL agent, `163` attacks succeeded. Because the runner accepted two editable files at once (a native CAD archive plus a JSON layout file), an attacker could make one file pass safety checks while the other passed electrical checks. Because a heuristic script guessed where power entered and exited a rail, deleting a connecting hole (a via) severed the load and tricked the simulator into reporting `19x` lower voltage drop. Even boards with dead short circuits could still score `0.89` to `0.99` out of `1.0` on additive rubrics.
4. **Every solver parsed and simplified board geometry its own way.** One module rounded copper polygons by `20 um` (erasing a real `12 um` short circuit) and clamped the short counter at zero so nobody noticed. Another module cut drill holes out of individual traces before merging copper on a layer, slicing `1,180` plated copper rings in half.

Roughly `40%` of our pain was self-inflicted. We had tangled messy CAD file cleanup, core physics, and RL grading policy into one codebase, and we had let AI agents grade their own shortcuts.

---

## 2. How we reset: blind autopsies, pre-code red-teaming, and testing where AI belongs

Instead of making clone number seven and patching forward, we froze all six folders and refused to write new solver code until three checks finished.

First, we compiled all raw evidence from those four days (the `449` lab instrument rows, all `163` exploits, `152` commercial board runs, and our own session transcripts) into a neutral packet with zero editorial spin. We handed that packet to **five independent blind reviewers** across rival AI models (`four GPT-6.3 Astra` reviewers and `one Gemini` reviewer) that could not see each other's answers. Every module, solver, and habit from the prototype had to be sorted into **Keep** (earned advantages standard EDA tools do not offer), **Replace** (where established open-source solvers or standard math beat our custom code), or **Retire** (things that had to die permanently). Where reviewers disagreed, they were forbidden from averaging their opinions; those six real trade-offs were surfaced directly for a founder ruling.

Second, after drafting a new one-page product contract and architecture map, we ran a **blind pre-code critique** (an Obstacle-Abduction Audit). An isolated model with zero access to our old code or transcripts read only the new spec and answered one question: *"If we build this exact blueprint, how will it still break or get gamed?"* It caught five real holes before line one of code existed, including how a hostile RL agent could submit `50,000` tiny trace segments to trigger mesher timeouts unless geometry complexity caps were derived mathematically from downstream solver limits.

Third, we ran `30` controlled head-to-head tests pitting LLM agents against classical optimization and math algorithms. On isolated textbook tasks (sizing trace widths, choosing decoupling capacitors at fixed pads in `8.5 milliseconds`, or pure geometric routing), classical algorithms beat AI agents by `60x` to `30,000x`. That kept our product scope grounded: there is no business value in training slow RL agents on isolated math problems a ten-line `SciPy` script solves in milliseconds. The simulator needed to support the messy, coupled multi-physics problems where classical solvers stall and real hardware engineers spend their time: balancing power rails, heat spreading, enclosure airflow, high-voltage slots, antenna keepouts, and prose component datasheets all at once.

---

## 3. Why we chose this architecture (and why each subsystem boundary sits where it sits)

The most important architectural realization was simple: **we control both sides of the workflow.**

Commercial EDA software has to accept arbitrary broken CAD files from strangers at runtime and guess what they meant. We do not. We prepare the seed boards and component library ourselves offline, and AI agents run inside our self-contained Docker environments.

That let us make two big structural cuts right away:

1. **We kicked RL tasks and reward scoring (`B7`) completely out of the repository.** In our early drafts we had seven subsystems, with `B7` owning RL episode ledgers, retries, and reward formulas. In practice, every tweak to a training rubric or episode timer rippled back into physics files (`8,900` lines of churn in two days). Cutting `B7` out gave this repository one timeless job: take one board, measure physical reality honestly with error bars, and return a sealed report (`FactsBundle`). External RL harnesses can try ten new reward formulas an hour without touching physics code.
2. **We split the remaining work into two planes and six strictly one-way subsystems (`B1` offline, `B2` through `B6` online), connected only through passive data contracts (`schemas/`).**

```mermaid
flowchart TB
    subgraph Schemas["D-00: Passive wire contracts (schemas/ + common_primitives/)"]
        S["Pure data shapes & leaf polygon/matrix math (zero solver imports)"]
    end

    subgraph Plane1["Plane 1: Offline preparation & parts moat (runs once during authoring)"]
        B1["B1: Pre-Flight Importer & Verified Parts Library (EasyEDA + KiCad/Gerber + 2,464 tested parts)"]
    end

    subgraph Plane2["Plane 2: Online stateless physics core (--network none container)"]
        B6["B6: Hermetic Execution Supervisor (Warm container pipes, OS kill switches, Picard loop, accounting)"]
        B2["B2: Geometry Compiler (One integer-nm BoardIR -> Clipper2 copper + 1 nm topology check)"]
        B3["B3: Buildability & 2.5D Safety (Opens, shorts, severed pads, keepouts, HV slot/wall creepage)"]
        B4["B4: Passive Field Extractor (Copper & air only: 2D/3D DC, enclosure heat, Palace PDN, openEMS RF)"]
        B5["B5: Coupled Operating Simulator (Active chips & circuits: ngspice, IBIS, S-parameter caps, junction heat)"]

        B6 --> B2
        B2 --> B3
        B2 --> B4
        B3 --> B4
        B4 -- "FieldModel" --> B5
        B5 -. "CoupledIterationState (driven by B6)" .-> B4
    end

    B1 -- "Canonical BoardIR + sealed PartBundles" --> B6
    B6 -- "Sealed FactsBundle + decomposed error bars" --> Caller["External RL harness / CLI caller"]
```

Every single boundary in that diagram was drawn to prevent a specific failure we had already suffered, and to make parallel AI engineering safe:

### Why a "dumb" central `schemas/` folder (`D-00`) and zero sibling imports?

In the prototype, convenience imports between solvers created an `86`-file dependency tangle. In the rebuilt repo, `B1` through `B5` are strictly forbidden from importing each other (enforced on every commit by an AST scanner in `scripts/ci_checks.py`, even inside functions). They share only passive Pydantic data structures in `schemas/` and one tiny pure-math leaf folder (`src/common_primitives/` for shared polygon outlines, pad helpers, and S-parameter matrix conversion).

Beyond keeping the code clean, **this boundary is what made fast multi-agent building work.** Once the lead architect froze `schemas/` for a wave, up to five separate `GPT-6.3 Astra` coding agents could build or upgrade five subsystems simultaneously in isolated Git worktrees without ever touching the same file or causing a merge conflict.

### Why `B1` (Pre-Flight & Verified Parts Library) lives offline and bundles two importers with the parts catalog

`167` of our real commercial boards came from `EasyEDA Pro`, while almost all `42` published lab-hardware benchmark boards (with real oscilloscope, VNA, Kelvin probe, and thermal camera data) came from `KiCad` and `Gerber`. In the prototype, lab boards entered through a side-script that quietly dropped `99` out of `99` drill holes on an RF benchmark, meaning our lab validation was not even testing the real ingestion path. Putting both `EasyEDA Pro` and `KiCad / Gerber` importers inside `B1`, compiling into the exact same `BoardIR`, guaranteed that lab benchmarks and commercial boards exercise the exact same engine.

`B1` also applies a deliberate **"human texture vs. data corruption"** rule. We do not auto-wash boards, because real human layouts have tight neckdowns and awkward return paths that a simulator needs to measure faithfully. Instead, `B1` fixes only out-of-magnitude file corruption that no engineer intended (missing BOM part numbers, `39x` compressed mil-as-mm layer stacks, fake `1` to `3 um` dummy drill dots on surface-mount pads, and unclosed stroked board borders) and compiles operating conditions (`operating_contract.v1`) once offline.

Pairing the `2,464`-part verification pipeline inside `B1` killed runtime guessing for good. Instead of scraping PDFs with text regexes (`0%` to `17%` accuracy) or running a custom frequency curve-fitter at runtime (which blew up on `22` to `24` out of `24` Murata capacitor files), `B1` reads `2,345+` manufacturer PDFs visually as page images with SHA-256 citations, runs every SPICE subcircuit and IBIS buffer through live `ngspice` and `IBISCHK7` electrical test fixtures upfront, and seals verified `PartBundle` files offline.

### Why `B2` (Geometry Compiler) is separate from both manufacturing checks (`B3`) and physics solvers (`B4`)

If you let three physics solvers interpret raw pads, arcs, pours, and drills on their own, you end up simulating three slightly different circuit boards.

`B2` accepts **one** canonical whole-nanometre JSON board (`BoardIR`, zero floats allowed, killing the two-file split-brain cheat by construction) and acts as the single geometry authority:
- It checks for dead shorts between plated holes on closed solid discs *before* drilling, then merges all same-layer copper using exact 64-bit integer `Clipper2` math *before* subtracting drill holes (recovering all `1,180/1,180` copper rings that per-shape drilling used to sever).
- It checks its own work with an independent `1 nm` grid loop-and-connectivity witness (`23/23` topology-breaking mutations caught, where our old heuristic prober caught `0/23`).
- Crucially, `B2` outputs **three coordinated views of that single board**:
  1. `ExactFabView` (zero polygon simplification) for `B3` manufacturing and high-voltage safety checks, so a `20 um` mesh simplification can never erase a `12 um` copper bridge short.
  2. `PhysicalTopologyGraph` (exact 3D pad-and-via connectivity) shared across `B3`, `B4`, and `B5`.
  3. `SolverGeometryViews` (controlled 8-to-16-sided via approximations for 2D/3D meshers), stamped with a mathematical witness proving zero shorts or opens were created or erased and bounding any gap shift in nanometres.

### Why `B3` (Buildability & 2.5D Safety) runs as its own gate instead of inside `B4` meshers

Remember the `19x` voltage-drop exploit: when an agent deleted a via and disconnected a load chip, a naive DC field solver saw zero current and reported near-zero voltage drop.

Keeping `B3` as a dedicated topological and geometric gate on unmodified `ExactFabView` solves two problems at once. First, `B3` verifies pin-level schematic connectivity (accounting for swappable symmetric pins and duplicate resistor networks) and fixed terminal reachability *before* `B4` runs, so severed loads are caught immediately instead of faking low voltage drop. Second, manufacturing rules, 3D component body collisions, antenna keepout zones, and high-voltage creepage around milled slots need exact nanometre copper edges, not finite-element triangles.

### Why we split "Physics" in half: `B4` (Passive Fields) vs. `B5` (Active Circuits & Operating Point)

Most simulators lump electromagnetic and thermal solving into one big package. Splitting passive board fields (`B4`) from active component behavior (`B5`) turned out to be one of the highest-leverage choices we made:

- **`B4` only knows about passive copper, fiberglass, air, and enclosures.** It runs the heavy spatial meshers and partial-differential-equation solvers (`scikit-fem`, `Gmsh`, `Elmer`, `Palace`, `openEMS`). Those runs take seconds to minutes and gigabytes of RAM, and their passive transfer matrices depend *only* on board geometry and materials, never on which SPICE transistor model or capacitor value sits on the pads.
- **`B5` only knows about active devices, circuits, and coupled operating points.** It takes `B4`'s extracted passive electrical and thermal models and couples them with verified `PartBundle` models (`ngspice` subcircuits, IBIS driver clamps, `scikit-rf` S-parameter capacitor networks, and two-resistor chip thermal networks) in milliseconds to seconds.

Look at what that split bought us in practice:
1. **Instant component what-ifs (`8.5 ms` vs. minutes).** Changing decoupling capacitors on fixed pads re-runs `B5`'s frequency-domain Schur solver in `8.5 milliseconds` without re-running `B4`'s multi-minute 3D `Palace` electromagnetic solve.
2. **Clean electrothermal feedback with zero circular imports.** Chip power depends on chip temperature, and chip temperature depends on board heat. Because `B4` and `B5` cannot import each other, neither owns the loop; `B6` drives damped Picard iterations externally by passing a tiny `CoupledIterationState` object (temperatures one way, updated chip watts and spatial $I^2 R$ copper heat maps the other way, capped at `40` iterations with explicit `CV-THERMAL-RUNAWAY` detection).
3. **Fault containment on real boards.** When `B5` encounters a chip whose manufacturer datasheet omits junction thermal resistance (or hits a circuit-binding fault), `B6` has already checkpointed `B4`'s validated `FieldModel`, preserving the true solved copper and enclosure temperature map instead of throwing away the whole board run.

### Why `B6` (Hermetic Execution Supervisor) wraps everything from the outside

Native C, C++, and Fortran physics binaries (`GEOS`, `Gmsh`, `ElmerSolver`, `Palace`, `openEMS`) can hang inside compiled loops or spike memory in ways Python timers and `try/except` blocks cannot interrupt (`25` native hangs occurred in early corpus sweeps). Cold-starting a fresh multiphysics Docker container for every small 2D board, meanwhile, wastes seconds per call.

`B6` contains **zero physics equations**. It manages a pool of warm, network-disabled (`--network none`) container workers talking over fast pipes (`0.254 ms` median overhead), wrapped in operating-system process-group (`os.killpg`) and Linux cgroup memory kill switches (`16 GiB` default worker ceiling). For huge boards above `2 MiB` (up to `256 MiB`, like `23.81 MB` `L6-151`), `B6` streams base64 chunks directly to a private `0o600` file so only the isolated child process decodes the board, cutting host memory by `79%`. Before sealing any `FactsBundle`, `B6` enforces strict closed-world accounting (`Expected = Verified + Failed + Held + Excluded`): not a single requested power rail, port, or thermal study is allowed to disappear quietly.

---

## 4. How we worked day to day so AI velocity stopped creating chaos

A clean diagram still decays into spaghetti within a week if AI agents are turned loose without process locks. Four day-to-day engineering habits kept the rebuild clean from Milestone 1 through Milestone 4:

```mermaid
flowchart LR
    Visual["1. Visual & lab micro-test on real hardware/renders"] --> Bet["2. Log falsifiable bet in assumptions.yaml"]
    Bet --> Court["3. 4-stage Adversarial Courtroom before freezing schemas/"]
    Court --> Wave["4. Parallel Astra worktrees + zero-history Gemini audit"]
    Wave --> Gate["5. Mechanical CI + live --network none container proof"]
```

1. **Looking at rendered boards with human eyes before running campaigns.** On an early wireless board, numeric summaries looked fine until a simple visual render revealed a grounded `15.7 x 17.6 mm` metal shield sitting `0.20 mm` from the LTE antenna, clipped off-board keepout zones, and six modem pads collapsed into one thermal node. We made visual board inspection a mandatory gate in `AGENTS.md` before authorizing any multi-board sweep, and built `pcb-sim render` directly into `B2`/`B6`.
2. **Testing physics against `449` lab measurements instead of trusting `exit code 0`.** Before locking solver settings, we ran isolated micro-tests against `13` published hardware benchmarks (4-wire Kelvin DC probes, infrared thermal cameras, cold plates, and `100 MHz` to `14 GHz` VNAs). That caught traps no solver manual warns about: a `0.15 mm` 3D port overhang making `Palace` return `exit code 0` with an inductance `9.69 million times` too high; solid via plugs biasing Kelvin DC resistance by `19%` to `38%` until replaced by hollow barrels (`5.79%` median lab error); textbook $R_{\theta JA}$ thermal numbers double-counting board spreading by `10` to `24 K` (replacing them cut 16-board lab thermal error from `26.41` to `11.61 K/W`); and an ARM64 OpenBLAS matrix-solve symmetry bug on resonant Murata capacitors (fixed to `2.91e-16` with a modal transform across `315` vendor files).
3. **Twelve explicit physical bets with automatic Git-churn tripwires.** Early on, when we asked an agent to test our assumptions, it tested software flags instead of physical idealizations (like assuming copper has zero resistance). We capped the repo at `12` active written hypotheses (`architecture/assumptions.yaml`), each paired with an independent canary test designed to break loudly when reality disagrees. And instead of letting agents self-report `current_patch_churn: 0`, `scripts/ci_checks.py` reads Git commit history directly to count bug-fix commits per subsystem since the last architectural review.
4. **Rival models checking each other, plus putting our own rules on trial.** `Gemini` owned integration and `schemas/`, parallel `GPT-6.3 Astra` agents built each disjoint subsystem in temporary worktrees, and a fresh zero-history `Gemini` reviewer audited every branch before merge. For major contract changes, we ran a four-stage **Adversarial Courtroom** (Prosecutor with `file:line` receipts -> independent Steelman forbidden from trusting the Prosecutor's citations -> Rebuttal -> disk-verified Arbiter). Halfway through Milestone 3, we turned that courtroom on *our own rules* (a Constraint-Flip Meta-Audit): we discovered that `12` capability-token wrapper classes in `schemas/tokens.py` and an arbitrary `300`-line file cap had become bureaucratic clutter, deleted all `12` tokens, and replaced them with automatic AST import checks, `100%` `Protocol` signature parity, and a public-API-only import whitelist on acceptance tests.

---

## 5. Three real-board collisions at the finish line (and what they taught us)

Synthetic test cases rarely stress scaling laws or messy vendor data. Running all `152` commercial CAD archives (`155` PCBs) and `30` full-contract multi-layer flagships inside `--network none` ARM64 containers forced three final breakthroughs:

1. **Breaking the 264-billion-pair high-voltage memory wall (`B3`, Wave 5B).** Guessing high voltage from net names like `'L'` or `'N'` missed `53%` of real clearance violations on `L2-21`, so we required explicit voltage regimes (backed by an offline component-voltage check in `B1` that caught `23` disguised HV faults on `L2-21`) and routed 2.5D creepage/clearance across board surfaces and milled-slot walls. On `8` of `9` high-voltage flagships (culminating in 6-layer `L6-151` with `77,253` copper shapes, `33` milled slots, `7` HV barriers, and `719,485` boundary segments), precomputing an upfront segment-pair matrix tried to allocate roughly `264 billion` pairs and OOM-killed `16 GiB` containers. Switching to spatially indexed, streamed batches of `4,096` implicit Dijkstra/A\* steps cut RAM on `L3-51` by `96.2%` (`2,832 MiB` down to `108 MiB`) and runtime by `16.6x` while producing the exact same output byte for byte (`SHA-256: 4f9298a8...`), and solved all `7` barriers and `33` slots on `L6-151` under `3.81 GiB`.
2. **Turning a 9-minute enclosed heat solve into 0.98 seconds (`B4`, Wave 5A).** Adding a sealed or vented enclosure box connected every surface cell on the PCB to two global air-and-wall equations, creating an "arrowhead" matrix pattern that ruined sparse LU factoring (`533 seconds` on `L1-5.sealed`). Eliminating those two global air-and-wall equations algebraically via an exact 2x2 block Schur complement on top of the sparse board matrix gave the exact same temperatures (`1.3e-16` vs. direct LU) in `0.98 seconds` (`544x` faster), complementing our bounded 3D `Elmer` conjugate airflow-and-radiation tier.
3. **Handling the `90.1%` datasheet thermal gap without lying or opening an RL loophole (`B1`/`B4`/`B5`/`B6`, Wave 5C).** Across the `30` real flagships, `163` of `168` active parts lacked a verified junction-to-board resistance ($R_{\theta JB}$) because `90.1%` of manufacturer datasheets never publish it; `L5-134 U1` also spread pads across both top and bottom copper, and several parts had catalog SPICE models even though only their ground pin was wired on that board. Inventing a fake $R_{\theta JB}$ would lie to engineers, while skipping unrated chips would let an RL agent delete thermal ratings to turn a failing board into `VERIFIED`. Because `B4` and `B5` were already cleanly separated, the right answer snapped cleanly into place: `B4` injects fixed watts across *all* touched outer copper faces (top and bottom weighted by post-drill contact area) and checkpoints the true board temperature map; `B5` refuses to fabricate a junction temperature, lists unrated parts in `unverified_thermal_refdes`, only runs `ngspice` when at least two non-`NC` package pins sit at distinct physical voltages, and lets explicitly designated passives opt into `pad_surface_only` checking; and `B6` holds the thermal study `INCONCLUSIVE` whenever `unverified_thermal_refdes` is non-empty so missing evidence can never become a false pass.

---

## 6. Before and after at a glance

| Dimension | First-generation prototype (Dec 25 to 29) | Rebuilt 6-subsystem engine on `main` |
| --- | --- | --- |
| **Architecture & coupling** | `85,229` lines across `128` files (`86` in one circular import loop), two conflicting runners, RL scoring mixed into physics, `6` diverged clones | `25,330` lines across `2` planes and `6` strictly one-way subsystems (`B1` offline, `B2` to `B6` online), passive `schemas/` hub, RL scoring externalized, `5,303` passing tests |
| **Dense 6-layer scale (`L6-151`, 77,253 shapes)** | Blocked at `16 MiB` / `17.39 GiB` double-parse RAM spike; HV slot check OOM-killed on `~264 billion` ray pairs | `B6` child-streamed `256 MiB` `BoardIR` (`3.43 GiB` pre-flight peak, `-79%`); `B3` streamed 2.5D slot Dijkstra solved all `7` HV barriers and `33` slots under `3.81 GiB` |
| **Geometry & safety integrity (`B2`, `B3`)** | Per-solver polygon rounding erased `12 um` shorts; pre-union drilling cut `1,180` rings; via deletion faked `19x` DC gain; HV regex missed `53%` of `L2-21` faults | Single `Clipper2` integer-nm union-before-drill compiler + `1 nm` topology witness (`23/23` mutations caught) + `ExactFabView` gate + explicit voltage domains (`23` `L2-21` faults caught offline) |
| **Upfront parts library (`B1`)** | `0%` to `17%` text-scraper accuracy, `227` wrong PDFs, `730` guessed priors, `24/24` curve-fit blowups | `2,464` sealed parts (`2,224 VERIFIED`) via `100%` visual PDF page reading (`2,345+` PDFs), `ngspice` pin-closure & `.include` SHA-256 locks, `IBISCHK7`, and `2.91e-16` modal S-parameter math |
| **Lab-hardware DC & thermal accuracy (`B4`, `B5`)** | `83%` DC mesher timeout rate; `0/20` thermal audit scenarios solid; `26.41 K/W` 16-board thermal error; `533 s` enclosed 2D solve | `5.79%` median DC error across `74` Kelvin lab rows (`7.40%` calibrated); `11.61 K/W` 16-board lab thermal error; `0.98 s` exact 2x2 Schur enclosed 2D solve (`544x` faster); `8.5 ms` `B5` decap Schur sweeps |
| **3D EM & conjugate airflow (`Palace`, `openEMS`, `Elmer`)** | `0.15 mm` port overhang lied by `9.69e6x` at `exit code 0`; `0.769` `stub_short` `S11` error | Clipped ports + `< 1%` refinement gates; `stub_short` `S11` error `0.168`; `ti_ifa` antenna within `0.6%` (`2.168 GHz`); `hwu-ring` within `5.42%` to `6.01%` of lab VNA; `0.00000000` cold-replay drift across 3D EM and 3D conjugate airflow |
| **30 real multi-layer flagship boards** | `14` container crashes/OOMs/timeouts and `0/30` honest DC + thermal completions | `0` crashes, `0` OOMs, `0` timeouts, `0` orphaned containers across `15/15` crash reruns and `7/7` multiphysics smoke runs, preserving `B4` heat maps with non-fabricating `B5`/`B6` thermal holds |
