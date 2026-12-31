# Permanent intent witnesses

These black-box tests submit canonical BoardIR bytes to the public supervisor and
check sealed results, accounting, and telemetry. Keep existing witnesses when
adding a regression for a bug, hardware discrepancy, or exploit.

## Public API whitelist

Project imports are limited to the following modules.

- `schemas.*` for public input, configuration, result, and error contracts
- `supervisor.runner` for `simulate_board_bytes` and `close_shared_pools`
- `preflight_library.easyeda_importer` and `preflight_library.kicad_gerber_importer` for board imports
- `preflight_library.parts_query` for offline catalog queries
- `preflight_library.operating_contract` for contract compilation and readiness
- `preflight_library.terminals` for terminal binding

Never import solver internals, worker pools, preflight audit internals, or
`HypothesisId`. Assert observable behavior, including which IDs failed, which
solver ran, and whether the requested fidelity was delivered.

## Coverage

Board files, hardware benchmarks, and the parts library live under the repository's
`pcb-data/` directory. See `pcb-data/manifest.json` for source hashes.

- **L2-50** covers the EX-10601 severed-via regression, intact and rewritten boards,
  cold replays, timeout and outage handling, malformed inputs, dense vias, and Kelvin measurements.
- **M2** covers calibrated DC, electrothermal coupling, SI, PDN, RF, and the parts catalog.
- **M3** covers thermal and VNA benchmarks, insulation and outline checks, pure-DC drop
  limits and Kelvin measurements, shared-rail heating, decap placement, and the board corpus.
- **M4** covers 6 GiB L6-151 insulation, thermal benchmarks and enclosed airflow,
  real-board RF and PDN, catalog conservation and SPICE include tampering, all 30
  sealed flagship contracts via `preflight_library.operating_contract`, false SELV
  claims, and three cold replays each for 2D thermal, Palace, openEMS and Elmer.
  The C15 halo check compares the live 1× crop with Wave 2B's recorded 1.5× result.

M4 runs the 30 contract and readiness checks offline. Its fast simulations cover
SPICE dependency integrity, missing junction evidence, pad temperatures on both
outer faces, unstimulated SPICE parts and field preservation after a coupling fault.
Docker is the default. Set `PCB_SIM_EXEC_MODE=in_process` for local fast checks
without the Docker manifest mount assertion. For the full heavy 3D and corpus
sweep, including cgroups, live barrier boards and cold replays, leave the execution
mode unset and set `PCB_SIM_RUN_SLOW_M4=1`.
