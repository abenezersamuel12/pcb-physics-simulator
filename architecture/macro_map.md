# PCB simulator architecture

The simulator measures one board and publishes deterministic facts. External callers own
task definitions, retries, comparisons and rewards. The acceptance cases live in
`tests/intent_witnesses/`. The ledger records six active macro assumptions (H-01 through H-06).

## Contracts and flow

D-00 covers the passive wire models and protocols in `schemas/`, the shared leaf package
`src/common_primitives/` and mechanical checks in `scripts/`. The leaf may use schemas,
the standard library, NumPy and Shapely. Subsystem imports form a DAG. B6 orchestrates
the runtime stages and owns the feedback loop. Arrows below show data flow.

```mermaid
flowchart LR
    Raw["CAD and models"] --> B1["B1 Pre-flight"]
    B1 -- "BoardIR and PartBundle" --> B6["B6 Supervisor"]
    Caller["Caller"] -- "BoardIR" --> B6
    B6 -- "BoardIR" --> B2["B2 Geometry"]
    B2 -- "CanonicalBoard" --> B3["B3 Buildability"]
    B2 -- "CanonicalBoard" --> B4["B4 Fields"]
    B3 -- "BuildFacts" --> B4
    B3 -- "BuildFacts" --> B6
    B4 -- "FieldModel" --> B5["B5 Operating point"]
    B5 -. "CoupledIterationState via B6" .-> B4
    B5 -- "PhysicsMetrics" --> B6
    B6 -- "FactsBundle" --> Ext["External scorer"]
```

## Milestone 4 boundaries (ADR-011)

B1 compiles the offline integer-unit `operating_contract.v1` sidecar into canonical
`BoardIR`. Only B1 reads the sidecar. H-11@v2 binds B4 and B5 to two thermal tiers,
analytical enclosure heat rejection and bounded 3D conjugate airflow with radiation.
B6 defaults to 16 GiB per worker (3 GiB for m1). Mac ARM64 Colima certifies heavy runs.

## Contract targets

All seven decisions budget $0.00 in external charges. The p99 budgets are targets under
ADR-009 and ADR-010. A caller can choose a shorter deadline.

| Decision | Wire model or contract | Required behavior | p99 |
| --- | --- | --- | ---: |
| D-00 | `schemas/interfaces.py` | Protocol parity, acyclic public imports, ledger and manifest checks | 5 s |
| D-01 | `BoardIR`, `PartBundle` | Preserve layout quirks, flag corruption and qualify parts offline (H-01, H-02) | 600 s |
| D-02 | `CanonicalBoard` | Check pre-drill contacts and topology using integer-nm copper (H-04, H-05) | 8 s |
| D-03 | `BuildFacts` | Report opens, shorts, terminal integrity and insulation margins (H-08) | 8 s |
| D-04 | `FieldModel`, `DcRailExtraction` | Record requested and executed fidelity, residuals and uncertainty (H-03, H-06, H-09, H-10, H-11@v2) | 1,200 s |
| D-05 | `PhysicsMetrics` in `coupled_state.py` | Bound Picard feedback at 40 iterations with `CV-THERMAL-RUNAWAY / INCONCLUSIVE` on failure (H-11@v2) | 30 s |
| D-06 | `FactsBundle`, `SealedFactsBundle`, `DeterministicReceipt` | Account for every expected observable and isolate worker faults (H-07, H-12) | 1,200 s |

`MAX_BOARD_IR_BYTES` caps a full board at 256 MiB. The supervised path allows in-parent
fast rejection at <= 2 MiB. For > 2 MiB it streams base64 in 64 KiB chunks to a private
file and isolates JSON decoding in the child.

`ErrorDecomposition` records numerical, model, dimensional and input errors plus their total.
`ErrorBarGatingHook` is read-only external-scorer contract metadata. The scorer decides
whether to apply the rule. The simulator never gates rewards.
