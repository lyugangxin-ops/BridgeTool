"""LM71 on one track: static position scan and linear influence-line option."""
from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from .apdl_generator import (
    APDLGenerationRequest, resolve_rail_coordinates, Rail, ensure_rail_node_file, read_rail_nodes,
)
from .mapdl_runner import MAPDLRunRequest, MAPDLRunner, bridge_tool_analysis_stop_requested
from .result_paths import analysis_root
from .lm71_sections import Section, channels, read_sections, require_dpf, signed_ratio, traffic_values
from .lm71_excel import export_lm71_excel
from .lm71_lastfalls import Lastfall, compare_uz, selection_values

AXLE_LOAD_KN = 250.0
UDL_KN_M = 80.0
AXLE_OFFSETS_M = (0.0, 1.6, 3.2, 4.8)
GAP_LEFT_M = 0.8
GAP_RIGHT_M = 5.6
MAX_POSITIONS = 10000


@dataclass(frozen=True)
class LM71Request:
    bridge_model: Path
    output_dir: Path
    track: str = "track1"
    nodes: tuple[int, ...] = (662, 2134)
    dx_m: float = 0.25
    mode: str = "direct"
    alpha: float = 1.0
    phi: float = 1.0
    phi_basis: str = "characteristic"
    determinant_length_m: float | None = None
    hslm_uz_mm: tuple[float | None, ...] = ()
    executable: Path | None = None
    processors: int = 1
    sections: tuple[Section, ...] = ()
    hslm_rsts: tuple[Path, ...] = ()
    hslm_cases: tuple[Lastfall, ...] = ()
    compare_displacement: bool = True
    vm_components: tuple[str, ...] = ("v", "m")
    beam_selection: dict | None = None


@dataclass(frozen=True)
class Placement:
    first_axle_m: float | None
    axles_m: tuple[float, ...]
    udl_intervals_m: tuple[tuple[float, float], ...]


def dynamic_factor(length_m: float, variant: int) -> float:
    if not math.isfinite(length_m) or length_m <= 0.04 or variant not in (2, 3):
        raise ValueError("Für Φ₂/Φ₃ eine gültige maßgebende Länge LΦ eingeben.")
    a, b, upper = {2: (1.44, 0.82, 1.67), 3: (2.16, 0.73, 2.0)}[variant]
    return min(upper, max(1.0, a / (math.sqrt(length_m) - 0.2) + b))


