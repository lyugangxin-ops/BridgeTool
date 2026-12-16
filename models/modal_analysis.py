from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess


@dataclass(frozen=True)
class ModalInput:
    apdl_file: Path
    output_directory: Path
    modes: int


@dataclass(frozen=True)
class ModeCharacteristic:
    mode: int
    ux: float
    uy: float
    uz: float
    effective_mass_x: float
    effective_mass_y: float
    effective_mass_z: float
    mass_ratio_x: float
    mass_ratio_y: float
    mass_ratio_z: float
    classification: str
    reason: str

    @property
    def recommended_vertical(self) -> bool:
        """Use modes with a meaningful vertical effective-mass contribution."""
        return self.mass_ratio_z >= 0.01


HSLM_A_CHARACTERISTIC_LENGTHS = {
    f"HSLM-A{index}": float(17 + index) for index in range(1, 11)
}


def create_modal_apdl(
    bridge_model: str | Path,
    output_directory: str | Path,
    modes: int = 20,
) -> ModalInput:
    source = Path(bridge_model).resolve()
    target_dir = Path(output_directory).resolve() / "modal_analysis"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "modal_analysis.apdl"
    modes = max(1, min(int(modes), 100))

    model_text = source.read_text(encoding="utf-8", errors="ignore")
    modal_block = f"""

! ===== BridgeTool Modalanalyse =====
/SOLU
ANTYPE,MODAL
MODOPT,LANB,{modes}
MXPAND,{modes},,,,YES
LUMPM,0
PSTRES,OFF
SOLVE
FINISH
SAVE

/POST1
*CFOPEN,modal_frequencies,csv
*VWRITE,'Mode','Frequency_Hz'
(A8,',',A20)
*DO,BT_I,1,{modes}
  SET,1,BT_I
  *GET,BT_FVAL,MODE,BT_I,FREQ
  *VWRITE,BT_I,BT_FVAL
  (F8.0,',',E20.10)
*ENDDO
*CFCLOSE

! Richtungsanteile und effektive Massen für den Modenfilter
*GET,BT_NNODE,NODE,0,COUNT
*DIM,BT_UX,ARRAY,BT_NNODE
*DIM,BT_UY,ARRAY,BT_NNODE
*DIM,BT_UZ,ARRAY,BT_NNODE
*GET,BT_MTX,ELEM,0,MTOT,X
*GET,BT_MTY,ELEM,0,MTOT,Y
*GET,BT_MTZ,ELEM,0,MTOT,Z
*CFOPEN,modal_characteristics,csv
*VWRITE,'Mode','MaxAbsUX','MaxAbsUY','MaxAbsUZ','EffMassX','EffMassY','EffMassZ','MassRatioX','MassRatioY','MassRatioZ'
(A8,',',A20,',',A20,',',A20,',',A20,',',A20,',',A20,',',A20,',',A20,',',A20)
*DO,BT_I,1,{modes}
  SET,1,BT_I
  *VGET,BT_UX(1),NODE,,U,X
  *VGET,BT_UY(1),NODE,,U,Y
  *VGET,BT_UZ(1),NODE,,U,Z
  *VSCFUN,BT_UXHI,MAX,BT_UX(1)
  *VSCFUN,BT_UXLO,MIN,BT_UX(1)
  *VSCFUN,BT_UYHI,MAX,BT_UY(1)
  *VSCFUN,BT_UYLO,MIN,BT_UY(1)
  *VSCFUN,BT_UZHI,MAX,BT_UZ(1)
  *VSCFUN,BT_UZLO,MIN,BT_UZ(1)
  BT_UXMAX=SQRT(BT_UXHI*BT_UXHI)
  BT_UXLOW=SQRT(BT_UXLO*BT_UXLO)
  *IF,BT_UXLOW,GT,BT_UXMAX,THEN
    BT_UXMAX=BT_UXLOW
  *ENDIF
  BT_UYMAX=SQRT(BT_UYHI*BT_UYHI)
  BT_UYLOW=SQRT(BT_UYLO*BT_UYLO)
  *IF,BT_UYLOW,GT,BT_UYMAX,THEN
    BT_UYMAX=BT_UYLOW
  *ENDIF
  BT_UZMAX=SQRT(BT_UZHI*BT_UZHI)
  BT_UZLOW=SQRT(BT_UZLO*BT_UZLO)
  *IF,BT_UZLOW,GT,BT_UZMAX,THEN
    BT_UZMAX=BT_UZLOW
  *ENDIF
  *GET,BT_EMX,MODE,BT_I,EFFM,,DIREC,X
  *GET,BT_EMY,MODE,BT_I,EFFM,,DIREC,Y
  *GET,BT_EMZ,MODE,BT_I,EFFM,,DIREC,Z
  BT_RX=0
  BT_RY=0
  BT_RZ=0
  *IF,BT_MTX,GT,0,THEN
    BT_RX=BT_EMX/BT_MTX
  *ENDIF
  *IF,BT_MTY,GT,0,THEN
    BT_RY=BT_EMY/BT_MTY
  *ENDIF
  *IF,BT_MTZ,GT,0,THEN
    BT_RZ=BT_EMZ/BT_MTZ
  *ENDIF
  *VWRITE,BT_I,BT_UXMAX,BT_UYMAX,BT_UZMAX,BT_EMX,BT_EMY,BT_EMZ,BT_RX,BT_RY,BT_RZ
  (F8.0,',',E20.10,',',E20.10,',',E20.10,',',E20.10,',',E20.10,',',E20.10,',',E20.10,',',E20.10,',',E20.10)
*ENDDO
*CFCLOSE
FINISH
"""
    target.write_text(model_text.rstrip() + modal_block, encoding="utf-8")
    return ModalInput(target, target_dir, modes)


