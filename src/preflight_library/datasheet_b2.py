"""Method B2. Page numbers are one-based. Never infer a column by cover order."""

from dataclasses import dataclass
import math
from pathlib import Path
import re
import shutil
import subprocess
from collections.abc import Callable

from schemas.errors import InfraViolation, InfraViolationCode, Verdict
from schemas.part_bundle import DatasheetSpec, SourceProvenance
from .parts_query import read_source, receipt


@dataclass(frozen=True)
class RoutedSheet:
    source: SourceProvenance
    scores: list[int]
    pages_routed: list[int]
    packages: dict[str, int]
    hazards: list[str]
    specs: list[DatasheetSpec]
    read_failed: bool = False

    @property
    def verdict(self):
        if self.read_failed or any(s.verdict == Verdict.FAILED for s in self.specs):
            return Verdict.FAILED
        if self.specs and all(s.verdict == Verdict.VERIFIED for s in self.specs):
            return Verdict.VERIFIED
        return Verdict.INCONCLUSIVE


def _normalize(s):
    return (
        s.replace("θ", "theta")
        .replace("Θ", "theta")
        .replace("", "°")
        .replace("−", "-")
        .replace("–", "-")
        .replace("Ω", "Ω")
    )


_THERMAL = r"\bR[ _]*theta[ _]*J(?:B|C\s*[_ (]*(?:bottom|bot)\)?)"
_TJ = r"(?:maximum\s+junction temperature|junction temperature(?: range)?,?\s*T[Jj]\b|T[Jj][ _]*(?:max|operating junction temperature))"
_SIGNALS = [
    (10, r"\bR[ _]*theta[ _]*J[BC]"),
    (6, _TJ),
    (4, r"absolute maximum ratings|thermal (?:metric|information)"),
    (5, r"\b(?:V[ _]?max|I[ _]?max|RDS[ _(]*on|ESR)\b|maximum (?:DC )?(?:current|voltage)"),
    (
        6,
        r"(?:module|package) (?:outline|dimensions)|mechanical (?:data|dimensions)|max(?:imum)? height|body height",
    ),
    (
        3,
        r"\b\d+[- ](?:pins?|leads?)\b|size\s*:.*mm|dimensions\s*:?\s*\d+.*mm|mechanical (?:drawing|specification)|(?:current|voltage) rating|rated voltage|number of contacts",
    ),
]


def score_page(page: str) -> int:
    page = _normalize(page)
    return sum(weight for weight, pattern in _SIGNALS if re.search(pattern, page, re.I))


def _header(lines, i):
    """Read one table's package order without borrowing a footer or later table."""
    headers = [lines[i]]
    if i > 0 and not re.search(_THERMAL, lines[i - 1], re.I):
        headers.append(lines[i - 1])
    if (
        i + 1 < len(lines)
        and "THERMAL METRIC" not in lines[i + 1].upper()
        and not re.search(_THERMAL, lines[i + 1], re.I)
    ):
        headers.append(lines[i + 1])
    counts = []
    for offset, row in enumerate(lines[i : i + 5]):
        if counts or re.search(_THERMAL, row, re.I) or (offset and "THERMAL METRIC" in row.upper()):
            break
        counts = [int(n) for n in re.findall(r"(\d+)[ -]+PINS?\b", row, re.I)]
    candidates = []
    for header in headers:
        codes = [
            c
            for c in re.findall(r"\b[A-Z]{3}\b", re.sub(r"\([^)]*\)", "", header))
            if c not in {"PCB", "EVM", "SOT", "SON", "BGA", "MAX", "MIN", "TYP"}
        ]
        if codes and len(set(codes)) == len(codes) and len(counts) in (0, 1, len(codes)):
            candidates.append(codes)
    if not candidates:
        return {}
    codes = max(candidates, key=len)
    # A named column can be located even if pin counts are given on a different page.
    if not counts:
        return dict.fromkeys(codes)
    return dict(zip(codes, counts * len(codes) if len(counts) == 1 else counts))


def _columns(page):
    lines = _normalize(page).splitlines()
    columns = {}
    for i, line in enumerate(lines):
        if "THERMAL METRIC" in line.upper():
            columns.update(_header(lines, i))
    return columns


