# Design decisions and earned insights in PCB Physics Simulator

> [!NOTE]
> Proprietary and confidential engineering architecture record (`Copyright (c) 2026 Abenezer Samuel. All Rights Reserved.`). Governed by [LICENSE](LICENSE).

Every major boundary in this simulator exists because an earlier version failed on a real circuit board, a lab instrument benchmark, or an adversarial red-team attack.

Before starting this clean-room repository on December 29, 2026, we ran a forensic audit across four days of first-generation prototype work (`85,229` lines of Python across `128` modules, `6` local clones, `449` lab-hardware benchmark rows, `220` red-team exploit attempts, and `152` commercial CAD archives). We then iterated through four formal milestones (`ADR-001` through `ADR-011`), an 18-item Constraint-Flip Meta-Audit (`CF-01` through `CF-18`), and live `--network none` container campaigns on `30` multi-layer flagship boards up to `77,253` copper primitives (`L6-151`).

This document records what broke in earlier designs, what data settled each argument, and the exact technical rules that survived into the final architecture.

---

## 1. What broke in the first-generation prototype (and why we reset)

By December 29, the prototype (`pcb_sim/`) had grown to `85,229` lines across `128` Python files. Size was not the core problem; coupling and silent dishonesty were.

1. `86` of the `128` modules formed a single top-level circular import strongly connected component (`107` modules when including function-local imports). Two separate execution engines (`v1_runner.py` at `4,759` lines and `pipeline/engine.py` at `2,321` lines) coexisted in the same tree and gave different physical answers on the same board. Bypassing the outer wrapper on `L3-58` shifted predicted temperature by `+18 C` and triggered `118` false DFM alarms, while leaving `component_registry` silently inert (`W-11`).
2. Online simulation tried to repair messy wild CAD files at runtime (`importer.py` at `4,254` lines), while agents submitted two separate editable representations of a board at once (`.epcb2` plus `layout.json`). Red-teamers exploited mismatches between those two files repeatedly (`EX-014`, `EX-4401`) and bypassed string-based net checks using Greek homoglyphs like `'GΝD'`.
3. Silent fallback constants (`0.045 Ohm`, `0.25 W`, `10 K/W`, `398.15 K`, `except: pass`) and quiet caps (`max_rails=3`, `max_routes=3`, `max_ic_thermal=5`) masked broken physics under `status="ok"`. In the Watchdog 20-scenario thermal audit (`W-01` through `W-45`), `0/20` scenarios were physically solid from end to end. In `T-SOL-04`, `19` required metrics disappeared while the runner reported success.
4. Across `220` structured red-team attacks, `163` succeeded (`36` in the verifier, `37` at the contract gate, and `90` inside simulator blind spots). Deleting a via on `EX-10601` fooled heuristic `prober.py` into reporting a `19.1x` DC improvement. Additive scoring over fatal faults let broken boards score `0.89` to `0.99`.
5. Governance tracking lied to us. Every decision entry (`D-01` through `D-12`) carried a hand-edited `current_patch_churn: 0` field in YAML even after modules had absorbed `10` to `30` emergency bug-fix commits.

Roughly `40%` of that pain was self-inflicted: we had mixed wild-CAD cleanup, physical measurement, and RL reward policy into one mutable runtime.

```mermaid
flowchart LR
    subgraph Offline["Offline authoring (B1 only)"]
        CAD["EasyEDA Pro / KiCad / Gerber X2"] --> B1["B1 Pre-flight & verified parts"]
        Contract["operating_contract.v1"] --> B1
        Catalog["2,464-part visual & behavioral catalog"] --> B1
    end
    subgraph Online["Stateless --network none container runtime (B2 to B6)"]
        B1 -- "Canonical BoardIR + PartBundle" --> B6["B6 Supervisor"]
        B6 --> B2["B2 Clipper2 + 1 nm H1 topology"]
        B2 --> B3["B3 Buildability & 2.5D HV insulation"]
        B2 --> B4["B4 2D/3D EM & enclosure thermal"]
        B3 --> B4
        B4 <--> B5["B5 Picard electrothermal & ngspice"]
        B3 --> B6
        B4 --> B6
        B5 --> B6
    end
    B6 -- "Sealed FactsBundle + ErrorDecomposition" --> Ext["External scorer / RL harness"]
```

---

## 2. Scope, wire representation, and CAD ingestion (`ADR-001` to `ADR-003`)

### Controlling both sides of the boundary (`ADR-001`, `H-07`)