def read_modal_frequencies(csv_path: str | Path) -> list[tuple[int, float]]:
    path = Path(csv_path)
    if not path.is_file():
        return []

    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()

    # Current format: exactly one numeric mode/frequency pair per line.
    rows: list[tuple[int, float]] = []
    for line in lines[1:]:
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            mode_value = float(parts[0])
            frequency = float(parts[1].replace("D", "E").replace("d", "e"))
            mode = int(mode_value)
            if mode < 1 or abs(mode_value - mode) > 1.0e-9 or frequency <= 0.0:
                continue
            rows.append((mode, frequency))
        except (ValueError, OverflowError):
            continue
    if rows:
        # Ignore any accidental duplicate rows while preserving mode order.
        unique_by_mode: dict[int, float] = {}
        for mode, frequency in rows:
            unique_by_mode.setdefault(mode, frequency)
        return sorted(unique_by_mode.items())

    # Compatibility with BridgeTool v3.2 CSV files. In that version MAPDL
    # printed "********" for the mode and expanded the frequency array on each
    # loop iteration, producing a triangular list of repeated values. Recover
    # the first occurrence of every positive frequency in file order.
    number_pattern = re.compile(
        r"(?<![A-Za-z])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?"
    )
    frequencies: list[float] = []
    for line in lines[1:]:
        for token in number_pattern.findall(line):
            try:
                value = float(token.replace("D", "E").replace("d", "e"))
            except ValueError:
                continue
            if value <= 0.0:
                continue
            if not any(abs(value - known) <= max(1.0e-10, abs(known) * 1.0e-9)
                       for known in frequencies):
                frequencies.append(value)

    return [(index, value) for index, value in enumerate(frequencies, start=1)]


