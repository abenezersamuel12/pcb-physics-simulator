# PRODUCT.md — Day-1 Product Contract

**Product:** Curated, QA'd/QC'd PCB reinforcement-learning environments powered by a deterministic, bounded-subsystem physics simulator and anti-gaming verifier.

## Core Architectural Lever: We Control Both Sides
- We do **not** ship a standalone EDA simulator to arbitrary third-party users running wild CAD files at runtime.
- **Offline (Plane 1):** We pick seed boards, clean and normalize CAD, qualify our private component library (datasheets, SPICE, IBIS, Touchstone), declare stackups/operating contracts, and run commercial release gates to emit an immutable `QualifiedTaskPackage`.
- **Online (Plane 2):** Agents edit designs inside our pre-packaged workbench and submit a single typed canonical design (`DesignSolution` / `DesignDelta`, integer nanometres, integer net IDs). Our hermetic physics core compiles and measures one board, emitting an authenticated `FactsBundle`.
- **Scoring (Plane 3):** A pure, solver-free verifier grades `(FactsBundle, FrozenRubric)` deterministically in `<50 ms`.

## Non-Negotiable Laws
1. **No silent fallbacks or substitutions.** Missing data, unsupported physics, or broken connectivity fails loud with typed codes.
2. **No dual-authority submissions.** Never accept two independently editable files (like `.epcb2` + `layout.json`).
3. **Never reward a board for becoming harder to measure.** Disconnected probes, erased copper, or timeouts never yield gain.
4. **Qualification is per observable and board regime.** "It ran and returned `rc=0`" is never proof of physical accuracy.
5. **The commercial unit of trust is the qualified task release** (end-to-end workbench + compiler + physics + verifier + controls).

## Initial Grading Scope (V1 Launch Targets)
- **Qualified for commercial grading (once witnesses pass):** Pin-level connectivity, fabrication DFM, IEC insulation/slot creepage, 2D DC IR drop (qualified families), uniform 2D transmission-line SI, manufacturer antenna keepout rules.
- **Conditional / regime-gated only:** Thermal junction temperature (requires validated package + cooling regime), 3D PDN/PI (requires qualified Palace M/C extraction + component networks), 3D RF resonance/efficiency (controlled fixture studies).
- **Explicitly out of V1 scope:** Full-system radiated EMI (>30 MHz), CFD enclosure airflow, mechanical warpage/fatigue, encrypted vendor IBIS-AMI/PSpice.

## Founder Decisions Currently `OPEN` (Agents Must Not Silently Settle)
1. **Certified vs. RL shaping score (`OPEN`):** Hard-zero certified score on any fatal gate + separate RL shaping reward, or unified `log_grad_0p30_cap`?
2. **Submission wire shape (`OPEN`):** Full-state canonical `DesignSolution` vs. typed `DesignDelta`, and CBOR vs. canonical JSON.
3. **OEM model delivery (`OPEN`):** Server-side hosted grading (keeping 0/35 non-redistributable OEM models private) vs. clean-room/licensed container models.
4. **Latency classes (`OPEN`):** Split `online_rl_fast` (`<=120 s`) vs. `reference_3d_cert` (`<=1,800 s`)?
5. **V1 thermal/PDN/RF release gate (`OPEN`):** Ship V1 strictly on Tier-1 qualified domains first, gating Thermal/PDN/RF behind regime proof?
6. **Classical-baseline veto (`OPEN`):** Require every commercial task family to fail a 10-second classical optimizer before release?
