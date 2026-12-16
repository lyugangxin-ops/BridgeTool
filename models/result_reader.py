"""
BridgeTool 2.3 Final
models/result_reader.py

DPF-basierter Ergebnisleser für transiente MAPDL-RST-Dateien.

Wesentliche Eigenschaften:
- Kein zweiter MAPDL-/POST1-Lauf.
- Verschiebung, Beschleunigung und Reaktionskräfte.
- Automatische Erkennung von BEAM188 oder BEAM189 aus dem APDL-Modell.
- SMISC: Axialkraft, Querkräfte, Biegemomente, Torsion
  und linearisierte Normalspannung.
- SMISC-Operatoren werden nur einmal erzeugt und anschließend
  paketweise für verschiedene Zeitbereiche wiederverwendet.
- Geringerer Speicherverbrauch und kontinuierliche Fortschrittsanzeige.
- CSV- und JSON-Ausgabe.
"""

from __future__ import annotations

import csv
import gc
import json
import re
import shutil
from datetime import datetime
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .acceleration_output import (
    needs_acceleration, DIRECT_ACCELERATION, NO_ACCELERATION, STATIC_ACCELERATION,
)

try:
    from ansys.dpf import core as dpf
except ImportError:
    dpf = None


ProgressCallback = Callable[[str, Optional[int]], None]

RESULT_CACHE_VERSION = 11
NUMERICAL_ACCELERATION = "Numerische zweite Ableitung der Verschiebung"
_ACCELERATION_PROMPT = None

def install_acceleration_prompt(callback):
    """GUI supplies a thread-safe confirmation; headless readers stay strict."""
    global _ACCELERATION_PROMPT
    _ACCELERATION_PROMPT = callback

def confirm_derivative(path, error):
    return bool(_ACCELERATION_PROMPT and _ACCELERATION_PROMPT(Path(path), str(error)))

def has_acceleration(source):
    return source in (DIRECT_ACCELERATION, NUMERICAL_ACCELERATION)


def preserve_result_exports(rst_file: Path, output_directory: Path):
    files = [output_directory / (rst_file.stem + suffix) for suffix in
             ('_history.csv','_results.json','.bridgetool_cache.json')]
    files = [p for p in files if p.is_file()]
    if files:
        folder = output_directory / '_postprocessing_archive' / datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        folder.mkdir(parents=True, exist_ok=False)
        for path in files:
            shutil.copy2(path, folder / path.name)


RESULT_CACHE_SUFFIX = ".bridgetool_cache.json"


class ResultReaderError(RuntimeError):
    """Fehler beim direkten Lesen einer MAPDL-RST-Datei mit DPF."""


# BEAM188 und BEAM189 verwenden für diese Grundgrößen dieselben
# SMISC-Sequenznummern an den Enden I und J.
BEAM_FORCE_ITEMS: dict[str, tuple[int, int]] = {
    "axial": (1, 14),
    "moment_y": (2, 15),
    "moment_z": (3, 16),
    "torsion": (4, 17),
    "shear_z": (5, 18),
    "shear_y": (6, 19),
}

# SDIR, SByT, SByB, SBzT, SBzB
BEAM_STRESS_I = (31, 32, 33, 34, 35)
BEAM_STRESS_J = (36, 37, 38, 39, 40)


@dataclass(frozen=True)
class ResultReadRequest:
    rst_file: Path
    output_directory: Path
    bridge_model: Path | None = None
    analysis_type: str = "transient"

    displacement_component: str = "TOTAL"
    acceleration_component: str = "Z"
    include_acceleration: bool = True

    # Optionaler fester Kontrollknoten für Uz. Wird er gesetzt, bleibt die
    # Uz-Auswertung an diesem Knoten über mehrere Δt-Punkte vergleichbar.
    displacement_control_node_id: int | None = None
    # Für die automatische Wahl des endgültigen Uz-Kontrollknotens werden
    # pro Δt die maximalen |Uz|-Werte jedes FE-Knotens kompakt archiviert.
    collect_displacement_node_peaks: bool = False

    # Optionaler fester Kontrollknoten für Az. Wird er gesetzt, bleibt die
    # Az-Auswertung an diesem Knoten über mehrere Δt-Punkte vergleichbar.
    acceleration_control_node_id: int | None = None
    # Legacy-Schalter. In der automatischen Δt-Konvergenz wird Az nicht mehr
    # vom Uz-Knoten abgeleitet; der endgültige Az-Kontrollknoten wird aus den
    # globalen Az-Maximumknoten der gesamten Δt-Reihe per Häufigkeit gewählt.
    use_uz_as_acceleration_control: bool = False
    # Für die automatische Wahl des endgültigen Az-Kontrollknotens werden
    # pro Δt die maximalen |Az|-Werte jedes FE-Knotens kompakt archiviert.
    collect_acceleration_node_peaks: bool = False

    include_reaction_force: bool = True
    include_beam_smisc: bool = True
    # None = alle Balkenergebnisse (Legacy-Verhalten). Ansonsten werden nur
    # die ausgewählten SMISC-Gruppen ausgewertet.
    selected_beam_results: tuple[str, ...] | None = None

    # "full" = vollständige GUI-/Exportauswertung,
    # "peak_only" = nur Verschiebungs-/Beschleunigungspeaks für die Voranalyse.
    postprocess_level: str = "full"

    export_history_csv: bool = True
    export_summary_json: bool = True
    preserve_previous_exports: bool = False

    # Modell-Einheiten: m, kN, t, s.
    # Spannung aus SMISC: kN/m²; 1 kN/m² = 0.001 MPa.
    stress_to_mpa_factor: float = 0.001

    # Kleine Pakete senken den Speicherbedarf.
    # Obergrenze der SMISC-Paketgröße. Die effektive Größe wird zusätzlich
    # anhand der Elementanzahl begrenzt, damit die Auswertung schnell bleibt,
    # ohne den Arbeitsspeicher unnötig zu belasten.
    smisc_batch_size: int = 500


@dataclass(frozen=True)
class ResultSummary:
    rst_file: str
    number_of_result_sets: int
    number_of_nodes: int
    number_of_elements: int
    # Exakte FE-Knoten aus der tatsächlich berechneten RST-Datei:
    # (Node-ID, X, Y, Z)
    mesh_nodes: tuple[tuple[int, float, float, float], ...]

    displacement_mode: str
    displacement_name: str
    displacement_peaks: dict[str, dict[str, float | int | str | None]]
    displacement_history_mm: dict[str, list[float]]
    result_times_s: list[float]

    maximum_displacement_m: float
    maximum_displacement_mm: float
    displacement_result_set: int
    displacement_time_s: float
    displacement_node_id: int | None
    uz_control_node_id: int | None
    uz_control_result_set: int | None
    uz_control_time_s: float | None
    maximum_displacement_control_mm: float | None
    uz_control_history_mm: list[float]
    # Nur in der Δt-Konvergenz gefüllt: (Node-ID, max|Uz| [mm], Result-Set, t).
    displacement_node_peaks: tuple[tuple[int, float, int, float], ...]

    maximum_acceleration_m_s2: float | None
    acceleration_result_set: int | None
    acceleration_time_s: float | None
    acceleration_node_id: int | None
    az_control_node_id: int | None
    az_control_result_set: int | None
    az_control_time_s: float | None
    maximum_acceleration_control_m_s2: float | None
    az_control_history_m_s2: list[float]
    # Nur in der Δt-Konvergenz gefüllt: (Node-ID, max|Az|, Result-Set, t).
    # Damit kann der globale Az-Peak-Knoten der feinsten Referenzlösung
    # rückwirkend für ALLE Δt-Punkte ausgewertet werden, ohne alle großen RST
    # behalten oder die Serie ein zweites Mal rechnen zu müssen.
    acceleration_node_peaks: tuple[tuple[int, float, int, float], ...]

    maximum_reaction_force_kN: float | None
    reaction_force_result_set: int | None
    reaction_force_time_s: float | None
    reaction_force_node_id: int | None

    maximum_beam_axial_force_kN: float | None
    beam_axial_force_result_set: int | None
    beam_axial_force_time_s: float | None

    maximum_beam_shear_force_y_kN: float | None
    beam_shear_force_y_result_set: int | None
    beam_shear_force_y_time_s: float | None

    maximum_beam_shear_force_z_kN: float | None
    beam_shear_force_z_result_set: int | None
    beam_shear_force_z_time_s: float | None

    maximum_beam_bending_moment_y_kNm: float | None
    beam_bending_moment_y_result_set: int | None
    beam_bending_moment_y_time_s: float | None

    maximum_beam_bending_moment_z_kNm: float | None
    beam_bending_moment_z_result_set: int | None
    beam_bending_moment_z_time_s: float | None

    maximum_beam_torsional_moment_kNm: float | None
    beam_torsional_moment_result_set: int | None
    beam_torsional_moment_time_s: float | None

    # Kompatibilität mit der vorhandenen GUI:
    # Dies ist keine von-Mises-Spannung, sondern die maximale
    # linearisierte BEAM188-/BEAM189-Normalspannung.
    maximum_equivalent_stress_kn_m2: float | None
    maximum_equivalent_stress_mpa: float | None
    stress_result_set: int | None
    stress_time_s: float | None
    stress_element_id: int | None
    stress_description: str | None

    history_csv: str | None
    summary_json: str | None

    acceleration_source: str
    beam_smisc_source: str | None
    analysis_type: str = "transient"
    postprocess_level: str = "full"
    beam_peak_sections: dict[str, str] = field(default_factory=dict)
    acceleration_policy: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ResultSummary":
        payload = dict(data)
        # Rückwärtskompatibilität zu Cache-/Summary-Version 6: dort war der
        # Az-Kontrollwert noch identisch mit dem globalen Az-Maximum und wurde
        # nicht als separates Feld gespeichert. Alte Geschwindigkeitsfälle
        # müssen deshalb nicht unnötig erneut aus der großen RST gelesen werden.
        payload.setdefault(
            "maximum_displacement_control_mm",
            payload.get("maximum_displacement_mm"),
        )
        payload.setdefault("displacement_node_peaks", ())
        payload.setdefault(
            "maximum_acceleration_control_m_s2",
            payload.get("maximum_acceleration_m_s2"),
        )
        payload.setdefault("acceleration_node_peaks", ())
        return cls(**payload)


@dataclass
class BeamHistory:
    axial: np.ndarray
    shear_y: np.ndarray
    shear_z: np.ndarray
    moment_y: np.ndarray
    moment_z: np.ndarray
    torsion: np.ndarray
    stress_mpa: np.ndarray

    stress_max_kn_m2: float | None = None
    stress_set_index: int | None = None
    stress_element_id: int | None = None
    peak_sections: dict[str, str] = field(default_factory=dict)


