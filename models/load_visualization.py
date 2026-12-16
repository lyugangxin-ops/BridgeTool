from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from models.apdl_generator import (
    resolve_rail_coordinates,
    APDLGeneratorError,
    Axle,
    Rail,
    build_rails,
    choose_time_step,
    hslm_a_axles,
    hslm_b_axles,
    interpolate_to_stations,
    parse_apdl_keypoints,
)


@dataclass(frozen=True)
class StationShare:
    """Anteil einer Achslast an einer Schienenstation, vor Aufteilung auf Schienen."""
    x_m: float
    force_kN: float


@dataclass(frozen=True)
class AxleState:
    """Position und Lastverteilung einer einzelnen Achse zu einem Zeitpunkt."""
    index: int
    offset_m: float
    position_m: float
    load_kN: float
    on_bridge: bool
    station_shares: tuple[StationShare, ...]


@dataclass(frozen=True)
class NodeLoad:
    """Resultierende vertikale Last an einem echten MAPDL-Knotenort."""
    rail_index: int
    station_index: int
    x_m: float
    y_m: float
    z_m: float
    fz_kN: float
    mapdl_node_id: int | None = None

    @property
    def reference(self) -> str:
        if self.mapdl_node_id is not None:
            return f"Node {self.mapdl_node_id}"

        # Bei LMESH-Modellen entsteht die Knotennummer erst beim Vernetzen
        # in MAPDL. Die Last wird trotzdem auf den echten FE-Knoten an
        # genau dieser XYZ-Koordinate selektiert.
        return (
            "MAPDL-Node @ "
            f"({self.x_m:.3f}, {self.y_m:.3f}, {self.z_m:.3f})"
        )


@dataclass(frozen=True)
class LoadSnapshot:
    """Ein vollständiger physikalischer Lastzustand für einen Zeitschritt."""
    step: int
    time_s: float
    lead_position_m: float
    axles: tuple[AxleState, ...]
    node_loads: tuple[NodeLoad, ...]

    @property
    def active_axles(self) -> int:
        return sum(1 for axle in self.axles if axle.on_bridge)


@dataclass(frozen=True)
class LoadCase:
    """
    Reine, solverunabhängige Beschreibung der bewegten Last.

    snapshot(step) verwendet exakt dieselben Grundgleichungen wie der
    APDL-Generator. Dadurch kann die Lastaufbringung vor einer MAPDL-Rechnung
    kontrolliert und animiert werden.
    """
    source_model: Path
    train: str
    speed_kmh: float
    track: str
    dt_s: float
    max_step: int
    rails: tuple[Rail, ...]
    axles: tuple[Axle, ...]
    x_start_m: float
    x_end_m: float
    explicit_nodes: tuple[tuple[int, float, float, float], ...] = ()

    @property
    def number_of_steps(self) -> int:
        return self.max_step + 1

    @property
    def duration_s(self) -> float:
        return self.max_step * self.dt_s

    def snapshot(self, step: int) -> LoadSnapshot:
        step = max(0, min(int(step), self.max_step))
        time_s = step * self.dt_s
        speed_m_s = self.speed_kmh / 3.6
        lead_position = self.x_start_m + speed_m_s * time_s
        stations = self.rails[0].stations
        rail_fraction = 1.0 / len(self.rails)

        axle_states: list[AxleState] = []
        accumulated: dict[tuple[int, int], float] = {}

        station_index = {
            round(x, 9): index
            for index, x in enumerate(stations, start=1)
        }

        for axle_index, axle in enumerate(self.axles, start=1):
            position = lead_position - axle.offset_m
            on_bridge = self.x_start_m - 1e-9 <= position <= self.x_end_m + 1e-9

            # Positive Werte für die nachvollziehbare Achslast-Aufteilung.
            positive_distribution = interpolate_to_stations(
                position,
                axle.load_kN,
                stations,
            )
            shares = tuple(
                StationShare(x_m=x, force_kN=value)
                for x, value in sorted(positive_distribution.items())
            )

            axle_states.append(
                AxleState(
                    index=axle_index,
                    offset_m=axle.offset_m,
                    position_m=position,
                    load_kN=axle.load_kN,
                    on_bridge=on_bridge,
                    station_shares=shares,
                )
            )

            # Modellkonvention: FZ nach unten ist positiv.
            for rail_index, _rail in enumerate(self.rails, start=1):
                for x, force in positive_distribution.items():
                    s_index = station_index[round(x, 9)]
                    key = (rail_index, s_index)
                    accumulated[key] = (
                        accumulated.get(key, 0.0)
                        + force * rail_fraction
                    )

        node_loads: list[NodeLoad] = []
        for (rail_index, s_index), fz in sorted(accumulated.items()):
            if abs(fz) < 1e-12:
                continue
            rail = self.rails[rail_index - 1]
            x = rail.stations[s_index - 1]
            explicit_node_map = {
                node_id: (nx, ny, nz)
                for node_id, nx, ny, nz in self.explicit_nodes
            }
            node_loads.append(
                NodeLoad(
                    rail_index=rail_index,
                    station_index=s_index,
                    x_m=x,
                    y_m=rail.y,
                    z_m=rail.z,
                    fz_kN=fz,
                    mapdl_node_id=_match_explicit_node_id(
                        explicit_node_map,
                        x,
                        rail.y,
                        rail.z,
                    ),
                )
            )

        return LoadSnapshot(
            step=step,
            time_s=time_s,
            lead_position_m=lead_position,
            axles=tuple(axle_states),
            node_loads=tuple(node_loads),
        )