def _packages(pages):
    packages = {}
    for page in pages:
        packages.update({code: n for code, n in _columns(page).items() if n})
        for code, count in re.findall(r"\b([A-Z]{3}) Package,\s*(\d+)-Pin", page):
            packages[code] = int(count)
        for code, count in re.findall(
            r"\b(U?DFN|MSOP|WQFN|UQFN|VFQFPN|UFQFPN|WLCSP|SOIC)[ -]?(\d{1,2})\b", page
        ):
            if int(count) > 0:
                packages[code + count] = int(count)
    cover = pages[0]
    for n, sot in re.findall(r"(?i)\b(\d+)-pin (SOT-\d+)\b", cover):
        packages[sot] = int(n)
    for code, n in re.findall(r"\b(SO|U-DFN\d+)-(\d+)\b", cover):
        packages[f"{code}-{n}"] = int(n)
    for code, n in re.findall(r"\b(X\d-DFN\d{4}-(\d+))\b", cover):
        packages[code] = int(n)
    if "Pin Assignments" in cover and re.search(r"1\s+6\s+Vcc", cover, re.I):
        for code in re.findall(r"\bSOT(?:26|363|563)\b", cover):
            packages[code] = 6
    if m := re.search(r"(?i)SIM card connector,.*?([0-9]+) pin", cover):
        packages["SIM"] = int(m[1])
    if "MSOP" in cover and "DFN10" in packages and "10-Lead" in cover:
        packages["MSOP10"] = 10
    for page in pages:
        if m := re.search(r"The module has (\d+) pins\.", page, re.I):
            packages["Module"] = int(m[1])
        if m := re.search(r"module provides (\d+) pins, including .*LGA pins", page, re.I):
            packages["LGA"] = int(m[1])
    return packages


def _candidates(page, package):
    columns = None
    absolute = False
    lines = _normalize(page).splitlines()
    for i, line in enumerate(lines):
        if "THERMAL METRIC" in line.upper():
            columns = _header(lines, i)
        if re.search("absolute maximum ratings", line, re.I):
            absolute = True
        if re.search("recommended operating|electrical characteristics", line, re.I):
            absolute = False
        if re.search(r"(?i)R[ _]*theta[ _]*JA|junction.to.ambient", line):
            continue
        if m := re.search(_THERMAL, line, re.I):
            cells = re.sub(r"\(\s*\d+\s*\)", " ", line[m.end() :]).replace("|", " ")
            values = re.findall(r"(?<!\S)(?:N/A|NA|—|--?|\d+(?:\.\d+)?)(?=\s|°|$)", cells, re.I)
            names = list(columns or {}) or [package]
            if package in names and len(values) == len(names):
                cell = values[names.index(package)]
                if cell[0].isdigit() and float(cell) > 0:
                    key = "r_theta_jb_k_per_w" if m[0].upper().endswith("B") else "r_theta_jc_bot_k_per_w"
                    yield key, float(cell)
        # Explicit rating labels or an absolute-maximum table only.
        if re.search(_TJ, line, re.I) and (absolute or re.search("max", line, re.I)):
            if m := re.search(r"\+?\s*(\d{2,3}(?:\.\d+)?)\s*°?\s*C\b", line):
                if 0 < float(m[1]) < 326:
                    yield "tj_max_k", round(float(m[1]) + 273.15, 5)
        if re.search(r"^\s*V[ _]?max\b|maximum (?:supply |input )?voltage", line, re.I) or (
            absolute
            and re.search(
                r"^\s*(?:(?:V(?:IN|DD\d*|CC)(?:\(A\), VCC\(B\))?\s+)?(?:power )?(?:supply|input) voltage|Any pin with respect to ground)",
                line,
                re.I,
            )
        ):
            if m := re.search(r"(?<![\w.+-])\+?(\d+(?:\.\d+)?)\s*V\s*$", line):
                yield "max_voltage_v", float(m[1])
        if m := re.search(r"(?i)\bvoltage rating:\s*(\d+(?:\.\d+)?)\s*V\b", line):
            yield "max_voltage_v", float(m[1])
        if m := re.search(r"(?i)\bcurrent rating:\s*(\d+(?:\.\d+)?)\s*A\b", line):
            yield "max_current_a", float(m[1])
        if re.search(r"\bI[ _]?max\b|maximum (?:DC )?current", line, re.I):
            if m := re.search(r"(\d+(?:\.\d+)?)\s*(m?)A\s*$", line):
                yield "max_current_a", float(m[1]) * (0.001 if m[2] else 1)
        if m := re.search(
            r"\b(?i:(ESR|RDS[ _(]*on\)?))\s*[:=]?\s*(\d+(?:\.\d+)?)\s*([mkM]?)(?i:Ω|ohms?)", line
        ):
            scale = {"": 1, "m": 1e-3, "k": 1e3, "M": 1e6}[m[3]]
            yield ("esr_ohm" if m[1].upper() == "ESR" else "rds_on_ohm"), float(m[2]) * scale
        if m := re.search(
            r"(?i)(\d+(?:\.\d+)?)\s*mm\s*max(?:imum)? height|(?:body height|maximum height|height|profile)\s*[:=]?\s*(\d+(?:\.\d+)?)\s*mm",
            line,
        ):
            yield "height_nm", round(float(m[1] or m[2]) * 1e6)


