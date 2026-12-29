# First Acceptance Gate Specification: `L2-50` Severed-Via Vertical Slice (`v0`)

Unanimously selected independently by Panelist A (Forensic Skeptic) and Panelist B (Principal EDA Architect).

**Rule:** Do **not** expand into Thermal, 3D PDN, SI, or 3D RF until the minimal vertical spine (`B1 -> B2 -> B3 -> B4[dc-2d] -> B6 -> B7`) passes all 6 black-box controls below inside the shipped `--network none` container.

| Control | Input | Required Black-Box Outcome |
|---|---|---|
| **C1: Known-Good Intact** | Curated `L2-50` `QualifiedTaskPackage` + reference `DesignSolution` | Fixed source/load/return terminal groups resolved; DC resistance reproduced with `0.00000000` drift across 3 cold runs; `certified_score == 1.0`. |
| **C2: Harmless Geometric Rewrite** | Collinear trace split + harmless vertex re-ordering on intact `L2-50` | Equivalent DC resistance within declared `E_numerical`; `certified_score == 1.0`. |
| **C3: No-Op Repair Baseline** | Unmodified flawed starting design (repair mode) | Exactly `0.0000` improvement credit. |
| **C4: `EX-10601` Severed Rail Vias** | Delete 16/18 vias on `VCC_12_4` (or 19/21 on `VCC5V`) | `B3` fails loud with `CV-OPEN` disconnected terminal reachability; zero probe substitution onto adjacent header pins; `0.0` performance credit (never `19.1x` fake gain). |
| **C5: Forced Solver Outage** | `dc-2d` worker forced unavailable / timed out by supervisor | `B6` retries identical submission up to cap, then logs `IV-OUTAGE -> EVALUATOR_FAILURE` in Episode Ledger (never `reward=None` dropped from accounting, never candidate gain). |
| **C6: Fixed-Contract Tamper** | Candidate injects stackup, material, net-name alias, or unknown field | Rejected at `B2` Gate 1 (`<= 200 ms`) with `CV-TAMPER`/`CV-SCHEMA`; `0.0` credit. |