class DPFResultReader:
    """Direkter DPF-Ergebnisleser für BEAM188/BEAM189 mit wiederverwendeten SMISC-Operatoren."""

    COMPONENT_INDEX = {"X": 0, "Y": 1, "Z": 2}

    def read(
        self,
        request: ResultReadRequest,
        progress_callback: ProgressCallback | None = None,
    ) -> ResultSummary:
        if dpf is None:
            raise ResultReaderError(
                "ansys-dpf-core ist nicht installiert. Nur das Auslesen von "
                "RST-Ergebnissen ist deaktiviert. Installation: "
                "python -m pip install ansys-dpf-core"
            )
        self._validate_request(request)

        rst_file = request.rst_file.resolve()
        output_directory = request.output_directory.resolve()
        output_directory.mkdir(parents=True, exist_ok=True)

        self._notify(
            progress_callback,
            "RST-Datei wird mit DPF geöffnet ...",
            5,
        )

        try:
            model = dpf.Model(str(rst_file))
        except Exception as exc:
            raise ResultReaderError(
                f"DPF konnte die RST-Datei nicht öffnen: {rst_file}. {exc}"
            ) from exc

        times = self._read_times(model)
        number_of_sets = len(times)

        if number_of_sets == 0:
            raise ResultReaderError(
                "Die RST-Datei enthält keine Ergebnissätze."
            )

        postprocess_level = str(request.postprocess_level or "full").strip().lower()
        peak_only = postprocess_level == "peak_only"

        beam_element_type = self._detect_beam_element_type(
            request.bridge_model
        )

        self._notify(
            progress_callback,
            (
                f"Balkenelement erkannt: {beam_element_type}."
                if beam_element_type != "BEAM18X"
                else (
                    "Balkenelement konnte nicht eindeutig erkannt werden; "
                    "kompatible BEAM188/BEAM189-SMISC-Zuordnung wird verwendet."
                )
            ),
            8,
        )

        self._notify(
            progress_callback,
            "Verschiebungen werden gelesen ...",
            15,
        )

        displacement, displacement_node_ids = self._read_vector_result(
            model=model,
            result_name="displacement",
            expected_sets=number_of_sets,
        )

        displacement_modes = {
            "TOTAL": np.linalg.norm(displacement, axis=2),
            "X": displacement[:, :, 0],
            "Y": displacement[:, :, 1],
            "Z": displacement[:, :, 2],
        }

        displacement_names = {
            "TOTAL": "Gesamtverschiebung (USUM / DMX)",
            "X": "Verschiebung Ux",
            "Y": "Verschiebung Uy",
            "Z": "Verschiebung Uz",
        }

        displacement_titles = {
            "TOTAL": "Max. Gesamtverschiebung",
            "X": "Max. Verschiebung Ux",
            "Y": "Max. Verschiebung Uy",
            "Z": "Max. Verschiebung Uz",
        }

        displacement_peaks: dict[
            str,
            dict[str, float | int | str | None],
        ] = {}

        # Kompakter Cache für Slider/Animation:
        # pro Ergebnissatz nur das betragsmäßige Maximum, nicht alle Knoten.
        displacement_history_mm = (
            {}
            if peak_only
            else {
                mode: (
                    np.nanmax(np.abs(values), axis=1) * 1000.0
                ).astype(float).tolist()
                for mode, values in displacement_modes.items()
            }
        )

        for mode, values in displacement_modes.items():
            peak_value, peak_set_index, peak_node_index = (
                self._absolute_global_max(values)
            )

            displacement_peaks[mode] = {
                "mode": mode,
                "name": displacement_names[mode],
                "title": displacement_titles[mode],
                "maximum_m": float(peak_value),
                "maximum_mm": float(peak_value * 1000.0),
                "result_set": int(peak_set_index + 1),
                "time_s": float(times[peak_set_index]),
                "node_id": self._safe_entity_id(
                    displacement_node_ids,
                    peak_node_index,
                ),
            }

        displacement_mode = request.displacement_component.upper()
        if displacement_mode not in displacement_peaks:
            displacement_mode = "TOTAL"

        displacement_component = displacement_modes[displacement_mode]
        displacement_name = displacement_names[displacement_mode]
        selected_displacement_peak = displacement_peaks[displacement_mode]

        uz_peak_value, uz_peak_set_index, uz_peak_node_index = (
            self._absolute_global_max(displacement_modes["Z"])
        )

        # Uz besitzt einen eigenen Kontrollknoten. Bei einem explizit
        # vorgegebenen Node wird genau dieser verwendet; im Auto-Modus ist
        # dieser einzelne RST zunächst am globalen Uz-Maximumknoten verankert.
        # dt_convergence_archive.py wählt anschließend über die gesamte Reihe
        # den häufigsten globalen Uz-Maximumknoten und wertet alle Δt-Punkte
        # rückwirkend an genau diesem Node aus.
        uz_control_node_index = None
        if request.displacement_control_node_id is not None:
            try:
                matches = np.where(
                    np.asarray(displacement_node_ids, dtype=int)
                    == int(request.displacement_control_node_id)
                )[0]
                if matches.size:
                    uz_control_node_index = int(matches[0])
            except (TypeError, ValueError):
                uz_control_node_index = None

        if uz_control_node_index is None and request.displacement_control_node_id is not None:
            raise ResultReaderError(
                f"Der für die Δt-Konvergenz gewählte Uz-Kontrollknoten "
                f"Node {int(request.displacement_control_node_id)} ist in der "
                "Verschiebungsauswertung der RST nicht vorhanden."
            )
        if uz_control_node_index is None:
            uz_control_node_index = uz_peak_node_index

        uz_control_node_id = self._safe_entity_id(
            displacement_node_ids,
            uz_control_node_index,
        )
        uz_control_values_m = displacement_modes["Z"][:, uz_control_node_index].astype(float)
        uz_control_abs = np.abs(uz_control_values_m)
        uz_control_safe = np.where(np.isfinite(uz_control_abs), uz_control_abs, -np.inf)
        if np.isfinite(uz_control_safe).any():
            uz_control_peak_index = int(np.argmax(uz_control_safe))
            maximum_displacement_control_mm = float(uz_control_safe[uz_control_peak_index] * 1000.0)
        else:
            uz_control_peak_index = int(uz_peak_set_index)
            maximum_displacement_control_mm = float(abs(uz_peak_value) * 1000.0)
        uz_control_history_mm = (
            []
            if peak_only
            else (uz_control_values_m * 1000.0).tolist()
        )

        # Kompakte nodale Uz-Hülle für die automatische Δt-Kontrollknotenwahl.
        displacement_node_peaks: tuple[tuple[int, float, int, float], ...] = ()
        if request.collect_displacement_node_peaks:
            absolute_uz_mm = np.abs(displacement_modes["Z"]) * 1000.0
            safe_uz = np.where(np.isfinite(absolute_uz_mm), absolute_uz_mm, -np.inf)
            if safe_uz.ndim == 2 and safe_uz.shape[1] == len(displacement_node_ids):
                peak_set_indices = np.argmax(safe_uz, axis=0)
                node_indices = np.arange(safe_uz.shape[1], dtype=int)
                peak_values = safe_uz[peak_set_indices, node_indices]
                compact_uz: list[tuple[int, float, int, float]] = []
                for node_index, peak_value in enumerate(peak_values):
                    if not np.isfinite(peak_value) or peak_value < 0:
                        continue
                    node_id = self._safe_entity_id(displacement_node_ids, node_index)
                    if node_id is None:
                        continue
                    set_index = int(peak_set_indices[node_index])
                    compact_uz.append((
                        int(node_id),
                        float(peak_value),
                        int(set_index + 1),
                        float(times[set_index]),
                    ))
                displacement_node_peaks = tuple(compact_uz)

        maximum_displacement = float(
            selected_displacement_peak["maximum_m"]
        )
        displacement_set_index = int(
            selected_displacement_peak["result_set"]
        ) - 1
        displacement_node_id = selected_displacement_peak["node_id"]

        self._notify(
            progress_callback,
            "Beschleunigungen werden ausgewertet ...",
            35,
        )

        is_static = request.analysis_type.strip().lower() == "static"
        if is_static or not request.include_acceleration:
            acceleration_component = np.zeros((number_of_sets, displacement.shape[1]), dtype=float)
            acceleration_node_ids = displacement_node_ids
            acceleration_source = STATIC_ACCELERATION if is_static else NO_ACCELERATION
        else:
            try:
                direct = self._try_read_direct_acceleration(
                    model=model, expected_sets=number_of_sets,
                    component=request.acceleration_component,
                    expected_node_ids=displacement_node_ids,
                    progress_callback=progress_callback,
                )
                if direct is None:
                    raise ResultReaderError("Direkte ANSYS-Beschleunigung fehlt (OUTRES,A,LAST).")
                acceleration_component, acceleration_node_ids = direct
                acceleration_source = DIRECT_ACCELERATION
            except Exception as exc:
                if not confirm_derivative(rst_file, exc):
                    raise ResultReaderError(f"Direkte Beschleunigung nicht lesbar; numerische Ableitung nicht bestätigt. {exc}") from exc
                acceleration_component = self._second_derivative(values=displacement[:, :, self._component_index(request.acceleration_component)], times=np.asarray(times, dtype=float))
                acceleration_node_ids = displacement_node_ids
                acceleration_source = NUMERICAL_ACCELERATION
                self._notify(progress_callback, "Az: bestätigte numerische zweite Ableitung der Verschiebung.", 38)

        acceleration_for_max = acceleration_component.copy()

        if number_of_sets >= 3 and acceleration_source != DIRECT_ACCELERATION:
            acceleration_for_max[0, :] = np.nan
            acceleration_for_max[-1, :] = np.nan

        (
            maximum_acceleration,
            acceleration_set_index,
            acceleration_node_index,
        ) = self._absolute_global_max(acceleration_for_max)
        acceleration_node_id = self._safe_entity_id(
            acceleration_node_ids,
            acceleration_node_index,
        )

        # Az-Kontrollpunkt bewusst von der globalen Az-Spitze trennen.
        # Für eine Δt-Konvergenz muss bei allen Δt derselbe physikalische
        # Knoten verglichen werden. Az besitzt bewusst einen eigenen
        # Kontrollknoten; der Uz-Knoten wird
        # hier niemals als Fallback verwendet. Ist kein manueller Az-Knoten
        # vorgegeben, bleibt dieser einzelne RST zunächst beim globalen
        # Az-Maximumknoten; für die Δt-Reihe wählt dt_convergence_archive.py
        # anschließend den globalen max.-|Az|-Knoten des feinsten Δt-Punkts
        # und wertet alle Δt-Punkte rückwirkend genau an diesem Node aus.
        control_node_id = request.acceleration_control_node_id

        control_node_index = None
        if control_node_id is not None:
            try:
                matches = np.where(
                    np.asarray(acceleration_node_ids, dtype=int) == int(control_node_id)
                )[0]
                if matches.size:
                    control_node_index = int(matches[0])
            except (TypeError, ValueError):
                control_node_index = None

        if control_node_index is None and request.acceleration_control_node_id is not None and has_acceleration(acceleration_source):
            raise ResultReaderError(
                f"Der für die Δt-Konvergenz gewählte Az-Kontrollknoten "
                f"Node {int(request.acceleration_control_node_id)} ist in der "
                "Beschleunigungsauswertung der RST nicht vorhanden."
            )
        if control_node_index is None:
            control_node_index = acceleration_node_index
            control_node_id = acceleration_node_id

        az_control_node_id = self._safe_entity_id(
            acceleration_node_ids,
            control_node_index,
        )
        az_control_values = acceleration_component[:, control_node_index].astype(float)
        az_control_for_max = az_control_values.copy()
        if number_of_sets >= 3 and acceleration_source != DIRECT_ACCELERATION:
            az_control_for_max[0] = np.nan
            az_control_for_max[-1] = np.nan
        finite_control = np.isfinite(az_control_for_max)
        if finite_control.any():
            az_control_peak_index = int(
                np.nanargmax(np.abs(az_control_for_max))
            )
            maximum_acceleration_control = float(
                abs(az_control_for_max[az_control_peak_index])
            )
        else:
            az_control_peak_index = acceleration_set_index
            maximum_acceleration_control = float(maximum_acceleration)

        az_control_history_m_s2 = (
            [] if peak_only or not has_acceleration(acceleration_source) else az_control_values.tolist()
        )

        # Kompakte nodale Az-Hülle für die automatische Δt-Kontrollknotenwahl.
        # Es wird NICHT der komplette Zeitverlauf je Knoten gespeichert, sondern
        # nur max|Az| samt Set/Zeit. Das ist klein genug für die Excel-Historie
        # und erlaubt später die rückwirkende Auswertung des endgültigen Knotens.
        acceleration_node_peaks: tuple[tuple[int, float, int, float], ...] = ()
        if request.collect_acceleration_node_peaks and has_acceleration(acceleration_source):
            absolute = np.abs(acceleration_for_max)
            safe = np.where(np.isfinite(absolute), absolute, -np.inf)
            if safe.ndim == 2 and safe.shape[1] == len(acceleration_node_ids):
                peak_set_indices = np.argmax(safe, axis=0)
                node_indices = np.arange(safe.shape[1], dtype=int)
                peak_values = safe[peak_set_indices, node_indices]
                compact: list[tuple[int, float, int, float]] = []
                for node_index, peak_value in enumerate(peak_values):
                    if not np.isfinite(peak_value) or peak_value < 0:
                        continue
                    node_id = self._safe_entity_id(acceleration_node_ids, node_index)
                    if node_id is None:
                        continue
                    set_index = int(peak_set_indices[node_index])
                    compact.append((
                        int(node_id),
                        float(peak_value),
                        int(set_index + 1),
                        float(times[set_index]),
                    ))
                acceleration_node_peaks = tuple(compact)

        reaction_history = None
        reaction_node_ids = None
        maximum_reaction = None
        reaction_set_index = None
        reaction_node_index = None

        if request.include_reaction_force:
            self._notify(
                progress_callback,
                "Reaktionskräfte werden gelesen ...",
                52,
            )

            try:
                reaction_history, reaction_node_ids = self._read_vector_result(
                    model=model,
                    result_name="reaction_force",
                    expected_sets=number_of_sets,
                    allow_missing_sets=True,
                )

                reaction_magnitude = np.linalg.norm(
                    reaction_history,
                    axis=2,
                )

                (
                    maximum_reaction,
                    reaction_set_index,
                    reaction_node_index,
                ) = self._absolute_global_max(reaction_magnitude)

            except Exception:
                reaction_history = None
                reaction_node_ids = None

        beam_history = None
        beam_source = None

        if request.include_beam_smisc:
            self._notify(
                progress_callback,
                f"{beam_element_type}-SMISC-Auswertung wird vorbereitet ...",
                65,
            )

            try:
                # Kleine Pakete (früher 50 Sets) verursachen bei 7.000+
                # Ergebnissätzen tausende einzelne DPF-Operatorauswertungen.
                # Die Paketgröße wird deshalb adaptiv an die Elementanzahl
                # angepasst. Ziel: ca. 500.000 Werte je SMISC-Item, maximal
                # request.smisc_batch_size Sets. Das reduziert die Anzahl der
                # DPF-Aufrufe deutlich, hält den Speicherbedarf aber begrenzt.
                try:
                    element_count = max(
                        1,
                        int(model.metadata.meshed_region.elements.n_elements),
                    )
                except Exception:
                    element_count = 1000

                memory_limited_batch = max(
                    50,
                    int(500_000 // element_count),
                )
                effective_batch_size = max(
                    50,
                    min(
                        int(request.smisc_batch_size),
                        memory_limited_batch,
                        number_of_sets,
                    ),
                )

                self._notify(
                    progress_callback,
                    (
                        f"{beam_element_type}-SMISC: Paketgröße "
                        f"{effective_batch_size} Sets "
                        f"({element_count} Elemente)."
                    ),
                    66,
                )

                beam_history = self._read_beam188_streaming(
                    model=model,
                    beam_element_type=beam_element_type,
                    number_of_sets=number_of_sets,
                    batch_size=effective_batch_size,
                    stress_to_mpa_factor=request.stress_to_mpa_factor,
                    progress_callback=progress_callback,
                    selected_results=request.selected_beam_results,
                )
                beam_source = (
                    f"DPF SMISC / {beam_element_type}, paketweise mit "
                    "wiederverwendeten Operatoren"
                )

            except Exception as exc:
                beam_history = None
                beam_source = None
                self._notify(
                    progress_callback,
                    f"SMISC wurde übersprungen: {exc}",
                    82,
                )

        if request.preserve_previous_exports:
            preserve_result_exports(rst_file, output_directory)
        history_csv = None

        if request.export_history_csv:
            self._notify(
                progress_callback,
                "Zeitverlauf wird als CSV gespeichert ...",
                87,
            )

            history_csv = (
                output_directory
                / f"{rst_file.stem}_history.csv"
            )

            # Reuse the already loaded arrays, including peak-only scans.
            # Write atomically so a cancelled/failed export cannot look complete.
            temporary_history = history_csv.with_suffix(".csv.tmp")
            try:
                self._write_history_csv(
                    path=temporary_history,
                    times=times,
                    displacement=displacement_component,
                    acceleration=acceleration_component if has_acceleration(acceleration_source) else None,
                    reaction_history=reaction_history,
                    beam_history=beam_history,
                    acceleration_source=acceleration_source,
                )
                temporary_history.replace(history_csv)
            finally:
                temporary_history.unlink(missing_ok=True)

        mesh = model.metadata.meshed_region

        # Exakte FE-Knoten direkt aus dem RST-Mesh lesen.
        # Damit verwendet die GUI nach einer Berechnung genau dieselben
        # Node-IDs und Koordinaten wie MAPDL/DPF.
        mesh_nodes: tuple[tuple[int, float, float, float], ...] = ()
        if not peak_only:
            try:
                node_ids = list(mesh.nodes.scoping.ids)
                coordinates = mesh.nodes.coordinates_field.data
                mesh_nodes = tuple(
                    (
                        int(node_ids[index]),
                        float(coordinates[index][0]),
                        float(coordinates[index][1]),
                        float(coordinates[index][2]),
                    )
                    for index in range(min(len(node_ids), len(coordinates)))
                )
            except Exception:
                # Ergebniswerte bleiben lesbar, auch falls eine ältere DPF-Version
                # die Koordinaten-API anders bereitstellt.
                mesh_nodes = ()

        summary_json = (
            output_directory
            / f"{rst_file.stem}_results.json"
            if request.export_summary_json
            else None
        )

        axial_peak = self._history_peak(
            beam_history.axial if beam_history else None
        )
        shear_y_peak = self._history_peak(
            beam_history.shear_y if beam_history else None
        )
        shear_z_peak = self._history_peak(
            beam_history.shear_z if beam_history else None
        )
        moment_y_peak = self._history_peak(
            beam_history.moment_y if beam_history else None
        )
        moment_z_peak = self._history_peak(
            beam_history.moment_z if beam_history else None
        )
        torsion_peak = self._history_peak(
            beam_history.torsion if beam_history else None
        )

        summary = ResultSummary(
            rst_file=str(rst_file),
            number_of_result_sets=number_of_sets,
            displacement_mode=displacement_mode,
            displacement_name=displacement_name,
            displacement_peaks=displacement_peaks,
            displacement_history_mm=(
                {} if peak_only else displacement_history_mm
            ),
            result_times_s=(
                [] if peak_only else [float(value) for value in times]
            ),
            number_of_nodes=int(mesh.nodes.n_nodes),
            number_of_elements=int(mesh.elements.n_elements),
            mesh_nodes=mesh_nodes,

            maximum_displacement_m=float(maximum_displacement),
            maximum_displacement_mm=float(
                maximum_displacement * 1000.0
            ),
            displacement_result_set=displacement_set_index + 1,
            displacement_time_s=float(
                times[displacement_set_index]
            ),
            displacement_node_id=(
                int(displacement_node_id)
                if displacement_node_id is not None
                else None
            ),
            uz_control_node_id=(
                int(uz_control_node_id)
                if uz_control_node_id is not None
                else None
            ),
            uz_control_result_set=int(uz_control_peak_index + 1),
            uz_control_time_s=float(times[uz_control_peak_index]),
            maximum_displacement_control_mm=float(maximum_displacement_control_mm),
            uz_control_history_mm=uz_control_history_mm,
            displacement_node_peaks=displacement_node_peaks,

            maximum_acceleration_m_s2=float(maximum_acceleration) if has_acceleration(acceleration_source) else None,
            acceleration_result_set=acceleration_set_index + 1 if has_acceleration(acceleration_source) else None,
            acceleration_time_s=float(times[acceleration_set_index]) if has_acceleration(acceleration_source) else None,
            acceleration_node_id=(
                int(acceleration_node_id)
                if acceleration_node_id is not None and has_acceleration(acceleration_source)
                else None
            ),
            az_control_node_id=(
                int(az_control_node_id)
                if az_control_node_id is not None and has_acceleration(acceleration_source)
                else None
            ),
            az_control_result_set=int(az_control_peak_index + 1) if has_acceleration(acceleration_source) else None,
            az_control_time_s=float(times[az_control_peak_index]) if has_acceleration(acceleration_source) else None,
            maximum_acceleration_control_m_s2=float(maximum_acceleration_control) if has_acceleration(acceleration_source) else None,
            az_control_history_m_s2=az_control_history_m_s2,
            acceleration_node_peaks=acceleration_node_peaks,

            maximum_reaction_force_kN=(
                float(maximum_reaction)
                if maximum_reaction is not None
                else None
            ),
            reaction_force_result_set=(
                reaction_set_index + 1
                if reaction_set_index is not None
                else None
            ),
            reaction_force_time_s=(
                float(times[reaction_set_index])
                if reaction_set_index is not None
                else None
            ),
            reaction_force_node_id=self._safe_entity_id(
                reaction_node_ids,
                reaction_node_index,
            ),

            maximum_beam_axial_force_kN=axial_peak[0],
            beam_axial_force_result_set=(
                axial_peak[1] + 1 if axial_peak[1] is not None else None
            ),
            beam_axial_force_time_s=(
                float(times[axial_peak[1]])
                if axial_peak[1] is not None else None
            ),

            maximum_beam_shear_force_y_kN=shear_y_peak[0],
            beam_shear_force_y_result_set=(
                shear_y_peak[1] + 1 if shear_y_peak[1] is not None else None
            ),
            beam_shear_force_y_time_s=(
                float(times[shear_y_peak[1]])
                if shear_y_peak[1] is not None else None
            ),

            maximum_beam_shear_force_z_kN=shear_z_peak[0],
            beam_shear_force_z_result_set=(
                shear_z_peak[1] + 1 if shear_z_peak[1] is not None else None
            ),
            beam_shear_force_z_time_s=(
                float(times[shear_z_peak[1]])
                if shear_z_peak[1] is not None else None
            ),

            maximum_beam_bending_moment_y_kNm=moment_y_peak[0],
            beam_bending_moment_y_result_set=(
                moment_y_peak[1] + 1 if moment_y_peak[1] is not None else None
            ),
            beam_bending_moment_y_time_s=(
                float(times[moment_y_peak[1]])
                if moment_y_peak[1] is not None else None
            ),

            maximum_beam_bending_moment_z_kNm=moment_z_peak[0],
            beam_bending_moment_z_result_set=(
                moment_z_peak[1] + 1 if moment_z_peak[1] is not None else None
            ),
            beam_bending_moment_z_time_s=(
                float(times[moment_z_peak[1]])
                if moment_z_peak[1] is not None else None
            ),

            maximum_beam_torsional_moment_kNm=torsion_peak[0],
            beam_torsional_moment_result_set=(
                torsion_peak[1] + 1 if torsion_peak[1] is not None else None
            ),
            beam_torsional_moment_time_s=(
                float(times[torsion_peak[1]])
                if torsion_peak[1] is not None else None
            ),

            maximum_equivalent_stress_kn_m2=(
                beam_history.stress_max_kn_m2
                if beam_history
                else None
            ),
            maximum_equivalent_stress_mpa=(
                beam_history.stress_max_kn_m2
                * request.stress_to_mpa_factor
                if beam_history
                and beam_history.stress_max_kn_m2 is not None
                else None
            ),
            stress_result_set=(
                beam_history.stress_set_index + 1
                if beam_history
                and beam_history.stress_set_index is not None
                else None
            ),
            stress_time_s=(
                float(times[beam_history.stress_set_index])
                if beam_history
                and beam_history.stress_set_index is not None
                else None
            ),
            stress_element_id=(
                beam_history.stress_element_id
                if beam_history
                else None
            ),
            stress_description=(
                f"Maximale absolute linearisierte "
                f"{beam_element_type}-Normalspannung"
                if (
                    beam_history
                    and beam_history.stress_max_kn_m2 is not None
                )
                else None
            ),

            history_csv=(
                str(history_csv)
                if history_csv
                else None
            ),
            summary_json=(
                str(summary_json)
                if summary_json
                else None
            ),
            acceleration_source=acceleration_source,
            acceleration_policy=("numerical_confirmed_v1" if acceleration_source == NUMERICAL_ACCELERATION else "direct_all_sets_v2"),
            beam_smisc_source=beam_source,
            beam_peak_sections=beam_history.peak_sections if beam_history else {},
            analysis_type=request.analysis_type.strip().lower(),
            postprocess_level=postprocess_level,
        )

        if summary_json is not None:
            self._notify(
                progress_callback,
                "Zusammenfassung wird gespeichert ...",
                95,
            )

            temporary_summary = summary_json.with_suffix(".json.tmp")
            temporary_summary.write_text(
                json.dumps(
                    summary.to_dict(),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            temporary_summary.replace(summary_json)

        self._notify(
            progress_callback,
            "Ergebnisse erfolgreich ausgelesen.",
            100,
        )

        return summary

    @staticmethod
    def _detect_beam_element_type(
        bridge_model: Path | None,
    ) -> str:
        """
        Erkennt BEAM188 oder BEAM189 aus ET-Befehlen im APDL-Modell.

        Unterstützte Schreibweisen:
            ET,1,BEAM189
            ET, 1, 189
            et,1,beam188

        Für die von BridgeTool ausgewerteten Kräfte, Momente und
        linearisierten Spannungen verwenden BEAM188 und BEAM189 dieselben
        SMISC-Sequenznummern. Bei fehlender Modelldatei wird deshalb die
        gemeinsame Kennzeichnung BEAM18X verwendet.
        """
        if bridge_model is None:
            return "BEAM18X"

        model_path = Path(bridge_model)

        if not model_path.is_file():
            return "BEAM18X"

        try:
            content = model_path.read_text(
                encoding="utf-8",
                errors="ignore",
            )
        except OSError:
            return "BEAM18X"

        detected: list[str] = []

        pattern = re.compile(
            r"(?im)^\s*ET\s*,\s*\d+\s*,\s*(?:BEAM\s*)?(188|189)\b"
        )

        for match in pattern.finditer(content):
            element_name = f"BEAM{match.group(1)}"
            if element_name not in detected:
                detected.append(element_name)

        if "BEAM189" in detected:
            return "BEAM189"

        if "BEAM188" in detected:
            return "BEAM188"

        return "BEAM18X"

    def _read_beam188_streaming(
        self,
        *,
        model: dpf.Model,
        beam_element_type: str,
        number_of_sets: int,
        batch_size: int,
        stress_to_mpa_factor: float,
        progress_callback: ProgressCallback | None,
        selected_results: tuple[str, ...] | None = None,
    ) -> BeamHistory:
        history = BeamHistory(
            axial=np.full(number_of_sets, np.nan),
            shear_y=np.full(number_of_sets, np.nan),
            shear_z=np.full(number_of_sets, np.nan),
            moment_y=np.full(number_of_sets, np.nan),
            moment_z=np.full(number_of_sets, np.nan),
            torsion=np.full(number_of_sets, np.nan),
            stress_mpa=np.full(number_of_sets, np.nan),
        )

        selected = {
            str(value).strip().lower()
            for value in (selected_results or ())
            if str(value).strip()
        }
        if not selected:
            selected = {
                "axial", "shear_y", "shear_z",
                "moment_y", "moment_z", "torsion", "stress",
            }

        required_items: set[int] = set()
        for name in (
            "axial", "shear_y", "shear_z",
            "moment_y", "moment_z", "torsion",
        ):
            if name in selected:
                required_items.update(BEAM_FORCE_ITEMS[name])

        if "stress" in selected:
            required_items.update(BEAM_STRESS_I)
            required_items.update(BEAM_STRESS_J)

        required_items = sorted(required_items)

        # Jeder Operator wird nur einmal erzeugt.
        operators = {
            item: self._create_smisc_operator(
                model=model,
                item_index=item,
            )
            for item in required_items
        }

        starts = list(
            range(
                0,
                number_of_sets,
                batch_size,
            )
        )
        total_batches = len(starts)
        peak_magnitudes: dict[str, float] = {}

        try:
            for batch_number, start_index in enumerate(
                starts,
                start=1,
            ):
                stop_index = min(
                    start_index + batch_size,
                    number_of_sets,
                )

                set_ids = list(
                    range(
                        start_index + 1,
                        stop_index + 1,
                    )
                )

                batch = self._evaluate_beam_batch(
                    operators=operators,
                    set_ids=set_ids,
                    stress_to_mpa_factor=(
                        stress_to_mpa_factor
                    ),
                    selected_results=selected,
                )

                history.axial[
                    start_index:stop_index
                ] = batch["axial"]
                history.shear_y[
                    start_index:stop_index
                ] = batch["shear_y"]
                history.shear_z[
                    start_index:stop_index
                ] = batch["shear_z"]
                history.moment_y[
                    start_index:stop_index
                ] = batch["moment_y"]
                history.moment_z[
                    start_index:stop_index
                ] = batch["moment_z"]
                history.torsion[
                    start_index:stop_index
                ] = batch["torsion"]
                history.stress_mpa[
                    start_index:stop_index
                ] = batch["stress_mpa"]

                for name, (magnitude, section) in batch["force_peaks"].items():
                    if magnitude > peak_magnitudes.get(name, -np.inf):
                        peak_magnitudes[name] = magnitude
                        history.peak_sections[name] = section

                batch_stress = batch[
                    "stress_max_kn_m2"
                ]

                if (
                    batch_stress is not None
                    and (
                        history.stress_max_kn_m2 is None
                        or batch_stress
                        > history.stress_max_kn_m2
                    )
                ):
                    history.stress_max_kn_m2 = (
                        batch_stress
                    )
                    history.stress_set_index = (
                        start_index
                        + batch["stress_local_set_index"]
                    )
                    history.stress_element_id = (
                        batch["stress_element_id"]
                    )

                progress = 65 + int(
                    17
                    * batch_number
                    / total_batches
                )

                self._notify(
                    progress_callback,
                    (
                        f"{beam_element_type}-SMISC: "
                        f"Paket {batch_number}/{total_batches}, "
                        f"Sets {start_index + 1}-{stop_index}"
                    ),
                    progress,
                )

                del batch
                # NumPy-Arrays werden über Referenzzählung unmittelbar
                # freigegeben. Eine vollständige gc.collect()-Runde nach
                # JEDEM Paket war bei tausenden Sets unnötig teuer.
                # Gelegentliche Bereinigung genügt für zyklische DPF-Objekte.
                if batch_number % 8 == 0:
                    gc.collect()

        finally:
            operators.clear()
            gc.collect()

        return history

    @staticmethod
    def _create_smisc_operator(
        *,
        model: dpf.Model,
        item_index: int,
    ):
        try:
            operator = dpf.operators.result.smisc()
            operator.inputs.data_sources.connect(
                model.metadata.data_sources
            )
            operator.inputs.item_index.connect(
                item_index
            )
            return operator

        except Exception as exc:
            raise ResultReaderError(
                f"SMISC-Operator {item_index} "
                f"konnte nicht erstellt werden: {exc}"
            ) from exc

    def _evaluate_beam_batch(
        self,
        *,
        operators: dict[int, object],
        set_ids: list[int],
        stress_to_mpa_factor: float,
        selected_results: set[str] | None = None,
    ) -> dict:
        time_scoping = dpf.Scoping(
            ids=set_ids,
            location=dpf.locations.time_freq,
        )

        data: dict[
            int,
            tuple[np.ndarray, np.ndarray],
        ] = {}

        for item_index, operator in operators.items():
            operator.inputs.time_scoping.connect(
                time_scoping
            )

            try:
                fields_container = (
                    operator.outputs.fields_container()
                )
            except Exception as exc:
                raise ResultReaderError(
                    f"SMISC {item_index} konnte "
                    f"nicht ausgewertet werden: {exc}"
                ) from exc

            data[item_index] = (
                self._fields_container_to_matrix(
                    fields_container=fields_container,
                    expected_fields=len(set_ids),
                    item_index=item_index,
                )
            )

        reference_ids = data[
            next(iter(data))
        ][1]

        for item_index, (
            _,
            current_ids,
        ) in data.items():
            if not np.array_equal(
                reference_ids,
                current_ids,
            ):
                raise ResultReaderError(
                    f"SMISC {item_index}: "
                    "unterschiedliche Elementreihenfolge."
                )

        selected = set(selected_results or {
            "axial", "shear_y", "shear_z",
            "moment_y", "moment_z", "torsion", "stress",
        })
        empty_history = np.full(len(set_ids), np.nan, dtype=float)

        force_histories: dict[str, np.ndarray] = {}
        force_peaks: dict[str, tuple[float, str]] = {}
        for name in (
            "axial", "shear_y", "shear_z",
            "moment_y", "moment_z", "torsion",
        ):
            if name in selected:
                item_i, item_j = BEAM_FORCE_ITEMS[name]
                values_i = data[item_i][0]
                values_j = data[item_j][0]
                envelope = np.fmax(np.abs(values_i), np.abs(values_j))
                with np.errstate(invalid="ignore"):
                    peaks = np.fmax.reduce(envelope, axis=1, initial=np.nan)
                force_histories[name] = peaks
                if not np.all(np.isnan(peaks)):
                    row = int(np.nanargmax(peaks))
                    col = int(np.nanargmax(envelope[row]))
                    magnitude = float(peaks[row])
                    end = "I" if abs(values_i[row, col]) == magnitude else "J"
                    force_peaks[name] = (magnitude, f"{reference_ids[col]}:{end}")
                del envelope
            else:
                force_histories[name] = empty_history.copy()

        maximum_stress = None
        stress_local_set_index = None
        stress_element_index = None
        stress_history_mpa = empty_history.copy()

        if "stress" in selected:
            stress_i = self._combined_stress(
                sdir=data[31][0],
                sbyt=data[32][0],
                sbyb=data[33][0],
                sbzt=data[34][0],
                sbzb=data[35][0],
            )

            stress_j = self._combined_stress(
                sdir=data[36][0],
                sbyt=data[37][0],
                sbyb=data[38][0],
                sbzt=data[39][0],
                sbzb=data[40][0],
            )

            stress = np.maximum(stress_i, stress_j)
            if not np.all(np.isnan(stress)):
                flat_index = int(np.nanargmax(stress))
                (
                    stress_local_set_index,
                    stress_element_index,
                ) = np.unravel_index(
                    flat_index,
                    stress.shape,
                )
                maximum_stress = float(
                    stress[
                        stress_local_set_index,
                        stress_element_index,
                    ]
                )
                stress_history_mpa = (
                    np.nanmax(stress, axis=1)
                    * stress_to_mpa_factor
                )

        result = {
            "axial": force_histories["axial"],
            "shear_y": force_histories["shear_y"],
            "shear_z": force_histories["shear_z"],
            "moment_y": force_histories["moment_y"],
            "moment_z": force_histories["moment_z"],
            "torsion": force_histories["torsion"],
            "force_peaks": force_peaks,
            "stress_mpa": stress_history_mpa,
            "stress_max_kn_m2": maximum_stress,
            "stress_local_set_index": (
                int(stress_local_set_index)
                if stress_local_set_index is not None
                else None
            ),
            "stress_element_id": (
                int(reference_ids[stress_element_index])
                if stress_element_index is not None
                else None
            ),
        }

        data.clear()
        if "stress" in selected:
            del stress_i, stress_j, stress
        gc.collect()

        return result

    @staticmethod
    def _fields_container_to_matrix(
        *,
        fields_container,
        expected_fields: int,
        item_index: int,
    ) -> tuple[np.ndarray, np.ndarray]:
        if len(fields_container) != expected_fields:
            raise ResultReaderError(
                f"SMISC {item_index}: "
                f"{len(fields_container)} Felder für "
                f"{expected_fields} angeforderte Sets."
            )

        first_field = fields_container[0]
        first_data = DPFResultReader._scalar_data(
            first_field
        )

        element_ids = np.asarray(
            first_field.scoping.ids,
            dtype=int,
        )

        if len(element_ids) != first_data.size:
            raise ResultReaderError(
                f"SMISC {item_index}: Elementnummern und Feldwerte passen nicht zusammen."
            )

        values = np.full(
            (
                expected_fields,
                first_data.size,
            ),
            np.nan,
            dtype=float,
        )

        for index, field in enumerate(
            fields_container
        ):
            current_data = (
                DPFResultReader._scalar_data(
                    field
                )
            )
            current_ids = np.asarray(
                field.scoping.ids,
                dtype=int,
            )

            if current_data.shape != first_data.shape:
                raise ResultReaderError(
                    f"SMISC {item_index}: "
                    "uneinheitliche Feldgröße."
                )

            if not np.array_equal(
                element_ids,
                current_ids,
            ):
                raise ResultReaderError(
                    f"SMISC {item_index}: "
                    "uneinheitliche Elementreihenfolge."
                )

            values[index] = current_data

        return values, element_ids

    @staticmethod
    def _combined_stress(
        *,
        sdir: np.ndarray,
        sbyt: np.ndarray,
        sbyb: np.ndarray,
        sbzt: np.ndarray,
        sbzb: np.ndarray,
    ) -> np.ndarray:
        combinations = np.stack(
            (
                sdir + sbyt + sbzt,
                sdir + sbyt + sbzb,
                sdir + sbyb + sbzt,
                sdir + sbyb + sbzb,
            ),
            axis=0,
        )

        return np.nanmax(
            np.abs(combinations),
            axis=0,
        )

    @staticmethod
    def _scalar_data(field) -> np.ndarray:
        data = np.asarray(
            field.data,
            dtype=float,
        )

        if data.ndim == 1:
            return data

        if (
            data.ndim == 2
            and data.shape[1] == 1
        ):
            return data[:, 0]

        raise ResultReaderError(
            "SMISC-Feld ist nicht skalar."
        )

    @staticmethod
    def _read_times(
        model: dpf.Model,
    ) -> list[float]:
        support = (
            model.metadata.time_freq_support
        )

        try:
            return [
                float(value)
                for value
                in support.time_frequencies.data
            ]
        except Exception:
            try:
                return [
                    float(
                        support.get_frequency(
                            index + 1
                        )
                    )
                    for index
                    in range(
                        int(support.n_sets)
                    )
                ]
            except Exception as exc:
                raise ResultReaderError(
                    "Zeitwerte konnten nicht "
                    "gelesen werden."
                ) from exc

    @staticmethod
    def _read_vector_result(
        *,
        model: dpf.Model,
        result_name: str,
        expected_sets: int,
        allow_missing_sets: bool = False,
    ) -> tuple[np.ndarray, np.ndarray]:
        try:
            result_factory = getattr(
                model.results,
                result_name,
            )
            result = (
                result_factory.on_all_time_freqs()
            )
            fields_container = (
                result.outputs.fields_container()
            )
        except Exception as exc:
            raise ResultReaderError(
                f"{result_name} konnte nicht "
                f"gelesen werden: {exc}"
            ) from exc

        if len(fields_container) == 0:
            raise ResultReaderError(
                f"{result_name} enthält keine Felder."
            )

        first_field = fields_container[0]
        first_data = np.asarray(
            first_field.data,
            dtype=float,
        )

        if (
            first_data.ndim != 2
            or first_data.shape[1] < 3
        ):
            raise ResultReaderError(
                f"{result_name} ist kein "
                "dreikomponentiges Vektorfeld."
            )

        entity_ids = np.asarray(
            first_field.scoping.ids,
            dtype=int,
        )

        values = np.full(
            (
                expected_sets,
                first_data.shape[0],
                3,
            ),
            np.nan,
            dtype=float,
        )

        seen = set()
        for index in range(min(len(fields_container), expected_sets)):
            field = fields_container[index]
            target_index = index
            if result_name == "acceleration" and hasattr(fields_container, "get_label_space"):
                target_index = int(fields_container.get_label_space(index)["time"]) - 1
                if target_index < 0 or target_index >= expected_sets or target_index in seen:
                    raise ResultReaderError(f"{result_name}: ungültiges oder doppeltes Zeitlabel {target_index + 1}.")
                seen.add(target_index)

            current_data = np.asarray(
                field.data,
                dtype=float,
            )
            current_ids = np.asarray(
                field.scoping.ids,
                dtype=int,
            )

            if (
                current_data.shape[0]
                != first_data.shape[0]
            ):
                raise ResultReaderError(
                    f"{result_name}: "
                    "uneinheitliche Feldgröße."
                )

            if not np.array_equal(
                entity_ids,
                current_ids,
            ):
                raise ResultReaderError(
                    f"{result_name}: "
                    "uneinheitliche Sortierung."
                )

            values[target_index] = current_data[:, :3]

        if (
            not allow_missing_sets
            and len(fields_container)
            != expected_sets
        ):
            raise ResultReaderError(
                f"{result_name}: "
                f"{len(fields_container)} statt "
                f"{expected_sets} Felder."
            )

        return values, entity_ids

    def _read_component_batches(
        self, *, model: dpf.Model, expected_sets: int, component: str,
        result_name: str, scalar_operator: bool, node_id: int | None = None,
        expected_node_ids=None, progress_callback: ProgressCallback | None = None,
        batch_size: int | None = None, node_ids: list[int] | None = None,
        use_streams: bool = False, streams_provider=None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Fast explicit DPF read, with bounded memory and persistent backoff.

        Use exact set labels and node IDs. Do not retry a known failing batch
        size at every subsequent offset. A singleton failure terminates this
        operator; the caller can try another operator or ask for a derivative.
        """
        if expected_sets < 1:
            raise ResultReaderError("RST enthält keine Ergebnissätze.")
        name = f"{result_name}_{component.upper()}" if scalar_operator else result_name
        factory = getattr(dpf.operators.result, name)
        mesh_scope = None
        if node_ids is not None:
            if node_id is not None or not node_ids or len(set(node_ids)) != len(node_ids):
                raise ResultReaderError("Ungültiger Knotenumfang.")
            mesh_scope = dpf.Scoping(ids=[int(n) for n in node_ids], location=dpf.locations.nodal)
            expected_node_ids = [int(n) for n in node_ids]
        elif node_id is not None:
            mesh_scope = dpf.Scoping(ids=[int(node_id)], location=dpf.locations.nodal)
            expected_node_ids = [int(node_id)]
        streams = streams_provider if use_streams else None
        if use_streams and streams is None:
            try:
                streams = model.metadata.streams_provider
            except Exception:
                pass
        def make_operator(shared):
            op = factory()
            if shared:
                op.inputs.streams_container.connect(streams)
            else:
                op.inputs.data_sources.connect(model.metadata.data_sources)
            rotate = getattr(op.inputs, "bool_rotate_to_global", None)
            if rotate is not None:
                rotate.connect(True)
            if mesh_scope is not None:
                op.inputs.mesh_scoping.connect(mesh_scope)
            return op
        shared = streams is not None
        try:
            operator = make_operator(shared)
        except Exception:
            if not shared:
                raise
            shared = False
            operator = make_operator(False)
        required_ids = (None if expected_node_ids is None else
                        np.asarray(expected_node_ids, dtype=int).reshape(-1))
        # Bound the estimated raw field data requested at once. The DPF
        # server may require additional memory (scoping/field metadata).
        try:
            n_nodes = len(required_ids) if required_ids is not None else int(model.metadata.meshed_region.nodes.n_nodes)
        except Exception:
            n_nodes = 0
        if batch_size is None:
            bytes_per_set = max(1, n_nodes) * (8 if scalar_operator else 24)
            batch_size = min(expected_sets, max(1, (128 * 1024**2) // bytes_per_set)) if n_nodes else min(expected_sets, 128)
        batch_size = max(1, int(batch_size))
        reference_ids = None
        reference_order = None
        values = None
        component_index = self._component_index(component)
        last_progress = -1
        description = "Beschleunigungen" if result_name == "acceleration" else "Verschiebungen"

        def report(done, *, force=False, note=""):
            nonlocal last_progress
            pct = int(100 * done / expected_sets)
            if force or pct > last_progress:
                last_progress = max(pct, last_progress)
                self._notify(progress_callback, f"{description}: {done}/{expected_sets} Sätze ({pct} %) {note}".rstrip(), 35 + int(15 * done / expected_sets))

        def read_batch(start, stop):
            nonlocal reference_ids, reference_order, values, operator, shared
            set_ids = list(range(start, stop))
            time_scope = dpf.Scoping(ids=set_ids, location=dpf.locations.time_freq)
            def fetch():
                operator.inputs.time_scoping.connect(time_scope)
                return operator.outputs.fields_container()
            try:
                fields = fetch()
            except Exception:
                if not shared:
                    raise
                shared = False
                operator = make_operator(False)
                fields = fetch()
            if len(fields) != len(set_ids):
                raise ResultReaderError(f"{name}: {len(fields)} statt {len(set_ids)} Felder.")
            field_indices = {}
            for i in range(len(fields)):
                set_id = int(fields.get_label_space(i)["time"])
                if set_id in field_indices:
                    raise ResultReaderError(f"Doppeltes Ergebnisfeld für Set {set_id}.")
                field_indices[set_id] = i
            if set(field_indices) != set(set_ids):
                raise ResultReaderError("Zeitlabels stimmen nicht mit den angeforderten Sätzen überein.")
            for set_id in set_ids:
                field = fields[field_indices[set_id]]
                ids = np.asarray(field.scoping.ids, dtype=int).reshape(-1)
                data = np.asarray(field.data, dtype=float)
                if scalar_operator:
                    if data.ndim == 2 and data.shape[1] == 1:
                        data = data[:, 0]
                    elif data.ndim != 1:
                        raise ResultReaderError(f"{name}: kein skalares Knotenfeld.")
                else:
                    if data.ndim != 2 or data.shape[1] < 3:
                        raise ResultReaderError(f"{name}: kein dreikomponentiges Vektorfeld.")
                    data = data[:, component_index]
                if ids.size == 0 or len(ids) != len(data) or not np.isfinite(data).all():
                    raise ResultReaderError("Knoten-IDs oder Ergebniswerte sind unvollständig oder ungültig.")
                if reference_ids is None:
                    if len(np.unique(ids)) != len(ids):
                        raise ResultReaderError("Doppelte Knoten-IDs.")
                    if required_ids is not None and not np.array_equal(np.sort(ids), np.sort(required_ids)):
                        raise ResultReaderError("Knotenumfang entspricht nicht der angeforderten Auswahl.")
                    reference_ids = ids.copy()
                    reference_order = np.argsort(reference_ids)
                    values = np.empty((expected_sets, len(ids)), dtype=float)
                if not np.array_equal(ids, reference_ids):
                    order = np.argsort(ids)
                    if not np.array_equal(ids[order], reference_ids[reference_order]):
                        raise ResultReaderError("Knotenumfang des Ergebnisfelds ändert sich.")
                    aligned = np.empty_like(data)
                    aligned[reference_order] = data[order]
                    data = aligned
                values[set_id - 1] = data
                # Callback while converting fields, not just between RPCs.
                report(set_id - 1)

        start = 1
        report(0, force=True, note=f"DPF-Paket: {batch_size}")
        while start <= expected_sets:
            stop = min(start + batch_size, expected_sets + 1)
            try:
                read_batch(start, stop)
            except Exception as exc:
                if stop - start == 1:
                    raise ResultReaderError(f"{name}, Ergebnissatz {start}/{expected_sets}: {type(exc).__name__}: {exc}") from exc
                # If the first set itself cannot be read, avoid traversing
                # a long chain of batch retries for absent A data.
                failed_size = stop - start
                if start == 1:
                    try:
                        read_batch(1, 2)
                    except Exception as probe_exc:
                        raise ResultReaderError(f"{name}, Ergebnissatz 1/{expected_sets}: {type(probe_exc).__name__}: {probe_exc}") from probe_exc
                    start = 2
                    if start > expected_sets:
                        break
                batch_size = max(1, failed_size // 2)
                report(start - 1, force=True, note=f"Kleineres DPF-Paket: {batch_size}")
                continue
            start = stop
            report(start - 1)
        if values is None or not np.isfinite(values).all():
            raise ResultReaderError("Ergebnis ist unvollständig.")
        return values, reference_ids

    def _read_acceleration_batches(self, *, model, expected_sets, component,
                                   scalar_operator, batch_size=None, node_id=None,
                                   expected_node_ids=None, progress_callback=None):
        return self._read_component_batches(
            model=model, expected_sets=expected_sets, component=component,
            result_name="acceleration", scalar_operator=scalar_operator,
            batch_size=batch_size, node_id=node_id, expected_node_ids=expected_node_ids,
            progress_callback=progress_callback,
        )

    def _try_read_direct_acceleration(
        self, *, model: dpf.Model, expected_sets: int, component: str,
        node_id: int | None = None, expected_node_ids=None,
        progress_callback: ProgressCallback | None = None,
    ) -> tuple[np.ndarray, np.ndarray] | None:
        errors = []
        for scalar_operator in (True, False):
            try:
                return self._read_acceleration_batches(
                    model=model, expected_sets=expected_sets, component=component,
                    scalar_operator=scalar_operator, node_id=node_id,
                    expected_node_ids=expected_node_ids, progress_callback=progress_callback,
                )
            except Exception as exc:
                errors.append(f"{'Komponentenoperator' if scalar_operator else 'Vektoroperator'}: {type(exc).__name__}: {exc}")
        # Compatibility path for DPF versions without explicit operators.
        try:
            self._notify(progress_callback, "Beschleunigungen: DPF-Kompatibilitätsreader ...", 35)
            acceleration, node_ids = self._read_vector_result(
                model=model, result_name="acceleration", expected_sets=expected_sets,
            )
            scalar = acceleration[:, :, self._component_index(component)]
            if scalar.shape[0] != expected_sets or scalar.size == 0 or not np.isfinite(scalar).all():
                raise ResultReaderError("Unvollständige oder ungültige Beschleunigungsfelder.")
            if expected_node_ids is not None and not np.array_equal(np.sort(node_ids), np.sort(expected_node_ids)):
                raise ResultReaderError("Knotenumfang der Beschleunigung ist unvollständig.")
            if node_id is not None:
                matches = np.flatnonzero(np.asarray(node_ids) == node_id)
                if len(matches) != 1:
                    raise ResultReaderError(f"Node {node_id} fehlt oder ist nicht eindeutig.")
                scalar, node_ids = scalar[:, matches], np.asarray(node_ids)[matches]
            self._notify(progress_callback, "Beschleunigungen vollständig gelesen.", 50)
            return scalar, node_ids
        except Exception as exc:
            errors.append(f"Metadaten-Reader: {type(exc).__name__}: {exc}")
        raise ResultReaderError(
            "Direkte ANSYS-Beschleunigung konnte nicht vollständig gelesen werden. "
            "RST und Solverprotokoll prüfen (OUTRES,A,LAST). "
            "Nur bei tatsächlich fehlenden A-Daten neu berechnen. "
            "Keine numerische Ableitung ohne Bestätigung. DPF-Diagnose: " + " | ".join(errors)
        )

    def _read_displacement_at_node(self, model, expected_sets, component, node_id):
        # Prefer DPF mesh scoping; old APIs can fall back to the full vector.
        for scalar in (True, False):
            try:
                return self._read_component_batches(model=model, expected_sets=expected_sets,
                    component=component, result_name="displacement", scalar_operator=scalar, node_id=node_id)
            except Exception:
                continue
        values, ids = self._read_vector_result(model=model, result_name="displacement", expected_sets=expected_sets)
        matches = np.flatnonzero(np.asarray(ids) == node_id)
        if len(matches) != 1:
            raise ResultReaderError(f"Node {node_id} fehlt oder ist nicht eindeutig.")
        selected = values[:, matches, self._component_index(component)]
        if not np.isfinite(selected).all():
            raise ResultReaderError("Unvollständiger Verschiebungszeitverlauf.")
        return selected, np.asarray(ids)[matches]

    @classmethod
    def _component_index(
        cls,
        component: str,
    ) -> int:
        return cls.COMPONENT_INDEX[
            component.upper()
        ]

    @staticmethod
    def _second_derivative(
        *,
        values: np.ndarray,
        times: np.ndarray,
    ) -> np.ndarray:
        if values.shape[0] < 3:
            raise ResultReaderError(
                "Mindestens drei Zeitpunkte "
                "sind erforderlich."
            )

        if np.any(
            np.diff(times) <= 0
        ):
            raise ResultReaderError(
                "Zeitwerte sind nicht streng "
                "monoton steigend."
            )

        velocity = np.gradient(
            values,
            times,
            axis=0,
            edge_order=2,
        )

        return np.gradient(
            velocity,
            times,
            axis=0,
            edge_order=2,
        )

    @staticmethod
    def _absolute_global_max(
        values: np.ndarray,
    ) -> tuple[float, int, int]:
        absolute_values = np.abs(values)

        if (
            absolute_values.size == 0
            or np.all(
                np.isnan(absolute_values)
            )
        ):
            raise ResultReaderError(
                "Ergebnis enthält keine "
                "gültigen Werte."
            )

        flat_index = int(
            np.nanargmax(
                absolute_values
            )
        )

        (
            set_index,
            entity_index,
        ) = np.unravel_index(
            flat_index,
            absolute_values.shape,
        )

        return (
            float(
                absolute_values[
                    set_index,
                    entity_index,
                ]
            ),
            int(set_index),
            int(entity_index),
        )

    @staticmethod
    def _history_peak(
        values: np.ndarray | None,
    ) -> tuple[float | None, int | None]:
        if (
            values is None
            or values.size == 0
            or np.all(np.isnan(values))
        ):
            return None, None

        absolute_values = np.abs(values)
        set_index = int(np.nanargmax(absolute_values))
        return float(absolute_values[set_index]), set_index

    @staticmethod
    def _history_max(
        values: np.ndarray | None,
    ) -> float | None:
        if (
            values is None
            or values.size == 0
            or np.all(np.isnan(values))
        ):
            return None

        return float(
            np.nanmax(
                np.abs(values)
            )
        )

    @staticmethod
    def _safe_entity_id(
        entity_ids: np.ndarray | None,
        entity_index: int | None,
    ) -> int | None:
        if (
            entity_ids is None
            or entity_index is None
        ):
            return None

        if (
            entity_index < 0
            or entity_index >= len(entity_ids)
        ):
            return None

        return int(
            entity_ids[entity_index]
        )

    @staticmethod
    def _write_history_csv(
        *,
        path: Path,
        times: list[float],
        displacement: np.ndarray,
        acceleration: np.ndarray | None,
        reaction_history: np.ndarray | None,
        beam_history: BeamHistory | None,
        acceleration_source: str = "",
    ) -> None:
        with path.open(
            "w",
            encoding="utf-8-sig",
            newline="",
        ) as csv_file:
            writer = csv.writer(csv_file)

            writer.writerow(
                [
                    "result_set",
                    "time_s",
                    "displacement_abs_max_m",
                    "acceleration_abs_max_m_s2",
                    "reaction_force_abs_max_kN",
                    "beam_axial_force_abs_max_kN",
                    "beam_shear_force_y_abs_max_kN",
                    "beam_shear_force_z_abs_max_kN",
                    "beam_bending_moment_y_abs_max_kNm",
                    "beam_bending_moment_z_abs_max_kNm",
                    "beam_torsional_moment_abs_max_kNm",
                    "beam_linearized_stress_abs_max_mpa",
                    "acceleration_source",
                ]
            )

            for index, time_value in enumerate(
                times
            ):
                reaction_max = ""

                if reaction_history is not None:
                    reaction_magnitude = (
                        np.linalg.norm(
                            reaction_history[index],
                            axis=1,
                        )
                    )

                    if not np.all(
                        np.isnan(
                            reaction_magnitude
                        )
                    ):
                        reaction_max = float(
                            np.nanmax(
                                np.abs(
                                    reaction_magnitude
                                )
                            )
                        )

                writer.writerow(
                    [
                        index + 1,
                        float(time_value),
                        float(
                            np.nanmax(
                                np.abs(
                                    displacement[index]
                                )
                            )
                        ),
                        (float(np.nanmax(np.abs(acceleration[index])))
                         if acceleration is not None else ""),
                        reaction_max,
                        (
                            beam_history.axial[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.shear_y[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.shear_z[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.moment_y[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.moment_z[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.torsion[index]
                            if beam_history
                            else ""
                        ),
                        (
                            beam_history.stress_mpa[index]
                            if beam_history
                            else ""
                        ),
                        acceleration_source,
                    ]
                )

    @staticmethod
    def _validate_request(
        request: ResultReadRequest,
    ) -> None:
        if not request.rst_file.is_file():
            raise ResultReaderError(
                "RST-Datei nicht gefunden: "
                f"{request.rst_file}"
            )

        for component in (
            request.displacement_component,
            request.acceleration_component,
        ):
            if (
                component.upper()
                not in {"TOTAL", "X", "Y", "Z"}
            ):
                raise ResultReaderError(
                    "Verschiebung muss TOTAL, X, Y oder Z sein; "
                    "Beschleunigung muss X, Y oder Z sein."
                )

        if request.acceleration_component.upper() not in {"X", "Y", "Z"}:
            raise ResultReaderError(
                "acceleration_component muss X, Y oder Z sein."
            )

        if request.smisc_batch_size < 1:
            raise ResultReaderError(
                "smisc_batch_size muss "
                "mindestens 1 sein."
            )

        if (
            request.stress_to_mpa_factor
            <= 0
        ):
            raise ResultReaderError(
                "stress_to_mpa_factor "
                "muss positiv sein."
            )

    @staticmethod
    def _notify(
        callback: ProgressCallback | None,
        message: str,
        progress: int | None,
    ) -> None:
        if callback is not None:
            callback(
                message,
                progress,
            )


def _file_signature(path: Path | None) -> dict | None:
    if path is None:
        return None

    path = Path(path)

    if not path.is_file():
        return None

    stat = path.stat()

    return {
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
    }


def _result_cache_path(
    rst_file: Path,
    output_directory: Path,
) -> Path:
    return (
        Path(output_directory)
        / f"{Path(rst_file).stem}{RESULT_CACHE_SUFFIX}"
    )


def _cache_metadata(
    *,
    rst_file: Path,
    bridge_model: Path | None,
    include_stress: bool,
    parameters: dict | None = None,
    postprocess_level: str = "full",
) -> dict:
    return {
        "cache_version": RESULT_CACHE_VERSION,
        "rst": _file_signature(rst_file),
        "bridge_model": _file_signature(bridge_model),
        "include_stress": bool(include_stress),
        "postprocess_level": str(postprocess_level),
        "case": {
            "train": str((parameters or {}).get(
                "train_code",
                (parameters or {}).get("train", ""),
            )),
            "speed_kmh": float((parameters or {}).get("speed_kmh", 0.0)),
            "track": str((parameters or {}).get(
                "track",
                (parameters or {}).get("track_name", ""),
            )),
        },
    }


def load_cached_result(
    *,
    rst_file: Path,
    output_directory: Path,
    bridge_model: Path | None,
    include_stress: bool,
    parameters: dict | None = None,
    progress_callback: ProgressCallback | None = None,
) -> ResultSummary | None:
    cache_file = _result_cache_path(
        rst_file,
        output_directory,
    )

    if not cache_file.is_file():
        return None

    try:
        payload = json.loads(
            cache_file.read_text(encoding="utf-8")
        )
    except (OSError, ValueError, TypeError):
        return None

    expected_metadata = _cache_metadata(
        rst_file=rst_file,
        bridge_model=bridge_model,
        include_stress=include_stress,
        parameters=parameters,
    )

    if payload.get("metadata") != expected_metadata:
        return None

    summary_data = payload.get("summary")

    if not isinstance(summary_data, dict):
        return None

    # Absolute Pfade im Cache stammen eventuell vom früheren Speicherort.
    # Nach dem Verschieben werden sie auf den aktuellen Lastfallordner
    # umgebogen, ohne die MAPDL-Berechnung oder DPF-Auswertung zu wiederholen.
    summary_data["rst_file"] = str(Path(rst_file).resolve())
    for field_name in ("history_csv", "summary_json"):
        old_value = summary_data.get(field_name)
        if old_value:
            local_file = Path(output_directory) / Path(old_value).name
            if local_file.is_file():
                summary_data[field_name] = str(local_file.resolve())

    try:
        summary = ResultSummary.from_dict(summary_data)
    except (TypeError, ValueError):
        return None

    # Ein Cache ohne Balkenergebnisse darf nicht wiederverwendet werden,
    # wenn SMISC angefordert wurde.
    if include_stress and summary.beam_smisc_source is None:
        return None

    DPFResultReader._notify(
        progress_callback,
        "Gültiger Ergebniscache wird geladen ...",
        85,
    )

    return summary


def save_result_cache(
    *,
    summary: ResultSummary,
    rst_file: Path,
    output_directory: Path,
    bridge_model: Path | None,
    include_stress: bool,
    parameters: dict | None = None,
) -> Path:
    cache_file = _result_cache_path(
        rst_file,
        output_directory,
    )

    payload = {
        "metadata": _cache_metadata(
            rst_file=rst_file,
            bridge_model=bridge_model,
            include_stress=include_stress,
            parameters=parameters,
        ),
        "summary": summary.to_dict(),
    }

    temporary_file = cache_file.with_suffix(
        cache_file.suffix + ".tmp"
    )

    temporary_file.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temporary_file.replace(cache_file)

    return cache_file


def _scan_history_required(parameters: dict) -> bool:
    """Ordinary speed/case scans export CSV; convergence retains its old policy."""
    convergence = (bool(parameters.get("dt_convergence_mode"))
                   or str(parameters.get("time_step_mode", "")).lower() == "convergence")
    return not convergence and bool(
        parameters.get("require_history_csv") or parameters.get("scan_peak_only")
    )


def _cached_history_available(data: dict, rst_file: Path) -> bool:
    """Only reuse a scan summary if its matching CSV was actually exported."""
    stored = str(data.get("history_csv") or "").replace("\\", "/")
    expected = rst_file.with_name(rst_file.stem + "_history.csv")
    if stored.rsplit("/", 1)[-1] != expected.name:
        return False
    try:
        stat = expected.stat()
        return (stat.st_size > 0 and expected.is_file()
                and (not rst_file.is_file() or stat.st_mtime_ns >= rst_file.stat().st_mtime_ns))
    except OSError:
        return False


def read_cached_or_from_gui_parameters(
    parameters: dict,
    rst_file: Path,
    *,
    executable: Path | None = None,
    progress_callback: ProgressCallback | None = None,
    include_stress: bool = True,
    force_refresh: bool = False,
) -> ResultSummary:
    """Reuse the portable summary/cache; only missing or stale data needs DPF."""
    del executable
    rst_file = Path(rst_file).resolve()
    scan_peak_only = bool(parameters.get("scan_peak_only", False))
    if not force_refresh:
        from .results_aggregator import find_summary
        data, source = find_summary(rst_file)
        if data:
            # Peak-only-Zusammenfassungen sind absichtlich klein. Beim späteren
            # manuellen Öffnen wird einmalig die vollständige Auswertung erzeugt.
            cached_level = str(data.get("postprocess_level", "full")).lower()
            # A fast/standard RST cannot supply SMISC; do not reread it for that.
            mode = str(parameters.get("calculation_mode", "fine")).lower()
            selected_results = {
                str(value).strip().lower()
                for value in parameters.get("selected_results", [])
                if str(value).strip()
            }
            beam_keys = {
                "stress", "axial", "shear_y", "shear_z",
                "moment_y", "moment_z", "torsion",
            }
            # Fehlt selected_results (alte GUI / alte Metadaten), bleibt das
            # bisherige Verhalten vollständig kompatibel.
            need_beam = (
                include_stress
                and mode in ("fine", "fein")
                and (not selected_results or bool(selected_results & beam_keys))
            )
            level_is_sufficient = scan_peak_only or cached_level != "peak_only"

            requested_field_map = {
                "reaction": "maximum_reaction_force_kN",
                "stress": "maximum_equivalent_stress_mpa",
                "axial": "maximum_beam_axial_force_kN",
                "shear_y": "maximum_beam_shear_force_y_kN",
                "shear_z": "maximum_beam_shear_force_z_kN",
                "moment_y": "maximum_beam_bending_moment_y_kNm",
                "moment_z": "maximum_beam_bending_moment_z_kNm",
                "torsion": "maximum_beam_torsional_moment_kNm",
            }
            selected_cache_complete = all(
                data.get(field_name) is not None
                for key, field_name in requested_field_map.items()
                if key in selected_results
            )

            # Alte Summaries mit V/M-Werten einmal aus der vorhandenen RST
            # ergänzen. Schnellscan und reine Knoten-Ergebnisse bleiben unverändert.
            force_sections = data.get("beam_peak_sections") or {}
            missing_sections = need_beam and not scan_peak_only and any(
                data.get(requested_field_map[name]) is not None
                and not force_sections.get(name)
                for name in BEAM_FORCE_ITEMS
                if not selected_results or name in selected_results
            )

            acceleration_cache_ok = (
                not needs_acceleration(parameters)
                or (data.get("acceleration_source") == DIRECT_ACCELERATION
                    and data.get("acceleration_policy") == "direct_all_sets_v2")
                or (bool(parameters.get("open_existing_result"))
                    and data.get("acceleration_source") == NUMERICAL_ACCELERATION
                    and data.get("acceleration_policy", "") in ("", "numerical_confirmed_v1")
                    and data.get("maximum_acceleration_m_s2") is not None)
            )
            controls_match = all(
                parameters.get(key) in (None, "", 0, "0")
                or str(parameters.get(key)) == str(data.get(field))
                for key, field in (("dt_convergence_uz_control_node_id", "uz_control_node_id"),
                                   ("dt_convergence_control_node_id", "az_control_node_id"))
            )
            history_complete = scan_peak_only or (
                len(data.get("result_times_s") or []) == data.get("number_of_result_sets")
                and (not needs_acceleration(parameters)
                     or len(data.get("az_control_history_m_s2") or []) == data.get("number_of_result_sets"))
            )
            csv_complete = (not _scan_history_required(parameters)
                            or _cached_history_available(data, rst_file))
            if level_is_sufficient and selected_cache_complete and acceleration_cache_ok and controls_match and history_complete and csv_complete and not missing_sections and (
                not need_beam or data.get("beam_smisc_source") is not None
            ):
                data = dict(data)
                data["rst_file"] = str(rst_file)
                for key in ("history_csv", "summary_json"):
                    if data.get(key):
                        local = rst_file.parent / str(data[key]).replace("\\", "/").rsplit("/", 1)[-1]
                        data[key] = str(local)
                try:
                    cached = ResultSummary.from_dict(data)
                except (TypeError, ValueError):
                    pass
                else:
                    DPFResultReader._notify(progress_callback, "Ergebniszusammenfassung geladen (ohne RST-Auswertung).", 90)
                    return cached
    summary = read_from_gui_parameters(
        parameters, rst_file, progress_callback=progress_callback,
        include_stress=include_stress,
    )
    return summary


def read_from_gui_parameters(
    parameters: dict,
    rst_file: Path,
    *,
    executable: Path | None = None,
    progress_callback: ProgressCallback | None = None,
    include_stress: bool = True,
) -> ResultSummary:
    """
    Controller-Schnittstelle.

    executable wird ignoriert, da DPF
    die RST-Datei direkt liest.
    """
    del executable

    scan_peak_only = bool(parameters.get("scan_peak_only", False))

    try:
        requested_smisc_batch_size = int(
            parameters.get("smisc_batch_size", 500)
        )
    except (TypeError, ValueError):
        requested_smisc_batch_size = 500
    requested_smisc_batch_size = max(50, min(1000, requested_smisc_batch_size))

    selected_results = {
        str(value).strip().lower()
        for value in parameters.get("selected_results", [])
        if str(value).strip()
    }
    beam_keys = {
        "stress", "axial", "shear_y", "shear_z",
        "moment_y", "moment_z", "torsion",
    }
    # Alte Aufrufer ohne Auswahl erhalten weiterhin die vollständige
    # Ergebnisauswertung. Bei neuer GUI wird nur das Gewählte nachbearbeitet.
    scan_include_reaction = bool(parameters.get("scan_include_reaction", False))
    include_reaction = (
        (not scan_peak_only or scan_include_reaction)
        and (not selected_results or "reaction" in selected_results)
    )
    include_beam = (
        include_stress
        and not scan_peak_only
        and (not selected_results or bool(selected_results & beam_keys))
    )

    request = ResultReadRequest(
        rst_file=Path(rst_file),
        output_directory=Path(rst_file).resolve().parent,
        bridge_model=(
            Path(parameters["bridge_model"])
            if parameters.get("bridge_model")
            else None
        ),
        analysis_type=str(
            parameters.get("analysis_type", "transient")
        ).strip().lower(),
        displacement_component=str(
            parameters.get("displacement_mode", "TOTAL")
        ).upper(),
        acceleration_component="Z",
        include_acceleration=needs_acceleration(parameters),
        displacement_control_node_id=(
            int(parameters["dt_convergence_uz_control_node_id"])
            if parameters.get("dt_convergence_uz_control_node_id") not in (None, "", 0, "0")
            else None
        ),
        collect_displacement_node_peaks=bool(
            parameters.get("dt_convergence_mode", False)
        ),
        acceleration_control_node_id=(
            int(parameters["dt_convergence_control_node_id"])
            if parameters.get("dt_convergence_control_node_id") not in (None, "", 0, "0")
            else None
        ),
        # Automatik: Uz und Az besitzen getrennte Kontrollknoten. Ein explizit
        # eingetragener Az-Knoten bleibt möglich; bei Auto wird der endgültige
        # Az-Knoten nach Abschluss der Reihe aus der Häufigkeit der globalen
        # Az-Maximumknoten bestimmt.
        use_uz_as_acceleration_control=False,
        collect_acceleration_node_peaks=bool(
            parameters.get("dt_convergence_mode", False)
        ),
        include_reaction_force=include_reaction,
        include_beam_smisc=include_beam,
        selected_beam_results=(
            tuple(sorted(selected_results & beam_keys))
            if selected_results
            else None
        ),
        postprocess_level=("peak_only" if scan_peak_only else "full"),
        export_history_csv=(not scan_peak_only or _scan_history_required(parameters)),
        export_summary_json=True,
        preserve_previous_exports=bool(parameters.get("open_existing_result")),
        smisc_batch_size=requested_smisc_batch_size,
    )

    return DPFResultReader().read(
        request,
        progress_callback=progress_callback,
    )


def read_node_component_history_with_source(
    rst_file: Path,
    node_id: int,
    *,
    quantity: str = "displacement",
    component: str = "Z",
) -> tuple[list[float], list[float], str]:
    """Liest einen Zeitverlauf an einer expliziten Node-ID direkt aus einer RST.

    ``acceleration`` liest nur das direkte DPF-Ergebnis. Für einen ausdrücklich
    angeforderten Vergleich steht ``acceleration_from_displacement`` zur Verfügung.
    """
    if dpf is None:
        raise ResultReaderError(
            "ansys-dpf-core ist nicht installiert."
        )

    path = Path(rst_file).resolve()
    if not path.is_file():
        raise ResultReaderError(f"RST-Datei nicht gefunden: {path}")

    target_node = int(node_id)
    if target_node <= 0:
        raise ResultReaderError("Node-ID muss größer als 0 sein.")

    quantity_key = str(quantity).strip().lower()
    # A signed time history for this exact node may already exist in the
    # validated summary. Never substitute global envelope data or another
    # acceleration source. Old numerical values are not new derivations.
    if component.upper() == "Z":
        from .results_aggregator import find_summary
        cached, _ = find_summary(path)
        field = None
        source = None
        factor = 1.0
        if quantity_key == "displacement" and str(cached.get("uz_control_node_id")) == str(target_node):
            field, source, factor = "uz_control_history_mm", "RST displacement", .001
        elif str(cached.get("az_control_node_id")) == str(target_node):
            if (quantity_key == "acceleration" and cached.get("acceleration_source") == DIRECT_ACCELERATION
                    and cached.get("acceleration_policy") == "direct_all_sets_v2"):
                field, source = "az_control_history_m_s2", DIRECT_ACCELERATION
            elif quantity_key == "acceleration_from_displacement" and cached.get("acceleration_source") == NUMERICAL_ACCELERATION:
                field, source = "az_control_history_m_s2", NUMERICAL_ACCELERATION
        if field:
            try:
                ct = np.asarray(cached.get("result_times_s", []), dtype=float)
                cv = np.asarray(cached.get(field, []), dtype=float)
                if (ct.ndim == cv.ndim == 1 and len(ct) == len(cv) == int(cached.get("number_of_result_sets", 0))
                        and len(ct) > 0 and np.isfinite(ct).all() and np.isfinite(cv).all()
                        and np.all(np.diff(ct) > 0)):
                    return ct.tolist(), (cv * factor).tolist(), source
            except (TypeError, ValueError):
                pass

    reader = DPFResultReader()
    model = dpf.Model(str(path))
    times = reader._read_times(model)
    expected_sets = len(times)
    quantity_key = str(quantity).strip().lower()
    source = "RST displacement"
    if quantity_key == "acceleration":
        try:
            direct = reader._try_read_direct_acceleration(model=model, expected_sets=expected_sets, component=component, node_id=target_node)
            if direct is None:
                raise ResultReaderError("Direkte Beschleunigung fehlt (OUTRES,A,LAST).")
            scalar_values, node_ids = direct
            source = DIRECT_ACCELERATION
        except Exception as exc:
            if not confirm_derivative(path, exc):
                raise ResultReaderError(f"Numerische Ableitung nicht bestätigt: {exc}") from exc
            displacement, node_ids = reader._read_displacement_at_node(model, expected_sets, component, target_node)
            scalar_values = reader._second_derivative(values=displacement, times=np.asarray(times, dtype=float))
            source = NUMERICAL_ACCELERATION
    elif quantity_key == "acceleration_from_displacement":
        source = NUMERICAL_ACCELERATION
        displacement, node_ids = reader._read_displacement_at_node(model, expected_sets, component, target_node)
        scalar_values = reader._second_derivative(values=displacement, times=np.asarray(times, dtype=float))
    elif quantity_key == "displacement":
        scalar_values, node_ids = reader._read_displacement_at_node(model, expected_sets, component, target_node)
    else:
        raise ResultReaderError(
            f"Unbekannte Ergebnisgröße für Kontrollpunkt: {quantity}."
        )

    matches = np.where(np.asarray(node_ids, dtype=int) == target_node)[0]
    if matches.size == 0:
        raise ResultReaderError(
            f"Node {target_node} ist in {path.name} nicht vorhanden."
        )
    index = int(matches[0])
    return (
        [float(value) for value in times],
        [float(value) for value in scalar_values[:, index]],
        source,
    )


def read_node_coordinates(rst_file: Path, node_id: int) -> tuple[float, float, float]:
    if dpf is None:
        raise ResultReaderError("ansys-dpf-core ist nicht installiert.")
    nodes = dpf.Model(str(Path(rst_file).resolve())).metadata.meshed_region.nodes
    field = nodes.coordinates_field
    ids = list(field.scoping.ids)
    if int(node_id) not in ids:
        raise ResultReaderError(f"Node {node_id} fehlt in {Path(rst_file).name}.")
    values = np.asarray(field.data, dtype=float)[ids.index(int(node_id))]
    if len(values) != 3 or not np.isfinite(values).all():
        raise ResultReaderError("Ungültige Knotenkoordinaten.")
    return tuple(float(x) for x in values)


def read_node_component_history(rst_file: Path, node_id: int, *, quantity: str = "displacement", component: str = "Z") -> tuple[list[float], list[float]]:
    times, values, _ = read_node_component_history_with_source(rst_file, node_id, quantity=quantity, component=component)
    return times, values
