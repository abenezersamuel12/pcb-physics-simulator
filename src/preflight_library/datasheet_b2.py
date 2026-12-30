"""Method B2. Page numbers are one-based. Never infer a column by cover order."""

from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
from typing import get_args
from collections.abc import Callable, Mapping

from schemas.errors import AssumptionViolation, HypothesisId, Verdict
from schemas.part_bundle import DatasheetSpec, SourceProvenance
from .parts_query import read_source, unique_keys


@dataclass(frozen=True)
class RoutedSheet:
    source: SourceProvenance
    scores: list[int]
    pages_routed: list[int]
    packages: dict[str, int | None]
    hazards: list[str]
    specs: list[DatasheetSpec]
    read_failed: bool = False
    package_dimensions_nm: dict[str, tuple[int, ...]] = field(default_factory=dict)
    mpn: str | None = None
    manufacturer: str | None = None
    visual_metadata_sha256: str | None = None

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


_THERMAL = r"\bR[ _]*theta[ _]*J(?:B\b|C\s*[_ (]*(?:bottom|bot)\)?)"
_TJ = r"(?:maximum\s+junction temperature|junction temperature(?: range)?,?\s*T[Jj]\b|T[Jj][ _]*(?:max|operating junction temperature))"
# A package family must be paired with a lead count. The number in
# a SOT outline (e.g. SOT-23) denotes geometry, not terminal count.
_FAMILY = r"(?:[A-Z]{0,3}(?:QFN|QFPN|QFP|DFN|BGA|LGA|SOP|CSP)|SOIC|SO(?=-)|[UW]?SON|[A-Z]{0,2}DIP)"
_COUNTED = re.compile(rf"\b({_FAMILY})[ -]?([1-9]\d{{0,3}})\b(?!\.\d|-\d)", re.I)
_OUTLINE = re.compile(r"\b(SOT-?\d+|(?:[A-Z]\d?-)?DFN\d{4})-([1-9]\d{0,3})\b", re.I)
_LEADS = re.compile(rf"\b([1-9]\d{{0,3}})[ -](?:pin|lead)s?[ \t]+({_FAMILY}|SOT-?\d+)\b", re.I)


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
    score = sum(weight for weight, pattern in _SIGNALS if re.search(pattern, page, re.I))
    # A package designation alone can route a page but shouldn't displace a ratings table.
    return score or (3 if _COUNTED.search(page) or _OUTLINE.search(page) else 0)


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
        labels = {
            family.upper() + ("-" if family.upper() == "SO" else "") + count: int(count)
            for family, count in _COUNTED.findall(header)
        }
        if labels:
            return labels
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
    generic = {}
    for i, page in enumerate(pages):
        page = _normalize(page)
        packages.update({code: n for code, n in _columns(page).items() if n})
        for code, count in re.findall(r"\b([A-Z]{3}) Package,\s*([1-9]\d{0,3})-Pin", page):
            packages[code] = int(count)
        for family, count in _COUNTED.findall(page):
            # Four digits on a flat package can encode its body dimensions.
            if len(count) == 4 and not family.upper().endswith(("BGA", "LGA")):
                continue
            family = family.upper()
            generic[family + ("-" if family == "SO" else "") + count] = int(count)
        for outline, count in _OUTLINE.findall(page):
            generic[outline.upper() + "-" + count] = int(count)
        # Lead-first descriptions in body comparison tables may refer to other devices.
        if i:
            continue
        for count, family in _LEADS.findall(page):
            family = family.upper()
            generic[family + ("-" if family.startswith("SOT") or family == "SO" else "") + count] = int(count)
    # A vendor's table can distinguish several variants of one JEDEC outline.
    # Do not mix less-specific aliases into the thermal column mapping.
    return packages or generic


def _compact(text):
    return re.sub(r"[- \t]", "", text).casefold()


def _mentions(text, package):
    # Match a whole package designation, never e.g. DFN10 in UDFN100.
    parts = re.findall(r"[A-Za-z]+|[0-9]+|[^A-Za-z0-9 \t-]+", package)
    pattern = r"[- \t]*".join(map(re.escape, parts))
    if pattern and re.search(r"(?<!\w)" + pattern + r"(?!\w)", text, re.I):
        return True
    return any(_compact(family + count) == _compact(package) for count, family in _LEADS.findall(text))


_DIMENSIONS = re.compile(
    r"(?i)(?<![\d.])(\d+(?:\.\d+)?)\s*(?:mm)?\s*[x×*]\s*(\d+(?:\.\d+)?)(?:\s*(?:mm)?\s*[x×*]\s*(\d+(?:\.\d+)?))?\s*mm\b"
)


