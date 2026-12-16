from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?"


@dataclass
class ModelInspection:
    path: Path
    keypoints: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    lines: list[tuple[int, int]] = field(default_factory=list)
    element_types: dict[int, str] = field(default_factory=dict)
    materials: set[int] = field(default_factory=set)
    sections: set[int] = field(default_factory=set)
    constraints: int = 0
    mass_elements: int = 0
    mesh_divisions: int | None = None
    explicit_nodes: int = 0
    explicit_node_coordinates: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    explicit_elements: int = 0
    explicit_structural_elements: int = 0
    has_solution: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def structural_element_types(self) -> list[str]:
        return sorted({
            value for value in self.element_types.values()
            if value.upper().startswith(("BEAM", "SHELL", "SOLID", "LINK"))
        })

    @property
    def bounds(self) -> tuple[float, float, float, float, float, float] | None:
        if not self.keypoints:
            return None
        xyz = list(self.keypoints.values())
        return (
            min(p[0] for p in xyz), max(p[0] for p in xyz),
            min(p[1] for p in xyz), max(p[1] for p in xyz),
            min(p[2] for p in xyz), max(p[2] for p in xyz),
        )

    @property
    def estimated_mesh_nodes(self) -> int | None:
        if self.explicit_nodes:
            return self.explicit_nodes
        if self.mesh_divisions == 1 and self.keypoints:
            return len(self.keypoints)
        return None

    @property
    def visual_fe_nodes(
        self,
    ) -> list[tuple[int | None, tuple[float, float, float]]]:
        """
        FE-Knotenpositionen für die Modellansicht.

        Explizite N-Befehle liefern echte Node-IDs.
        Bei LMESH mit bekannter LESIZE werden die Knotenpositionen aus den
        Linien interpoliert; die Node-ID entsteht erst beim MAPDL-Meshing.
        """
        if self.explicit_node_coordinates:
            return [
                (node_id, xyz)
                for node_id, xyz in sorted(
                    self.explicit_node_coordinates.items()
                )
            ]

        if not self.lines or not self.mesh_divisions or not self.keypoints:
            return []

        divisions = max(1, int(self.mesh_divisions))
        unique: dict[
            tuple[float, float, float],
            tuple[float, float, float],
        ] = {}

        for start_id, end_id in self.lines:
            start = self.keypoints.get(start_id)
            end = self.keypoints.get(end_id)
            if start is None or end is None:
                continue

            for i in range(divisions + 1):
                t = i / divisions
                xyz = (
                    start[0] + (end[0] - start[0]) * t,
                    start[1] + (end[1] - start[1]) * t,
                    start[2] + (end[2] - start[2]) * t,
                )
                key = (
                    round(xyz[0], 9),
                    round(xyz[1], 9),
                    round(xyz[2], 9),
                )
                unique[key] = xyz

        return [
            (None, xyz)
            for _key, xyz in sorted(unique.items())
        ]

    @property
    def estimated_beam_elements(self) -> int | None:
        if self.explicit_structural_elements:
            return self.explicit_structural_elements
        if self.lines and self.mesh_divisions:
            return len(self.lines) * self.mesh_divisions
        return None


def _clean(line: str) -> str:
    return line.split("!", 1)[0].strip()


def inspect_apdl_model(path: str | Path) -> ModelInspection:
    model_path = Path(path).expanduser().resolve()
    if not model_path.is_file():
        raise FileNotFoundError(f"Modelldatei nicht gefunden: {model_path}")

    result = ModelInspection(path=model_path)
    text = model_path.read_text(encoding="utf-8", errors="ignore")

    current_type: int | None = None
    for raw in text.splitlines():
        line = _clean(raw)
        if not line:
            continue
        fields = [part.strip() for part in line.split(",")]
        command = fields[0].upper()

        try:
            if command in {"K", "KP"} and len(fields) >= 5:
                kid = int(float(fields[1]))
                result.keypoints[kid] = (
                    float(fields[2]), float(fields[3]), float(fields[4])
                )
            elif command == "L" and len(fields) >= 3:
                result.lines.append((int(float(fields[1])), int(float(fields[2]))))
            elif command == "ET" and len(fields) >= 3:
                result.element_types[int(float(fields[1]))] = fields[2].upper()
            elif command == "TYPE" and len(fields) >= 2:
                current_type = int(float(fields[1]))
            elif command == "MP" and len(fields) >= 3:
                result.materials.add(int(float(fields[2])))
            elif command == "SECTYPE" and len(fields) >= 2:
                result.sections.add(int(float(fields[1])))
            elif command in {"D", "DK"}:
                result.constraints += 1
            elif command == "LESIZE" and len(fields) >= 5 and fields[4]:
                result.mesh_divisions = int(float(fields[4]))
            elif command == "N":
                result.explicit_nodes += 1
                if len(fields) >= 5:
                    node_id = int(float(fields[1]))
                    result.explicit_node_coordinates[node_id] = (
                        float(fields[2]),
                        float(fields[3]),
                        float(fields[4]),
                    )
            elif command in {"E", "EN"}:
                result.explicit_elements += 1
                if current_type and result.element_types.get(current_type) == "MASS21":
                    result.mass_elements += 1
                else:
                    result.explicit_structural_elements += 1
            elif command in {"ANTYPE", "SOLVE"}:
                result.has_solution = True
        except (ValueError, IndexError):
            continue

    if "IYY" not in text.upper() and re.search(
        rf"SECDATA\s*,\s*{_NUMBER}", text, re.IGNORECASE
    ):
        pass
    if not result.element_types:
        result.warnings.append("Keine ET-Elementdefinition gefunden.")
    if not result.keypoints and not result.explicit_nodes:
        result.warnings.append("Keine Knoten oder Keypoints erkannt.")
    if not result.has_solution:
        result.warnings.append(
            "Das Quellmodell enthält keinen SOLVE-Abschnitt; die Analyse wird vom Tool ergänzt."
        )
    return result