A general-purpose commercial EDA tool has to accept arbitrary broken third-party files at runtime and guess what the designer meant. An RL verifier factory does not. We curate the seed boards and component library offline, and agents run inside our container environment.

That observation let us draw a hard line in `ADR-001`:
- Inside this repository: offline board preparation and upfront component verification (`B1`), plus stateless single-board physical measurement (`B2` through `B6`) returning an immutable `FactsBundle` with error bars and layer renders.
- Outside this repository: RL task prompts, episode budgets, retry loops, classical-baseline screening, licensing filters, and reward shaping formulas.

Two empirical surface-area labs (`30` controlled tests) also taught us what *not* to ask an AI agent to do. Classical solvers (`SciPy`, `CP-SAT`, Schur complements) beat LLM agents by `60x` to `30,435x` on isolated trace sizing, fixed-site decoupling capacitor selection (`8.5 ms` via Schur complement), VNA signal processing, and pure 2D-to-3D routing (`0/15` LLM wins). Where classical solvers genuinely struggle, and tool-equipped agents earn their keep, is coupled multi-domain layout and ECO co-design, prose-datasheet-to-SPICE behavioral synthesis, end-of-life part substitution, and exact topology debugging. Keeping task definitions outside the physics engine lets task authors target those genuinely hard regimes without editing solver code.

### One canonical integer-nanometre `BoardIR` and 256 MiB child streaming (`ADR-002`, `ADR-010 Q-4`, `H-04`)

To kill the `.epcb2` versus `layout.json` split-brain exploits permanently, `ADR-002` banned dual-file submissions, banned floating-point numbers on the wire, and postponed incremental patch verbs (`apply_delta`). Every board enters `B2` as one canonical UTF-8 JSON `BoardIR` using sorted keys, integer nanometres, integer millikelvins, and integer net/component/pin IDs.

Real 6-layer boards forced two refinements to that contract:
- `L6-151` (`77,253` copper primitives) serialized to `23.81 MB`, breaking our initial `16 MiB` limit. `ADR-010 Q-4` raised `MAX_BOARD_IR_BYTES` to `256 MiB`.
- Decoding a `24 MB` JSON board in the parent supervisor and again in the worker ballooned host RAM to `17.39 GiB` on `L6-151`. In Milestone 3 (`CF-09`) and Milestone 4 Wave 1, we kept in-parent fast-rejection only for payloads `<= 2 MiB`. Payloads `> 2 MiB` stream as base64 in `64 KiB` chunks into an exclusively created `0o600` temporary file inside the workspace, and only the isolated child decodes `BoardIR` (even on error paths). Combined with streaming primitive lowering, `L6-151` pre-flight memory fell `79%` to `3.69 GiB` on host and `3.43 GiB` cgroup peak in Docker.

### Preserving human layout texture while fixing data corruption (`ADR-003`, `ADR-011`, `H-01`)

When we looked at why `167` commercial boards were in EasyEDA Pro while `42` public lab-hardware benchmark boards (`atx/padne`, `KiTherm`, `ZiadHatab`, `gerber2ems`) were in KiCad and Gerber, we found that maintaining separate evaluation side-adapters had silently dropped `99/99` drill holes on `gerber2ems`. `ADR-003` required two thin offline importers (`easyeda_importer.py` and `kicad_gerber_importer.py`) that both compile into the exact same `BoardIR` schema.

We also stopped "washing" CAD layouts automatically. Aggressive auto-cleanup erases realistic human layout quirks (tight neckdowns, asymmetric ground return paths, imperfect via stitching) that real boards exhibit. At the same time, raw exports contain genuine data corruption: missing BOM tables, `39x` millimetre-as-mil compressed stackups (`S154`), stale CRDT caches, and fake `1` to `3 um` dummy drill dots attached to surface-mount pads. `H-01` fixes out-of-magnitude corruption offline in `B1` and forbids `B2` through `B6` from ever silently repairing copper at runtime.

In Milestone 4 (`ADR-011` Wave 2C), we extended `B1` with `operating_contract.v1` sidecars so multi-rail currents, enclosures, voltage barriers, and Gerber X2 RF ports compile losslessly into canonical `BoardIR` offline, with zero hardcoded net names and zero sidecar parsing in `B2` through `B6`.

---

## 3. Exact copper geometry, topology witnesses, and 2.5D high-voltage insulation (`B2`, `B3`)

### Union before drilling and the `1 nm` `H_1` topology witness (`H-05`)

