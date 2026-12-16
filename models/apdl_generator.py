from __future__ import annotations

import csv
import hashlib
from .result_paths import analysis_root, new_case_directory
from .result_series import project_result_root
from .damping import solver_coefficients
from .acceleration_output import output_categories
import json
import math
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Sequence

"""
Automatische Erzeugung von bewegten HSLM-Lasten für ANSYS MAPDL.

Berechnungsprinzip
------------------
1. MAPDL führt das Ausgangsmodell einschließlich Meshing aus und exportiert
   die realen Schienenknoten mit Node-ID und X/Y/Z-Koordinaten.
2. Python liest diese Knotentabelle und sortiert jede Schiene nach X.
3. Das gewählte HSLM-Modell wird in Achslasten P_i und Achsabstände s_i
   umgewandelt.
4. Für jeden Zeitpunkt t wird die Position jeder Achse berechnet:

       x_i(t) = x_start + v * t - s_i

5. Liegt eine Achse zwischen zwei realen FE-Schienenknoten, wird ihre Last mit linearen
   Formfunktionen auf beide Knoten verteilt:

       F_links  = P * (1 - xi / L_e)
       F_rechts = P * (xi / L_e)

6. Lastanteile mehrerer Achsen am selben Knoten werden addiert.
7. Die Last wird gleichmäßig auf die modellierten Schienenlinien verteilt.
8. Für jeden Zeitschritt werden direkte F,Node-ID,FZ-Befehle geschrieben.

Vorzeichenkonvention:
Im vorliegenden Modell zeigt +Z nach unten. Die vertikale Achslast wird daher als positive FZ-Kraft angesetzt. Es werden die im Projekt vorausgesetzten Einheiten m, kN, t und s
verwendet.
"""


# Normparameter der zehn Universalzüge HSLM-A1 bis HSLM-A10:
# N = Anzahl der Mittelwagen, D = regelmäßige Wagenlänge [m],
# d = Achsabstand im Drehgestell [m], P = Last einer einzelnen Achse [kN].
HSLM_A_TABLE: dict[str, dict[str, float | int]] = {
    "A1":  {"N": 18, "D": 18.0, "d": 2.0, "P": 170.0},
    "A2":  {"N": 17, "D": 19.0, "d": 3.5, "P": 200.0},
    "A3":  {"N": 16, "D": 20.0, "d": 2.0, "P": 180.0},
    "A4":  {"N": 15, "D": 21.0, "d": 3.0, "P": 190.0},
    "A5":  {"N": 14, "D": 22.0, "d": 2.0, "P": 170.0},
    "A6":  {"N": 13, "D": 23.0, "d": 2.0, "P": 180.0},
    "A7":  {"N": 13, "D": 24.0, "d": 2.0, "P": 190.0},
    "A8":  {"N": 12, "D": 25.0, "d": 2.5, "P": 190.0},
    "A9":  {"N": 11, "D": 26.0, "d": 2.0, "P": 210.0},
    "A10": {"N": 11, "D": 27.0, "d": 2.0, "P": 210.0},
}

class APDLGeneratorError(RuntimeError):
    """Fehler beim Einlesen des Modells oder beim Erzeugen der APDL-Datei."""


def resolve_rail_coordinates(model, track, *, require_confirmed=False):
    from .track_detection import track_coordinates, TrackDetectionError
    try:
        return track_coordinates(model, track, require_confirmed=require_confirmed)
    except (TrackDetectionError, OSError) as exc:
        raise APDLGeneratorError(str(exc)) from exc


@dataclass(frozen=True)
class Axle:
    """Eine Zugachse mit Abstand zur führenden Achse und zugehöriger Achslast."""

    offset_m: float
    load_kN: float


@dataclass(frozen=True)
class Rail:
    """Eine Schienenlinie mit realen, nach X sortierten FE-Knoten."""

    y: float
    z: float
    stations: tuple[float, ...]
    node_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ModelInfo:
    """Aus dem APDL-Ausgangsmodell gelesene geometrische Grunddaten."""

    x_min: float
    x_max: float
    keypoints: dict[int, tuple[float, float, float]]


@dataclass(frozen=True)
class APDLGenerationRequest:
    bridge_model: Path
    output_path: Path
    train: str
    speed_kmh: float
    analysis_type: str = "transient"
    calculation_mode: str = "fine"
    track: str = "track1"
    custom_rail_coordinates: Sequence[tuple[float, float]] | None = None
    spatial_substeps: int = 4
    max_dt_s: float | None = 0.002
    # Bei manueller Zeitintegration wird dieser Wert exakt verwendet.
    # None bedeutet: automatisch aus Netzgröße, Geschwindigkeit und max_dt_s.
    manual_dt_s: float | None = None
    # Optionaler OUTRES-Override aus der GUI. Für Schnellscan/Standard bleibt
    # das Profil erhalten; bei Fein/Einzelfällen kann die Ergebnisauswahl die
    # gespeicherten Kategorien gezielt reduzieren.
    saved_results_override: tuple[str, ...] | None = None
    damping_alpha: float = 0.0
    damping_beta: float = 0.0
    output_every: int = 1
    coordinate_tolerance_m: float = 1e-4
    monitor_xyz: tuple[float, float, float] | None = (32.75, 3.55, 10.05)
    load_scale: float = 1.0
    summary_path: Path | None = None

    # Reale Schienenknoten aus einem vorgeschalteten MAPDL-Meshing-Lauf.
    # Fehlt die CSV oder ist sie älter als das Modell, wird sie automatisch
    # neu erzeugt. Dafür muss mapdl_runner.py neben diesem Modul verfügbar sein.
    rail_node_csv: Path | None = None
    refresh_rail_nodes: bool = False
    mapdl_executable: Path | None = None
    mapdl_number_of_processors: int = 2
    mapdl_timeout_seconds: float | None = 600.0

    # HSLM-B
    hslm_b_axles: int = 10
    hslm_b_spacing_m: float = 3.0
    hslm_b_load_kN: float = 170.0

    # Benutzerdefinierter Zug
    custom_train_csv: Path | None = None


