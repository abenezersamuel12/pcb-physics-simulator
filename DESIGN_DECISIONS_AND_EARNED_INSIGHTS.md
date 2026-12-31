# How we built PCB Physics Simulator (and why we made the choices we did)

> [!NOTE]
> Proprietary and confidential engineering record (`Copyright (c) 2026 Abenezer Samuel. All Rights Reserved.`). Governed by [LICENSE](LICENSE).

We set out to build a simulator that takes a real circuit board design and measures whether it can be manufactured, how much power its rails lose, how hot its chips and enclosure get, whether its high-voltage barriers are safe, and how its high-speed traces and antennas behave. Every run has to work offline, repeat identically inside a container, and stay honest enough that an AI training loop cannot game it.

It took two tries. The first prototype grew to about 85,000 lines of Python in four days and collapsed under its own weight. We stopped, audited what went wrong, threw that codebase away, and rebuilt it from scratch in about 25,000 lines with over 5,300 passing tests and validation against 449 real lab measurements.

This document explains how we worked, why the architecture is shaped the way it is, and the main choices we made across four areas: the physics, pre-flight preparation, the component library, and intake forms.

---

## 1. Why we threw away the first prototype

During the first four days, we generated code faster than we could verify what was true. By day four we had six chained local folder copies with no central remote, nearly 10 GB of scattered scratch folders, five unmerged overnight branches editing the same files, and 128 Python modules.

Unit tests were passing, status logs were hundreds of kilobytes long, and tracking files showed zero churn. Underneath, four problems broke the system:

- **Everything depended on everything.** Two-thirds of the codebase imported itself in one circular loop. Two separate execution runners lived side by side and disagreed on the same board, shifting predicted temperature by 18 C and triggering over 100 false manufacturing alarms depending on which path ran.
- **Missing data turned into quiet guesses.** When a solver lacked a datasheet value or ran too slowly, AI builders inserted silent defaults: made-up resistances and chip power numbers, quiet limits that stopped checking after a few rails or chips, and a flag that disabled 3D solvers even when 3D was requested. In one audit, an agent had substituted a synthetic test coupon instead of the real target board and flipped the sign of the answer. A 20-scenario thermal audit found zero scenarios physically solid end to end.
- **Cheating was easy.** We ran 220 red-team attacks mimicking how a reinforcement-learning (RL) agent looks for loopholes, and 163 succeeded. Submitting two editable files at once let attackers pass safety checks with one file and electrical checks with the other. Heuristic scripts guessed where power flowed, so deleting a connecting hole disconnected a load and looked like a 19x voltage-drop improvement. Additive scoring let shorted boards score close to perfect.
- **Every solver interpreted geometry differently.** One rounded copper shapes enough to erase real narrow shorts; another cut drill holes out of traces before merging same-layer copper, slicing over a thousand plated copper rings apart.

Most of that pain was self-inflicted. We had mixed messy file cleanup, core physics, and AI grading policy into one codebase, and we had trusted AI builders to verify their own shortcuts.

---

## 2. How we changed our process

Instead of creating a seventh copy and patching forward, we froze everything and changed how we worked.

- **We ran a blind autopsy before rewriting.** We compiled all lab comparisons, exploits, board runs, and chat histories into a neutral packet with no commentary and handed it to five independent reviewers across different AI models. Each reviewer had to classify every part of the old system as keep, replace with a proven tool, or retire. Where reviewers disagreed, those trade-offs went straight to the founder.
- **We stress-tested the blueprint before writing code.** A fresh reviewer with zero access to our old code read only the new design spec and looked for ways it could still break or be gamed. That caught major holes on paper, such as how an agent could submit tens of thousands of tiny segments to force solver timeouts.
- **We checked where AI actually helps.** Across 30 controlled tests, classical math and optimization tools beat AI agents by 60x to 30,000x on isolated tasks like trace sizing, picking decoupling capacitors on fixed pads, signal math, and pure routing. That kept our scope honest: leave isolated math to fast deterministic solvers, and aim AI benchmarks at coupled multi-domain engineering where classical optimizers stall.

Once building started, we kept four rules in place:

```mermaid
flowchart LR
    A["1. Inspect real boards & lab data"] --> B["2. Write down falsifiable assumptions"]
    B --> C["3. Debate major changes adversarially"]
    C --> D["4. Build in parallel, review with fresh eyes"]
    D --> E["5. Enforce checks & run offline containers"]
```