def _dimensions(page, package, packages):
    for line in page.splitlines():
        if not _mentions(line, package) or any(_mentions(line, p) for p in packages if p != package):
            continue
        if re.search(r"(?i)land pattern|thermal pad|exposed pad|footprint", line):
            continue
        for m in _DIMENSIONS.finditer(line):
            dims = tuple(round(float(v) * 1e6) for v in m.groups() if v)
            if all(dims):
                yield dims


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
                    key = "r_theta_jb_k_per_w" if m[0].upper().endswith("JB") else "r_theta_jc_bot_k_per_w"
                    yield key, float(cell)
        # Explicit rating labels or an absolute-maximum table only.
        if re.search(_TJ, line, re.I) and (absolute or re.search("max", line, re.I)):
            if m := re.search(r"(?<![\d.-])([0-9]{3}(?:\.\d+)?)\s*K\b", line):
                yield "tj_max_k", float(m[1])
            elif m := re.search(r"(?<![\d.-])(\d{2,3}(?:\.\d+)?)\s*°?\s*C\b", line):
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


def _validate_package(package_name, pin_count):
    if package_name is not None and (not isinstance(package_name, str) or not package_name.strip()):
        raise ValueError("package_name must be a nonblank string")
    if pin_count is not None and (type(pin_count) is not int or pin_count <= 0):
        raise ValueError("pin_count must be a positive integer")


def _vision_fields(extractor, path, num, package):
    values = extractor(path, num, package)
    if not isinstance(values, Mapping):
        raise ValueError("vision_extractor must return a mapping")
    _validate_package(values.get("package_name"), values.get("pin_count"))
    return values


def visual_sidecar(path: Path) -> Path:
    local = path.with_name("visual_metadata.json")
    if not local.exists() and path.parent.name.lower() == "pdfs":
        return path.parent.parent / local.name
    return local


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


@lru_cache(maxsize=2)
def _decode_sidecar(data):
    return json.loads(data, object_pairs_hook=unique_keys, parse_constant=_reject_json_constant)


def _visual_record(path: Path, pdf_sha: str, expected_sha256: str | None):
    sidecar = visual_sidecar(path)
    if not sidecar.exists() and expected_sha256 is None:
        return None, None
    if not sidecar.is_file():
        raise AssumptionViolation(HypothesisId.H02, f"Missing visual metadata: {sidecar}")
    data = sidecar.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise AssumptionViolation(HypothesisId.H02, f"Visual metadata SHA-256 mismatch: {sidecar}")
    metadata = _decode_sidecar(data)
    version = metadata.get("schema_version")
    if version == "visual_datasheet_metadata.v1":
        records, key = metadata["records"], path.name
    elif version == "visual_datasheet_metadata_sha256.v2":
        records, key = metadata["records_by_sha256"], pdf_sha
    else:
        raise AssumptionViolation(HypothesisId.H02, f"Unsupported visual metadata schema: {sidecar}")
    if not isinstance(records, dict):
        raise ValueError("Expected a visual record mapping")
    if key not in records:
        return None, None
    record = records[key]
    if not isinstance(record, dict) or record.get("sha256", key) != pdf_sha:
        raise AssumptionViolation(HypothesisId.H02, f"Visual metadata SHA-256 mismatch for {path.name}")
    return record, digest


def _visual_notes(data):
    return [
        n
        for n in (data.get("engineering_notes") or [])
        if not re.search(r"(?i)R[ _]*theta[ _]*JA|junction.to.ambient", _normalize(n))
    ]


def _dielectric(value):
    return "C0G_NP0" if str(value).upper() in {"C0G", "NP0", "C0G/NP0"} else value


_VARIANT_METRICS = {
    "max_current_a",
    "max_voltage_v",
    "withstand_voltage_v",
    "operating_temp_min_k",
    "operating_temp_max_k",
    "tj_max_k",
}


def _validate_visual_ratings(data):
    for key in ("document_kind", "rating_scope"):
        if key in data and data[key] not in get_args(DatasheetSpec.model_fields[key].annotation):
            raise ValueError(f"Invalid {key}")
    voltage = data.get("withstand_voltage_v")
    if voltage is not None and not _valid("withstand_voltage_v", voltage):
        raise ValueError("Invalid withstand_voltage_v")
    variants = data.get("variant_ratings", {})
    if not isinstance(variants, dict):
        raise ValueError("Expected variant_ratings mapping")
    for mpn, metrics in variants.items():
        if not isinstance(mpn, str) or not mpn.strip() or not isinstance(metrics, dict) or not metrics:
            raise ValueError("Invalid variant_ratings entry")
        for metric, value in metrics.items():
            if metric not in _VARIANT_METRICS or not _valid(metric, value):
                raise ValueError(f"Invalid variant_ratings metric {metric} for {mpn}")


