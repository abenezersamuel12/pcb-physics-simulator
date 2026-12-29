# Permanent Intent Witnesses (`tests/intent_witnesses/`)

These tests are the monotonic, assumption-free black-box scoreboard for `blank-slate-pcb-simulator`.
- **Zero internal `H-id` or solver-internal imports.** Every witness feeds a raw submission + frozen `QualifiedTaskPackage` and asserts top-level Product Intent `R`.
- **Never delete or weaken a witness.** Every bug fix, hardware discrepancy, or exploit discovery appends a new permanent witness here before code merges.

## Witness Suites to Seed First (Before Broad Feature Work)
1. **`SPEC_L2_50_ACCEPTANCE.md` (`v0` Gate):** End-to-end replay of the `L2-50` severed-via incident (`EX-10601`) + intact baseline + collinear split + no-op + forced solver unavailable + tampered contract.
2. **Hardware Ground-Truth Witnesses:** Real instrument rows from `~/PCB-Data/raw/` (`atx/padne` 74 Kelvin DC, `ZiadHatab` mTRL SI, `KiTherm` cold-plate thermal, `LC-Linkous` patch RF).
3. **Adversarial Exploit Witnesses:** Top critical exploit families from the 163-exploit red-team ledger (`EX-001`, `EX-003`, `EX-011`, `EX-014`, `EX-200`, `EX-4401`, `EX-5801`, `EX-10601`, `BP-1A` Palace overhang, `BP-6A` `12 µm` sliver short, `BP-6B` `reward=None` survivorship bias).
4. **Metamorphic Clean-Board Witnesses (`M0–M6`):** Off-center trace entry, dual USB-C pin ties, multi-drop T-junctions, curved pours, and exact-lattice `23/23` topology mutations.
