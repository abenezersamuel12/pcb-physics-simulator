# `pcb-data/` — Single-Folder Datasets, Boards & Verified Parts Library

Per **ADR-004 (Option A)**, all raw commercial boards, real lab-hardware corpora, and verified component models (official + unofficial R&D sources) live right here inside `blank-slate-pcb-simulator/pcb-data/`.

- Heavy binary/board/PDF/model files are `.gitignore`d to keep Git operations instant.
- `pcb-data/manifest.json` (committed to Git) tracks exact SHA-256 checksums, provenance tags, and verification status for every curated asset.
- Populated in Milestone 1 via selective smart-agent salvage from the 6 frozen legacy directories.