def validate(request: LM71Request) -> None:
    if not request.bridge_model.is_file() or not request.bridge_model.suffix:
        raise ValueError("Bitte ein vorhandenes APDL-Brückenmodell mit Dateiendung auswählen.")
    if any(c in str(request.bridge_model) for c in ("'", "\n", "\r")):
        raise ValueError("Der Modellpfad darf kein einfaches Anführungszeichen enthalten.")
    from .track_detection import track_coordinates
    track_coordinates(request.bridge_model, request.track, require_confirmed=True)
    if request.mode not in {"direct", "influence"}:
        raise ValueError("Unbekannte LM71-Auswertung.")
    if (len(request.nodes) > 16 or len(set(request.nodes)) != len(request.nodes)
            or any(type(n) is not int or n <= 0 for n in request.nodes)):
        raise ValueError("Bitte höchstens 16 unterschiedliche positive Knoten-IDs angeben.")
    if not request.nodes and not request.sections:
        raise ValueError("Bitte mindestens einen Kontrollknoten oder Balkenschnitt angeben.")
    if (len(request.sections) > 16 or len(set(request.sections)) != len(request.sections)
            or any(type(s.element) is not int or s.element <= 0 or s.end not in ("I", "J")
                   for s in request.sections)):
        raise ValueError("Bitte höchstens 16 unterschiedliche Balkenschnitte angeben.")
    if request.sections and (not request.vm_components or not set(request.vm_components) <= {"v", "m"}):
        raise ValueError("V/M-Ergebnisgrößen auswählen.")
    if request.sections and request.mode != "direct":
        raise ValueError("Für V/M bitte die direkte LM71-Auswertung wählen.")
    if request.hslm_rsts and ((not request.sections and not request.hslm_cases) or len(set(request.hslm_rsts)) != len(request.hslm_rsts)
            or any(p.suffix.lower() != ".rst" or not p.is_file() for p in request.hslm_rsts)):
        raise ValueError("Für HSLM bitte vorhandene, unterschiedliche RST-Dateien und Balkenschnitte wählen.")
    if request.hslm_cases:
        track, nodes, _ = selection_values(request.hslm_cases)
        if track != request.track or (request.compare_displacement and not set(nodes) <= set(request.nodes)):
            raise ValueError("Gleis und UZ-Kontrollknoten müssen zu den ausgewählten Lastfällen passen.")
        if tuple(c.rst for c in request.hslm_cases) != request.hslm_rsts or request.hslm_uz_mm:
            raise ValueError("Automatische Lastfallwerte nicht mit manuellen HSLM-Werten mischen.")
    if not math.isfinite(request.dx_m) or request.dx_m <= 0:
        raise ValueError("Ortsinkrement Δs muss positiv sein.")
    if any(not math.isfinite(x) or x <= 0 for x in (request.alpha, request.phi)):
        raise ValueError("α und Φ müssen positiv sein.")
    if request.hslm_uz_mm and len(request.hslm_uz_mm) != len(request.nodes):
        raise ValueError("HSLM-Werte müssen der Reihenfolge der Knoten entsprechen.")
    if any(x is not None and (not math.isfinite(x) or x <= 0) for x in request.hslm_uz_mm):
        raise ValueError("HSLM-Vergleichswerte als positive Absenkungsbeträge in mm eingeben.")


def scan_positions(stations: Sequence[float], dx: float) -> list[float]:
    """Include entry/exit and breakpoints as well as a uniform position grid."""
    start, end = stations[0] - GAP_RIGHT_M, stations[-1] + GAP_LEFT_M
    n = math.ceil((end - start) / dx)
    if n + 1 > MAX_POSITIONS:
        raise ValueError("Mehr als 10.000 Stellungen. Bitte ein größeres Δs wählen.")
    values = {round(min(end, start + i * dx), 10) for i in range(n + 1)}
    offsets = (-GAP_LEFT_M, *AXLE_OFFSETS_M, GAP_RIGHT_M)
    for x in (stations[0], stations[-1]):
        values.update(round(x - offset, 10) for offset in offsets)
    if len(values) > MAX_POSITIONS:
        raise ValueError("Mehr als 10.000 Stellungen. Bitte ein größeres Δs wählen.")
    return sorted(values)


def placement(first_axle: float | None, lo: float, hi: float) -> Placement:
    if first_axle is None:
        return Placement(None, (), ((lo, hi),))
    axles = tuple(
        min(hi, max(lo, first_axle + offset))
        for offset in AXLE_OFFSETS_M
        if lo - 1e-9 <= first_axle + offset <= hi + 1e-9
    )
    extents = ((lo, min(hi, first_axle - GAP_LEFT_M)), (max(lo, first_axle + GAP_RIGHT_M), hi))
    return Placement(first_axle, axles, tuple((a, b) for a, b in extents if b > a))