def _visual_sheet(source, record, digest, target, pins, ratings):
    """Bind each package only to its own page citations and measurements."""
    notes = []
    specs = []
    packages = {}
    mismatch = record["filename_matches_content"] is False
    common = dict(
        engineering_notes=_visual_notes(record),
        dielectric_class=_dielectric(record.get("dielectric_class", "na")),
    )
    # A package can override the document-level defaults below. Keep
    # withstand evidence independent of continuous operating limits.
    _validate_visual_ratings(record)
    for key in ("document_kind", "rating_scope", "withstand_voltage_v", "variant_ratings"):
        if key in record and not (key == "withstand_voltage_v" and record[key] is None):
            common[key] = record[key]
    if mismatch:
        notes.append(
            f"Filename/content mismatch for {source.source_path}: "
            + (record.get("mismatch_reason") or f"PDF identifies {record['manufacturer']} {record['mpn']}")
        )
    elif record["filename_matches_content"] is not True:
        raise ValueError("Expected boolean filename_matches_content")
    if record["is_part_datasheet"] is False:
        if ratings:
            raise ValueError("Thermal overrides require one resolved package")
        notes.append(record.get("component_type") or "Not a standalone part datasheet")
        if record.get("document_kind") and record["total_pages"] > 0:
            specs.append(
                DatasheetSpec(
                    pdf_provenance=source,
                    package_name=target or "unknown",
                    total_pages=record["total_pages"],
                    extraction_method="method_b2_hybrid_vision",
                    verdict=Verdict.FAILED if mismatch else Verdict.INCONCLUSIVE,
                    **common,
                )
            )
    elif record["is_part_datasheet"] is not True:
        raise ValueError("Expected boolean is_part_datasheet")
    else:
        allowed = DatasheetSpec.model_fields.keys() - {
            "pdf_provenance",
            "total_pages",
            "extraction_method",
            "pages_routed",
            "verdict",
        }
        selected = [
            p for p in record["packages"] if not target or _compact(p["package_name"]) == _compact(target)
        ]
        if ratings and len(selected) != 1:
            raise ValueError("Thermal overrides require one resolved package")
        for package in selected:
            _validate_visual_ratings(package)
            name = package["package_name"]
            if name in packages:
                raise ValueError(f"Duplicate visual package {name}")
            citations = package["page_citations"]
            pages = sorted({p for group in citations.values() for p in group})
            if not pages or any(type(p) is not int or not 1 <= p <= record["total_pages"] for p in pages):
                raise AssumptionViolation(
                    HypothesisId.H02, f"Invalid page citations for {source.source_path} {name}"
                )
            verdict = Verdict.VERIFIED
            pinout = package.get("pinout") or []
            numbers = {pin["pin_number"].strip().casefold() for pin in pinout}
            _validate_package(name, package.get("pin_count"))
            count = package.get("pin_count") or (len(numbers) or None)
            if len(numbers) != len(pinout) or (count and len(numbers) > count) or (pins and pins != count):
                notes.append(f"{name}: conflicting pin count")
                verdict = Verdict.INCONCLUSIVE
            fields = common | {key: package[key] for key in allowed & package.keys()}
            fields.update(pin_count=count, pinout=pinout)
            fields["engineering_notes"] = list(
                dict.fromkeys(common["engineering_notes"] + _visual_notes(package))
            )
            if "dielectric_class" in package:
                fields["dielectric_class"] = _dielectric(package["dielectric_class"])
            method = "method_b2_hybrid_vision"
            if ratings:
                notes.append(f"{name}: explicit thermal metadata for {sorted(ratings)}")
            for key, value in ratings.items():
                if fields.get(key) is None:
                    fields[key] = value
                    method = "manual_verified"
                elif fields[key] != value:
                    raise AssumptionViolation(
                        HypothesisId.H02, f"{source.source_path} {name}: conflicting {key}"
                    )
            specs.append(
                DatasheetSpec(
                    pdf_provenance=source,
                    total_pages=record["total_pages"],
                    extraction_method=method,
                    pages_routed=pages,
                    verdict=Verdict.FAILED if mismatch else verdict,
                    **fields,
                )
            )
            packages[name] = count
        if not packages:
            notes.append("No matching visual package")
        elif len(packages) > 1:
            notes.append("Multiple packages: " + ", ".join(sorted(packages)))
    return RoutedSheet(
        source,
        [],
        sorted({p for s in specs for p in s.pages_routed}),
        packages,
        notes,
        specs,
        read_failed=mismatch,
        mpn=record["mpn"],
        manufacturer=record["manufacturer"],
        visual_metadata_sha256=digest,
    )