@dataclass(frozen=True)
class APDLGenerationResult:
    source_model: str
    generated_apdl: str
    bridge_length_m: float
    train_length_m: float
    speed_kmh: float
    dt_s: float
    time_steps: int
    axles: int
    peak_active_axles: int
    rails: int
    track: str
    train: str
    rail_coordinates: list[tuple[float, float]]
    analysis_type: str = "transient"
    output_level: str = "Fein"
    saved_results: tuple[str, ...] = ("NSOL", "RSOL", "ESOL")
    summary_file: str | None = None
    rail_node_file: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def parse_apdl_keypoints(path: Path) -> ModelInfo:
    """
    Liest alle mit K definierten Keypoints aus dem vorhandenen APDL-Modell.

    Die Keypoints werden später benutzt, um die Schienenstationen und damit
    die möglichen Angriffspunkte der bewegten Last zu bestimmen.
    """
    if not path.is_file():
        raise APDLGeneratorError(f"Modelldatei nicht gefunden: {path}")

    keypoints: dict[int, tuple[float, float, float]] = {}
    
    pattern = re.compile(
        r"^\s*K\s*,\s*([+-]?\d+(?:\.\d+)?)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)"
    )

    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        match = pattern.match(raw_line)
        if not match:
            continue

        keypoint_id = int(float(match.group(1)))
        keypoints[keypoint_id] = (
            float(match.group(2)),
            float(match.group(3)),
            float(match.group(4)),
        )

    if not keypoints:
        raise APDLGeneratorError(
            f"Keine APDL-Keypoints in der Datei gefunden: {path}"
        )

    x_coordinates = [xyz[0] for xyz in keypoints.values()]
    return ModelInfo(
        x_min=min(x_coordinates),
        x_max=max(x_coordinates),
        keypoints=keypoints,
    )


def rail_stations(
    model: ModelInfo,
    y: float,
    z: float,
    tolerance: float = 1e-5,
) -> tuple[float, ...]:
    """
    Ermittelt alle X-Koordinaten einer Schiene anhand ihrer Y-/Z-Lage.

    Die Toleranz verhindert, dass kleine Rundungsabweichungen beim Vergleich
    der Koordinaten eine vorhandene Schienenlinie ungewollt ausschließen.
    """
    x_coordinates = sorted(
        {
            round(x, 9)
            for x, keypoint_y, keypoint_z in model.keypoints.values()
            if abs(keypoint_y - y) <= tolerance
            and abs(keypoint_z - z) <= tolerance
        }
    )

    if len(x_coordinates) < 2:
        raise APDLGeneratorError(
            f"Die Schienenlinie Y={y}, Z={z} enthält weniger als zwei Keypoints."
        )

    return tuple(x_coordinates)


def build_rails(
    model: ModelInfo,
    rail_coordinates: Sequence[tuple[float, float]],
) -> list[Rail]:
    """
    Erstellt die ausgewählten Schienen und prüft ihre Diskretisierung.

    Alle Schienen eines Gleises müssen dieselben X-Stationen besitzen, damit
    jeder Achslastanteil an derselben Längsposition angesetzt werden kann.
    """
    rails = [
        Rail(y=y, z=z, stations=rail_stations(model, y, z))
        for y, z in rail_coordinates
    ]

    if not rails:
        raise APDLGeneratorError("Mindestens eine Schienenlinie ist erforderlich.")

    reference_stations = rails[0].stations
    for rail in rails[1:]:
        if rail.stations != reference_stations:
            raise APDLGeneratorError(
                "Die ausgewählten Schienenlinien besitzen nicht dieselben "
                "X-Stationen. Bitte Schienenkoordinaten und Modell prüfen."
            )

    return rails


def _apdl_path_without_suffix(path: Path) -> str:
    """Liefert einen absoluten, von MAPDL lesbaren Pfad ohne Endung."""
    return path.resolve().with_suffix("").as_posix().replace("'", "''")