Early geometry lowering used floating-point Shapely booleans, simplified polygons by `20 um`, and subtracted drill holes per primitive before unioning copper on a layer. Three bad things happened:
1. Per-primitive drill subtraction severed `1,180` plated annular rings on `MB4`. Unioning all same-layer copper *before* cutting drill bores recovered `1,180/1,180` rings and jumped blind signal-integrity pass rates from `21.2%` to `98.3%`.
2. `20 um` polygon simplification erased real `12 um` copper bridge shorts (`BP-6A`), and legacy `geom_norm.py` hid the mistake by clamping `shorts_delta = max(0, ...)`.
3. Heuristic connectivity probing (`prober.probe_board`) caught `0/23` synthetic topology-destroying mutations in our benchmark while permitting the `EX-10601` via-deletion cheat.

The final `B2` compiler (`H-05`) runs exact 64-bit integer-nanometre `Clipper2` booleans, checks cross-net plated-through-hole shorts on closed solid discs (`distance == 0`) *before* drill subtraction, expands curved `BoardOutline.analytic_arcs` identically across manufacturing and physics (`ADR-010 Q-2`), and verifies every compiled board with an independent `1 nm` 2.5D CW-complex `H_1` homology witness that caught `23/23` destructive mutations (`0/5` false positives).

### Explicit voltage barriers and solving the 264-billion-pair `L6-151` ray OOM (`H-08`, `ADR-010 Q-1`, `Wave 5B`)

Legacy high-voltage safety checks used a regular expression (`_MAINS_NET_RE`) looking for net names like `'L'` or `'N'`. On real power electronics (`L2-21`), it achieved `30%` recall and missed `53%` of actual high-voltage clearance violations (`EX-5801`). Meanwhile, Euclidean straight-line checks false-failed valid slotted barriers (`BP-5A`: `3.200 mm` Euclidean failure where the real IEC 60664-1 / 62368-1 surface path around a milled slot was `6.4626 mm`).

We replaced both in `H-08` and `ADR-010 Q-1`:
- Voltage domains and galvanic barriers must be declared explicitly (`BARRIER_RATED` versus `SELV_NO_BARRIER`; any `"UNRATED"` domain reaching `B3` raises `AssumptionViolation(H-08)`). Offline `B1` also runs a two-layer false-SELV safety gate against board components and withstand ratings, catching `23` disguised HV violations on `L2-21` before simulation even starts.
- `insulation_25d.py` builds a 2.5D surface-and-wall graph over top copper, bottom copper, exposed milled-slot walls (crediting grooves only where `maximum_inscribed_circle` meets the pollution-degree floor), board edges, solid distance-through-insulation (`DTI`), and IEC floating-metal bridging, returning signed nanometre margins for smooth RL gradient.

Running all `30` sealed flagships inside `--network none` Colima `:m4` containers in Wave 5 exposed a major scaling cliff: `8` of the `9` `BARRIER_RATED` flagships OOM-killed their `16 GiB` containers inside `insulation_25d.py:182-194`. Dense boards with milled slots (`L6-151` has `33` slots and `7` HV barriers across `719,485` contact segments) caused `np.triu_indices` and `sh.shortest_line` to materialize up to `~264 billion` unordered segment pairs in memory.

In Wave 5B (`2f30269`), we replaced dense pair materialization with `STRtree`-indexed obstacle queries and `_BATCH = 4096` streamed implicit Dijkstra/A\* shortest-path routing with triangle-inequality reverse-potential pruning. On `L3-51`, `InsulationFact` stayed byte-for-byte identical (`SHA-256: 4f9298a8f61a66d832035223b1410aaf309b27f671818f7082b0c9a29e33385f`) while runtime dropped `16.6x` (`8.76 s` to `0.53 s`) and peak RSS fell `96.2%` (`2,832 MiB` to `108 MiB`), matching `200/200` differential fuzz trials with zero drift. On `L6-151`, all `7` HV barriers and `33` slots solved inside `3,810.1 MiB` peak container RAM (`0` OOMs across `15/15` flagship reruns).

---

## 4. Upfront verified parts moat, modal `S -> Y` math, and SPICE excitation (`B1`, `B5`)

### Why upfront visual and behavioral verification beat runtime parsing (`ADR-004`, `ADR-010 Q-6`, `ADR-011`, `H-02`)

