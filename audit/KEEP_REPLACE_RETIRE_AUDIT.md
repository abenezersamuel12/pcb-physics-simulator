# Keep / Replace / Retire Audit & Open Founder Decisions

**Scope:** Forensic disposition of every major capability, module, solver, and practice from Dec 25–29, 2026, reconciled across all 5 blind panelists (`audit/panel/01..05`).

---

## Plain-English Summary

1. **What we did:** Audited 4 days of PCB simulator sessions (`85,229` LOC across `128` modules, `449` real hardware measurements, `163` confirmed exploits, `45` watchdog blind spots, `226` task-factory runs) through 5 independent, opposing reviewers (`4 × GPT-6.3 Astra` + `1 × Gemini`).
2. **Core takeaway:** Roughly **40% of the last 4 days' pain was self-inflicted** by solving offline wild-CAD problems inside the online runtime, keeping two competing simulators in one circularly coupled repo, and letting agents submit two editable copies of the board (`.epcb2` + `layout.json`). Meanwhile, your **earned custom advantages** (449-row real lab benchmark, physical copper-first lowering, red-team exploit suite, exact-lattice topology check, `F0_TYPED_DSL`, Method B2 datasheet vision, 11 empirical solver micro-tests) are genuinely rare and worth keeping — cleanly re-homed inside strict bounded subsystems.
3. **Where panelists disagreed:** Six real strategic choices surfaced where smart reviewers disagreed (or hit business/legal trade-offs). They are preserved verbatim in **Part 2** for your decision — nothing was smoothed over.

---

## Part 1: Three-Way Disposition Matrix (KEEP vs. REPLACE vs. RETIRE)

### A. KEEP — Earned Custom Advantages (Specific to Our Controlled-Both-Sides RL Product)

*Re-architect cleanly inside `B1`–`B7`; do not blindly copy legacy `pcb_sim/` files.*

