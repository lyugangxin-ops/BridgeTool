"""Signed, section-scoped BEAM188/189 histories for the LM71 comparison."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import numpy as np

from .mapdl_runner import bridge_tool_analysis_stop_requested
from .result_reader import BEAM_FORCE_ITEMS, DPFResultReader, dpf

COMPONENTS = (
    ("Vy", "kN", BEAM_FORCE_ITEMS["shear_y"]),
    ("Vz", "kN", BEAM_FORCE_ITEMS["shear_z"]),
    ("My", "kN·m", BEAM_FORCE_ITEMS["moment_y"]),
    ("Mz", "kN·m", BEAM_FORCE_ITEMS["moment_z"]),
)


@dataclass(frozen=True)
class Section:
    element: int
    end: str


def parse_sections(text: str) -> tuple[Section, ...]:
    sections = []
    for token in re.split(r"[;,\s]+", text.strip()):
        if not token:
            continue
        match = re.fullmatch(r"([1-9][0-9]*):([IJ])", token.upper())
        if not match:
            raise ValueError("Balkenschnitte als Element-ID:I oder Element-ID:J eingeben.")
        sections.append(Section(int(match[1]), match[2]))
    return tuple(sections)


def channels(sections):
    for section in sections:
        for name, unit, items in COMPONENTS:
            yield section, name, unit, items[section.end == "J"]


@dataclass
class SectionHistory:
    times: np.ndarray
    geometry: dict
    values: dict


def check_geometry(reference, actual):
    for eid, (ids, coords) in reference.items():
        if eid not in actual or actual[eid][0] != ids or not np.allclose(
                actual[eid][1], coords, rtol=0.0, atol=1e-6):
            raise ValueError(f"Element {eid}: Knotennummern, I/J-Reihenfolge oder Geometrie weichen ab.")


def require_dpf():
    if dpf is None:
        raise ValueError("Für Schnittgrößen wird ansys-dpf-core mit ANSYS-DPF-Server benötigt.")


def read_sections(path: Path, sections: tuple[Section, ...], *, transient=False,
                  reference=None, expected_count=None) -> SectionHistory:
    require_dpf()
    model = dpf.Model(str(path))
    metadata = model.metadata
    if transient and str(metadata.result_info.analysis_type).strip().lower() != "transient":
        raise ValueError("Für den HSLM-Vergleich bitte eine transiente RST wählen.")
    time_field = metadata.time_freq_support.time_frequencies
    times = np.array(time_field.data, dtype=float, copy=True).reshape(-1)
    set_ids = tuple(int(x) for x in time_field.scoping.ids)
    if (len(times) < 2 or len(set_ids) != len(times)
            or set_ids != tuple(range(1, len(times) + 1))
            or not np.isfinite(times).all() or not (np.diff(times) > 0).all()
            or (expected_count is not None and len(times) != expected_count)):
        raise ValueError("Die RST enthält keine vollständige, geordnete Zeit-/Lastschrittfolge.")
    mesh = metadata.meshed_region
    element_ids = sorted({s.element for s in sections})
    geometry = {}
    for eid in element_ids:
        try:
            element = mesh.elements.element_by_id(eid)
            node_ids = tuple(int(x) for x in element.node_ids)
            coords = tuple(tuple(float(x) for x in mesh.nodes.node_by_id(n).coordinates)
                           for n in node_ids)
        except Exception as exc:
            raise ValueError(f"Element {eid} oder seine Knoten fehlen in {path.name}.") from exc
        geometry[eid] = node_ids, coords
    if reference is not None:
        check_geometry(reference, geometry)

    values = {}
    groups = {}
    for section, name, _, item in channels(sections):
        key = (section, name)
        groups.setdefault(item, []).append(key)
        values[key] = np.empty(len(times), dtype=float)
    for item, keys in groups.items():
        expected_ids = {s.element for s, _ in keys}
        op = DPFResultReader._create_smisc_operator(model=model, item_index=item)
        scope = dpf.Scoping(ids=sorted(expected_ids), location=dpf.locations.elemental)
        op.inputs.mesh_scoping.connect(scope)
        for start in range(0, len(times), 256):
            if bridge_tool_analysis_stop_requested():
                raise RuntimeError("LM71-Lauf wurde abgebrochen.")
            batch = set_ids[start:start + 256]
            op.inputs.time_scoping.connect(dpf.Scoping(ids=list(batch), location=dpf.locations.time_freq))
            try:
                container = op.outputs.fields_container()
                if len(container) != len(batch):
                    raise ValueError("Anzahl der SMISC-Ergebnissätze stimmt nicht.")
                for i, set_id in enumerate(batch, start):
                    field = container.get_field_by_time_id(set_id)
                    ids = tuple(int(x) for x in field.scoping.ids)
                    data = DPFResultReader._scalar_data(field)
                    if (len(ids) != len(data) or len(set(ids)) != len(ids)
                            or set(ids) != expected_ids
                            or not np.isfinite(data).all()):
                        raise ValueError("Unvollständige oder ungültige SMISC-Elementdaten.")
                    lookup = dict(zip(ids, data))
                    for key in keys:
                        values[key][i] = lookup[key[0].element]
            except Exception as exc:
                hint = (" HSLM mit Elementergebnissen (OUTRES,ESOL oder OUTRES,MISC) rechnen."
                        if transient else " MAPDL-Protokoll und OUTRES,MISC prüfen.")
                raise ValueError(f"{path.name}: SMISC {item} fehlt oder ist nicht lesbar."
                                 f"{hint} Detail: {exc}") from exc
    return SectionHistory(times, geometry, values)


def traffic_values(history, *, include_baseline):
    offset = 0 if include_baseline else 1
    return {key: data[offset:] - data[0] for key, data in history.values.items()}


def signed_ratio(dynamic, static, limit):
    # A ratio for the same sign only. A missing same-sign reference
    # does not mean zero utilisation.
    if limit == "min" and static < 0:
        return min(0.0, dynamic) / static
    if limit == "max" and static > 0:
        return max(0.0, dynamic) / static
    return None