Our first-generation component store had `227` wrong-category PDFs, `730` unverified family priors laundered into trusted numbers, `0%` to `17%` accuracy from `pdftotext` regexes on multi-column datasheets, a custom IBIS parser that choked on real `Submodel` and `Terminator` syntax, and a custom broadband `vector_fit.py` routine that diverged on `22` to `24` out of `24` clean Murata `.s2p` capacitor files (producing singular values up to `1.08e13`). Worse, `0` of `35` audited OEM IBIS and Touchstone files granted redistribution rights for customer-shipped containers, even though just `24` Murata `.sNp` files covered `37.4%` of passive placements across our corpus.

`ADR-004`, `ADR-010 Q-6`, and `ADR-011` consolidated component handling into one offline pipeline under `pcb-data/parts_library/` (`2,464` sealed `PartBundle` records: `2,224 VERIFIED`, `154 FAILED`, `86 INCONCLUSIVE`, SHA-256 manifest `3abee571...` committed to Git while the `1.95 GB` binary corpus stays `.gitignore`d and provenance-tagged):
- Datasheets are extracted `100%` offline via `Method B2` page-image visual reading (`2,345+` OEM PDFs, zero `pdftotext`), requiring `document_kind == "datasheet"`, page-cited SHA-256 hashes, variant-scoped ratings, and preserved negative controls (`TL431BQDBZTG4` and `1N4148W_clean` must fail).
- IBIS buffers (`814` endpoints) are checked by the official IBIS Open Forum `IBISCHK7 V7.2.1` binary and compiled against `Vcc - Vpin` load-line fixtures (`6x` lower endpoint error than raw table min/max, including `Terminator` sub-models on `ADS1115` and `ADS1256`).
- SPICE subcircuits (`ngspice 44.2`) must pass behavioral pin-binding closure (`60/60` matchable parts), `SubcktPinBinding.reference_kind` ground separation, `SpiceModelSpec.transitive_closure_sha256` over every nested `.include` file (tampering with a second-level `.include` inside `/parts_data` triggers immediate `IV-REPLAY-DRIFT` / `H-02` rejection), and differential vs. common-mode polarity checks (`Murata DLW21SN900SQ2L` verified at `59.83x` CM/DM ratio, `Z_cm @ 100 MHz = 96.249 Ohm`).
- Frequency-domain Touchstone `.s2p/.s4p` networks stay in native `scikit-rf 2.3.0` frequency domain (`vector_fit.py` deleted permanently).

### Fixing ARM64 OpenBLAS symmetry drift in `bilinear_s_to_y` (`Milestone 3 Wave 2.7`)

During live ARM64 container PDN runs in Milestone 3, Murata `GRM21BR61A106KE19.s2p` failed reciprocity checks near series resonance where $\text{cond}(I + S) = 2.65 \times 10^4$: standard `np.linalg.solve` in ARM64 OpenBLAS introduced small asymmetric floating-point drift across symmetric ports.

In commit `7312189` (`src/common_primitives/bilinear.py`), we replaced naive matrix inversion in $Y = G_{\text{ref}}^{1/2}(I - S)(I + S)^{-1}G_{\text{ref}}^{1/2}$ with an adaptive port/Hadamard modal transform, 106-bit double-double residual verification, and phase-aligned SVD rank-lifting. Maximum reciprocity/conversion error in live Docker PDN dropped to `2.91e-16`, passing `315/315` vendor `.s2p` files and `1,000` complex fuzz trials against 100-digit `Decimal` reference arithmetic.

### Requiring `>= 2` distinct physical package potentials before running SPICE (`Wave 5C`, `H-02`)

When we ran all `30` real flagship contracts in Wave 5, several boards contained passive or auxiliary components that matched a verified SPICE model in the catalog, yet on that specific board only one pin (or only `GND` plus `NC` pins, plus an internal `spice_ground_ref` node) was stimulated in the operating contract. Launching `ngspice` on an unstimulated part either failed binding or returned `0 W`, which risked overwriting declared component dissipation with zero heat.

Wave 5C (`ba706c6`) added `SchematicAndTerminalContract.spice_component_ids` (omitted when `None` so `187/187` canonical `BoardIR` digests stayed byte-identical) and tightened `H-02`: `B5` only runs SPICE when a component has `>= 2` stimulated physical non-`NC` package nets at distinct electrical potentials, never counting an internal `spice_ground_ref` as a physical stimulus. Unstimulated auxiliary candidates record `SKIPPED` (`NOT_APPLICABLE_UNSTIMULATED`) without overwriting declared watts or poisoning `overall_verdict`, while broken bindings on genuinely stimulated parts surface as `INCONCLUSIVE` (`CIRCUIT_BINDING_UNAVAILABLE`) and security/SHA-256 tamper faults still fail loud.