def write_rail_node_export_apdl(
    source_model: Path,
    output_path: Path,
    node_csv: Path,
    rail_coordinates: Sequence[tuple[float, float]],
    tolerance: float,
) -> None:
    """
    Schreibt einen vorgeschalteten MAPDL-Lauf zur Ermittlung der realen
    Schienenknoten nach dem Meshing.

    Die Datei liest das vollständige Ausgangsmodell ein. Erst danach werden
    die Knoten jeder Schienenlinie über Y/Z selektiert und mit Node-ID sowie
    X/Y/Z-Koordinaten in eine CSV-Datei geschrieben.
    """
    if tolerance <= 0:
        raise APDLGeneratorError("Die Koordinatentoleranz muss positiv sein.")
    if not rail_coordinates:
        raise APDLGeneratorError("Mindestens eine Schienenlinie ist erforderlich.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    node_csv.parent.mkdir(parents=True, exist_ok=True)
    model_suffix = source_model.suffix.lstrip(".") or "apdl"
    csv_without_suffix = _apdl_path_without_suffix(node_csv)

    lines = [
        "! BridgeTool - Export realer Schienenknoten nach dem Meshing",
        f"/INPUT,'{_apdl_path_without_suffix(source_model)}',{model_suffix}",
        "ALLSEL,ALL",
        "FINISH",
        "/PREP7",
        "CSYS,0",
        "SELTOL,1e-10",
        f"*CFOPEN,'{csv_without_suffix}',csv",
    ]

    for rail_index, (y, z) in enumerate(rail_coordinates, start=1):
        lines.extend(
            [
                "ALLSEL,ALL",
                f"NSEL,S,LOC,Y,{y - tolerance:.9f},{y + tolerance:.9f}",
                f"NSEL,R,LOC,Z,{z - tolerance:.9f},{z + tolerance:.9f}",
                f"*GET,_r{rail_index}cnt,NODE,0,COUNT",
                f"*IF,_r{rail_index}cnt,LT,2,THEN",
                (
                    "  /COM,FEHLER: Weniger als zwei FE-Knoten auf "
                    f"Schiene {rail_index} bei Y={y:.9f}, Z={z:.9f}"
                ),
                "  *CFCLOS",
                "  *ABORT",
                "*ENDIF",
                f"_rnid=0",
                f"*DO,_ri,1,_r{rail_index}cnt",
                "  _rnid=NDNEXT(_rnid)",
                "  *GET,_rx,NODE,_rnid,LOC,X",
                "  *GET,_ry,NODE,_rnid,LOC,Y",
                "  *GET,_rz,NODE,_rnid,LOC,Z",
                f"  *VWRITE,{rail_index},_rnid,_rx,_ry,_rz",
                "  (F8.0,',',F20.0,',',ES24.16,',',ES24.16,',',ES24.16)",
                "*ENDDO",
            ]
        )

    lines.extend(["*CFCLOS", "SELTOL,", "ALLSEL,ALL", "FINISH", ""])
    output_path.write_text("\n".join(lines), encoding="utf-8")


def read_rail_nodes(
    node_csv: Path,
    rail_coordinates: Sequence[tuple[float, float]],
    coordinate_tolerance: float,
) -> list[Rail]:
    """Liest und validiert die von MAPDL exportierten realen FE-Knoten."""
    if not node_csv.is_file():
        raise APDLGeneratorError(f"Schienenknotendatei nicht gefunden: {node_csv}")

    grouped: dict[int, list[tuple[int, float, float, float]]] = {
        index: [] for index in range(1, len(rail_coordinates) + 1)
    }
    with node_csv.open("r", encoding="utf-8", errors="ignore", newline="") as source:
        for line_number, row in enumerate(csv.reader(source), start=1):
            if not row or all(not cell.strip() for cell in row):
                continue
            try:
                rail_index = int(float(row[0].strip()))
                node_id = int(float(row[1].strip()))
                x, y, z = (float(row[i].strip()) for i in range(2, 5))
            except (ValueError, OverflowError, IndexError) as exc:
                raise APDLGeneratorError(
                    f"Ungültige Schienenknotenzeile {line_number}: {row}"
                ) from exc
            if node_id <= 0 or not all(math.isfinite(value) for value in (x, y, z)):
                raise APDLGeneratorError(f"Ungültige FE-Knotenwerte in Zeile {line_number}")
            if rail_index not in grouped:
                raise APDLGeneratorError(
                    f"Ungültiger Schienenindex {rail_index} in {node_csv}."
                )
            grouped[rail_index].append((node_id, x, y, z))

    return _validated_rail_groups(grouped, rail_coordinates, coordinate_tolerance)


def rails_from_fe_nodes(
    nodes: Iterable[tuple[int, float, float, float]],
    rail_coordinates: Sequence[tuple[float, float]],
    coordinate_tolerance: float = 1e-4,
) -> list[Rail]:
    """Use exactly the solver's rail-node selection tolerance and validation."""
    grouped = {i: [] for i in range(1, len(rail_coordinates) + 1)}
    for node_id, x, y, z in nodes:
        if node_id <= 0 or not all(math.isfinite(v) for v in (x, y, z)):
            raise APDLGeneratorError("Ungültige FE-Knotenwerte.")
        for i, (ry, rz) in enumerate(rail_coordinates, 1):
            if abs(y - ry) <= coordinate_tolerance and abs(z - rz) <= coordinate_tolerance:
                grouped[i].append((node_id, x, y, z))
    return _validated_rail_groups(grouped, rail_coordinates, coordinate_tolerance)


def _validated_rail_groups(grouped, rail_coordinates, coordinate_tolerance):
    rails: list[Rail] = []
    for rail_index, (expected_y, expected_z) in enumerate(
        rail_coordinates, start=1
    ):
        nodes = sorted(grouped[rail_index], key=lambda item: (item[1], item[0]))
        if len(nodes) < 2:
            raise APDLGeneratorError(
                f"Schiene {rail_index} enthält weniger als zwei FE-Knoten."
            )
        node_ids = [item[0] for item in nodes]
        if len(node_ids) != len(set(node_ids)):
            raise APDLGeneratorError(
                f"Schiene {rail_index} enthält doppelte Node-IDs."
            )
        stations = [item[1] for item in nodes]
        for left, right in zip(stations, stations[1:]):
            if right - left <= coordinate_tolerance:
                raise APDLGeneratorError(
                    "Mehrere Schienenknoten besitzen dieselbe X-Station; "
                    f"Schiene {rail_index}, X={left:.9f}."
                )
        for _, _, y, z in nodes:
            if (
                abs(y - expected_y) > coordinate_tolerance
                or abs(z - expected_z) > coordinate_tolerance
            ):
                raise APDLGeneratorError(
                    f"Knoten außerhalb der Schienenlage {rail_index}: "
                    f"Y={y:.9f}, Z={z:.9f}."
                )
        rails.append(
            Rail(
                y=expected_y,
                z=expected_z,
                stations=tuple(stations),
                node_ids=tuple(node_ids),
            )
        )

    reference_stations = rails[0].stations
    for rail in rails[1:]:
        if len(rail.stations) != len(reference_stations) or any(
            abs(a - b) > coordinate_tolerance
            for a, b in zip(rail.stations, reference_stations)
        ):
            raise APDLGeneratorError(
                "Die Schienenlinien besitzen nach dem Meshing nicht dieselben "
                "X-Stationen. Das Lastverteilungsmodell muss angepasst werden."
            )
    return rails


def _append_spacer_and_loads(
    sequence: list[tuple[float, float]],
    rows: Iterable[tuple[float, float]],
) -> None:
    sequence.extend(rows)


def hslm_a_axles(name: str) -> list[Axle]:
    """
    Erzeugt die vollständige Achsfolge eines HSLM-A-Universalzuges.

    Aus N, D, d und P werden Triebköpfe, Endwagen und Mittelwagen
    zusammengesetzt. Anschließend werden die inkrementellen Abstände in
    absolute Abstände zur ersten Achse umgerechnet.
    """
    key = (
        name.upper()
        .replace("HSLM-", "")
        .replace("HSLM_", "")
        .strip()
    )

    if key not in HSLM_A_TABLE:
        raise APDLGeneratorError(
            f"Unbekannter HSLM-A-Zug: {name}. Zulässig sind A1 bis A10."
        )

    parameters = HSLM_A_TABLE[key]
    number_of_coaches = int(parameters["N"])
    coach_length = float(parameters["D"])
    axle_spacing = float(parameters["d"])
    axle_load = float(parameters["P"])
    # Übergangsabstand zwischen Triebkopf und angrenzendem Endwagen.
    transition_distance = 3.525

    sequence: list[tuple[float, float]] = []

    # Vier Achsen eines Triebkopfes. Der erste Wert jeder Zeile ist jeweils
    # der Abstand zur zuvor eingetragenen Achse.
    power_car = [
        (0.0, axle_load),
        (3.0, axle_load),
        (11.0, axle_load),
        (3.0, axle_load),
    ]
    # Achsfolge des vorderen Endwagens.
    first_end = [
        (0.0, axle_load),
        (axle_spacing, axle_load),
        (
            coach_length
            - 1.5 * axle_spacing
            - 0.5 * transition_distance,
            axle_load,
        ),
    ]
    # Gespiegelte Achsfolge des hinteren Endwagens.
    last_end = [
        (0.0, axle_load),
        (
            coach_length
            - 1.5 * axle_spacing
            - 0.5 * transition_distance,
            axle_load,
        ),
        (axle_spacing, axle_load),
    ]

    _append_spacer_and_loads(sequence, power_car)
    sequence.append((transition_distance, 0.0))
    _append_spacer_and_loads(sequence, first_end)

    # Jeder Mittelwagen besitzt zwei Achsen; die Wagenstruktur wiederholt
    # sich N-mal mit der regelmäßigen Länge D.
    for _ in range(number_of_coaches):
        sequence.append((axle_spacing, 0.0))
        sequence.append((0.0, axle_load))
        sequence.append((coach_length - axle_spacing, axle_load))

    sequence.append((axle_spacing, 0.0))
    _append_spacer_and_loads(sequence, last_end)
    sequence.append((transition_distance, 0.0))
    _append_spacer_and_loads(sequence, power_car)

    # Inkrementelle Abstände in absolute Achspositionen umwandeln.
    position = 0.0
    axles: list[Axle] = []

    for incremental_distance, load in sequence:
        position += incremental_distance
        if load != 0.0:
            axles.append(Axle(position, load))

    # Erste Achse auf s = 0 normieren. Damit gilt später direkt
    # x_i(t) = x_Kopf(t) - s_i.
    first_position = axles[0].offset_m
    normalized_axles = [
        Axle(axle.offset_m - first_position, axle.load_kN)
        for axle in axles
    ]

    expected_number = 2 * number_of_coaches + 14
    if len(normalized_axles) != expected_number:
        raise APDLGeneratorError(
            "Interner Fehler in der HSLM-A-Geometrie: "
            f"{len(normalized_axles)} statt {expected_number} Achsen."
        )

    return normalized_axles


def hslm_b_axles(
    number_of_axles: int,
    spacing_m: float,
    load_kN: float = 170.0,
) -> list[Axle]:
    """
    Erzeugt eine regelmäßige HSLM-B-Lastfolge.

    Für N Einzellasten mit konstantem Abstand d gilt:
        s_i = i * d,  i = 0, ..., N-1
    """
    if number_of_axles < 2:
        raise APDLGeneratorError("HSLM-B benötigt mindestens zwei Achsen.")
    if spacing_m <= 0:
        raise APDLGeneratorError("Der HSLM-B-Achsabstand muss positiv sein.")
    if load_kN <= 0:
        raise APDLGeneratorError("Die HSLM-B-Achslast muss positiv sein.")

    return [
        Axle(index * spacing_m, load_kN)
        for index in range(number_of_axles)
    ]


def custom_axles_from_csv(path: Path) -> list[Axle]:
    """Liest eine benutzerdefinierte Achsfolge aus offset_m und load_kN."""
    if not path.is_file():
        raise APDLGeneratorError(f"CSV-Datei nicht gefunden: {path}")

    axles: list[Axle] = []

    with path.open("r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        required_columns = {"offset_m", "load_kN"}

        if not reader.fieldnames or not required_columns.issubset(reader.fieldnames):
            raise APDLGeneratorError(
                "Die Zug-CSV benötigt die Spalten offset_m und load_kN."
            )

        for row in reader:
            axles.append(
                Axle(
                    offset_m=float(row["offset_m"]),
                    load_kN=float(row["load_kN"]),
                )
            )

    if not axles:
        raise APDLGeneratorError("Die benutzerdefinierte Zug-CSV ist leer.")

    axles.sort(key=lambda axle: axle.offset_m)
    first_position = axles[0].offset_m

    return [
        Axle(axle.offset_m - first_position, axle.load_kN)
        for axle in axles
    ]


def interpolate_to_stations(
    position: float,
    load: float,
    stations: tuple[float, ...],
    tolerance: float = 1e-9,
) -> dict[float, float]:
    """
    Verteilt eine Achslast linear auf die zwei benachbarten Schienenstationen.

    Außerhalb der Brücke wird ein leeres Dictionary zurückgegeben. Trifft die
    Achse genau einen Knoten, wird die gesamte Last diesem Knoten zugeordnet.
    Innerhalb eines Elements bleibt die Last erhalten:

        F_links + F_rechts = P
    """
    # Achse befindet sich noch vor beziehungsweise bereits hinter der Brücke.
    if position < stations[0] - tolerance:
        return {}
    if position > stations[-1] + tolerance:
        return {}

    # Sonderfall: Achse liegt genau auf dem letzten Schienenknoten.
    if abs(position - stations[-1]) <= tolerance:
        return {stations[-1]: load}

    for left, right in zip(stations, stations[1:]):
        if left - tolerance <= position <= right + tolerance:
            if abs(position - left) <= tolerance:
                return {left: load}

            # Lokale Koordinate und lineare Formfunktionen des Elements.
            segment_length = right - left
            right_weight = (position - left) / segment_length
            left_weight = 1.0 - right_weight

            return {
                left: load * left_weight,
                right: load * right_weight,
            }

    raise APDLGeneratorError(
        f"Die Position {position} konnte nicht interpoliert werden."
    )


def choose_time_step(
    stations: tuple[float, ...],
    speed_m_s: float,
    spatial_substeps: int,
    max_dt_s: float | None,
) -> float:
    """
    Bestimmt die Zeitschrittweite aus Netzgröße und Fahrgeschwindigkeit.

    Eine Achse benötigt mindestens spatial_substeps Schritte zum Durchfahren
    des kürzesten Schienenelements:

        Delta_t = L_e,min / (spatial_substeps * v)

    max_dt_s begrenzt den Wert zusätzlich nach oben.
    """
    if speed_m_s <= 0:
        raise APDLGeneratorError("Die Geschwindigkeit muss positiv sein.")
    if spatial_substeps < 1:
        raise APDLGeneratorError(
            "spatial_substeps muss mindestens 1 sein."
        )

    minimum_segment_length = min(
        right - left
        for left, right in zip(stations, stations[1:])
    )

    time_step = minimum_segment_length / (
        spatial_substeps * speed_m_s
    )

    if max_dt_s is not None:
        if max_dt_s <= 0:
            raise APDLGeneratorError("max_dt_s muss positiv sein.")
        time_step = min(time_step, max_dt_s)

    return time_step


def apdl_select_node(
    x: float,
    y: float,
    z: float,
    tolerance: float,
    variable: str = "_mlnid",
) -> list[str]:
    """
    Erzeugt APDL-Befehle zur Knotensuche an einer vorgegebenen Koordinate.

    Die Auswahl erfolgt nacheinander in X-, Y- und Z-Richtung innerhalb der
    Koordinatentoleranz. Die gefundene Knotennummer wird in variable abgelegt.
    """
    return [
        f"NSEL,S,LOC,X,{x - tolerance:.9f},{x + tolerance:.9f}",
        f"NSEL,R,LOC,Y,{y - tolerance:.9f},{y + tolerance:.9f}",
        f"NSEL,R,LOC,Z,{z - tolerance:.9f},{z + tolerance:.9f}",
        f"*GET,{variable},NODE,0,NUM,MIN",
        "ALLSEL,ALL",
    ]


def generate_apdl_file(
    source_model: Path,
    output_path: Path,
    rails: list[Rail],
    axles: list[Axle],
    speed_kmh: float,
    dt_s: float,
    damping_alpha: float,
    damping_beta: float,
    output_every: int,
    coordinate_tolerance_m: float,
    monitor_xyz: tuple[float, float, float] | None,
    load_scale: float = 1.0,
    analysis_type: str = "transient",
    saved_results: Sequence[str] = ("NSOL", "A", "RSOL", "ESOL"),
) -> dict[str, float | int | str]:
    """
    Berechnet alle zeitabhängigen Knotenlasten und schreibt die APDL-Datei.

    Dies ist der zentrale Teil der automatischen Lastgenerierung. Die
    Schienenknoten wurden zuvor aus dem gemeshten Modell exportiert. Deshalb
    werden die Lasten hier direkt über ihre geprüften Node-IDs angesetzt.
    """
    if speed_kmh <= 0:
        raise APDLGeneratorError("Die Geschwindigkeit muss positiv sein.")
    if dt_s <= 0:
        raise APDLGeneratorError("Die Zeitschrittweite muss positiv sein.")
    if output_every < 1:
        raise APDLGeneratorError("output_every muss mindestens 1 sein.")
    if coordinate_tolerance_m <= 0:
        raise APDLGeneratorError(
            "Die Koordinatentoleranz muss positiv sein."
        )
    analysis_type = analysis_type.strip().lower()
    if analysis_type not in {"transient", "static"}:
        raise APDLGeneratorError(
            "analysis_type muss 'transient' oder 'static' sein."
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)

    # GUI-Eingabe von km/h in die für x = v*t benötigte Einheit m/s umrechnen.
    speed_m_s = speed_kmh / 3.6
    stations = rails[0].stations
    for rail in rails:
        if len(rail.node_ids) != len(rail.stations):
            raise APDLGeneratorError(
                "Zu jeder Schienenstation muss genau eine reale Node-ID vorliegen."
            )
    station_node_maps = [
        dict(zip(rail.stations, rail.node_ids)) for rail in rails
    ]
    x_start = stations[0]
    x_end = stations[-1]

    # Gesamtdauer: führende Achse fährt auf die Brücke, anschließend verlässt
    # die letzte Achse die Brücke vollständig.
    train_length = max(axle.offset_m for axle in axles)
    physical_duration = (
        x_end - x_start + train_length
    ) / speed_m_s

    number_of_steps = math.ceil(physical_duration / dt_s) + 1
    # Gleichmäßige Verteilung einer Achslast auf alle modellierten Schienen.
    # Bei zwei Schienen erhält jede Schiene 50 % der Achslast.
    rail_fraction = 1.0 / len(rails)

    source_path_without_suffix = (
        source_model.resolve().with_suffix("").as_posix()
    )
    source_suffix = source_model.suffix.lstrip(".") or "apdl"

    is_static = analysis_type == "static"
    analysis_label = (
        "statische Wanderlastanalyse"
        if is_static
        else "transiente Wanderlastanalyse"
    )
    saved_results = tuple(c for c in saved_results if not (is_static and c.upper() == "A"))
    output_commands = [
        f"OUTRES,{category},LAST"
        for category in saved_results
    ]
    total_result_steps = number_of_steps + (1 if is_static else 2)
    lines: list[str] = [
        "! ============================================================",
        f"! BridgeTool - automatisch erzeugte {analysis_label}",
        f"! Ausgangsmodell: {source_model.resolve().as_posix()}",
        "! Korrektur: positive globale Z-Richtung nach unten; FZ > 0.",
        f"! Geschwindigkeit: {speed_kmh:.3f} km/h",
        f"! Zeitschrittweite: {dt_s:.9f} s",
        f"! Anzahl der Achsen: {len(axles)}",
        f"! Anzahl der Schienenlinien: {len(rails)}",
        "! Vorausgesetzte Modelleinheiten: m, kN, t, s",
        "! ============================================================",
        f"/INPUT,'{source_path_without_suffix}',{source_suffix}",
        "ALLSEL,ALL",
        "FINISH",
        "/SOLU",
        "ANTYPE,STATIC" if is_static else "ANTYPE,TRANS",
        *( [] if is_static else ["TRNOPT,FULL"] ),
        "KBC,1",
        *( [] if is_static else [
            "AUTOTS,OFF",
            f"DELTIM,{dt_s:.12g}",
            f"ALPHAD,{damping_alpha:.12g}",
            f"BETAD,{damping_beta:.12g}",
            # Restartpunkt alle 100 Lastschritte, maximal 6 Dateien behalten.
            # Dadurch kann eine sauber abgebrochene transiente Rechnung mit
            # höchstens rund 100 erneut zu lösenden Zeitschritten fortgesetzt werden.
            "RESCONTROL,DEFINE,-100,LAST,-1,,6",
        ] ),
        "OUTRES,ALL,NONE",
        *output_commands,
        "ALLSEL,ALL",
        "FDELE,ALL,ALL",
        *( [] if is_static else [
            f"! BRIDGETOOL_LOADSTEP,1,{total_result_steps}",
            f"TIME,{dt_s:.12g}",
            "NSUBST,1,1,1",
            "SOLVE",
            "",
        ] ),
    ]

    peak_active_axles = 0

    # Zeitintegration der bewegten Last: In jedem Schritt werden sämtliche
    # Achspositionen und daraus die aktuellen Knotenlasten neu berechnet.
    for step in range(number_of_steps + 1):
        physical_time = step * dt_s
        # Position der führenden Achse zum physikalischen Zeitpunkt t.
        lead_position = x_start + speed_m_s * physical_time

        # Schlüssel: reale Node-ID des belasteten Knotens; Wert: resultierende Last.
        # Das Dictionary ermöglicht das korrekte Addieren mehrerer Achslasten,
        # die im selben Zeitschritt auf denselben Knoten wirken.
        loads: dict[int, float] = {}
        active_axles = 0

        for axle in axles:
            # Grundgleichung der bewegten Achslast:
            # x_i(t) = x_start + v*t - s_i.
            axle_position = lead_position - axle.offset_m

            if x_start - 1e-9 <= axle_position <= x_end + 1e-9:
                active_axles += 1

            # Modellkonvention: positive FZ-Richtung bedeutet eine nach unten wirkende Last.
            # load_scale kann für Lastfaktoren verwendet werden.
            distributed_loads = interpolate_to_stations(
                axle_position,
                axle.load_kN * load_scale,
                stations,
            )

            for rail, station_node_map in zip(rails, station_node_maps):
                for x_coordinate, load_value in distributed_loads.items():
                    try:
                        node_id = station_node_map[x_coordinate]
                    except KeyError as exc:
                        raise APDLGeneratorError(
                            "Für die Laststation wurde keine reale Node-ID "
                            f"gefunden: X={x_coordinate:.9f}, "
                            f"Y={rail.y:.9f}, Z={rail.z:.9f}."
                        ) from exc
                    # Wichtig: Lasten addieren und nicht überschreiben.
                    # Dadurch bleibt die Gesamtlast auch bei gleichzeitig am
                    # selben Knoten wirkenden Achsen erhalten.
                    loads[node_id] = (
                        loads.get(node_id, 0.0)
                        + load_value * rail_fraction
                    )

        peak_active_axles = max(
            peak_active_axles,
            active_axles,
        )

        # Bei der statischen Analyse ist TIME nur ein monoton wachsender
        # Lastschrittparameter. Bei der transienten Analyse kommt der
        # unbelastete Initialisierungsschritt hinzu.
        apdl_time = (step + (1 if is_static else 2)) * dt_s

        lines.extend(
            [
                (
                    f"! Lastschritt {step + 1}/{number_of_steps + 1}; "
                    f"physikalische Zeit t={physical_time:.9f} s; "
                    f"aktive Achsen={active_axles}"
                ),
                "ALLSEL,ALL",
                "FDELE,ALL,ALL",
            ]
        )

        for node_id, load_value in sorted(loads.items()):
            if abs(load_value) < 1e-10:
                continue
            lines.append(f"F,{node_id},FZ,{load_value:.9f}")

        load_step_index = step + (1 if is_static else 2)
        lines.extend(
            [
                f"! BRIDGETOOL_LOADSTEP,{load_step_index},{total_result_steps}",
                f"TIME,{apdl_time:.12g}",
                "NSUBST,1,1,1",
                "SOLVE",
                "",
            ]
        )

    lines.extend(
        [
            "ALLSEL,ALL",
            "FDELE,ALL,ALL",
            "FINISH",
            "",
        ]
    )

    if monitor_xyz is not None:
        monitor_x, monitor_y, monitor_z = monitor_xyz

        lines.extend(
            [
                "! Automatische Ausgabe der Zeitverlaeufe mit POST26",
                "/POST26",
                *apdl_select_node(
                    monitor_x,
                    monitor_y,
                    monitor_z,
                    coordinate_tolerance_m,
                    "_monid",
                ),
                "*IF,_monid,LE,0,THEN",
                (
                    "  /COM,WARNUNG: Monitorknoten nicht gefunden bei "
                    f"X={monitor_x}, Y={monitor_y}, Z={monitor_z}"
                ),
                "*ELSE",
                "  NSOL,2,_monid,U,Z,UZ",
                *(["  NSOL,3,_monid,ACC,Z,AZ"] if "A" in saved_results else []),
                "  /OUTPUT,monitor_history,txt",
                "  PRVAR,2,3" if "A" in saved_results else "  PRVAR,2",
                "  /OUTPUT",
                "*ENDIF",
                "FINISH",
            ]
        )

    output_path.write_text(
        "\n".join(lines),
        encoding="utf-8",
    )

    return {
        "source_model": str(source_model),
        "generated_apdl": str(output_path),
        "bridge_length_m": x_end - x_start,
        "train_length_m": train_length,
        "speed_kmh": speed_kmh,
        "dt_s": dt_s,
        "time_steps": total_result_steps,
        "axles": len(axles),
        "peak_active_axles": peak_active_axles,
        "rails": len(rails),
        "analysis_type": analysis_type,
        "restart_checkpoint_interval": (100 if not is_static else None),
        "restart_max_files": (6 if not is_static else None),
    }


def ensure_rail_node_file(
    request: APDLGenerationRequest,
    rail_coordinates: Sequence[tuple[float, float]],
) -> Path:
    """Erzeugt bei Bedarf die reale Schienenknotentabelle mit MAPDL."""
    # Source path + contents and rail selection prevent cross-model cache reuse.
    identity = hashlib.sha256()
    identity.update(str(request.bridge_model.resolve()).encode("utf-8"))
    identity.update(request.bridge_model.read_bytes())
    identity.update(repr((rail_coordinates, request.coordinate_tolerance_m)).encode("utf-8"))
    cache_directory = (project_result_root(request.output_path.parent) / "_cache" / "rail_nodes"
                       / identity.hexdigest()[:24])
    node_csv = (
        request.rail_node_csv
        if request.rail_node_csv is not None
        else cache_directory
        / f"{request.bridge_model.stem}_{request.track}_rail_nodes.csv"
    )
    node_csv = node_csv.resolve()
    cache_is_current = (
        node_csv.is_file()
        and node_csv.stat().st_mtime >= request.bridge_model.stat().st_mtime
    )
    if cache_is_current and not request.refresh_rail_nodes:
        try:
            read_rail_nodes(
                node_csv,
                rail_coordinates,
                request.coordinate_tolerance_m,
            )
        except APDLGeneratorError:
            # Ein alter oder fehlerhaft formatierter Cache wird automatisch
            # verworfen und neu mit MAPDL erzeugt.
            pass
        else:
            return node_csv

    pending_csv = node_csv.with_name(f"{node_csv.stem}.pending.csv")
    if pending_csv.exists():
        pending_csv.unlink()
    export_apdl = node_csv.with_name(f"{node_csv.stem}_export.apdl")
    write_rail_node_export_apdl(
        source_model=request.bridge_model,
        output_path=export_apdl,
        node_csv=pending_csv,
        rail_coordinates=rail_coordinates,
        tolerance=request.coordinate_tolerance_m,
    )

    try:
        from .mapdl_runner import MAPDLRunRequest, MAPDLRunner
    except ImportError as exc:
        raise APDLGeneratorError(
            f"MAPDL-Runner konnte nicht importiert werden: {exc}"
        ) from exc

    working_directory = node_csv.parent
    runner_request = MAPDLRunRequest(
        apdl_file=export_apdl,
        working_directory=working_directory,
        job_name=f"rail_nodes_{request.track}",
        executable=request.mapdl_executable,
        number_of_processors=request.mapdl_number_of_processors,
        timeout_seconds=request.mapdl_timeout_seconds,
        require_result_file=False,
    )
    MAPDLRunner().run(runner_request)

    if not pending_csv.is_file() or pending_csv.stat().st_size == 0:
        raise APDLGeneratorError(
            "MAPDL hat keine verwertbare Schienenknotendatei erzeugt: "
            f"{pending_csv}"
        )

    # Den frisch erzeugten Export prüfen, bevor er den Cache ersetzt.
    read_rail_nodes(
        pending_csv,
        rail_coordinates,
        request.coordinate_tolerance_m,
    )

    # Erst nach einem erfolgreichen Export wird der bestehende Cache atomar
    # ersetzt; ein fehlgeschlagener MAPDL-Lauf zerstört ihn dadurch nicht.
    pending_csv.replace(node_csv)
    return node_csv


class APDLGenerator:
    """
    GUI-freundliche Fassade für die APDL-Erzeugung.

    Beispiel:
        generator = APDLGenerator()
        result = generator.generate(request)
    """

    def generate(
        self,
        request: APDLGenerationRequest,
    ) -> APDLGenerationResult:
        self._validate_request(request)

        rail_coordinates = self._resolve_rail_coordinates(request)
        rail_node_file = ensure_rail_node_file(request, rail_coordinates)
        rails = read_rail_nodes(
            rail_node_file,
            rail_coordinates,
            request.coordinate_tolerance_m,
        )
        axles = self._resolve_axles(request)
        monitor_xyz = request.monitor_xyz
        if monitor_xyz == (32.75, 3.55, 10.05):
            from .track_detection import REFERENCE_SHA
            if hashlib.sha256(request.bridge_model.read_bytes()).hexdigest() != REFERENCE_SHA:
                rail = rails[-1]
                mid = (rail.stations[0] + rail.stations[-1])/2
                monitor_xyz = (min(rail.stations,key=lambda x:abs(x-mid)), rail.y, rail.z)

        if request.manual_dt_s is not None:
            dt_s = float(request.manual_dt_s)
            if dt_s <= 0:
                raise APDLGeneratorError(
                    "Die manuelle Zeitschrittweite muss positiv sein."
                )
        else:
            dt_s = choose_time_step(
                rails[0].stations,
                request.speed_kmh / 3.6,
                request.spatial_substeps,
                request.max_dt_s,
            )

        profile_saved_results = self._profile(request.calculation_mode)[2]
        saved_results = (
            tuple(request.saved_results_override)
            if request.saved_results_override
            else output_categories({"analysis_type": request.analysis_type}, profile_saved_results)
        )
        if request.analysis_type.strip().lower() == "static":
            saved_results = tuple(c for c in saved_results if c.upper() != "A")

        summary = generate_apdl_file(
            source_model=request.bridge_model,
            output_path=request.output_path,
            rails=rails,
            axles=axles,
            speed_kmh=request.speed_kmh,
            dt_s=dt_s,
            damping_alpha=request.damping_alpha,
            damping_beta=request.damping_beta,
            output_every=request.output_every,
            coordinate_tolerance_m=request.coordinate_tolerance_m,
            monitor_xyz=monitor_xyz,
            load_scale=request.load_scale,
            analysis_type=request.analysis_type,
            saved_results=saved_results,
        )

        summary_path = request.summary_path
        if summary_path is None:
            summary_path = request.output_path.with_suffix(".json")

        output_level, _, _profile_saved_results, _ = self._profile(
            request.calculation_mode
        )
        result = APDLGenerationResult(
            source_model=str(summary["source_model"]),
            generated_apdl=str(summary["generated_apdl"]),
            bridge_length_m=float(summary["bridge_length_m"]),
            train_length_m=float(summary["train_length_m"]),
            speed_kmh=float(summary["speed_kmh"]),
            dt_s=float(summary["dt_s"]),
            time_steps=int(summary["time_steps"]),
            axles=int(summary["axles"]),
            peak_active_axles=int(summary["peak_active_axles"]),
            rails=int(summary["rails"]),
            track=request.track,
            train=request.train,
            rail_coordinates=list(rail_coordinates),
            analysis_type=request.analysis_type,
            output_level=output_level,
            saved_results=tuple(saved_results),
            summary_file=str(summary_path),
            rail_node_file=str(rail_node_file),
        )

        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(
            json.dumps(
                {
                    **result.to_dict(),
                    "calculation_mode": request.calculation_mode,
                    "vertical_load_sign": 1,
                    "model_sha256": hashlib.sha256(request.bridge_model.read_bytes()).hexdigest(),
                    "time_step_mode": (
                        "manual" if request.manual_dt_s is not None else "auto"
                    ),
                    "manual_dt_s": request.manual_dt_s,
                    "spatial_substeps": request.spatial_substeps,
                    "max_dt_s": request.max_dt_s,
                    "damping_alpha": request.damping_alpha if request.analysis_type == "transient" else 0.0,
                    "damping_beta": request.damping_beta if request.analysis_type == "transient" else 0.0,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        return result

    @staticmethod
    def _validate_request(request: APDLGenerationRequest) -> None:
        if not all(math.isfinite(x) and x >= 0 for x in (request.damping_alpha, request.damping_beta)):
            raise APDLGeneratorError("Ungültige Rayleigh-Koeffizienten.")
        if not request.bridge_model.is_file():
            raise APDLGeneratorError(
                f"Brückenmodell nicht gefunden: {request.bridge_model}"
            )

        if request.speed_kmh <= 0:
            raise APDLGeneratorError(
                "Die Geschwindigkeit muss positiv sein."
            )

        if request.spatial_substeps < 1:
            raise APDLGeneratorError(
                "spatial_substeps muss mindestens 1 sein."
            )
        if request.manual_dt_s is not None and request.manual_dt_s <= 0:
            raise APDLGeneratorError(
                "manual_dt_s muss positiv sein."
            )

        if request.output_every < 1:
            raise APDLGeneratorError(
                "output_every muss mindestens 1 sein."
            )

        if request.coordinate_tolerance_m <= 0:
            raise APDLGeneratorError(
                "Die Koordinatentoleranz muss positiv sein."
            )

        if request.load_scale <= 0:
            raise APDLGeneratorError(
                "Der Lastfaktor muss positiv sein."
            )
        if request.mapdl_number_of_processors < 1:
            raise APDLGeneratorError(
                "mapdl_number_of_processors muss mindestens 1 sein."
            )
        if (
            request.mapdl_timeout_seconds is not None
            and request.mapdl_timeout_seconds <= 0
        ):
            raise APDLGeneratorError(
                "mapdl_timeout_seconds muss positiv sein."
            )
        if request.analysis_type.strip().lower() not in {
            "transient",
            "static",
        }:
            raise APDLGeneratorError(
                "Analyseart muss 'transient' oder 'static' sein."
            )
        if request.calculation_mode.strip().lower() not in {
            "fast",
            "standard",
            "fine",
        }:
            raise APDLGeneratorError(
                "Rechenmodus muss 'fast', 'standard' oder 'fine' sein."
            )

    @staticmethod
    def _profile(
        calculation_mode: str,
    ) -> tuple[str, int, tuple[str, ...], float]:
        profiles = {
            "fast": ("Schnellscan", 1, ("NSOL",), 0.008),
            "standard": ("Standard", 2, ("NSOL", "RSOL"), 0.004),
            "fine": (
                "Fein",
                4,
                ("NSOL", "RSOL", "ESOL"),
                0.002,
            ),
        }
        return profiles[calculation_mode.strip().lower()]

    @staticmethod
    def _resolve_rail_coordinates(
        request: APDLGenerationRequest,
    ) -> Sequence[tuple[float, float]]:
        if request.track == "custom":
            if not request.custom_rail_coordinates:
                raise APDLGeneratorError(
                    "Für track='custom' müssen Schienenkoordinaten "
                    "angegeben werden."
                )
            return request.custom_rail_coordinates

        return resolve_rail_coordinates(
            request.bridge_model, request.track, require_confirmed=True
        )

    @staticmethod
    def _resolve_axles(
        request: APDLGenerationRequest,
    ) -> list[Axle]:
        train_name = request.train.upper().strip()

        if train_name in HSLM_A_TABLE or train_name.startswith("HSLM-A"):
            return hslm_a_axles(train_name)

        if train_name in {"B", "HSLM-B"}:
            return hslm_b_axles(
                request.hslm_b_axles,
                request.hslm_b_spacing_m,
                request.hslm_b_load_kN,
            )

        if train_name == "CUSTOM":
            if request.custom_train_csv is None:
                raise APDLGeneratorError(
                    "Für einen benutzerdefinierten Zug ist eine CSV-Datei "
                    "erforderlich."
                )
            return custom_axles_from_csv(request.custom_train_csv)

        raise APDLGeneratorError(
            "Zugmodell muss A1 bis A10, HSLM-B oder CUSTOM sein."
        )


def generate_from_gui_parameters(parameters: dict) -> APDLGenerationResult:
    """
    Komfortfunktion für die direkte Verwendung im Controller.

    Erwartete GUI-Schlüssel:
        bridge_model
        train
        speed_kmh
        track
        output_dir
    """
    bridge_model = Path(parameters["bridge_model"])
    output_dir = new_case_directory(parameters)
    train = str(parameters["train"])
    speed_kmh = float(parameters["speed_kmh"])
    track = str(parameters["track"])
    analysis_type = str(
        parameters.get("analysis_type", "transient")
    ).strip().lower()
    calculation_mode = str(
        parameters.get("calculation_mode", "fine")
    ).strip().lower()
    _, profile_spatial_substeps, profile_saved_results, profile_max_dt_s = (
        APDLGenerator._profile(calculation_mode)
    )

    time_step_mode = str(
        parameters.get("time_step_mode", "auto")
    ).strip().lower()
    if time_step_mode == "manual":
        manual_dt_s = float(parameters.get("manual_dt_s", 0.0))
        if manual_dt_s <= 0:
            raise APDLGeneratorError(
                "Die manuelle Zeitschrittweite muss positiv sein."
            )
        spatial_substeps = max(
            1,
            int(parameters.get("spatial_substeps", profile_spatial_substeps)),
        )
        max_dt_s = None
    else:
        # Schnellscan, Standard und Fein sind gleichermaßen frei konfigurierbar.
        manual_dt_s = None
        spatial_substeps = max(
            1,
            int(parameters.get("spatial_substeps", profile_spatial_substeps)),
        )
        raw_max_dt = parameters.get("max_dt_s", profile_max_dt_s)
        max_dt_s = float(raw_max_dt) if raw_max_dt is not None else None

    # Die Ergebnisauswahl steuert in JEDEM Profil die RST-Ausgabefamilien.
    # NSOL bleibt technisch aktiv. A ist eine separate RST-Ausgabefamilie.
    selected_results = {
        str(value).strip().lower()
        for value in parameters.get("selected_results", [])
        if str(value).strip()
    }
    if selected_results:
        selected_saved_results = ["NSOL"]
        if "reaction" in selected_results:
            selected_saved_results.append("RSOL")
        beam_keys = {
            "stress", "axial", "shear_y", "shear_z",
            "moment_y", "moment_z", "torsion",
        }
        if selected_results & beam_keys:
            selected_saved_results.append("ESOL")
        saved_results_override = tuple(selected_saved_results)
    else:
        saved_results_override = tuple(profile_saved_results)
    saved_results_override = output_categories(parameters, saved_results_override)

    # Die automatische Voranalyse benötigt keinen zusätzlichen POST26-Monitor.
    # Dadurch entfällt nach jedem Schnellscan-/Standard-Lauf ein kompletter
    # zusätzlicher Ergebniszugriff. Für Fein bleibt das bisherige Verhalten.
    if (
        calculation_mode in {"fast", "standard"}
        or str(parameters.get("analysis_workflow", "")).lower() == "search"
    ):
        monitor_xyz = None
    else:
        raw_monitor = parameters.get("monitor_xyz")
        monitor_xyz = (
            tuple(float(value) for value in raw_monitor)
            if raw_monitor
            else (32.75, 3.55, 10.05)
        )

    safe_train_name = (
        train.upper()
        .replace("HSLM-", "")
        .replace(" ", "_")
    )
    speed_label = f"{speed_kmh:g}".replace(".", "_")

    output_path = output_dir / (
        f"run_{safe_train_name}_{speed_label}kmh_{track}_{analysis_type}.apdl"
    )

    damping_alpha, damping_beta = solver_coefficients(parameters)
    request = APDLGenerationRequest(
        damping_alpha=damping_alpha,
        damping_beta=damping_beta,
        bridge_model=bridge_model,
        output_path=output_path,
        train=train,
        speed_kmh=speed_kmh,
        analysis_type=analysis_type,
        calculation_mode=calculation_mode,
        track=track,
        spatial_substeps=spatial_substeps,
        monitor_xyz=monitor_xyz,
        max_dt_s=max_dt_s,
        manual_dt_s=manual_dt_s,
        saved_results_override=saved_results_override,
        rail_node_csv=(
            Path(parameters["rail_node_csv"])
            if parameters.get("rail_node_csv")
            else None
        ),
        refresh_rail_nodes=bool(parameters.get("refresh_rail_nodes", False)),
        mapdl_executable=(
            Path(
                parameters.get("mapdl_executable")
                or os.getenv("MAPDL_EXECUTABLE", "")
            )
            if (
                parameters.get("mapdl_executable")
                or os.getenv("MAPDL_EXECUTABLE")
            )
            else None
        ),
        mapdl_number_of_processors=int(
            parameters.get("mapdl_number_of_processors", 2)
        ),
        mapdl_timeout_seconds=(
            float(parameters["mapdl_timeout_seconds"])
            if parameters.get("mapdl_timeout_seconds") is not None
            else 600.0
        ),
        hslm_b_axles=int(parameters.get("hslm_b_axles", 10)),
        hslm_b_spacing_m=float(parameters.get("hslm_b_spacing_m", 3.0)),
        hslm_b_load_kN=float(parameters.get("hslm_b_load_kN", 170.0)),
    )

    result = APDLGenerator().generate(request)
    if analysis_type == "transient" and (damping_alpha or damping_beta):
        settings = {k: parameters[k] for k in ("damping_alpha", "damping_beta", "damping_f1_hz", "damping_f2_hz", "damping_zeta_percent", "damping_model_hash") if k in parameters}
        settings.update(damping_alpha=damping_alpha, damping_beta=damping_beta)
        (output_dir / "rayleigh_settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")

    # Search-step information is metadata only; it never changes the physical
    # Lastfall identity or output directory. Keep it next to the APDL so a
    # later report can explain how a speed was found.
    if result.summary_file:
        try:
            summary_path = Path(result.summary_file)
            payload = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload["analysis_workflow"] = str(
                    parameters.get("analysis_workflow", "cases")
                )
                if parameters.get("search_step"):
                    payload["search_step"] = str(parameters.get("search_step"))
                payload["calculation_mode_name"] = str(
                    parameters.get("calculation_mode_name", "Berechnung")
                )
                if analysis_type == "transient":
                    for key in ("damping_f1_hz", "damping_f2_hz", "damping_zeta_percent", "damping_model_hash"):
                        if key in parameters:
                            payload[key] = parameters[key]
                payload["selected_results"] = list(
                    parameters.get("selected_results", [])
                )
                payload["direct_acceleration_required"] = "A" in result.saved_results
                summary_path.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
        except (OSError, ValueError, TypeError):
            pass

    return result
