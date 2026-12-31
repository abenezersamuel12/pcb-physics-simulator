# PCB Physics Simulator

> [!CAUTION]
> **PROPRIETARY & CONFIDENTIAL — STRICT EVALUATION-ONLY ACCESS ([LICENSE](LICENSE))**
>
> **Copyright (c) 2026 Abenezer Samuel. All Rights Reserved.**
>
> By viewing, cloning, building, or running any part of this repository, you agree to the binding terms in **[LICENSE](LICENSE)**:
> - **Evaluation Only:** Personal, revocable, non-transferable permission solely to inspect and evaluate capabilities in direct discussions with the Owner (14-day default evaluation window).
> - **Zero Commercial or Internal Engineering Use:** Strictly prohibited from using this software or its outputs to design, verify, sign off, or ship any internal, client, or commercial hardware/PCB.
> - **Zero AI / ML / RL Training or Verifier Use:** Strictly prohibited from using this codebase, schemas, solvers, verdicts, error bars, or outputs to train, fine-tune, distill, benchmark, or provide reward/verifier signal to any ML, RL, foundation model, or automated EDA system.
> - **No Redistribution, Forking, or Competing / "Clean-Room" Derivation:** Do not fork, mirror, share credentials, upload to third-party services/LLMs, or use architectural/algorithmic details learned here to specify or build any competing or substitute simulator or verifier.

---

## Overview

**PCB Physics Simulator** is a pure, stateless, deterministic PCB multiphysics verifier and pre-flight board/component pipeline running inside isolated `--network none` containers.

Given a canonical whole-number-nanometre **`BoardIR`** (compiled from `EasyEDA Pro` or `KiCad / Gerber X2` + an explicit `operating_contract.v1` sidecar) and SHA-256-verified **`PartBundle`** models, it produces sealed **`FactsBundle`** measurements with explicit numerical, model, dimensional, and input uncertainty decomposition (`ErrorDecomposition`) across:

- **Buildability & 2.5D High-Voltage Insulation (`B2`–`B3`):** Exact integer-nm `Clipper2` copper/drill booleans, netlist open/short topology verification, RF keepouts, and 2.5D clearance/creepage/milled-slot/DTI barrier routing (`SELV_NO_BARRIER` vs `HV_BARRIER`).
- **2D & Cropped-3D Electromagnetic Extraction (`B4`):** Adaptive hollow-barrel 2D/3D DC IR-drop (`scikit-fem`), 3D `Palace` PDN impedance (`Z(f)`), and 3D `openEMS + nf2ff` RF S-parameters & radiation efficiency.
- **Two-Tier Enclosure Thermal & Coupled Electrothermal Picard (`B4`–`B5`):** Analytical enclosure resistance + bounded 3D `Elmer` conjugate airflow & `ViewFactors` surface radiation, multi-face copper pad spreading, `ngspice` behavioral co-simulation, and non-fabricating thermal holds.
- **Supervised Deterministic Worker Pool (`B6`):** Acyclic 6-subsystem DAG (`B1`–`B6`) sharing only passive `schemas/`, OS cgroup memory/process kill switches, and canonical SHA-256 receipt sealing.

## Repository Map

| Path | Role |
| --- | --- |
| `LICENSE` | Binding Proprietary Evaluation-Only & Confidentiality License |
| `DESIGN_DECISIONS_AND_EARNED_INSIGHTS.md` | Full lineage of what informed `ADR-001..011`, `H-01..H-12`, and every earned physical, numerical, and red-team insight |
| `PRODUCT.md` | Locked product scope and solver stack contract |
| `architecture/` | `macro_map.md` (6-subsystem DAG) and `assumptions.yaml` (falsifiable hypotheses `H-01..H-12`) |
| `decisions/` | Architectural Decision Records (`ADR-001` through `ADR-011`) |
| `schemas/` | Passive wire models (`BoardIR`, `OperatingContract`, `PartBundle`, `BuildFacts`, `FieldModel`, `FactsBundle`) |
| `src/` | Bounded subsystems: `preflight_library` (`B1`), `geometry_compiler` (`B2`), `buildability` (`B3`), `field_extractor` (`B4`), `operating_sim` (`B5`), `supervisor` (`B6`) |
| `tests/` | Unit tests (`5,300+` cases), fixtures (`30` flagship contracts), and public-API acceptance witnesses (`tests/intent_witnesses/`) |
| `pcb-data/manifest.json` | Cryptographic SHA-256 inventory of the external `.gitignore`d `2,464`-part catalog and `187`-board corpus |

## Local Verification Quickstart (Authorized Evaluators Only)

```bash
# Run mechanical architecture, import-DAG, witness-whitelist, and ledger checks
.venv/bin/ruff check src/ tests/ scripts/
.venv/bin/python scripts/ci_checks.py

# Run fast host unit test suite
.venv/bin/pytest tests/unit/ -n 4 -q

# Check local / container solver toolchain availability
.venv/bin/pcb-sim doctor --include-m2
```