---

## 5. Scaling DC, 3D EM, and conjugate enclosure thermal solvers (`B4`, `B5`)

| Domain & solver | Failure mode that forced the change | Final architecture & measured receipt |
| --- | --- | --- |
| **2D/3D DC IR drop** (`Gmsh 2D` + `scikit-fem`, `H-09`) | Unbounded GEOS CDT caused `25/30` (`83%`) of DC timeouts (`100%` on 6L); solid via plugs biased `atx/padne` Kelvin sense rows by `-19%` to `-38%`; independent per-rail Joule sums missed shared return-plane heating. | Hollow plated via barrels (`barrel_only=True`), 8-to-16-sided via polygons, 2-to-5-pass local bottleneck mesh refinement (`5.79%` median error across `74` `atx/padne` Kelvin rows; `19.93% -> 7.40%` on Eurocircuits with integer `fab_process_calibration`), unconditional `0 mV` Kelvin Collapse guard, and vector superposition $\mathbf{J}_{\text{total}} = \sum_k \mathbf{J}_k$ capturing exact $2\,\mathbf{J}_1\cdot\mathbf{J}_2$ cross-terms (`ADR-010 Q-3`). |
| **3D PDN impedance** (`Palace 0.20`, `H-06`, `H-10`) | Analytical 2D `L`/`C` erred `3.8x` to `19x` vs 3D; a `0.15 mm` port overhang ($\nabla\cdot\mathbf{J}_s \neq 0$) returned `rc=0` and `5.4e-13` energy balance while diverging `9.69e6x` (`15.3 mH` instead of `1.58 nH`, `BP-1A`); OpenMP threads inside MPI thrashed `4.4x` to `5.7x` slower; full-board 6L foils exceeded `15k` OCC vertices. | Strictly clipped $\nabla\cdot\mathbf{J}_s = 0$ `M x M` multi-port foils, `nt=1` per MPI rank, `<1%` `p`-refinement gate, bounded integer-nm `roi_crop` (`1x` vs `1.5x` halo check) with anchored remote PEC closure, and 3D-mesh-only 12-gon via-bore refaceting (`L4-120 C15`: `2.274 nH` / `1.430 Ohm @ 100 MHz` in `2.41 GiB`; `L6-150 C19`: `0.677 nH` / `0.425 Ohm @ 100 MHz` in `1.70 GiB`; `C5` anti-cheat ranking `0.4701 > 0.4645 > 0.4496 Ohm`). |
| **3D RF & antennas** (`openEMS 0.0.35 + nf2ff`, `H-10`) | Hand-coded CBCPW `4*h` formula erred `+29.6%` (`route.py:449`); wall-clock polling broke cross-arch replay; unclipped edge launches gave `0.769` complex `S11` MAE on `stub_short`. | Cached 2D quasi-TEM `scikit-fem` RLGC for uniform SI (`0.09` to `0.22 dB` MAE vs `ZiadHatab` 0.1-14 GHz mTRL); 3D `openEMS` locked to `<= lambda/15` cells, grading `<1.3`, `6` to `10` PML cells (`>= 7.4` cells clearance), fixed step caps, vertical pad-to-plane launches, 1/3-2/3 edge mesh, and `[eval_freq_start_hz, eval_freq_stop_hz]` windows (`stub_short` `S11` MAE `0.769 -> 0.168`, `0.00000000` 3-run cold replay; `ti_ifa` `2.168 GHz` within `0.6%` of `kicad2ant`; `hwu-ring` `5.42%`/`6.01%` vs VNA). |
| **3D FEM & conjugate airflow** (`Gmsh 4.13` + `Elmer 9.0` + `ViewFactors`, `H-10`, `H-11@v2`) | Gmsh unnormalized curve winding drifted `0.27%`; Elmer `Normal Projector` Mortar BC failed `0/2` (`NaN` / `+118,952 A`) and bridged a `5 um` air gap; temperature-only convergence hid nonconservative convective drift in sealed cavities. | `Gmsh` locked to normalized loop winding + `RandomSeed=1` + `NumThreads=1`; conformal Elmer meshes only (zero Mortar); Tier 2 laminar conjugate `FlowSolve + HeatSolve + ViewFactors` (`<= 350k` tets, `Re <= 2,300`, `Ra <= 10^6`, `BiCGStabl + ILU1`) gated independently on solid balance `<= 1e-6`, fluid mass `<= 1e-3`, and air enthalpy `<= 1e-3` (`sealed 310.44 K > vent 309.12 K > fan 308.42 K`, `0.00000000 K` cold replay; adiabatic powered box rejected). |