def extract_datasheet(
    path: str | Path,
    provenance: SourceProvenance | None = None,
    *,
    package_name: str | None = None,
    pin_count: int | None = None,
    target_package: str | None = None,
    expected_pin_count: int | None = None,
    thermal_ratings: Mapping[str, float] | None = None,
    vision_extractor: Callable[[Path, int, str], Mapping] | None = None,
    visual_metadata_sha256: str | None = None,
) -> RoutedSheet:
    """Ingest only a content-bound visual record or explicit manual ratings."""
    if vision_extractor is not None:
        raise ValueError("vision_extractor retired; supply visual_metadata.json")
    _validate_package(package_name, pin_count)
    _validate_package(target_package, expected_pin_count)
    ratings = {} if thermal_ratings is None else dict(thermal_ratings)
    for key, value in ratings.items():
        if key not in {"r_theta_jc_bot_k_per_w", "r_theta_jb_k_per_w", "tj_max_k"} or not _valid(key, value):
            raise ValueError(f"Invalid thermal rating {key}")
    if pin_count is not None and package_name is None and target_package is None:
        raise ValueError("pin_count requires package_name")
    path = Path(path)
    raw = path.read_bytes()
    record, digest = _visual_record(path, hashlib.sha256(raw).hexdigest(), visual_metadata_sha256)
    _, source = read_source(path, provenance, data=raw)
    target = target_package or package_name
    if record is not None:
        return _visual_sheet(source, record, digest, target, expected_pin_count or pin_count, ratings)
    if ratings and not target:
        raise ValueError("Thermal overrides require one resolved package")
    notes = (
        ["Explicit manual thermal ratings without visual metadata"]
        if ratings
        else ["visual_metadata_missing: run scripts/luna_pdf_reader.py (pdftotext retired)"]
    )
    total = None
    if raw.startswith(b"%PDF-"):
        try:
            info = subprocess.run(["pdfinfo", "-"], input=raw, capture_output=True, timeout=15)
            match = re.search(rb"(?m)^Pages:\s*(\d+)", info.stdout)
            if not info.returncode and match:
                total = int(match[1])
        except (OSError, subprocess.TimeoutExpired):
            pass
    if not total:
        notes.append("Page count unavailable; total_pages=1 is the schema minimum")
    spec = DatasheetSpec(
        pdf_provenance=source,
        package_name=target or "unknown",
        total_pages=total or 1,
        pin_count=pin_count,
        extraction_method="manual_verified" if ratings else "method_b2_hybrid_vision",
        verdict=Verdict.VERIFIED if ratings else Verdict.INCONCLUSIVE,
        engineering_notes=notes,
        **ratings,
    )
    return RoutedSheet(
        source, [], [], {spec.package_name: pin_count}, notes, [spec], visual_metadata_sha256=digest
    )