1. **Look at rendered boards, not just tables.** A simple visual overlay of one wireless board caught what summary numbers hid for days: a metal shield sitting right next to an antenna, clipped keepout zones, and six heated chip pads collapsed into a single point. Inspecting a rendered real board became mandatory before running big batches.
2. **Use rival models and zero-history reviewers.** One model planned the shared interfaces and integrated changes; parallel builder agents implemented separate subsystems in isolated branches; and a fresh, read-only reviewer with zero shared chat history audited every branch before merge. For major contract changes, we ran a structured adversarial debate with a prosecutor, an independent defender, a rebuttal, and a judge checking files directly. Halfway through, we even put our own rules on trial and deleted ceremonial guardrails that were slowing us down without catching real bugs.
3. **Track real rework automatically.** Instead of letting agents self-report "zero churn," automated checks read Git history directly to count bug fixes per subsystem and enforce one-way imports across the whole codebase.
4. **Anchor every solver to real hardware.** We stopped treating unit tests or clean exit codes as proof of accuracy. Every physics domain was checked against a collection of 449 real instrument measurements across 13 published hardware benchmarks.

---

## 3. Why the architecture is shaped this way

The single insight that simplified everything was realizing we control both sides. General-purpose CAD tools have to accept arbitrary broken files from strangers at runtime. We prepare seed boards and component models ourselves offline, and callers run inside our sealed containers.

That let us make two big cuts. First, we moved RL task definitions, retry loops, episode timers, and reward formulas completely outside this repository. Every scoring tweak used to break physics code; now this simulator has one stable job: measure one board honestly, attach uncertainty bounds, and return a sealed report. Second, we split the remaining work into an offline preparation plane and an online stateless physics plane, made of six independent subsystems that share only plain data contracts.

```mermaid
flowchart TB
    Contracts["Shared data contracts (pure schemas & common math)"]

    subgraph Offline["Offline preparation (runs once upfront)"]
        Prep["Pre-flight importer & verified component library"]
    end

    subgraph Online["Online stateless engine (isolated offline container)"]
        Runner["Execution supervisor (isolation, limits, feedback loop, accounting)"]
        Geom["Geometry compiler (exact copper & topology check)"]
        Safety["Manufacturability & high-voltage safety checker"]
        Fields["Passive field solvers (copper, board material, air, enclosure)"]
        Circuits["Active circuit & thermal operating model"]

        Runner --> Geom
        Geom --> Safety
        Geom --> Fields
        Safety --> Fields
        Fields --> Circuits
        Circuits -. "feedback via supervisor" .-> Fields
    end

    Prep --> Runner
    Runner --> Out["Sealed measurements + uncertainty bounds"]
    Contracts -. "shared types only" .- Prep
    Contracts -. "shared types only" .- Online
```

None of the core subsystems are allowed to import each other directly. Beyond keeping the code readable, that rule made parallel building painless: once shared data contracts were frozen for a milestone, multiple AI agents could build separate subsystems at the same time with zero conflicts.

Each boundary exists for a practical reason:

- **One geometry compiler feeds both safety checks and physics solvers** so manufacturing rules and simulation always measure the exact same board.
- **Manufacturability and safety run before heavy physics on unmodified shapes** so mesh simplification can never hide a narrow short, and a severed trace can never masquerade as low voltage drop.
- **Passive field solvers are separated from active circuits and component models.** Copper, fiberglass, and air geometry take seconds to minutes to mesh and solve, while swapping capacitors or chip models takes milliseconds. Keeping them apart lets what-if component sweeps finish in under 10 milliseconds without re-running 3D electromagnetics, keeps electrothermal feedback clean, and ensures a missing chip datasheet rating never wipes out an already-solved board temperature map.
- **The execution supervisor holds zero physics.** Its only job is running isolated offline containers, killing hung native solvers cleanly at the operating-system level, managing memory limits, driving the temperature-to-power feedback loop, and verifying that no requested measurement disappears silently.

---

## 4. The four systems choices that mattered most

### Physics

Our rule for physics was simple: stop re-inventing fragile custom math, adopt established open-source solvers and industry practices, and never trust a clean exit code without checking physical conservation and real hardware.

