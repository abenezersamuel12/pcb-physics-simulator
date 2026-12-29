# AGENTS.md — Permanent Operating Rules for `blank-slate-pcb-simulator`

These rules are mandatory for every human session, coding agent, and reviewer working in this repository.

## 1. Plain English First
Every substantial report or handoff must start with five short plain-English answers before any technical detail:
1. What did you find or change?
2. Why does it matter to the product?
3. What concrete evidence supports it?
4. What remains uncertain or unverified?
5. What decision (if any) do I need to make?

## 2. Hard Honesty & Receipt Laws
- **Zero silent substitutions:** Every experiment or verification claim must state the exact source file, content SHA-256, Git commit SHA, effective config, solver inputs, and raw output path. Substituting a synthetic board, another rollout, or default physics constants invalidates the claim.
- **Explicit coverage accounting:** Always report `requested`, `attempted`, `completed`, `failed`, and `skipped` counts. Never silently drop required rails, nets, ICs, or solvers to make a run finish.
- **Four verdicts only:** Label every claim `VERIFIED`, `FAILED`, `INCONCLUSIVE`, or `SKIPPED`. "Tests passed" or `rc=0` never implies physical accuracy.
- **Never touch `OPEN` product decisions silently:** Record any discovered unstated design choice and escalate scope/product decisions to the founder.
- **Never fake metrics:** Never hand-maintain `current_patch_churn: 0` or guess missing numbers; derive churn from Git history over a declared interval.

## 3. Single-Repo, Zero-Clone Git & Storage Hygiene
- **This directory is the sole authoritative repository.** Never spawn another local clone (`-final-push`, `-overnight-a`, `-clean-slate`, etc.).
- **Use linked Git worktrees** under `~/PCB-Worktrees/<task-id>` for parallel work, with problem-based branch names (`feat/`, `fix/`, `exp/`).
- **Keep large/raw/private assets outside Git:**
  - `~/PCB-Data/raw/` (immutable source corpora — never rely on `~/Downloads/`)
  - `~/PCB-Data/prepared/` (versioned normalized packs with checksums)
  - `~/PCB-Data/private-oem/` (non-redistributable OEM PDFs/SPICE/IBIS/Touchstone)
  - `~/PCB-Data/holdouts/` (sealed evaluation sets — once inspected, retire from blind status)
  - `~/PCB-Runs/<run-id>/` (logs, meshes, scratch outputs)
- **Verify workspace first:** At session start, confirm exact repo path, branch, commit SHA, and permitted scope before editing anything.

## 4. Parallel Work & Overnight Fan-In
- Default team: **1 integration owner + at most 2 builders (disjoint file ownership) + 1 independent reviewer**.
- **Mandatory fan-in:** No new implementation wave starts while the prior wave has unmerged/unclassified branches or `.diff` files.
- Overnight runs must freeze baseline SHA + dataset manifests, run 1 known-good control first, stop fast on shared infra failures, and reserve the final window for reconciliation so the morning report fits on one screen (`BASELINE / INTEGRATED COMMIT / IMPROVED / REGRESSED / UNVERIFIED / REJECTED / NEXT DECISION`).

## 5. Hard Documentation Caps (Enforced by CI)
- `PRODUCT.md`: `<= 4 KB` / `<= 60 lines`
- `HANDOFF.md`: `<= 4 KB` / `<= 60 lines` (only integration owner updates)
- `PROGRESS.md`: `<= 8 KB` / `<= 100 lines` (rewrite current state; leave history to Git)
- Individual decision records (`decisions/*.md`): `<= 3 KB` / `<= 40 lines`

## 6. Architecture Enforcement
- Respect the **7 Bounded Subsystems** in `architecture/macro_map.md` and `requirements/BOUNDED_SUBSYSTEM_REQUIREMENTS.md`.
- **Zero circular imports** (including function-local imports and eager `__init__.py` re-exports), enforced mechanically in CI.
- **No implementation code** is written before the founder approves `PRODUCT.md` open decisions and `requirements/BOUNDED_SUBSYSTEM_REQUIREMENTS.md`.