### How thermal modeling evolved from `0/20` Watchdog solidity to `11.61 K/W` lab MAE and `544x` faster enclosures

Thermal physics went through the deepest evolution in the codebase (`H-11@v1` superseded by `H-11@v2` in `ADR-011`, followed by Waves 5A, 5B, and 5C):

1. **Banning `R_theta_JA` and isotropic smearing (`ADR-006`, `ADR-009`, `Wave 2A`):** Datasheet $R_{\theta JA}$ already embeds a specific JEDEC test board; adding it on top of a simulated PCB double-counted spreading resistance by `+10.6` to `+24.2 K` (`BP-3A`). Uniform `2 mm` copper smearing created `160x` to `320x` fake lateral heat spreading across narrow gaps (`W-31`), uniform `0.5` emissivity missed bare-copper radiation by `~10` percentage points on `TI AN-1520` (`0.15` bare copper versus `0.85` to `0.90` soldermask), single-pad heat injection shifted `U66` by `+15.81 C`, and open vias in `_coupled()` injected phantom power. Moving to JEDEC 2-Resistor (`R_JC` + `R_JB`) / DELPHI models, directional copper conductance with local Thermal Territories, material-specific emissivity, residual-gated Picard iteration (`<= 1e-3 K`, `CV-THERMAL-RUNAWAY` ceiling), and `B4`/`B5` `r_theta_jc_top` power-split parity cut 16-board lab hardware MAE from `26.41 K/W` down to `11.61 K/W`.
2. **Exact 2x2 Schur complement for enclosed 2D thermal (`Wave 5A`, `1436c89`):** Adding Tier 1 global enclosure `air` and `wall` nodes coupled every board surface cell to two dense rows/columns. That arrowhead sparsity pattern ruined sparse LU ordering and pushed `L1-5.sealed` to `533 s`. Eliminating the two global enclosure nodes via an exact 2x2 block Schur complement over the sparse board solve cut `L1-5.sealed` from `533 s` to `0.98 s` (`544x` speedup) with `1.3e-16` agreement against direct LU, while smoothed-aggregation multigrid CG (`MG-CG`) and exact non-cylindrical `slot_pth` plated-slot conduction brought `L4-121` from a `650 s` timeout to `3.71 s` (`0.0000%` drift across all `48` hardware benchmark runs).
3. **GEOS 3.13.1 mixed-dimensional crash and via-rim grid explosion (`Wave 5B`, `3ec2fca`):** Live flagship runs exposed three subtle geometry/grid traps in `thermal_2d.py`: `GeometryCollection.boundary` crashed on disconnected lands (`L3-73`, `L6-150`); `L6-150`'s dense via field generated `6.62M` finite-volume grid lines (coalescing sub-pitch cylindrical via-rim lines above `4M` cells cut it to `2.79M` cells with `0%` `AN50019` hardware drift); and `L4-116` / `L5-131` timed out at `1,200 s` overlapping Joule bins across the full board. Clipping Joule overlays to a `1 um` local halo cut `L4-116` and `L5-131` bin assembly from `1.91 s`/`1.31 s` to `0.086 s`/`0.032 s` (`< 2.2e-15` weight diff), which in turn exposed a symmetric GEOS 3.13.1 (`Shapely 2.1.1`) bug: `sh.intersection(A, B)` throws `AssertionFailedException: Unable to determine overlay result geometry dimension` whenever *either* operand is a mixed-dimensional `GeometryCollection` and the *other* is empty (`L2-44` hit empty cell vs. mixed copper; non-rectangular boards hit mixed outline cell vs. `GEOMETRYCOLLECTION EMPTY`). Guarding both sides symmetrically closed all `B4` crashes across the corpus.
4. **Why `90.1%` missing OEM `R_theta_JB` forced non-fabricating holds and multi-face pad heating (`Wave 5C`, `ba706c6`):** Even after `0` infra crashes in Wave 5B, `0/30` flagships had achieved end-to-end `dc` + `thermal` verification because `163` of `168` active flagship components lacked verified `R_theta_JB` (only `9.9%` of real OEM datasheets publish $R_{\theta JB}$), `L5-134 U1` distributed pads across both `F.Cu` (`13` pads) and `B.Cu` (`12` pads), and `B6` wiped `bundle.field_model` to `None` (`SCHEMA_INVALID`) whenever `B5` raised an error.
   - We could not invent a fallback $R_{\theta JB}$ (violates zero-fabrication honesty), and we could not drop unrated parts from the thermal verdict (an RL agent could strip thermal metadata to turn a failing study into `VERIFIED`).
   - Final Wave 5C rule (`H-11@v2`): fixed-power (`beta == 0`) parts without exposed-pad or active package-top escape still inject their full declared watts into the board across *all* outer copper faces (`F.Cu` and `B.Cu`) weighted by post-drill solid contact area, preserving the physical board temperature field (`FieldModel` is checkpointed before `B5`). For parts missing verified $R_{\theta JB}$ in default `junction_2r` mode, `B5` emits no fabricated `T_j`, records the refdes in `PhysicsMetrics.unverified_thermal_refdes`, marks `thermal:<ref>:tj` `INCONCLUSIVE` (`MISSING_THERMAL_EVIDENCE`), and `B6` holds the parent `thermal:<study_id>` `INCONCLUSIVE` whenever `unverified_thermal_refdes` is non-empty (unless an already-computed board or rated-device violation fails it). Explicitly cited fixed-power passives can opt into `thermal_model_kind = "pad_surface_only"` (`thermal:<ref>:pad_temp`), checking pad copper against the board ceiling without claiming a junction model.