def nodal_loads(rails: Sequence[Rail], state: Placement) -> dict[int, float]:
    """Exact segment integration of the existing linear load split; returns FZ kN."""
    xs = rails[0].stations
    weights = [0.0] * len(xs)

    for x in state.axles_m:
        i = max(0, min(len(xs) - 2, bisect.bisect_right(xs, x) - 1))
        w = (x - xs[i]) / (xs[i + 1] - xs[i])
        weights[i] += AXLE_LOAD_KN * (1.0 - w)
        weights[i + 1] += AXLE_LOAD_KN * w
    for a, b in state.udl_intervals_m:
        i = max(0, bisect.bisect_right(xs, a) - 1)
        while i < len(xs) - 1 and xs[i] < b:
            l, r = xs[i], xs[i + 1]
            aa, bb = max(a, l), min(b, r)
            if bb > aa:
                load = UDL_KN_M * (bb - aa)
                w = ((aa + bb) / 2.0 - l) / (r - l)
                weights[i] += load * (1.0 - w)
                weights[i + 1] += load * w
            i += 1
    result: dict[int, float] = {}
    for rail in rails:
        for node, load in zip(rail.node_ids, weights, strict=True):
            if load:
                result[node] = result.get(node, 0.0) + load / len(rails)
    return result


class Influence:
    """Piecewise linear ordinate in mm/kN and its positive-part integral."""

    def __init__(self, xs: Sequence[float], values: Sequence[float]) -> None:
        self.xs, self.values = xs, values
        self.ranges: list[tuple[float, float]] = []
        self.prefix = [0.0]
        for l, r, u, v in zip(xs, xs[1:], values, values[1:]):
            interval = self._positive(l, r, u, v)
            if interval:
                a, b = interval
                if self.ranges and a == self.ranges[-1][1]:
                    self.ranges[-1] = self.ranges[-1][0], b
                else:
                    self.ranges.append(interval)
                self.prefix.append(self.prefix[-1] + (b - a) * (self.value(a) + self.value(b)) / 2.0)
            else:
                self.prefix.append(self.prefix[-1])

    @staticmethod
    def _positive(l: float, r: float, u: float, v: float) -> tuple[float, float] | None:
        if u <= 0 and v <= 0:
            return None
        if u >= 0 and v >= 0:
            return l, r
        root = l + (r - l) * u / (u - v)
        return (l, root) if u > 0 else (root, r)

    def index(self, x: float) -> int:
        return max(0, min(len(self.xs) - 2, bisect.bisect_right(self.xs, x) - 1))

    def value(self, x: float) -> float:
        i = self.index(x)
        w = (x - self.xs[i]) / (self.xs[i + 1] - self.xs[i])
        return (1.0 - w) * self.values[i] + w * self.values[i + 1]

    def integral(self, x: float) -> float:
        i = self.index(x)
        l = self.xs[i]
        interval = self._positive(l, x, self.values[i], self.value(x))
        if interval is None:
            return self.prefix[i]
        a, b = interval
        return self.prefix[i] + (b - a) * (self.value(a) + self.value(b)) / 2.0

    def response(self, state: Placement) -> float:
        return (AXLE_LOAD_KN * sum(self.value(x) for x in state.axles_m)
                + UDL_KN_M * sum(self.integral(b) - self.integral(a) for a, b in state.udl_intervals_m))

    def controlling_placement(self, state: Placement) -> Placement:
        return Placement(
            state.first_axle_m, state.axles_m,
            tuple((max(a, l), min(b, r)) for a, b in state.udl_intervals_m for l, r in self.ranges
                  if min(b, r) > max(a, l)),
        )


