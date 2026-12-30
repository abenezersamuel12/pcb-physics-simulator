#!/usr/bin/env python3
"""Print current inventory facts or update only the marked handoff block and ADR range."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADR_RANGE = re.compile(r"ADR-(\d+)\.\.(?:ADR-)?(\d+)")
START = "<!-- begin generated inventory -->"
END = "<!-- end generated inventory -->"


def decision_numbers(root: Path) -> list[int]:
    return sorted(
        int(match[1])
        for path in (root / "decisions").glob("ADR-*.md")
        if (match := re.fullmatch(r"ADR-(\d+)", path.stem))
    )


def inventory(root: Path, data_dir: Path) -> str:
    numbers = decision_numbers(root)
    raw = json.loads((root / "pcb-data/manifest.json").read_text())
    catalog = json.loads((data_dir / "parts_library/catalog_manifest.json").read_text())
    loc = sum(len(p.read_bytes().splitlines()) for p in (root / "src").rglob("*.py"))
    return "\n".join(
        [
            START,
            "## Current checkout inventory",
            "",
            f"- {len(numbers)} decisions (`ADR-{numbers[0]:03}..{numbers[-1]:03}`) and {loc:,} physical Python lines under `src/`.",
            f"- The raw manifest covers {raw['combined_total_files']:,} files "
            f"({raw['combined_total_bytes']:,} bytes), including "
            f"{raw['total_files']:,} active curated files ({raw['total_bytes']:,} bytes) and "
            f"{raw['staging_total_files']:,} staging archive files ({raw['staging_total_bytes']:,} bytes).",
            f"- Parts catalog lists {catalog['total_parts']:,} parts ({catalog['verified_parts']:,} VERIFIED, "
            f"{catalog['failed_parts']:,} FAILED, {catalog['inconclusive_parts']:,} INCONCLUSIVE).",
            END,
        ]
    )


def refresh(root: Path, data_dir: Path, write: bool) -> str:
    block = inventory(root, data_dir)
    if write:
        path = root / "HANDOFF.md"
        text = path.read_text()
        if START in text or END in text:
            if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
                raise ValueError("Invalid inventory markers in HANDOFF.md")
            text = text[: text.index(START)] + block + text[text.index(END) + len(END) :]
        else:
            head, sep, tail = text.partition("\n## ")
            text = head.rstrip() + "\n\n" + block + "\n" + sep + tail
        last = decision_numbers(root)[-1]
        path.write_text(ADR_RANGE.sub(lambda m: f"ADR-{m[1]}..{last:03}", text))
    return block


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "pcb-data")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    print(refresh(ROOT, args.data_dir, args.write))