---

## 6. Hermetic execution, uncertainty separation, and build governance (`B6`, `D-00`)

### OS kill switches over warm `--network none` workers (`ADR-007`, `ADR-011`, `H-12`)

`25` native C and Fortran solver hangs (`GEOS`, `ElmerSolver`, `openEMS`) proved that Python-level `asyncio` or signal timeouts cannot stop stuck native extensions without corrupting in-process state. At the same time, cold-starting a full multiphysics container per small 2D evaluation adds seconds of overhead.

`B6` (`H-12`) runs persistent warm `--network none` Docker workers communicating over length-bounded JSONL pipes (`0.254 ms` median IPC latency, `16 GiB` default cgroup memory limit on `:m4`), wrapped by external OS process-group kills (`os.killpg`), container cgroup teardown, `BaseException` cleanup, and read-only `/parts_data/manifest.json` bind-mounting whose SHA-256 is sealed into `config_sha256` so stale workers automatically rotate whenever the catalog changes.

### Disjoint failure namespaces, complete accounting, and externalized uncertainty gating (`H-03`, `H-07`)

The pre-code Obstacle-Abduction Audit exposed how easily error codes blur together when an RL agent submits a pathological board (for example, `50,000` micro-segments designed to trigger a mesher timeout). We split all failures into three disjoint types:
- `CandidateViolation (CV-*)`: flaws or complexity-cap breaches in the submitted board (`CV-SHORT`, `CV-OPEN`, `CV-ISOLATION`, `CV-COMPLEXITY`, `CV-THERMAL-RUNAWAY`), attributable to the design under test.
- `AssumptionViolation (H-*)`: inputs or solver states outside the simulator's modeled physical regime (such as an `"UNRATED"` voltage domain, a `0 mV` Kelvin collapse, or an unverified part bundle).
- `InfraViolation (IV-*)`: container daemon faults, deadlines (`IV-TIMEOUT`), or SHA-256 tamper/drift (`IV-REPLAY-DRIFT`, `IV-ACCOUNTING`).

Every sealed `FactsBundle` enforces exact set conservation across expected observables:

$$\text{Expected} = \text{Verified} \cup \text{Failed} \cup \text{Held} \cup \text{Excluded}$$

No required rail, study, port, or component can vanish silently. Every numeric measurement carries an explicit `ErrorDecomposition` ($e_{\text{numerical}}, e_{\text{model}}, e_{\text{dimensional}}, e_{\text{input}}, e_{\text{total}}$) plus a read-only `ErrorBarGatingHook` (`enabled_by_default = False`, `ADR-010 Q-5`), leaving smooth continuous shaping versus $2\,e_{\text{total}}$ hard gating completely up to the external scorer.

### Cross-model build governance and the Constraint-Flip Meta-Audit (`ADR-008`, `CF-01` to `CF-18`)

