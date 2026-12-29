# AGENTS.md — Permanent Operating Rules for `blank-slate-pcb-simulator`

Mandatory for every human session, orchestrator, builder, and reviewer working in this repository.

## 1. Plain English First
Every substantial report or handoff must open with five short plain-English answers before technical detail:
1. What did you find or change?
2. Why does it matter?
3. What concrete evidence supports it?
4. What remains uncertain or unverified?
5. What decision (if any) do I need to make?

## 2. Hard Honesty & Receipt Laws
- **Zero silent substitutions:** Every experiment or claim must cite the exact source file, SHA-256, Git commit SHA, effective config, solver inputs, and raw output path. Any undisclosed substitution invalidates the claim.
- **Explicit coverage accounting:** Always report `requested`, `attempted`, `completed`, `failed`, and `skipped` counts. Never silently drop rails, nets, ICs, or solvers to make a run finish.
- **Four verdicts only:** `VERIFIED`, `FAILED`, `INCONCLUSIVE`, or `SKIPPED`. Passing unit tests or `rc = 0` never proves physical accuracy.
- **Never fake churn metrics:** Derive patch churn automatically from Git history in CI; never hand-maintain `current_patch_churn: 0`.
- **Visual board check rule:** Before authorizing any large multi-board campaign, visually inspect at least one rendered real board showing the exact physical objects entering each solver.

## 3. Single-Folder Repo, `pcb-data/` & Worktree Hygiene
- **Sole authoritative repo:** `/Users/abenezersamuel/.gemini/antigravity/scratch/blank-slate-pcb-simulator`. Never create clone #7; all 6 older simulator clones are read-only historical archives.
- **Single-folder data (`pcb-data/`):** Raw boards, hardware benchmarks, and private/unofficial models live inside `blank-slate-pcb-simulator/pcb-data/`. Heavy binary blobs are `.gitignore`d and tracked via a committed SHA-256 `pcb-data/manifest.json` (Option A).
- **Linked worktrees for parallel builds:** Create temporary linked worktrees outside the repo (or clean branch worktrees) with problem-based names (`feat/`, `fix/`, `exp/`). Verify repo path, branch, and SHA at session start.

## 4. Cross-Model Build Governance & Mandatory Fan-In
- **Roles:** **Gemini (Orchestrator & Integration Owner)** → **Parallel `GPT-6.3 Astra` Builders (Codex CLI)** → **Isolated Gemini Adversarial Reviewer** (fresh read-only context, zero chat history).
- **Parallelism law (No arbitrary cap):** Scale parallel `GPT-6.3 Astra` builders freely up to the number of **disjoint bounded subsystems** (`1` builder per subsystem/worktree once `schemas/` are frozen for the wave), enforcing:
  1. Zero overlapping file ownership within a wave.
  2. Every builder branch passes the isolated Gemini Adversarial Reviewer before merge.
  3. Orchestrator reconciles the whole wave onto `main` and runs full tests before launching the next wave (no unclassified leftover `.diff`s or branches).

## 5. Architecture & Hard Documentation Caps (CI-Enforced)
- Strictly acyclic **6 Bounded Subsystems (`B1`–`B6`)** sharing only passive `schemas/` — zero circular imports (including function-local imports and eager `__init__.py` re-exports).
- `PRODUCT.md`: `<= 4 KB` / `<= 60 lines` · `HANDOFF.md`: `<= 4 KB` / `<= 60 lines` · `PROGRESS.md`: `<= 8 KB` / `<= 100 lines` · `decisions/ADR-*.md`: `<= 3 KB` / `<= 40 lines`.
