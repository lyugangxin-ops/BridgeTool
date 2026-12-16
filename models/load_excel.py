"""Export the actual load commands of a BridgeTool solver input, not its preview."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from itertools import chain
from pathlib import Path


MAX_DATA_ROWS = 1_048_575  # Excel limit, excluding the header
_PHYSICAL_TIME = re.compile(r"^! Lastschritt .*?physikalische Zeit t=([^ ]+) s;")


def iter_load_steps(apdl: Path):
    """Yield solver step, physical time, solver TIME, and the written nodal FZ loads.

    Only BridgeTool's explicit, complete moving-load steps are accepted.  The
    unloaded transient initialization is included with no physical train time.
    """
    physical_time = solver_time = step = None
    loads = []
    with Path(apdl).open(encoding="utf-8-sig", errors="strict") as source:
        for raw in source:
            line = raw.strip()
            match = _PHYSICAL_TIME.match(line)
            if match:
                physical_time = float(match[1])
                loads = []
                continue
            if line.startswith("! BRIDGETOOL_LOADSTEP,"):
                step = int(line.split(",")[1])
                continue
            if line.startswith("F,"):
                fields = line.split(",")
                if len(fields) == 4 and fields[2].upper() == "FZ":
                    loads.append((int(fields[1]), float(fields[3])))
            elif line.startswith("TIME,"):
                solver_time = float(line.split(",")[1])
            elif line == "SOLVE" and step is not None:
                if solver_time is None:
                    raise ValueError(f"TIME fehlt in Lastschritt {step}")
                yield step, physical_time, solver_time, loads
                physical_time = solver_time = step = None
                loads = []


def export_solver_node_loads(apdl: Path) -> Path | None:
    """Write a compact, lossless nodal-load workbook once per distinct input.

    Keep signs, original FE IDs, APDL rounding, and both time conventions.
    Split long series across worksheets; never overwrite another input's file.
    """
    apdl = Path(apdl)
    digest = hashlib.sha256()
    with apdl.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    target = apdl.parent / f"Knotenlasten_{digest.hexdigest()[:16]}.xlsx"
    if target.is_file() and target.stat().st_size > 0:
        return target

    steps = iter_load_steps(apdl)
    first = next(steps, None)
    if first is None:
        return None  # not a BridgeTool moving-load script

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font

    workbook = Workbook(write_only=True)
    info = workbook.create_sheet("Information")
    info.column_dimensions["A"].width = 24
    info.column_dimensions["B"].width = 92
    info.append(["APDL", apdl.name])
    info.append(["SHA-256", digest.hexdigest()])
    info.append(["Zeit physikalisch", "Zugposition; leer beim Initialisierungsschritt"])
    info.append(["TIME MAPDL", "Tatsächlich an den Solver übergebener Zeitparameter"])
    info.append(["FZ", "Resultierende Knotenlast [kN]; positiv in globaler z-Richtung"])
    info.append(["Leere Node-ID", "Lastschritt ohne aufgebrachte bewegliche Knotenlast"])
    sheet = None
    row_count = MAX_DATA_ROWS
    sheet_number = 0
    for step, physical_time, solver_time, loads in chain((first,), steps):
        for node, force in loads or [(None, 0.0)]:
            if row_count >= MAX_DATA_ROWS:
                sheet_number += 1
                sheet = workbook.create_sheet(f"Knotenlasten_{sheet_number}")
                sheet.freeze_panes = "A2"
                headers = ["Lastschritt", "Zeit phys. [s]", "TIME MAPDL [s]", "Node-ID", "FZ [kN]"]
                for col in "ABCDE":
                    sheet.column_dimensions[col].width = 20
                cells = [WriteOnlyCell(sheet, value=h) for h in headers]
                for cell in cells:
                    cell.font = Font(bold=True)
                sheet.append(cells)
                row_count = 0
            sheet.append([step, physical_time, solver_time, node, force])
            row_count += 1

    # An interrupted/failed export must not leave a file that looks complete.
    with tempfile.NamedTemporaryFile(dir=apdl.parent, suffix=".xlsx.tmp", delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        workbook.save(temporary)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