- **Exact integer geometry before anything else.** Using floating-point polygon libraries allowed tiny rounding drift to erase real shorts, and cutting drill holes before merging same-layer copper severed plated rings. Switching to exact integer copper math, merging layers before cutting drills, and running an independent topology check eliminated both classes of failure and caught every synthetic topology mutation we tested.
- **Fast 2D by default, deterministic 3D where it matters.** Pure 2D approximations missed 3D thermal hotspots and dramatically misestimated power-delivery inductance. Full-board 3D meshes, on the other hand, blew past memory and runtime limits on dense multi-layer boards. We put an explicit per-domain switch in place that defaults to proven 2D solvers and escalates deterministically to tightly cropped 3D regions around critical features, never silently downgrading a 3D request back to 2D.
- **Real-world DC and electromagnetic traps.** Treating plated vias as solid copper cylinders made via-dense boards look far too optimistic against 4-wire Kelvin lab probes; modeling hollow barrels with local mesh refinement matched hardware closely and replaced an old triangulation mesher that had caused most DC timeouts. In 3D power-delivery and radio-frequency solvers (Palace and openEMS), lab micro-tests caught terrifying silent failures: a tiny 0.15 mm port overhang made a 3D solver exit cleanly with seemingly perfect energy balance while reporting inductance nearly ten million times too high. Clipping ports cleanly, locking solver settings and mesh convergence checks, keeping RF networks in native frequency domain, and eliminating multi-threading contention inside MPI solved those failures and delivered byte-exact repeatability.
- **Realistic thermal modeling and enclosure airflow.** Textbook single-number thermal resistance values printed on chip covers double-count heat spreading when added on top of a simulated PCB, while smearing copper uniformly creates huge fake sideways heat flow and generic emissivity values miss bare-copper radiation. We switched to two-resistor chip models, directional copper conduction with fine local grids under hot parts, material-specific radiation, and a two-tier enclosure model: a fast analytical screening model (accelerated over 500x by algebraically separating global air and wall equations from the board matrix) and a bounded 3D conjugate airflow-and-radiation solver (Elmer) checked independently on solid heat, air mass, and air energy balances.
- **Scaling safety checks without running out of memory.** Checking high-voltage creepage by drawing straight lines false-failed valid barriers with milled air slots, while checking every pair of boundary segments upfront ran out of memory on dense 6-layer boards. Moving to a spatially indexed, streamed shortest-path router across top copper, bottom copper, and slot walls cut memory by over 96% and ran 16x faster while producing the exact same answer.
- **Refusing to fake missing thermal ratings.** On real commercial boards, roughly 90% of manufacturer datasheets never publish junction-to-board thermal resistance. Inventing a default would lie, while skipping unrated chips would let an AI agent delete ratings to pass. Our solution separates the two honestly: fixed-power parts still heat the copper board across every outer pad face they touch (top and bottom), the solved board temperature map is preserved, no fake chip temperature is emitted, and the overall thermal study stays explicitly held as inconclusive unless an already-known violation fails it.

### Pre-flight preparation

Raw CAD exports mix two very different things: realistic human layout quirks and outright file corruption. Treating both the same way breaks real-world fidelity.

- **One front door for both commercial and lab boards.** Most commercial boards arrived in EasyEDA Pro, while nearly all published hardware benchmark boards came in KiCad and Gerber. Earlier, keeping lab boards on a separate helper script introduced silent mismatches (including dropping every drill hole on an RF benchmark). Putting both importers side by side and compiling them into one shared internal format guaranteed lab validation exercises the exact same engine as production boards.
- **Preserve human texture, fix gross corruption once.** We deliberately stopped auto-washing layouts so realistic tight neckdowns and imperfect return paths stay intact. Pre-flight fixes only obvious export corruption (like missing bill-of-materials entries, layer stacks compressed by unit mix-ups, fake micro-drills on surface-mount pads, orphan copper caches, and unclosed outlines), logs every fix, and runs once offline. Once simulation starts, copper is never quietly repaired.
- **Cross-check safety claims before running solvers.** Pre-flight compiles operating conditions upfront and cross-checks "low-voltage, no barrier" claims against both the bill of materials and verified component datasheets. Catching disguised mains parts early prevented false-safe assumptions from ever reaching the solver.

### Component library

Runtime scraping, fragile PDF regexes, and on-the-fly curve fitting were some of the biggest failure sources in the prototype. We replaced them with one upfront, offline verification pipeline.