To prevent both the 5-way unmerged fork chaos of December 28 and single-model blind spots ("grading our own homework"), `ADR-008` established a strict build loop backed by mechanical CI checks (`scripts/ci_checks.py` and `.githooks/pre-commit`):
1. Freeze passive `schemas/` for the wave first.
2. Dispatch parallel `GPT-6.3 Astra` builders in isolated linked Git worktrees, with zero overlapping file ownership across bounded subsystems (`D-00` through `D-06`).
3. Audit every builder branch with a fresh, read-only isolated `Gemini` reviewer with zero shared conversation history before merging `--no-ff` onto `main`.

Halfway through Milestone 3, we also ran a Constraint-Flip Meta-Audit (`CF-01` through `CF-18`) asking which of our own guardrails had become ceremony or dead weight. That audit led us to delete all `12` decorative capability-token wrappers in `schemas/tokens.py` (replacing them with real AST import checks and `100%` `Protocol` signature parity across all `7` interfaces), eliminate an arbitrary `< 300 LOC` file cap in `B6` that had encouraged awkward private cross-file helpers, extract `src/common_primitives/{outline,pads,bilinear}.py` to delete duplicated geometry code between `B1`/`B3`/`B4`/`B5`, strip docs and tests out of runtime Docker layers (`m1`/`m2`) into a separate `--network=none` `ci` stage so documentation commits never invalidate certified solver image digests, and enforce a strict `WITNESS_API` AST import whitelist on `tests/intent_witnesses/` so acceptance tests only exercise public caller entry points.

---

## 7. Summary ledger of final quantitative receipts (`main`)

| Area | Baseline before these decisions | Final measured state on `main` |
| --- | --- | --- |
| **Architecture & coupling** | `85,229` LOC, `128` files, `86`-module circular import SCC, dual runners, hand-faked `0` churn | `25,330` LOC under `src/`, acyclic 6-subsystem DAG (`B1` to `B6`), `100%` Protocol parity, Git-derived `0/5` post-review churn, `5,303` passing host unit tests |
| **Large-board memory & pre-flight (`L6-151`, 77,253 prims)** | `16 MiB` hard wall / `17.39 GiB` host decode peak | `256 MiB` child-streamed `BoardIR`, `3.69 GiB` host / `3.43 GiB` Docker pre-flight peak (`-79%`), `155/155` corpus PCBs imported |
| **2.5D HV insulation (`B3`)** | Regex missed `53%` of `L2-21` HV faults; `O(N^2)` rays OOM'd `8/9` `BARRIER_RATED` flagships (`~264B` pairs) | Explicit `VoltageRegime` + offline false-SELV gate (`23` `L2-21` faults caught); streamed `STRtree` Dijkstra (`-96.2%` RSS, `16.6x` faster, byte-identical `L3-51`, `L6-151` solved in `3.81 GiB`) |
| **Verified parts library (`B1`)** | `pdftotext` `0-17%`, `227` wrong PDFs, `730` priors, `24/24` `vector_fit` failures, ARM64 `S->Y` drift | `2,464` parts (`2,224 VERIFIED`), `100%` Method B2 visual PDFs, `60/60` SPICE pin closure + transitive `.include` SHA-256, `2.91e-16` modal `S->Y` across `315` `.s2p` files |
| **DC & thermal bench accuracy (`B4`, `B5`)** | `25/30` GEOS CDT timeouts; `0/20` Watchdog thermal solid; `26.41 K/W` 16-board thermal MAE; `533 s` enclosed 2D solve | `5.79%` median DC error (`74` `atx/padne` Kelvin rows, `7.40%` calibrated); `11.61 K/W` 16-board thermal MAE; `0.98 s` 2x2 Schur enclosed 2D (`544x` faster, `1.3e-16` LU parity); `0.00000000 K` 3D Elmer conjugate cold replay |
| **3D EM real-board verification (`Palace`, `openEMS`)** | `9.69e6x` `rc=0` port-overhang divergence; `0.769` `stub_short` `S11` MAE | `stub_short` complex `S11` MAE `0.168` (`0.00000000` cold replay); `ti_ifa` `2.168 GHz` (`0.6%` vs `kicad2ant`); `hwu-ring` `5.42%`/`6.01%` vs VNA; `L6-150 C19` 3D Palace PDN + DC `VERIFIED` in `1.70-2.48 GiB` |
| **30 real `L1-L6` flagship campaign** | `14` container OOMs/crashes/timeouts and `0/30` DC/thermal completions | `15/15` Wave 5B crash reruns + `7/7` Wave 5C multiphysics smoke runs with `0` OOMs, `0` timeouts, `0` orphaned containers, and honest `unverified_thermal_refdes` RL holds |
