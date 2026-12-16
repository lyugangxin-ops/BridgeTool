"""Excel view of the same critical LM71 placements and loads as the CSVs."""
from __future__ import annotations

import csv
import tempfile
from pathlib import Path


WORKBOOK_NAME = "LM71_Knotenlasten_nach_Position.xlsx"


def export_lm71_excel(directory: Path, summary: dict, forces_by_node: dict, *, rail_csv: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    overview = workbook.active
    overview.title = "Übersicht"

    def setup(sheet, headers, widths, *, filter_rows=False):
        sheet.sheet_view.showGridLines = False
        for index, (heading, width) in enumerate(zip(headers, widths), 1):
            cell = sheet.cell(1, index, heading)
            cell.fill = PatternFill("solid", fgColor="17354A")
            cell.font = Font(bold=True, color="FFFFFF")
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.row_dimensions[1].height = 23
        sheet.freeze_panes = "C2" if filter_rows else "A2"

    results = summary["results"]
    nodes = [r["node"] for r in results]
    setup(overview, ["Kenngröße", *(f"Knoten {n}" for n in nodes)] if nodes else ["Kenngröße", "Wert"],
          [38, *([24] * max(1, len(nodes)))])
    if nodes:
        overview.append(["Scan-Index", *(r["scan_index"] for r in results)])
        overview.append(["Max. UZ [mm]", *(r["uz_max_mm"] for r in results)])
        overview.append(["Max. Absenkung LM71 [mm]", *(r["peak_down_characteristic_mm"] for r in results)])
        overview.append(["Max. Absenkung α·Φ·LM71 [mm]", *(r["peak_down_scaled_mm"] for r in results)])
        overview.append(["Max. Absenkung HSLM [mm]", *(r["hslm_peak_down_mm"] for r in results)])
        overview.append(["HSLM / skaliertes LM71", *(r["hslm_to_scaled_lm71"] for r in results)])
        overview.append(["1. Achse der Lastgruppe x [m]", *(r["placement"]["first_axle_m"] for r in results)])
        for index in range(4):
            axles = [r["placement"]["axles_m"] for r in results]
            overview.append([f"{index + 1}. Achse auf dem Gleis x [m]",
                             *(x[index] if index < len(x) else None for x in axles)])
        intervals = [r["placement"]["udl_intervals_m"] for r in results]
        for index in range(max(map(len, intervals))):
            for bound, label in enumerate(("von", "bis")):
                overview.append([f"Streckenlast {index + 1} {label} [m]",
                                 *(x[index][bound] if index < len(x) else None for x in intervals)])
        overview.append(["Belastete Schienenknoten", *(sum(f != 0 for f in forces_by_node[n].values()) for n in nodes)])
        overview.append(["Summe FZ [kN]", *(r["total_fz_kN"] for r in results)])
        for row in overview.iter_rows(min_row=3, min_col=2):
            for cell in row:
                if isinstance(cell.value, float):
                    cell.number_format = "0.0000"
        overview.append([])
    for label, key in (("Gleis", "track"), ("Auswertung", "mode"), ("Δs [m]", "dx_m"),
                       ("α", "alpha"), ("Φ", "phi")):
        overview.append([label, summary[key]])

    if nodes:
        overview.append([])
        overview.append(["FZ > 0: nach unten. FZ = 0: kein Lastanteil im jeweiligen UZ-Fall."])
        overview.append(["FZ enthält die charakteristische Last vor α und Φ."])
        detail = workbook.create_sheet("Knoten nach x")
        setup(detail, ["Schiene", "Node ID", "x [m]", "y [m]", "z [m]", "Δx [m]",
                       *(f"FZ bei {n} [kN]" for n in nodes)],
              [12, 13, 14, 14, 14, 14, *([22] * len(nodes))], filter_rows=True)
        with rail_csv.open(encoding="utf-8-sig", newline="") as src:
            rows = (row for row in csv.reader(src) if any(cell.strip() for cell in row))
            positions = [(int(float(r)), int(float(n)), float(x), float(y), float(z))
                         for r, n, x, y, z in rows]
        positions.sort(key=lambda row: (row[0], row[2], row[1]))
        ids = {row[1] for row in positions}
        if len(ids) != len(positions) or any(not forces.keys() <= ids for forces in forces_by_node.values()):
            raise ValueError("Schienenknoten und LM71-Lasten sind nicht eindeutig zuzuordnen.")
        prev = None
        for rail, node, x, y, z in positions:
            dx = x - prev[1] if prev is not None and prev[0] == rail else None
            detail.append([rail, node, x, y, z, dx, *(forces_by_node[n].get(node, 0.0) for n in nodes)])
            for cell in detail[detail.max_row][2:]:
                cell.number_format = "0.0000" if cell.column <= 6 else "0.000"
            prev = (rail, x)
        detail.auto_filter.ref = detail.dimensions

    if summary.get("uz_comparisons"):
        uz = workbook.create_sheet("HSLM-LM71 UZ")
        cols = (("Lastfall", "lastfall", 60), ("Knoten", "node", 12),
                ("1. Achse x [m]", "first_axle_m", 18), ("LM71 stat. [mm]", "lm71_characteristic_mm", 20),
                ("α·Φ·LM71 [mm]", "lm71_scaled_mm", 20), ("HSLM Absenkung [mm]", "hslm_peak_down_mm", 23),
                ("HSLM / skaliert", "hslm_to_scaled_lm71", 20), ("HSLM RST", "hslm_rst", 65))
        setup(uz, [c[0] for c in cols], [c[2] for c in cols], filter_rows=True)
        for row in summary["uz_comparisons"]:
            uz.append([row[c[1]] for c in cols])
            for cell in uz[uz.max_row]:
                if isinstance(cell.value, float):
                    cell.number_format = "0.0000"
        uz.auto_filter.ref = uz.dimensions

    if summary["section_results"]:
        vm = workbook.create_sheet("Schnittgrößen VM")
        vm_cols = (
            ("Element", "element_id", 12), ("Ende", "end", 10), ("Lokal", "component_local", 12),
            ("Einheit", "unit", 10), ("Extremum", "limit", 12), ("Scan-Index", "lm71_scan_index", 14),
            ("1. Achse x [m]", "first_axle_m", 18), ("LM71 stat.", "lm71_characteristic", 17),
            ("α·Φ·LM71", "lm71_scaled", 17), ("HSLM", "hslm", 17),
            ("HSLM / skaliert", "hslm_to_scaled_lm71", 19), ("HSLM RST", "hslm_rst", 50),
            ("HSLM-Lastfall", "hslm_lastfall", 60), ("RST-Satz", "hslm_result_set", 15), ("RST-Zeit [s]", "hslm_rst_time_s", 18),
        )
        setup(vm, [label for label, _, _ in vm_cols], [width for _, _, width in vm_cols], filter_rows=True)
        for result in summary["section_results"]:
            vm.append([result.get(key) for _, key, _ in vm_cols])
            for cell in vm[vm.max_row]:
                if isinstance(cell.value, float):
                    cell.number_format = "0.0000"
        vm.auto_filter.ref = vm.dimensions

    target = directory / WORKBOOK_NAME
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".xlsx", delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        workbook.save(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