def classify_mode(
    ux: float,
    uy: float,
    uz: float,
    mass_ratio_x: float = 0.0,
    mass_ratio_y: float = 0.0,
    mass_ratio_z: float = 0.0,
) -> tuple[str, str]:
    """Classify from effective mass first and displacement amplitudes second."""
    mass_values = {
        "Längs": max(0.0, mass_ratio_x),
        "Quer": max(0.0, mass_ratio_y),
        "Vertikal": max(0.0, mass_ratio_z),
    }
    mass_ordered = sorted(
        mass_values.items(), key=lambda item: item[1], reverse=True
    )
    mass_dominant, mass_maximum = mass_ordered[0]
    if mass_maximum > 1.0e-8:
        names = {
            "Längs": "Längsschwingung",
            "Quer": "Querbiegung",
            "Vertikal": "Vertikalbiegung",
        }
        z_note = (
            f"; Z-Anteil {100.0 * mass_ratio_z:.2f}%"
            if mass_ratio_z >= 0.01 and mass_dominant != "Vertikal" else ""
        )
        return (
            names[mass_dominant],
            f"Effektive Masse: {mass_dominant} dominiert "
            f"({100.0 * mass_maximum:.2f}%){z_note}",
        )

    values = {"Längs": abs(ux), "Quer": abs(uy), "Vertikal": abs(uz)}
    ordered = sorted(values.items(), key=lambda item: item[1], reverse=True)
    dominant, maximum = ordered[0]
    second = ordered[1][1]
    if maximum <= 1.0e-15:
        return "Unbekannt", "Keine auswertbare Verschiebung"
    ratio = maximum / max(second, 1.0e-15)
    if ratio < 1.5:
        return "Gekoppelt/Torsion", f"Keine eindeutige Richtung (Verhältnis {ratio:.2f})"
    names = {
        "Längs": "Längsschwingung",
        "Quer": "Querbiegung",
        "Vertikal": "Vertikalbiegung",
    }
    return names[dominant], f"{dominant}-Anteil dominiert mit Faktor {ratio:.2f}"


def read_modal_characteristics(
    csv_path: str | Path,
) -> dict[int, ModeCharacteristic]:
    path = Path(csv_path)
    if not path.is_file():
        return {}
    result: dict[int, ModeCharacteristic] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            mode = int(float(parts[0]))
            ux, uy, uz = (
                float(value.replace("D", "E").replace("d", "e"))
                for value in parts[1:4]
            )
            if len(parts) >= 10:
                effective_masses = tuple(
                    float(value.replace("D", "E").replace("d", "e"))
                    for value in parts[4:7]
                )
                mass_ratios = tuple(
                    float(value.replace("D", "E").replace("d", "e"))
                    for value in parts[7:10]
                )
            else:
                effective_masses = (0.0, 0.0, 0.0)
                mass_ratios = (0.0, 0.0, 0.0)
        except (ValueError, OverflowError):
            continue
        classification, reason = classify_mode(
            ux, uy, uz, *mass_ratios
        )
        result[mode] = ModeCharacteristic(
            mode, ux, uy, uz,
            *effective_masses, *mass_ratios,
            classification, reason,
        )
    return result


def calculate_hslm_resonance_candidates(
    rows: list[tuple[int, float]],
    minimum_speed: float = 160.0,
    maximum_speed: float = 420.0,
    maximum_harmonic: int = 4,
) -> list[tuple[str, int, int, float, float]]:
    """Return train, mode, harmonic, frequency and candidate speed."""
    candidates: list[tuple[str, int, int, float, float]] = []
    low, high = sorted((float(minimum_speed), float(maximum_speed)))
    for train, length in HSLM_A_CHARACTERISTIC_LENGTHS.items():
        for mode, frequency in rows:
            for harmonic in range(1, max(1, int(maximum_harmonic)) + 1):
                speed = 3.6 * float(frequency) * length / harmonic
                if low <= speed <= high:
                    candidates.append(
                        (train, int(mode), harmonic, float(frequency), speed)
                    )
    return sorted(candidates, key=lambda item: (item[4], item[0], item[1], item[2]))


def create_mode_shape_apdl(
    result_directory: str | Path,
    mode: int,
) -> Path:
    """Create an interactive MAPDL post-processing input for one mode."""
    from .mapdl_view import prepare_view
    directory = Path(result_directory).resolve()
    rst_file = directory / "modal_analysis.rst"
    if not rst_file.is_file():
        rst_file = directory / "file.rst"
    if not rst_file.is_file():
        alternatives = sorted(directory.glob("*.rst"))
        if len(alternatives) != 1:
            raise FileNotFoundError(f"Keine eindeutige Modal-RST in {directory}")
        rst_file = alternatives[0]
    return prepare_view(rst_file, mode=int(mode))


def launch_mode_shape(mapdl_executable, result_directory, mode):
    """Start MAPDL GUI with an isolated start.ans, not batch -i."""
    from .mapdl_view import launch_view
    script = create_mode_shape_apdl(result_directory, mode)
    return script, launch_view(mapdl_executable, script)