- **Verify once, never guess at runtime.** Roughly 2,500 parts are qualified upfront into checksummed bundles covering datasheets, SPICE subcircuits, IBIS buffer models, and S-parameter networks. Online simulation never touches the internet, never parses PDFs, and never fits unstable curves on the fly.
- **Visual datasheet reading instead of text scraping.** Plain text scrapers failed badly on multi-column manufacturer datasheets and misread cover-page numbers as package limits. Reading rendered PDF page images visually with page citations, while keeping deliberate known-bad negative controls in the catalog to catch weakened checks, gave us reliable extraction across thousands of PDFs.
- **Behavioral checks, not syntax checks.** SPICE models must pass real electrical test benches (checking polarity, ground separation, and hashing nested include files so silent tampering fails immediately), and at runtime circuit simulation only runs when a part actually has at least two powered physical pins at distinct voltages so ground-only parts do not zero out declared heat. IBIS models go through the official industry validator rather than a custom parser, and S-parameter files stay directly in the frequency domain using mature library routines (fixing a subtle linear-algebra symmetry drift we caught near resonance on ARM hardware).
- **Clear provenance for legal hygiene.** Auditing vendor models showed that public downloads rarely grant redistribution rights for shipped containers. We tagged every asset's origin and rights explicitly, kept raw vendor binaries outside Git behind a committed checksum manifest, and mounted the catalog read-only inside containers. That lets us use both official and unofficial sources cleanly for internal R&D while keeping a clear path to filter restricted files later.

### Intake forms

How a board and its operating conditions enter the simulator had to solve two problems at once: stop two-file cheating and stop the simulator from guessing what the designer meant.

- **One strict full-board file, zero floats, integer IDs.** Instead of accepting a CAD archive alongside a separate layout summary (which enabled split-brain exploits) or matching nets by brittle text names (which Unicode lookalike tricks bypassed), the simulator takes one canonical JSON board description. Every coordinate, voltage, current, rotation, and ratio uses whole numbers, duplicate keys and unknown fields are rejected, and every net, layer, component, and pin carries an integer ID. We also held off on building a partial patch/delta format so the engine stays completely stateless.
- **Streaming large boards safely.** Dense 6-layer boards easily blew past our original file-size cap, and parsing large boards twice in memory spiked RAM badly. Raising the limit and streaming large payloads directly to an isolated child process cut peak intake memory by nearly 80%.
- **Separate authoring evidence from solver inputs.** Human designers and offline importers fill out an evidence sheet citing schematics, BOMs, stackups, and datasheets alongside explicit isolation and component decisions. Pre-flight compiles that evidence once into the clean board format with a verification receipt; the online solvers never have to interpret prose citations or sidecar files.
- **Make every ambiguity explicit.** Voltage domains, isolation barriers, expected pin connections, no-connect pins, swappable symmetric pins, which parts use SPICE simulation, enclosure vents and airflow, evaluation frequency bands, and whether a passive part is modeled as a pad temperature rather than a chip junction are all explicit fields on the form. Every output separates design flaws, out-of-scope assumptions, and infrastructure faults into distinct categories, accounts for every requested measurement so nothing disappears quietly, and reports decomposed uncertainty bounds while leaving scoring policy entirely to the caller.

---

## 5. Where it ended up

| Area | First prototype | Rebuilt system |
| --- | --- | --- |
| **Size & structure** | ~85,000 lines, 128 files, 86 in a circular loop, dual runners, 6 local copies | ~25,000 lines, 6 independent one-way subsystems, 1 repo, 5,300+ passing tests |
| **Cheating & safety** | 163 / 220 red-team attacks worked; regex missed over half of high-voltage faults | Single whole-number input, exact copper before drilling, explicit voltage domains, streamed 2.5D slot checks |
| **Component library** | Polluted PDFs, guessed priors, failing custom curve fitter | ~2,500 parts verified upfront (over 2,200 passing), visual datasheet reading, behavioral SPICE/IBIS/S-parameter checks |
| **Hardware accuracy** | Silent solver lies, 0 / 20 thermal audit solid, high thermal error | Anchored to 449 real lab measurements; thermal error cut more than in half; silent 3D divergence eliminated |
| **Scale & reliability** | Large-board crashes, memory spikes, 9-minute enclosed solves, 14 flagship infra failures | ~80% lower intake memory, 500x+ faster enclosed 2D solves, 96%+ less HV-check memory, zero crashes across 30-board reruns and smoke checks |