def _valid(key, value):
    if type(value) not in (float, int) or not math.isfinite(value):
        return False
    if key == "tj_max_k":
        return 273.15 < value < 600
    if key == "height_nm":
        return type(value) is int and value >= 0
    if key in {"esr_ohm", "nominal_resistance_ohm"}:
        return value >= 0
    return value > 0


def _fields(page, package):
    for key, value in _candidates(page, package):
        if _valid(key, value):
            yield key, value


_ALLOWED = {
    k
    for k in DatasheetSpec.model_fields
    if k.endswith(("_ohm", "_k_per_w", "_k", "_nm", "_a", "_v", "_h", "_f"))
}


def extract_datasheet(
    path: str | Path,
    provenance: SourceProvenance | None = None,
    *,
    package_name: str | None = None,
    pin_count: int | None = None,
    vision_extractor: Callable[[Path, int, str], dict] | None = None,
) -> RoutedSheet:
    """Callback receives (PDF path, page number, target package), returning SI fields."""
    path = Path(path)
    raw, source = read_source(path, provenance)
    binary = shutil.which("pdftotext")
    if not binary:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, "pdftotext unavailable")
    try:
        run = subprocess.run(
            [binary, "-layout", "-enc", "UTF-8", "-", "-"], input=raw, capture_output=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, str(exc)) from exc
    receipt(source, "pages.txt", run.stdout)
    receipt(source, "pdftotext.log", run.stderr)
    if run.returncode:
        return RoutedSheet(
            source,
            [],
            [],
            {},
            ["pdftotext failed: " + run.stderr.decode(errors="replace").strip()],
            [],
            read_failed=True,
        )
    pages = [_normalize(s) for s in run.stdout.decode(errors="replace").removesuffix("\f").split("\f")]
    scores = [score_page(p) for p in pages]
    ranked = sorted((i for i, s in enumerate(scores, 1) if s >= 3), key=lambda i: -scores[i - 1])
    routed = sorted(ranked[: max(1, len(pages) * 3 // 10)])
    packages = _packages(pages)
    hazards = []
    if len(packages) > 1:
        hazards.append("Multiple packages: " + ", ".join(sorted(packages)))
        for page in pages:
            columns = list(_columns(page))
            if columns and all(code in pages[0] for code in columns):
                cover = sorted(columns, key=pages[0].index)
                if cover != columns:
                    hazards.append(f"Cover order {cover} differs from thermal table {columns}")
        missing = [
            p for p in packages if p.replace("-", "") not in pages[0].replace("-", "").replace(" ", "")
        ]
        if missing:
            hazards.append("Body packages absent from cover: " + ", ".join(sorted(missing)))
    if package_name and pin_count:
        if package_name in packages and packages[package_name] != pin_count:
            raise ValueError("Pin count conflicts with datasheet")
        packages[package_name] = pin_count
    if not packages:
        hazards.append("Unresolved package or pin count")
    specs = []
    for package, pins in packages.items():
        if package_name and package != package_name:
            continue
        fields = {}
        conflicts = set()
        for num in routed:
            page = pages[num - 1]
            columns = _columns(page)
            compact = page.replace("-", "").replace(" ", "")
            present = [p for p in packages if p.replace("-", "") in compact]
            specific = len(packages) == 1 or present == [package]
            for key, value in _fields(page, package):
                shared = key in {"max_voltage_v", "tj_max_k", "max_current_a"} and not present
                if not specific and not shared and not (key.startswith("r_theta") and package in columns):
                    continue
                if key in fields and fields[key] != value:
                    conflicts.add(key)
                fields[key] = value
            if vision_extractor:
                values = vision_extractor(path, num, package)
                for key in values.keys() & _ALLOWED:
                    if not _valid(key, values[key]):
                        continue
                    if key in fields and fields[key] != values[key]:
                        conflicts.add(key)
                    fields[key] = values[key]
        for key in sorted(conflicts):
            fields.pop(key)
            hazards.append(f"{package}: conflicting {key}")
        specs.append(
            DatasheetSpec(
                pdf_provenance=source,
                package_name=package,
                pin_count=pins,
                pages_routed=routed,
                total_pages=len(pages),
                extraction_method="method_b2_hybrid_vision" if vision_extractor else "structured_text_routed",
                verdict=Verdict.VERIFIED if fields and not conflicts else Verdict.INCONCLUSIVE,
                **fields,
            )
        )
    return RoutedSheet(source, scores, routed, packages, hazards, specs)
