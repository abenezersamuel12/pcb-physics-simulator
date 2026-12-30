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