def _legacy_text_fixture(
    path,
    text,
    *,
    package_name=None,
    pin_count=None,
    target_package=None,
    expected_pin_count=None,
    vision_extractor=None,
):
    """Exercise the old parser on supplied unit-test text only. Never open a PDF reader."""
    _, source = read_source(path, None)
    pages = [_normalize(s) for s in text.decode(errors="replace").removesuffix("\f").split("\f")]
    scores = [score_page(p) for p in pages]
    ranked = sorted((i for i, s in enumerate(scores, 1) if s >= 3), key=lambda i: -scores[i - 1])
    routed = sorted(ranked[: max(1, len(pages) * 3 // 10)])
    packages = _packages(pages)
    hazards = []
    confirmed_target = False
    if target_package:
        matches = [p for p in packages if _compact(p) == _compact(target_package)]
        if packages and not matches:
            return RoutedSheet(
                source, scores, routed, {}, ["Target package absent from datasheet packages"], []
            )
        package_name = matches[0] if matches else target_package
        if not any(_mentions(pages[num - 1], package_name) for num in routed):
            return RoutedSheet(source, scores, routed, {}, ["Target package absent from routed pages"], [])
        # Only corroborated package/count pairs can qualify on identity
        # alone. A supplied count is a constraint, never PDF evidence.
        observed = {
            count
            for num in routed
            for label, count in _packages([pages[num - 1]]).items()
            if _compact(label) == _compact(package_name)
        }
        pin_count = expected_pin_count or pin_count
        if len(observed) > 1 or (pin_count and observed and pin_count not in observed):
            return RoutedSheet(
                source, scores, routed, {}, ["Target pin count conflicts with routed pages"], []
            )
        if observed:
            confirmed_target = True
            pin_count = next(iter(observed))
        if pin_count and package_name in packages and packages[package_name] != pin_count:
            return RoutedSheet(source, scores, routed, {}, ["Target pin count conflicts with datasheet"], [])
    if package_name and pin_count:
        if package_name in packages and packages[package_name] != pin_count:
            raise ValueError("Pin count conflicts with datasheet")
        packages[package_name] = pin_count

    discovered = {}
    if vision_extractor is not None and not packages:
        # Cache each response so discovery neither repeats vision calls nor
        # transfers one package's measurements to another.
        conflicts = set()
        for num in routed:
            values = _vision_fields(vision_extractor, path, num, package_name or "")
            name = values.get("package_name") or package_name
            pins = values.get("pin_count", pin_count)
            if name is None or pins is None:
                continue
            name = name.strip()
            if package_name and package_name != name:
                continue
            if (name in packages and packages[name] != pins) or (pin_count is not None and pins != pin_count):
                conflicts.add(name)
                continue
            packages[name] = pins
            discovered[num] = (name, values)
        for name in sorted(conflicts):
            packages.pop(name, None)
            hazards.append(f"{name}: conflicting pin count")
    if len(packages) > 1:
        hazards.append("Multiple packages: " + ", ".join(sorted(packages)))
        for page in pages:
            columns = list(_columns(page))
            if columns and all(code in pages[0] for code in columns):
                cover = sorted(columns, key=pages[0].index)
                if cover != columns:
                    hazards.append(f"Cover order {cover} differs from thermal table {columns}")
        cover_text = _compact(pages[0])
        missing = [p for p in packages if _compact(p) not in cover_text]
        if missing:
            hazards.append("Body packages absent from cover: " + ", ".join(sorted(missing)))
    if not packages:
        hazards.append("Unresolved package or pin count")
    specs = []
    dimensions = {}
    for package, pins in packages.items():
        if package_name and package != package_name:
            continue
        if expected_pin_count and expected_pin_count != pins:
            hazards.append(f"{package}: conflicting pin count")
            continue
        fields = {}
        dims = set()
        conflicts = set()
        for num in routed:
            page = pages[num - 1]
            columns = _columns(page)
            present = [p for p in packages if _mentions(page, p)]
            if present == [package] and len(packages) == 1 and target_package:
                # Separate package headings and body-size lines are common
                # in single-package module drawings.
                for line in page.splitlines():
                    if re.search(
                        r"(?i)\b(?:physical dimensions?|body size|module dimensions?|package dimensions?)\b",
                        line,
                    ):
                        dims.update(_dimensions(f"{package} {line}", package, packages))
            dims.update(_dimensions(page, package, packages))
            if num in discovered and discovered[num][0] != package:
                continue
            specific = len(packages) == 1 or present == [package]
            for key, value in _fields(page, package):
                shared = key in {"max_voltage_v", "tj_max_k", "max_current_a"} and not present
                if not specific and not shared and not (key.startswith("r_theta") and package in columns):
                    continue
                if key in fields and fields[key] != value:
                    conflicts.add(key)
                fields[key] = value
            if vision_extractor is not None:
                if discovered and num not in discovered:
                    continue
                values = (
                    discovered[num][1] if discovered else _vision_fields(vision_extractor, path, num, package)
                )
                for key in values.keys() & _ALLOWED:
                    if not _valid(key, values[key]):
                        continue
                    if key in fields and fields[key] != values[key]:
                        conflicts.add(key)
                    fields[key] = values[key]
        if len(dims) == 1:
            dimensions[package] = size = dims.pop()
            if len(size) == 3:
                if "height_nm" in fields and fields["height_nm"] != size[2]:
                    conflicts.add("height_nm")
                fields["height_nm"] = size[2]
        elif dims:
            hazards.append(f"{package}: ambiguous package dimensions")
        extracted_fields = bool(fields)
        method = "method_b2_hybrid_vision" if vision_extractor is not None else "structured_text_routed"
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
                extraction_method=method,
                verdict=Verdict.VERIFIED
                if (extracted_fields or confirmed_target or (target_package and package in dimensions))
                and not conflicts
                and routed
                else Verdict.INCONCLUSIVE,
                **fields,
            )
        )
    if target_package:
        packages = {s.package_name: s.pin_count for s in specs}
    return RoutedSheet(source, scores, routed, packages, hazards, specs, package_dimensions_nm=dimensions)