def _parse_explicit_apdl_nodes(
    model_path: Path,
) -> dict[int, tuple[float, float, float]]:
    """Liest echte MAPDL-Knoten aus expliziten N,ID,X,Y,Z-Befehlen."""
    nodes: dict[int, tuple[float, float, float]] = {}
    pattern = re.compile(
        r"^\s*N\s*,\s*([+-]?\d+)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)\s*,\s*"
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)",
        re.IGNORECASE,
    )

    try:
        lines = model_path.read_text(
            encoding="utf-8",
            errors="ignore",
        ).splitlines()
    except OSError:
        return nodes

    for raw_line in lines:
        line = raw_line.split("!", 1)[0].strip()
        match = pattern.match(line)
        if match is None:
            continue
        nodes[int(match.group(1))] = (
            float(match.group(2)),
            float(match.group(3)),
            float(match.group(4)),
        )
    return nodes


def _match_explicit_node_id(
    nodes: Mapping[int, tuple[float, float, float]],
    x: float,
    y: float,
    z: float,
    tolerance: float = 1e-5,
) -> int | None:
    matches = [
        node_id
        for node_id, (nx, ny, nz) in nodes.items()
        if abs(nx - x) <= tolerance
        and abs(ny - y) <= tolerance
        and abs(nz - z) <= tolerance
    ]
    return min(matches) if matches else None


def _profile(calculation_mode: str) -> tuple[int, float]:
    """spatial_substeps, max_dt_s – identisch zu APDLGenerator._profile()."""
    profiles = {
        "fast": (1, 0.008),
        "standard": (2, 0.004),
        "fine": (4, 0.002),
    }
    key = str(calculation_mode or "fine").strip().lower()
    if key not in profiles:
        key = "fine"
    return profiles[key]


def _resolve_axles(parameters: Mapping[str, object]) -> list[Axle]:
    train = str(parameters.get("train", "HSLM-A1")).strip()
    upper = train.upper()

    if upper in {"B", "HSLM-B"}:
        return hslm_b_axles(
            int(parameters.get("hslm_b_axles", 10)),
            float(parameters.get("hslm_b_spacing_m", 3.0)),
            float(parameters.get("hslm_b_load_kN", 170.0)),
        )

    return hslm_a_axles(train)


def build_load_case(parameters: Mapping[str, object]) -> LoadCase:
    """Erzeugt die Lastkinematik aus den aktuellen GUI-Parametern."""
    model_path = Path(str(parameters.get("bridge_model", ""))).expanduser()
    if not model_path.is_file():
        raise APDLGeneratorError(f"Modelldatei nicht gefunden: {model_path}")

    speed_kmh = float(parameters.get("speed_kmh", 0.0))
    if speed_kmh <= 0:
        raise APDLGeneratorError("Die Geschwindigkeit muss positiv sein.")

    track = str(parameters.get("track", "track1"))
    model = parse_apdl_keypoints(model_path)
    rails = build_rails(model, resolve_rail_coordinates(model_path, track))
    axles = _resolve_axles(parameters)
    explicit_nodes_map = _parse_explicit_apdl_nodes(model_path)

    default_substeps, default_max_dt_s = _profile(
        str(parameters.get("calculation_mode", "fine"))
    )
    time_step_mode = str(parameters.get("time_step_mode", "auto")).lower()
    if time_step_mode == "manual":
        dt_s = float(parameters.get("manual_dt_s", 0.0))
        if dt_s <= 0:
            raise APDLGeneratorError("Die manuelle Zeitschrittweite muss positiv sein.")
    else:
        spatial_substeps = max(
            1, int(parameters.get("spatial_substeps", default_substeps))
        )
        max_dt_s = float(parameters.get("max_dt_s", default_max_dt_s))
        dt_s = choose_time_step(
            rails[0].stations,
            speed_kmh / 3.6,
            spatial_substeps,
            max_dt_s,
        )

    x_start = rails[0].stations[0]
    x_end = rails[0].stations[-1]
    train_length = max(axle.offset_m for axle in axles)
    duration = (x_end - x_start + train_length) / (speed_kmh / 3.6)

    # Entspricht der Schleifenlogik des APDL-Generators.
    max_step = math.ceil(duration / dt_s) + 1

    return LoadCase(
        source_model=model_path,
        train=str(parameters.get("train", "HSLM-A1")),
        speed_kmh=speed_kmh,
        track=track,
        dt_s=dt_s,
        max_step=max_step,
        rails=tuple(rails),
        axles=tuple(axles),
        x_start_m=x_start,
        x_end_m=x_end,
        explicit_nodes=tuple(
            (node_id, xyz[0], xyz[1], xyz[2])
            for node_id, xyz in sorted(explicit_nodes_map.items())
        ),
    )