def _csv(path: Path, header: Iterable[object], rows: Iterable[Iterable[object]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out, delimiter=";")
        writer.writerow(header)
        writer.writerows(rows)


def _position(value: float | None) -> str:
    return "" if value is None else f"{value:.10g}"


def write_static_apdl(path: Path, bridge_model: Path, cases: Iterable[dict[int, float]],
                      expected_cases: int, read_nodes: Sequence[int], raw_name: str,
                      sections: tuple[Section, ...] = ()) -> None:
    """Baseline plus one static result set per load case; write UZ using POST1."""
    source = bridge_model.resolve().with_suffix("").as_posix()
    if "'" in source or "\n" in source or "\r" in source:
        raise ValueError("Der Modellpfad darf kein einfaches Anführungszeichen enthalten.")
    nsets = expected_cases + 1
    with path.open("w", encoding="utf-8", newline="\n") as f:
        def put(*lines: str) -> None:
            f.write("\n".join(lines) + "\n")

        put("! BridgeTool LM71: kN, m, static positions; TIME is a load-step index.",
            f"/INPUT,'{source}',{bridge_model.suffix.lstrip('.')}", "FINISH", "/PREP7",
            "ALLSEL,ALL")
        for node in read_nodes:
            put(f"NSEL,S,NODE,,{node}", "*GET,BTLMcnt,NODE,0,COUNT", "*IF,BTLMcnt,NE,1,THEN",
                f"/COM,LM71 ERROR: node {node} missing from mesh", "/EXIT,NOSAVE", "*ENDIF")
        element_ids = sorted({s.element for s in sections})
        for eid in element_ids:
            put(f"ESEL,S,ELEM,,{eid}", "ESEL,R,ENAME,,188,189", "*GET,BTLMcnt,ELEM,0,COUNT",
                "*IF,BTLMcnt,NE,1,THEN", f"/COM,LM71 ERROR: element {eid} is not a BEAM188/189",
                "/EXIT,NOSAVE", "*ENDIF")
        if element_ids:
            for i, eid in enumerate(element_ids):
                put(f"ESEL,{'A' if i else 'S'},ELEM,,{eid}")
            put("CM,BTLM71BEAMS,ELEM")
        put("ALLSEL,ALL", "FINISH", "/SOLU", "ANTYPE,STATIC,NEW", "AUTOTS,OFF", "KBC,1",
            "OUTRES,ALL,NONE", "OUTRES,NSOL,LAST")
        if element_ids:
            put("OUTRES,MISC,LAST,BTLM71BEAMS")
        put("FDELE,ALL,FZ", "TIME,1", "NSUBST,1,1,1", "SOLVE")
        written = 0
        for written, loads in enumerate(cases, start=1):
            put("FDELE,ALL,FZ")
            for node, force in sorted(loads.items()):
                put(f"F,{node},FZ,{force:.14g}")
            put(f"TIME,{written + 1}", "NSUBST,1,1,1", "SOLVE")
        if written != expected_cases:
            raise ValueError("Anzahl der LM71-Laststellungen stimmt nicht.")
        if not read_nodes:
            put("FINISH")
            return
        put("FINISH", "/POST1", "ALLSEL,ALL", "RSYS,0", "SET,FIRST",
            "*GET,BTLMsets,ACTIVE,0,SET,NSET", f"*IF,BTLMsets,NE,{nsets},THEN",
            "/COM,LM71 ERROR: missing static result sets", "/EXIT,NOSAVE", "*ENDIF",
            f"*CFOPEN,{raw_name},csv", f"*DO,BTLMi,1,{nsets}",
            "*GET,BTLMstep,ACTIVE,0,SET,LSTP")
        for node in read_nodes:
            put(f"*GET,BTLMu,NODE,{node},U,Z", f"*VWRITE,BTLMstep,{node},BTLMu",
                "(F10.0,',',F12.0,',',ES24.16)")
        put(f"*IF,BTLMi,LT,{nsets},THEN", "SET,NEXT", "*ENDIF", "*ENDDO", "*CFCLOS", "FINISH")


def read_static_export(path: Path, nodes: Sequence[int], ncases: int) -> dict[int, list[float]]:
    """Reject partial/misaligned sets; return traffic-only UZ in mm."""
    by_node: dict[int, dict[int, float]] = {n: {} for n in nodes}
    if not path.is_file():
        raise ValueError(f"MAPDL hat keine LM71-Knotenausgabe geschrieben: {path.name}.")
    with path.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if not row or not any(x.strip() for x in row):
                continue
            if len(row) != 3:
                raise ValueError("Ungültige LM71-Knotenausgabe (erwartet 3 Spalten).")
            identifiers = [float(x) for x in row[:2]]
            if any(not x.is_integer() for x in identifiers):
                raise ValueError("Ungültige Lastschritt- oder Knotennummer in der LM71-Ausgabe.")
            step, node = (int(x) for x in identifiers)
            value = float(row[2].replace("D", "E"))
            if node not in by_node or step in by_node[node] or not math.isfinite(value):
                raise ValueError("Doppelter, ungültiger oder unerwarteter LM71-Ergebnissatz.")
            by_node[node][step] = value
    expected = set(range(1, ncases + 2))
    if any(set(v) != expected for v in by_node.values()):
        raise ValueError("Die LM71-Ergebnissätze sind unvollständig.")
    return {n: [(v[s] - v[1]) * 1000.0 for s in range(2, ncases + 2)] for n, v in by_node.items()}


def run_lm71(request: LM71Request, progress: Callable[[str, int], None] | None = None) -> dict:
    validate(request)
    if not request.output_dir.is_dir():
        raise ValueError("Bitte einen vorhandenen Ausgabeordner auswählen.")
    if request.executable is None or not request.executable.is_file():
        raise ValueError("MAPDL wurde nicht gefunden. Den MAPDL-Pfad in BridgeTool prüfen.")
    if request.sections:
        require_dpf()

    def check_stop() -> None:
        if bridge_tool_analysis_stop_requested():
            raise RuntimeError("LM71-Lauf wurde abgebrochen.")

    def notify(message: str, percent: int) -> None:
        if progress:
            progress(message, percent)

    coordinates = resolve_rail_coordinates(request.bridge_model, request.track, require_confirmed=True)
    from .result_series import project_result_root
    root = project_result_root(request.output_dir) / "LM71" / request.track
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d_%H%M%S_"), dir=root))
    notify("LM71: reale Schienenknoten werden ermittelt …", 2)
    check_stop()
    model_sha256 = hashlib.sha256(request.bridge_model.read_bytes()).hexdigest()
    rail_request = APDLGenerationRequest(
        bridge_model=request.bridge_model, output_path=directory / "lm71.apdl",
        train="LM71", speed_kmh=0.0, track=request.track, analysis_type="static",
        mapdl_executable=request.executable, mapdl_number_of_processors=request.processors,
    )
    rail_csv = ensure_rail_node_file(rail_request, coordinates)
    rails = read_rail_nodes(rail_csv, coordinates, rail_request.coordinate_tolerance_m)
    xs = rails[0].stations
    states = [placement(x, xs[0], xs[-1]) for x in scan_positions(xs, request.dx_m)]
    # Explicit no-axle candidate retained separately even when it duplicates a boundary position.
    states.append(placement(None, xs[0], xs[-1]))
    _csv(directory / "lm71_positions.csv", ("scan_index", "first_axle_m", "axles_m", "udl_intervals_m"),
         ((i, _position(p.first_axle_m), json.dumps(p.axles_m), json.dumps(p.udl_intervals_m))
          for i, p in enumerate(states, start=1)))

    def solve(job: str, forces: Iterable[dict[int, float]], count: int, nodes: Sequence[int],
              start: int, end: int, sections: tuple[Section, ...] = ()) -> dict[int, list[float]]:
        check_stop()
        apdl = directory / f"{job}.apdl"
        raw = f"{job}_uz_raw"
        write_static_apdl(apdl, request.bridge_model, forces, count, nodes, raw, sections)
        notify(f"MAPDL: {job} ({count} Laststellungen) …", start)
        MAPDLRunner().run(
            MAPDLRunRequest(apdl, directory, job, executable=request.executable,
                            number_of_processors=request.processors, require_result_file=False),
            progress_callback=lambda msg, pct: notify(f"{job}: {msg}", start + int((end-start)*(pct or 0)/100)),
            expected_result_sets=count + 1,
        )
        check_stop()
        if not (directory / f"{job}.rst").is_file() or (directory / f"{job}.rst").stat().st_size == 0:
            raise ValueError(f"MAPDL hat keine RST für {job} erzeugt. "
                             f"Modell, IDs und Protokoll prüfen: {directory / (job + '.out')}")
        if not nodes:
            return {}
        try:
            return read_static_export(directory / f"{raw}.csv", nodes, count)
        except (ValueError, OSError) as exc:
            raise ValueError(f"{exc} MAPDL-Protokoll: {directory / (job + '.out')}") from exc

    notify(f"LM71: {len(states)} Laststellungen je Kontrollknoten.", 8)
    direct = None
    if request.mode == "direct":
        direct = solve("lm71_scan", (nodal_loads(rails, p) for p in states),
                       len(states), request.nodes, 10, 80 if request.sections else 90, request.sections)

    results = []
    critical_forces = {}
    all_rows = []
    all_ordinates = []
    count_nodes = len(request.nodes)
    for i, node in enumerate(request.nodes):
        check_stop()
        line = None
        verification = None
        if direct is None:
            start = 10 + (80 * i) // count_nodes
            end = 10 + (80 * (i + 1)) // count_nodes
            rail_nodes = tuple(dict.fromkeys(n for rail in rails for n in rail.node_ids))
            solved = solve(f"lm71_unit_{node}", [{node: 1.0}], 1, rail_nodes, start, (start + end) // 2)
            values = [sum(solved[rail.node_ids[k]][0] for rail in rails) / len(rails) for k in range(len(xs))]
            line = Influence(xs, values)
            all_ordinates.extend((node, x, u) for x, u in zip(xs, values))
            uz = [line.response(p) for p in states]
        else:
            uz = direct[node]

        k = max(range(len(states)), key=uz.__getitem__)
        control = line.controlling_placement(states[k]) if line else states[k]
        force = nodal_loads(rails, control)
        critical_forces[node] = force
        if line:
            ref = solve(f"lm71_check_{node}", [force], 1, (node,), (start + end) // 2, end)[node][0]
            error = abs(ref - uz[k])
            verification = {"mapdl_uz_mm": ref, "difference_mm": error,
                            "matches": error <= max(1e-5, abs(ref) * 1e-5)}
            if not verification["matches"]:
                raise ValueError(f"Knoten {node}: Einflusslinie und direkte Kontrollrechnung stimmen "
                                 f"nicht überein ({error:.6g} mm). Siehe {directory}.")
        peak_down = max(0.0, uz[k])
        hslm = request.hslm_uz_mm[i] if request.hslm_uz_mm else None
        scaled = request.alpha * request.phi * peak_down
        results.append({
            "node": node, "scan_index": k + 1, "uz_min_mm": min(uz), "uz_max_mm": uz[k],
            "peak_down_characteristic_mm": peak_down, "peak_down_scaled_mm": scaled,
            "hslm_peak_down_mm": hslm, "hslm_to_scaled_lm71": hslm / scaled if hslm and scaled > 0 else None,
            "placement": asdict(control), "total_fz_kN": sum(force.values()), "verification": verification,
        })
        all_rows.extend((node, j, _position(p.first_axle_m), u, u * request.alpha * request.phi)
                        for j, (p, u) in enumerate(zip(states, uz), start=1))

    _csv(directory / "lm71_uz.csv", ("node_id", "scan_index", "first_axle_m",
         "Uz_characteristic_mm", "Uz_scaled_mm"), all_rows)
    if all_ordinates:
        _csv(directory / "lm71_influence.csv", ("node_id", "x_m", "eta_mm_per_kN"), all_ordinates)
    section_results, section_warnings = [], []
    if request.sections:
        notify("LM71: V und M an den gewählten Balkenenden werden gelesen …", 81)
        section_results, section_warnings = export_sections(request, directory, states, check_stop, notify)
    uz_comparisons, uz_warnings = [], []
    if request.hslm_cases and request.compare_displacement:
        from .result_reader import read_node_component_history
        notify("HSLM: UZ-Zeitverläufe der ausgewählten Lastfälle werden gelesen …", 96)
        uz_comparisons, uz_warnings = compare_uz(request.hslm_cases, results,
            read_history=read_node_component_history, check_stop=check_stop)
        _csv(directory / "lm71_hslm_uz.csv", uz_comparisons[0].keys(), (r.values() for r in uz_comparisons))
    summary = {
        "model": str(request.bridge_model.resolve()), "model_sha256": model_sha256, "rail_coordinates": coordinates,
        "directory": str(directory), "load_model": "LM71", "vertical_load_sign": 1, "track": request.track, "mode": request.mode,
        "dx_m": request.dx_m, "positions": len(states), "track_extent_m": [xs[0], xs[-1]],
        "alpha": request.alpha, "phi": request.phi, "phi_basis": request.phi_basis,
        "determinant_length_m": request.determinant_length_m, "results": results,
        "section_results": section_results, "section_warnings": section_warnings,
        "beam_selection": request.beam_selection,
        "uz_comparisons": uz_comparisons, "uz_warnings": uz_warnings,
        "selected_lastfalls": [dict(lastfall=c.label, rst=str(c.rst), track=c.track, node=c.node,
            sections=[f"{s.element}:{s.end}" for s in c.sections], missing_vm_keys=list(c.missing),
            model_warning=c.model_warning) for c in request.hslm_cases],
        "scope": ("Single-track downward UZ and optional local beam-end V/M, fixed four-axle pattern clipped at model limits "
                  "plus UDL-only; no exhaustive multi-track, SW/0 or code verification."),
    }
    check_stop()
    notify("LM71: Excel-Bericht wird erstellt …", 97)
    summary["excel_file"] = None
    try:
        summary["excel_file"] = export_lm71_excel(directory, summary, critical_forces, rail_csv=rail_csv).name
    except (ImportError, OSError, ValueError) as exc:
        summary["excel_warning"] = (
            "Excel-Bericht fehlt: openpyxl ist nicht installiert."
            if isinstance(exc, ImportError) else f"Excel-Bericht konnte nicht erstellt werden: {exc}"
        )
    if not summary["excel_file"] or not results:
        # The V/M-only workbook does not contain the rail node table.
        shutil.copy2(rail_csv, directory / "lm71_rail_nodes.csv")
    if not summary["excel_file"] and results:
        for node, force in critical_forces.items():
            _csv(directory / f"lm71_critical_loads_node_{node}.csv", ("node_id", "FZ_kN"),
                 sorted(force.items()))
        fields = ("node", "scan_index", "uz_min_mm", "uz_max_mm", "peak_down_characteristic_mm",
                  "peak_down_scaled_mm", "hslm_peak_down_mm", "hslm_to_scaled_lm71")
        _csv(directory / "lm71_peaks.csv", (*fields, "first_axle_m", "axles_m", "udl_intervals_m"),
             ([*(r[key] for key in fields), _position(r["placement"]["first_axle_m"]),
               json.dumps(r["placement"]["axles_m"]), json.dumps(r["placement"]["udl_intervals_m"])]
              for r in results))
    (directory / "lm71_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    notify("LM71 abgeschlossen. Ergebnisse gespeichert.", 100)
    return summary


def export_sections(request, directory, states, check_stop, notify):
    scale = request.alpha * request.phi
    static = read_sections(directory / "lm71_scan.rst", request.sections, expected_count=len(states) + 1)
    if any(abs(t - i) > 1e-8 for i, t in enumerate(static.times, start=1)):
        raise ValueError("Die statischen V/M-Ergebnissätze passen nicht zu den LM71-Laststellungen.")
    static_values = traffic_values(static, include_baseline=False)
    components = tuple(c for c in channels(request.sections) if c[1][0].lower() in request.vm_components)
    _csv(directory / "lm71_vm.csv",
         ("element_id", "end", "component_local", "unit", "scan_index", "first_axle_m",
          "lm71_characteristic", "lm71_scaled"),
         ((s.element, s.end, name, unit, i, _position(p.first_axle_m), float(v), float(v) * scale)
          for s, name, unit, _ in components
          for i, (p, v) in enumerate(zip(states, static_values[s, name]), start=1)))
    _csv(directory / "lm71_vm_sections.csv", ("element_id", "end", "node_id", "x_m", "y_m", "z_m", "beam_node_ids"),
         ((s.element, s.end, ids[s.end == "J"], *coords[s.end == "J"], json.dumps(ids))
          for s in request.sections for ids, coords in [static.geometry[s.element]]))

    dynamics, warnings = {}, []
    case_labels = {str(c.rst): c.label for c in request.hslm_cases}
    auto_sections = {s for c in request.hslm_cases for s in c.sections}
    extra_sections = set(request.sections) - auto_sections
    case_sections = {str(c.rst): set(c.sections) | extra_sections for c in request.hslm_cases}
    for i, rst in enumerate(request.hslm_rsts, start=1):
        check_stop()
        notify(f"HSLM: {rst.name} – V/M-Zeitverläufe werden gelesen …", 82 + int(14 * (i-1)/len(request.hslm_rsts)))
        try:
            source_track = re.search(r"(?:^|[_-])track([12])(?:[_-]|$)", rst.stem, re.I)
            if source_track and f"track{source_track[1]}" != request.track:
                raise ValueError("Die Gleisangabe im Dateinamen stimmt nicht mit LM71 überein.")
            selected_sections = tuple(s for s in request.sections if not request.hslm_cases or s in case_sections[str(rst)])
            if not selected_sections:
                continue
            history = read_sections(rst, selected_sections, transient=True,
                                    reference={s.element: static.geometry[s.element] for s in selected_sections})
            for key, data in history.values.items():
                if not math.isclose(data[0], static.values[key][0], rel_tol=1e-5, abs_tol=1e-5):
                    raise ValueError("Der erste HSLM-Satz entspricht nicht dem unbelasteten LM71-Referenzsatz.")
            dynamic_values = traffic_values(history, include_baseline=True)
        except Exception as exc:
            check_stop()
            warnings.append(f"{rst.name}: {exc}")
            continue
        _csv(directory / f"hslm_vm_{i:02d}.csv",
             ("rst_file", "element_id", "end", "component_local", "unit", "result_set", "rst_time_s", "hslm"),
             ((str(rst), s.element, s.end, name, unit, j, float(t), float(v))
              for s, name, unit, _ in channels(selected_sections) if name[0].lower() in request.vm_components
              for j, (t, v) in enumerate(zip(history.times, dynamic_values[s, name]), start=1)))
        dynamics[str(rst)] = (history.times, dynamic_values)

    rows = []
    for s, name, unit, _ in components:
        values = static_values[s, name]
        for limit in ("min", "max"):
            idx = int(values.argmin() if limit == "min" else values.argmax())
            lm71 = float(values[idx])
            matching = [(path, dynamic) for path, dynamic in dynamics.items() if (s, name) in dynamic[1]]
            for path, dynamic in matching or [("", None)]:
                hslm = time = result_set = ratio = None
                if dynamic is not None:
                    ts, data = dynamic
                    y = data[s, name]
                    j = int(y.argmin() if limit == "min" else y.argmax())
                    hslm, time, result_set = float(y[j]), float(ts[j]), j + 1
                    ratio = signed_ratio(hslm, scale * lm71, limit)
                rows.append(dict(element_id=s.element, end=s.end, component_local=name, unit=unit, limit=limit,
                                 lm71_scan_index=idx+1, first_axle_m=states[idx].first_axle_m,
                                 lm71_characteristic=lm71, lm71_scaled=lm71*scale,
                                 hslm_rst=path, hslm_lastfall=case_labels.get(path, ""), hslm=hslm, hslm_result_set=result_set,
                                 hslm_rst_time_s=time, hslm_to_scaled_lm71=ratio))
    _csv(directory / "lm71_vm_peaks.csv", rows[0].keys(), (row.values() for row in rows))
    return rows, warnings
