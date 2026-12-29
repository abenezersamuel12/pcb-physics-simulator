# First Acceptance Gate Specification: `L2-50` Severed-Via Vertical Slice (`v0`)

Unanimously selected independently by Panelist A and Panelist B, updated to match our locked **pure-simulator scope** (zero RL scoring inside the simulator repo — assertions test the sealed `FactsBundle` directly!).

**Rule:** Do **not** expand into Thermal, 3D PDN, SI, or 3D RF until the minimal vertical spine (`B1 -> B2 -> B3 -> B4[dc-2d] -> B6`) passes all 6 black-box controls inside self-contained `--network none` Docker on **both Mac ARM64 (Colima) and Linux x86-64 (`ovh-pcb`)**.

| Control | Input (`Strict Canonical BoardIR JSON`) | Required Pure-Simulator `FactsBundle` Outcome |
|---|---|---|
| **C1: Known-Good Intact** | Pre-flighted `L2-50` `BoardIR` + explicit fixed terminal groups | Fixed source/load/return groups verified connected; 2D adaptive DC resistance (hollow barrels, 8–16 sided vias) + per-via current table + `E_total` reproduced with `0.00000000` drift across 3 cold runs on each platform; `KCL/Joule <= 1e-7`. |
| **C2: Harmless Geometric Rewrite** | Collinear trace split + harmless vertex re-ordering on intact `L2-50` | Equivalent DC resistance within declared `E_numerical`; identical topology & `0` buildability regressions. |
| **C3: `EX-10601` Severed Rail Vias** | Delete 16/18 vias on `VCC_12_4` (or 19/21 on `VCC5V`) | `B3` fails loud with `CV-OPEN` disconnected terminal reachability; zero probe substitution onto adjacent header pins; `dc:VCC_12_4` explicitly marked `SKIPPED_BY_CONNECTIVITY_FAILURE` (never `19.1x` fake DC gain or `status="ok"`). |
| **C4: Forced Native Hang / Outage** | `dc-2d` worker forced hung or unavailable | `B6` external OS kill switch cleanly terminates worker (`0` zombies), logs `IV-OUTAGE` explicitly in `FactsBundle` (never silent drop, never fake metric). |
| **C5: Malformed / Non-Canonical Input** | Float coordinate, unknown field, duplicate ID, or missing net voltage domain | Rejected at `B2` decode (`<= 200 ms`) with `CV-SCHEMA` / `AssumptionViolation(H-04/H-08)` — zero runtime auto-repair. |
| **C6: Dense-Via Scaling Witness** | `L2-50` (1,016 drills) + 1,424–2,028 via board (`B12`/`B13`) | Adaptive local Gmsh 2D DC finishes cleanly with zero GEOS CDT hang and complete via-current accounting. |