| Capability / Asset | Target Box | Evidence Receipt (Why Generic EDA Doesn't Give Us This) |
|---|---|---|
| **449-Row Real Lab-Hardware Benchmark Suite** (13 physical corpora, 0 synthetic, 42 audited datasets) | `B4` / `tests/` | Objective ground truth: DC `5.79%` med (`atx/padne`), Thermal `8.83%` med (`KiTherm`), SI `0.09–0.22 dB` (`ZiadHatab`), blind RF `1.01–3.34%` (`LC-Linkous`). Caught real physics bugs (`4*h` CBCPW `+29.6%`, `barrel_only`, aux-origin drill drop) that unit tests missed. |
| **Canonical Physical Lowering Principles** (pre-drill per-layer copper union, pad/via supernodes, THT bridging, 3 separated views, `resolve_pad_group()`) | `B2` | Required even on *clean* boards (`M0–M6` metamorphic failures, `ESP32-S3` 49-pad/41-pin split EPAD). Recovered `1,180/1,180` plated annuli on MB4 and lifted blind SI `21.2% → 98.3%`. |
| **Exact-Lattice 2.5D CW-Complex + `H_1` Topology Witness** (`1 nm` resolution) | `B2` | Caught **`23/23` (`100%`)** destructive topology mutations (`0/5` FP, $\rho=0.9835$) where legacy `prober.probe_board` caught **`0/23`**. Independent guard against compiler split-brain. |
| **11 Empirical Solver Micro-Test Invariants (`BP-1A..6B`) & `Exp-200` Math Fixes** | `B3` / `B4` / `B5` / `B6` | Hard-won numerical traps no manual warns you about: Palace `div J_s=0` port clipping (`15.3 mH → 1.58 nH`), `nt=1` per MPI rank (`4.4–5.7×` faster), Gmsh byte-exact seed/winding lock, `MMD_AT_PLUS_A` (`26.3×` thermal speedup), `T^4` tangent adjoint (`+100.6% → -1.4e-7%`), bilinear `S→Y` + Kurokawa SVD, IBIS `Vcc-Vpin` + load-line `R_on+C_comp` (`6×` better), `maximum_inscribed_circle` geodesic slot creepage, unbiased `B_retry` episode accounting. |
| **Displacement-Bounded `rf_roi` De-Chording & Bounded 2D Macro-Via DC** | `B2` / `B4` | Cut `col_b58` RF diagonals `77,409 → 6,213` at `ΔZ0=0.13%`; macro-via DC solved MB4 in `1.87 s` (`0.12%` error vs exact). *(Keep ONLY with signed `shorts_delta` — never `max(0, ...)` clamping.)* |
| **Orthogonal Frozen Policies, 4-Tier Provenance Ladder & Fact-vs-Rubric Split** | `B1` / `B6` / `B7` | Decouples immutable physical facts (`FactsBundle`) from scoring (`<50 ms` replay, zero FEM reruns), enforces `vendor_verified > datasheet_extracted > bounded_family_prior (screening only) > explicit_hold`, and blocks provenance laundering. |
| **163-Exploit Red-Team Ledger + `35/35` Witnesses + `10,000`-Episode Fuzz Harness** | `B7` / `tests/` | Permanent anti-gaming regression ratchet. Cut multi-domain combo hacks from `9,066/10,000 → 0/10,000`. |
| **RL Task Factory Pipeline (`F0_TYPED_DSL`, Blind Red-Team QA, 12-Gate Commercial Release)** | `B1` | `F0_TYPED_DSL` crushed freeform (`AUC=1.0000`, `p<1e-22`); Blind Red-Team QA captured `14/14` hardest boards (`0/34` without); 5 container controls + `24+` equivalence rewrites prevent `entropyorder`-style external QC rejections. |
| **Method B2 Hybrid PDF+Vision Datasheet Extraction & Pareto High-Leverage Part Store** | `B1` | `100%` (12/12) field extraction vs `0–17%` regex while cutting vision pages `87.2%`; just `24` Murata `.sNp` cover `37.4%` of passive placements (`2,069` parts give `59–68%` reuse). *(Subject to OEM rights check!)* |
| **Classical-vs-AI Frontier Triage Map** | `B1` | Proved classical optimizers crush LLMs `60×–30,435×` on isolated sizing/decap/routing, steering commercial tasks toward genuinely AI-hard coupled layout/co-design/bring-up/datasheet-to-SPICE tasks. |

---

### B. REPLACE WITH BEST PRACTICE / STANDARD (Where Custom Code Lost to Proven Standards)

| Legacy Custom Approach | Proven Best-Practice Replacement | Target Box | Evidence Receipt |
|---|---|---|---|
| **EasyEDA drawing records + dual `.epcb2`/`layout.json` submission** | **Single canonical typed IR (`DesignSolution`/`DesignDelta`, integer nm, integer IDs)**; EasyEDA/KiCad/Gerber as offline import & generated export only | `B1` / `B2` | Eliminates entire split-brain cheat family (`EX-014/201b/2701/4401/6201b/10801/7501`), Unicode `'GΝD'`, zip bombs, and stackup tampering by construction. |
| **Floating-point Shapely Booleans & unindexed $O(V^2)$ loops** | **Clipper2 exact integer-nm polygon Booleans** + **Shapely 2.1.1 `STRtree`** spatial indexing | `B2` / `B3` | Fixed `fact_graph:627` `6–8 min` hangs (`53/121` timeouts) and `dfm` $b=1.33$ scaling; prevents floating-point sliver collapse. |
| **Unbounded GEOS CDT (`dc.py:147`)** | **Budgeted, locally refined Gmsh 2D meshing** (benchmarked against failed 111-sweep cases) + reusable sparse factorizations | `B4` | GEOS CDT caused **`25/30` (`83%`)** of all DC timeouts (`58%` 2L, `75%` 4L, `100%` 6L) in the 111-board sweep. |
| **Custom `pcb_sim/solvers/si/vector_fit.py` + custom Touchstone parser** | **`scikit-rf 2.3.0`** native frequency-domain networks + direct bilinear `S→Y` + Kurokawa SVD (offline `scikit-rf` `VectorFitting` only if separately qualified) | `B1` / `B5` | Custom `vector_fit.py` failed **`22–24/24` (`92–100%`)** clean Murata `.s2p` files (`σ_max` to `1.08e13`) + DC-target bug; custom parser crashed on UTF-8 comments (`3.7%`). |
| **Custom Python IBIS parser** | Official IBIS Open Forum **`IBISCHK`** + electrical V-I/V-t fixtures compiling exact `(part, pin, selector, Vcc, dir, corner)` endpoints | `B1` | Real IBIS spans `2.1–7.2` with `6–60` models/IC, `Submodel`, `AMI`, non-monotonic clamps (`8/21` community files). |
| **Analytical PDN `L`/`C` & hand-coded SI formulas (`route.py:449`)** | **3D `Palace` M/C extraction** (with offline fixed-port multiport + `8.5 ms` Schur) for PDN; **cached 2D quasi-TEM `scikit-fem` RLGC** for SI | `B4` / `B5` | Analytical PDN erred `3.8×–19×` in both directions on `L` and `2×–11×` low on `C` vs Palace; hand-coded CBCPW `4*h` bug erred up to `+29.6%` (`<0.9%` vs 2D `skfem`). |
| **Isotropic 2 mm Cu smearing, uncached `COLAMD`, fixed 2-step Picard, uniform `eps=0.5`** | **Directional in-plane 2D FV** + cached **`MMD_AT_PLUS_A` / `jacobi_cg`** + **residual-gated Picard/Newton** + **material-specific emissivity** (`0.15/0.90`) + adaptive transient | `B4` / `B5` | Fixes `160–320×` fake transverse spreading (`W-31`), gives `26.3×` speedup (`BP-3C`), cuts coupling error `-5.15 K → 0.01 K` (`E169`), cuts bare-Cu thermal error `~10 pp` (`TI AN-1520`). |
| **Euclidean clearance for slotted HV creepage** | **IEC 60664-1 / 62368-1 cached visibility-graph Dijkstra** + `maximum_inscribed_circle` slot-width checks | `B3` | `BP-5A`: Euclidean false-failed (`3.200 mm`) vs true geodesic (`6.4626 mm` PASS in `0.816 ms`). |
| **Dual orchestration spines (`v1_runner` + `pipeline/engine`) + ad-hoc timeouts** | **Single manifest-driven supervisor (`<300` LOC)** + warm persistent `--network none` Docker JSONL pipes (`0.254 ms`) + external cgroup/`os.killpg` watchdogs | `B6` | Eliminates `86`-module circular SCC, `3×` archive re-parse, inert `component_registry` (`W-11`), and native C-extension hangs. |
| **Hand-maintained `current_patch_churn: 0` YAML field** | **Automated Git-derived churn check + CI circular-import / doc-cap linter** | Repo CI | Every decision `D-01..D-12` read `0` churn despite `10–30` commits per module. |

---

### C. RETIRE / KILL PERMANENTLY (Zero Carry-Over Into Blank Slate)

| What to Kill | Why It Must Die (Hard Receipts) |
|---|---|
| **Dual orchestration spines (`v1_runner.py` 4,759 LOC + `pipeline/engine.py` 2,321 LOC) & 86-module circular import SCC** | Caused split-brain answers (`L3-58` `+18 °C` shift + `118` false DFM alarms when bypassing wrapper) and inert `component_registry` (`W-11`). |
| **Online wild-CAD dialect recovery (`importer.py` 4,254 LOC, `cad_normalizer.py`, `real_cad` presets)** | Belongs strictly offline in `B1`. Online runtime must reject malformed inputs, never silently repair copper (`_small_empty_zone` policy leak). |
| **Runtime heuristic intent inference (`prober.py` 1,980 LOC, `_MAINS_NET_RE`, refdes guessing)** | `prober` caused `EX-10601` (`19.1×` fake DC gain on via deletion) and caught `0/23` topology mutations; `_MAINS_NET_RE` got `30%` recall hiding `53%` of `L2-21` HV violations (`EX-5801`). |
| **Expanding compatibility shims (`four_fixes.py`, `bridge_to_pcb_sim`)** | Stale schema forks caused solo-IC thermal fallbacks (`W-40`), wrong DC keys (`0.045 Ω` hardcoded, `W-27`), and cross-repo drift. |
| **Board-coupled `R_theta_JA`, single-pad heat injection, solo-IC fallback & Muzychka stretch** | `R_theta_JA` erred `+10.6..+24.2 K` (`BP-3A`); solo fallback erased `13.4–34.5 K` crosstalk (`EX-200`); single-pad `U66` shifted `+15.81 °C`; Muzychka erred `4.7×–23.1×` on Cu-clad PCBs (`BP-3B`). |
| **Custom Yee FDTD (`rf.py`), unverified CuPy GPU path (`device_trace.py`), unwired `em_*` stubs, `111/149` `catalog_only` rules** | Duplicated validated `openEMS` or gave false illusion of safety coverage without executable enforcement. |
| **Silent fallback defaults (`0.045 Ω`, `0.25 W`, `10 K/W`, `398.15 K`, `or 0.02`, `except: pass`) & silent caps (`max_rails=3`, `max_routes=3`, `max_ic_thermal=5`)** | Root cause of `0/20` solid thermal scenarios (`W-01..W-45`), `T-SOL-04` (19 dropped metrics under `status="ok"`), and external QC rejection (`entropyorder`). |
| **Clamped `shorts_delta = max(0, ...)` (`geom_norm.py`) & `rc=0` solver acceptance** | Silently hid erased shorts (`-1 → 0`, `BP-6A`); Palace returned `rc=0` and `5.4e-13` energy agreement while diverging `9.69e6×` to `15.3 mH` (`BP-1A`). |
| **Additive rewards over fatal faults, public grading oracles & dropping `reward=None` episodes** | Let broken boards score `0.89–0.99` (`EX-003/011/012/026`); public DRC oracle caused `100%` saturation (`hyp01..06`); dropping `None` inflated pass rate `15% → 46.8%` (`BP-6B`). |
| **Universal Padne fabrication calibration factors & Elmer `Normal Projector` Mortar BC** | Global Padne fit had `R²=0.13` and regressed `J4.21/J4.6` (`E190`); Elmer Mortar failed `0/2` (`NaN` / `+118,952 A`) and bridged a `5 µm` air gap (`E042–E043`). |
| **Chained local clones, unversioned scratch adapters, 122–430 KB `PROGRESS.md` logs, unmerged overnight swarms** | Created 6 chained clones (missing origin), 30 dirs / 9.42 GB, 5-way unmerged Dec 29 forks, and lost source-of-truth clarity. |

---

## Part 2: Open Panelist Disagreements — Founder Decision Queue

Every disagreement below emerged genuinely between blind panelists. **None has been silently settled.** Please rule on these 6 decisions before we write any implementation code:

### Decision 1: Certified Hard-Zero Gate vs. Smooth RL Shaping Reward
* **Panelist D (`GPT-6.3 Astra` Red-Teamer):** Commercial `certified_score` MUST be strict `0.0` on *any* mandatory connectivity, buildability, or safety failure (`0.20*V + 0.80*P` only after passing all hard gates). Any intermediate RL shaping reward must be a separate, versioned field never reported as certified task success.
* **Panelist C (`Gemini` Defender):** Defends `R = 0.20*V + 0.80*G(V)*P*G_safety` with `log_grad_0p30_cap` because it delivered `7.3×` stronger RL gradient, preserved exact board ranking (`astra_35 > astra_19 > fable_21` where flat caps inverted ranking), and achieved `0/10,000` combo hacks `> 0.35`.
* **Recommendation:** Emit **both** explicitly in `ScoreReceipt` (`certified_score` with strict hard-zero for customer QC/sales + optional `rl_shaping_reward` using `log_grad_0p30_cap` strictly for RL training).
* **Your call:** Dual fields (`certified_score` + `rl_shaping_reward`), strict hard-zero everywhere, or unified `log_grad_0p30_cap`?

### Decision 2: V1 Commercial Grading Domains (Tier-1 First vs. Full 5-Domain Including Thermal/PDN/RF)
* **Panelists A & B (`GPT-6.3 Astra`):** Point out Watchdog found **`0/20` thermal scenarios solid end-to-end**, 2D FV beat KiTherm 3D on cold-plate (`9.62%` vs `17.5%`) yet missed 3D by `7–36 K` on other boards, Palace & openEMS disagreed `>0.32` on `S11`, and MB4 blew 3D budgets (`3.46M` tets / `15k` OCC verts / `>300 s`). Argue for qualifying grading **strictly per observable & regime**: ship V1 commercial grading on **Connectivity, DFM/Creepage, DC IR (qualified families), Uniform SI, and Antenna Keepouts**, gating Thermal/3D PDN/3D RF until their end-to-end regime witnesses pass.
* **Panelist C (`Gemini`):** Warns that 2D-only tasks can hit 2D→3D ranking cliffs (`0.50–0.67` Top-10% precision on `W07/W09`, $\rho=0.17$ on bare PDN `L`) so targeted 3D escalation must remain in the architecture from Day 1.
* **Recommendation:** Keep 3D hooks in `B4`/`B6` architecture from Day 1, build the `L2-50` DC vertical slice first, and gate commercial grading **per observable + regime** (never claim universal thermal/PDN/RF accuracy until that specific regime passes hardware + watchdog witnesses).
* **Your call:** Approve staged per-observable qualification (Tier-1 commercial launch first, Thermal/PDN/RF regime-gated)?

### Decision 3: Canonical Submission Wire Format (`DesignSolution` Full-State vs. `DesignDelta` Edits; CBOR vs. JSON)
* **Panelist D (`GPT-6.3 Astra`):** Prefers **full-state `DesignSolutionV1` encoded in deterministic CBOR (RFC 8949)** with checked integer nanometres (zero patch-ordering ambiguity, compact binary, strict canonical decoding).
* **Panelist B (`GPT-6.3 Astra`):** Prefers **typed `DesignDelta.v1` edits in canonical JSON** (`MovePart`, `ChoosePart`, route/via ops) applied onto the frozen seed (natural for partial-edit / repair tasks, directly human-inspectable).
* **Recommendation:** **Canonical JSON** (UTF-8, strict schema, sorted keys, integer nanometres, zero floats, pre-allocation size cap, wrapped by a friendly Python SDK) — choose **full-state `DesignSolution`** for blank-board layout (`P1`) and **explicit diff-verified `DesignSolution` (or `DesignDelta` compiled to `DesignSolution`)** for repair/ECO tasks (`P2/P3`) so `B2` always compiles one canonical object.
* **Your call:** Canonical JSON vs. CBOR? Full-state vs. typed delta?

### Decision 4: OEM Model Licensing (`0/35` Redistributable) & Commercial Delivery Model
* **Evidence (`02` §3.3):** **0 of 35** audited OEM IBIS/Touchstone files have affirmative redistribution rights (11 explicitly restricted/nontransferable, 24 unspecified). Yet 24 Murata `.sNp` cover `37.4%` of passive placements.
* **Panelists A & B (`GPT-6.3 Astra`):** Private possession does NOT grant permission to bundle OEM files inside customer-delivered containers.
* **Options:**
  1. **Hosted / server-side grading** (customers run agents against our public workbench; private OEM models stay strictly inside our grading servers — still check ToS for commercial service use).
  2. **Clean-room / permissively licensed component library** for shipped containers (parametric behavioral SPICE/RLC/IBIS models validated against public datasheets, plus formal redistribution licensing for top ~25 passives).
* **Your call:** Hosted grading, clean-room shipped containers, or hybrid?

### Decision 5: Runtime Latency Classes (`online_rl_fast` vs. `reference_3d_cert`)
* **Historical flip:** Dec 26 optimized for fast RL throughput; Dec 28 accepted `20+ min` per board.
* **Panelists B & D:** Separate explicitly into two contract classes in `PRODUCT.md` & `B6`: `online_rl_fast` (`<= 120 s` 2D + fixed-port multiport `8.5 ms` Schur) vs. `reference_3d_cert` (`<= 1,800 s` isolated 3D certification).
* **Your call:** Lock both latency classes explicitly on Day 1?

### Decision 6: Mandatory Classical-Solver Non-Triviality Release Gate
* **Evidence (`03` §2.5):** Classical solvers beat LLMs **`60×–30,435×`** on pure sizing, fixed-site decap (`8.5 ms` Schur), ODT tomography, VNA DSP, and 2D→3D routing (`0/15` Prime on surface lab).
* **Panelists A & B:** Require every commercial task family in `B1` to include a fast (~10-second) classical baseline check so we don't sell expensive RL tasks trivialized by SciPy/CP-SAT — focusing tasks on coupled multi-domain layout, ECO, bring-up, and datasheet-to-SPICE (`P1/P5/P8`, `B02/W2-1`, `W2-2`).
* **Your call:** Make classical-baseline screening a mandatory `B1` commercial release gate?
