"""
BridgeTool Exporter

Erzeugt:
- Excel-Arbeitsmappe (.xlsx)
- PDF-Ergebnisbericht (.pdf)

Benötigte Pakete:
    python -m pip install openpyxl reportlab matplotlib
"""

from __future__ import annotations

import csv
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from models.result_reader import ResultSummary


class ExportError(RuntimeError):
    pass


def _paired_summary(summary: ResultSummary) -> ResultSummary | None:
    """Findet den Gegenlauf (static/transient) desselben Lastfalls."""
    from .result_paths import analysis_root
    from .results_aggregator import case_metadata, find_summary, _sources
    current = Path(summary.rst_file).resolve()
    meta = case_metadata(current.parent, current)
    wanted = "static" if summary.analysis_type == "transient" else "transient"
    for rst in _sources(analysis_root(current.parent)):
        candidate_meta = case_metadata(rst.parent, rst)
        keys = ("train", "track", "speed_kmh", "calculation_mode")
        if any(meta.get(key) != candidate_meta.get(key) for key in keys):
            continue
        data, source = find_summary(rst)
        if not data or data.get("analysis_type") != wanted:
            continue
        try:
            data = dict(data, rst_file=str(rst))
            return ResultSummary.from_dict(data)
        except (ValueError, TypeError):
            continue
    return None


def _amplification_rows(
    summary: ResultSummary,
    parameters: dict,
) -> list[tuple[str, float, float, float]]:
    paired = _paired_summary(summary)
    if paired is None:
        return []
    dynamic = summary if summary.analysis_type == "transient" else paired
    static = summary if summary.analysis_type == "static" else paired
    mode = str(parameters.get("displacement_mode", "Z")).upper()
    dynamic_peak = dynamic.displacement_peaks.get(mode)
    static_peak = static.displacement_peaks.get(mode)
    rows: list[tuple[str, float, float, float]] = []
    if dynamic_peak and static_peak:
        dyn = abs(float(dynamic_peak["maximum_mm"]))
        stat = abs(float(static_peak["maximum_mm"]))
        if stat > 0:
            rows.append((f"Verschiebung {mode}", dyn, stat, dyn / stat))
    for label, dyn_value, stat_value in (
        (
            "Biegemoment Y",
            dynamic.maximum_beam_bending_moment_y_kNm,
            static.maximum_beam_bending_moment_y_kNm,
        ),
        (
            "Biegemoment Z",
            dynamic.maximum_beam_bending_moment_z_kNm,
            static.maximum_beam_bending_moment_z_kNm,
        ),
    ):
        if dyn_value is not None and stat_value not in (None, 0):
            dyn = abs(float(dyn_value))
            stat = abs(float(stat_value))
            rows.append((label, dyn, stat, dyn / stat))
    return rows


def _read_history_csv(summary: ResultSummary) -> tuple[list[str], list[list[Any]]]:
    if not summary.history_csv:
        return [], []

    path = Path(summary.history_csv)
    if not path.is_file():
        return [], []

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        rows = list(reader)

    if not rows:
        return [], []

    headers = rows[0]
    data: list[list[Any]] = []

    for row in rows[1:]:
        converted: list[Any] = []
        for value in row:
            value = value.strip()
            if value == "":
                converted.append(None)
                continue
            try:
                converted.append(float(value))
            except ValueError:
                converted.append(value)
        data.append(converted)

    return headers, data


def _summary_rows(
    summary: ResultSummary,
    parameters: dict,
) -> list[tuple[str, Any, str, int | None, float | None, str | None]]:
    mode = str(parameters.get("displacement_mode", summary.displacement_mode)).upper()
    peak = summary.displacement_peaks.get(
        mode,
        summary.displacement_peaks[summary.displacement_mode],
    )

    sections = summary.beam_peak_sections
    rows = [
        (
            str(peak["name"]),
            float(peak["maximum_mm"]),
            "mm",
            int(peak["result_set"]),
            float(peak["time_s"]),
            None,
        ),
        (
            "Maximale Beschleunigung",
            summary.maximum_acceleration_m_s2,
            "m/s²",
            summary.acceleration_result_set,
            summary.acceleration_time_s,
            None,
        ),
        (
            "Maximale Reaktionskraft",
            summary.maximum_reaction_force_kN,
            "kN",
            summary.reaction_force_result_set,
            summary.reaction_force_time_s,
            None,
        ),
        (
            "Maximale linearisierte Balkenspannung",
            summary.maximum_equivalent_stress_mpa,
            "MPa",
            summary.stress_result_set,
            summary.stress_time_s,
            None,
        ),
        (
            "Maximale Axialkraft",
            summary.maximum_beam_axial_force_kN,
            "kN",
            summary.beam_axial_force_result_set,
            summary.beam_axial_force_time_s,
            sections.get("axial"),
        ),
        (
            "Maximale Querkraft Y",
            summary.maximum_beam_shear_force_y_kN,
            "kN",
            summary.beam_shear_force_y_result_set,
            summary.beam_shear_force_y_time_s,
            sections.get("shear_y"),
        ),
        (
            "Maximale Querkraft Z",
            summary.maximum_beam_shear_force_z_kN,
            "kN",
            summary.beam_shear_force_z_result_set,
            summary.beam_shear_force_z_time_s,
            sections.get("shear_z"),
        ),
        (
            "Maximales Biegemoment Y",
            summary.maximum_beam_bending_moment_y_kNm,
            "kN·m",
            summary.beam_bending_moment_y_result_set,
            summary.beam_bending_moment_y_time_s,
            sections.get("moment_y"),
        ),
        (
            "Maximales Biegemoment Z",
            summary.maximum_beam_bending_moment_z_kNm,
            "kN·m",
            summary.beam_bending_moment_z_result_set,
            summary.beam_bending_moment_z_time_s,
            sections.get("moment_z"),
        ),
        (
            "Maximales Torsionsmoment",
            summary.maximum_beam_torsional_moment_kNm,
            "kN·m",
            summary.beam_torsional_moment_result_set,
            summary.beam_torsional_moment_time_s,
            sections.get("torsion"),
        ),
    ]
    if summary.analysis_type == "static" or getattr(summary, "maximum_acceleration_m_s2", None) is None:
        rows = [
            row
            for row in rows
            if row[0] != "Maximale Beschleunigung"
        ]
    return rows


def export_excel(
    summary: ResultSummary,
    parameters: dict,
    output_file: Path,
) -> Path:
    try:
        from openpyxl import Workbook
        from openpyxl.chart import LineChart, Reference
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as exc:
        raise ExportError(
            "openpyxl ist nicht installiert. "
            "Installation: python -m pip install openpyxl"
        ) from exc

    output_file = Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "Zusammenfassung"

    title_fill = PatternFill("solid", fgColor="44558F")
    header_fill = PatternFill("solid", fgColor="DCE4F5")
    thin = Side(style="thin", color="CCD2DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    summary_sheet.merge_cells("A1:F1")
    summary_sheet["A1"] = "BridgeTool Ergebnisbericht"
    summary_sheet["A1"].font = Font(size=18, bold=True, color="FFFFFF")
    summary_sheet["A1"].fill = title_fill
    summary_sheet["A1"].alignment = Alignment(horizontal="center")
    summary_sheet.row_dimensions[1].height = 28

    case_rows = [
        ("RST-Datei", summary.rst_file),
        (
            "Analyseart",
            "Statisch (Wanderlast)"
            if summary.analysis_type == "static"
            else "Transient (dynamisch)",
        ),
        ("Brückenmodell", parameters.get("bridge_model", "")),
        ("Zugmodell", parameters.get("train", "")),
        ("Geschwindigkeit", f"{parameters.get('speed_kmh', '')} km/h"),
        ("Gleis", parameters.get("track_name", parameters.get("track", ""))),
        ("Ergebnissätze", summary.number_of_result_sets),
        ("Knoten", summary.number_of_nodes),
        ("Elemente", summary.number_of_elements),
        ("Beschleunigungsquelle", summary.acceleration_source),
        ("Balkenergebnisquelle", summary.beam_smisc_source or "nicht verfügbar"),
    ]

    summary_sheet["A3"] = "Lastfall"
    summary_sheet["A3"].font = Font(bold=True)
    summary_sheet["A3"].fill = header_fill

    for row_index, (label, value) in enumerate(case_rows, start=4):
        summary_sheet.cell(row_index, 1, label)
        summary_sheet.cell(row_index, 2, value)

    result_start = 16
    parameter_header = (
        "Lastparameter [s]"
        if summary.analysis_type == "static"
        else "Zeit [s]"
    )
    headers = ["Ergebnis", "Maximum", "Einheit", "Set", parameter_header, "Element-ID:Ende"]
    for column, header in enumerate(headers, start=1):
        cell = summary_sheet.cell(result_start, column, header)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center")

    for row_index, row in enumerate(
        _summary_rows(summary, parameters),
        start=result_start + 1,
    ):
        for column, value in enumerate(row, start=1):
            cell = summary_sheet.cell(row_index, column, value)
            cell.border = border
            if column == 2 and isinstance(value, (int, float)):
                cell.number_format = "0.000000"
            elif column == 5 and isinstance(value, (int, float)):
                cell.number_format = "0.000000"

    amplification_rows = _amplification_rows(summary, parameters)
    if amplification_rows:
        comparison = workbook.create_sheet("Dynamischer Faktor")
        comparison.append(
            ["Ergebnis", "Dynamisch", "Statisch", "φ = dyn./stat."]
        )
        for row in amplification_rows:
            comparison.append(row)
        for cell in comparison[1]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.border = border
        for row in comparison.iter_rows(min_row=2):
            for cell in row:
                cell.border = border
                if isinstance(cell.value, (int, float)):
                    cell.number_format = "0.000000"
        comparison.column_dimensions["A"].width = 28
        for column in ("B", "C", "D"):
            comparison.column_dimensions[column].width = 18

    widths = {1: 39, 2: 19, 3: 13, 4: 12, 5: 20, 6: 19}
    for column, width in widths.items():
        summary_sheet.column_dimensions[get_column_letter(column)].width = width

    summary_sheet.freeze_panes = "A17"

    headers_history, history_data = _read_history_csv(summary)

    if headers_history:
        history_sheet = workbook.create_sheet("Zeitverlauf")

        for column, header in enumerate(headers_history, start=1):
            cell = history_sheet.cell(1, column, header)
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.border = border
            cell.alignment = Alignment(horizontal="center", wrap_text=True)

        for row_index, row in enumerate(history_data, start=2):
            for column, value in enumerate(row, start=1):
                cell = history_sheet.cell(row_index, column, value)
                if isinstance(value, float):
                    cell.number_format = "0.000000"

        history_sheet.freeze_panes = "A2"
        history_sheet.auto_filter.ref = history_sheet.dimensions

        for column in range(1, len(headers_history) + 1):
            history_sheet.column_dimensions[get_column_letter(column)].width = 23

        time_column = None
        for index, header in enumerate(headers_history, start=1):
            if header == "time_s":
                time_column = index
                break

        if time_column is not None and len(history_data) > 1:
            chart_sheet = workbook.create_sheet("Diagramme")
            chart_sheet["A1"] = "Zeitverlaufsdiagramme"
            chart_sheet["A1"].font = Font(size=16, bold=True)

            chart_columns = [
                ("displacement_abs_max_m", "Max. Verschiebung", "m"),
                ("acceleration_abs_max_m_s2", "Max. Beschleunigung", "m/s²"),
                ("reaction_force_abs_max_kN", "Max. Reaktionskraft", "kN"),
                ("beam_linearized_stress_abs_max_mpa", "Max. Balkenspannung", "MPa"),
                ("beam_bending_moment_y_abs_max_kNm", "Max. Biegemoment Y", "kN·m"),
            ]

            chart_row = 3
            for header_name, title, y_title in chart_columns:
                if header_name not in headers_history:
                    continue

                data_column = headers_history.index(header_name) + 1
                chart = LineChart()
                chart.title = title
                chart.y_axis.title = y_title
                chart.x_axis.title = "Zeit [s]"
                chart.height = 7.5
                chart.width = 15

                data_ref = Reference(
                    history_sheet,
                    min_col=data_column,
                    min_row=1,
                    max_row=len(history_data) + 1,
                )
                time_ref = Reference(
                    history_sheet,
                    min_col=time_column,
                    min_row=2,
                    max_row=len(history_data) + 1,
                )
                chart.add_data(data_ref, titles_from_data=True)
                chart.set_categories(time_ref)
                chart.legend = None

                chart_sheet.add_chart(chart, f"A{chart_row}")
                chart_row += 16

    control_times = [float(v) for v in getattr(summary, "result_times_s", [])]
    uz_history = [float(v) for v in getattr(summary, "uz_control_history_mm", [])]
    az_history = [float(v) for v in getattr(summary, "az_control_history_m_s2", [])]
    if control_times and uz_history and az_history:
        control_sheet = workbook.create_sheet("Kontrollpunkt")
        control_sheet.append([
            "result_set",
            "time_s",
            "uz_control_mm",
            "az_control_m_s2",
        ])
        for cell in control_sheet[1]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.border = border
            cell.alignment = Alignment(horizontal="center")

        row_count = min(len(control_times), len(uz_history), len(az_history))
        for idx in range(row_count):
            control_sheet.append([
                idx + 1,
                control_times[idx],
                uz_history[idx],
                az_history[idx],
            ])

        control_sheet.freeze_panes = "A2"
        control_sheet.auto_filter.ref = control_sheet.dimensions
        control_sheet.column_dimensions["A"].width = 12
        control_sheet.column_dimensions["B"].width = 16
        control_sheet.column_dimensions["C"].width = 18
        control_sheet.column_dimensions["D"].width = 18

        control_sheet["F2"] = "Uz-Kontrollpunkt"
        control_sheet["F3"] = "Node-ID"
        control_sheet["G3"] = getattr(summary, "uz_control_node_id", None)
        control_sheet["F4"] = "Peak-Set"
        control_sheet["G4"] = getattr(summary, "uz_control_result_set", None)
        control_sheet["F5"] = "Peak-Zeit [s]"
        control_sheet["G5"] = getattr(summary, "uz_control_time_s", None)
        control_sheet["F7"] = "Az-Kontrollpunkt"
        control_sheet["F8"] = "Node-ID"
        control_sheet["G8"] = getattr(summary, "az_control_node_id", None)
        control_sheet["F9"] = "Peak-Set"
        control_sheet["G9"] = getattr(summary, "az_control_result_set", None)
        control_sheet["F10"] = "Peak-Zeit [s]"
        control_sheet["G10"] = getattr(summary, "az_control_time_s", None)

        control_chart_sheet = workbook.create_sheet("Kontrollpunkt-Diagramme")
        control_chart_sheet["A1"] = "Zeitverläufe an den maßgebenden Kontrollpunkten"
        control_chart_sheet["A1"].font = Font(size=16, bold=True)

        time_ref = Reference(control_sheet, min_col=2, min_row=2, max_row=row_count + 1)

        uz_chart = LineChart()
        uz_chart.title = (
            f"Uz-Zeitverlauf (Node {getattr(summary, 'uz_control_node_id', '—')})"
        )
        uz_chart.y_axis.title = "Uz [mm]"
        uz_chart.x_axis.title = "Zeit [s]"
        uz_chart.height = 8
        uz_chart.width = 16
        uz_chart.add_data(
            Reference(control_sheet, min_col=3, min_row=1, max_row=row_count + 1),
            titles_from_data=True,
        )
        uz_chart.set_categories(time_ref)
        uz_chart.legend = None
        control_chart_sheet.add_chart(uz_chart, "A3")

        az_chart = LineChart()
        az_chart.title = (
            f"Az-Zeitverlauf (Node {getattr(summary, 'az_control_node_id', '—')})"
        )
        az_chart.y_axis.title = "Az [m/s²]"
        az_chart.x_axis.title = "Zeit [s]"
        az_chart.height = 8
        az_chart.width = 16
        az_chart.add_data(
            Reference(control_sheet, min_col=4, min_row=1, max_row=row_count + 1),
            titles_from_data=True,
        )
        az_chart.set_categories(time_ref)
        az_chart.legend = None
        control_chart_sheet.add_chart(az_chart, "A22")


    workbook.save(output_file)
    return output_file


def _create_plot_images(
    summary: ResultSummary,
    working_directory: Path,
) -> list[tuple[str, Path]]:
    try:
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise ExportError(
            "matplotlib ist nicht installiert. "
            "Installation: python -m pip install matplotlib"
        ) from exc

    headers, rows = _read_history_csv(summary)
    if not headers or not rows or "time_s" not in headers:
        return []

    time_index = headers.index("time_s")
    times = [float(row[time_index]) for row in rows if row[time_index] is not None]

    definitions = [
        ("displacement_abs_max_m", "Maximale Verschiebung", "m"),
        ("acceleration_abs_max_m_s2", "Maximale Beschleunigung", "m/s²"),
        ("reaction_force_abs_max_kN", "Maximale Reaktionskraft", "kN"),
        ("beam_linearized_stress_abs_max_mpa", "Maximale Balkenspannung", "MPa"),
    ]

    images: list[tuple[str, Path]] = []

    for header, title, unit in definitions:
        if header not in headers:
            continue

        value_index = headers.index(header)
        values = []
        plot_times = []

        for row in rows:
            if row[time_index] is None or row[value_index] is None:
                continue
            plot_times.append(float(row[time_index]))
            values.append(float(row[value_index]))

        if not values:
            continue

        figure, axis = plt.subplots(figsize=(8.0, 3.3))
        axis.plot(plot_times, values, linewidth=1.2)
        axis.set_title(title)
        axis.set_xlabel("Zeit [s]")
        axis.set_ylabel(unit)
        axis.grid(True, linewidth=0.5, alpha=0.4)
        figure.tight_layout()

        image_file = working_directory / f"{header}.png"
        figure.savefig(image_file, dpi=160)
        plt.close(figure)
        images.append((title, image_file))

    return images


def export_pdf(
    summary: ResultSummary,
    parameters: dict,
    output_file: Path,
) -> Path:
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            Image,
            PageBreak,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )
    except ImportError as exc:
        raise ExportError(
            "reportlab ist nicht installiert. "
            "Installation: python -m pip install reportlab"
        ) from exc

    output_file = Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    temp_directory = output_file.parent / ".bridgetool_report_images"
    temp_directory.mkdir(parents=True, exist_ok=True)

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "BridgeTitle",
        parent=styles["Title"],
        alignment=TA_CENTER,
        fontSize=20,
        leading=24,
        spaceAfter=14,
    )
    heading_style = styles["Heading2"]
    body_style = styles["BodyText"]

    document = SimpleDocTemplate(
        str(output_file),
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title="BridgeTool Ergebnisbericht",
    )

    story = [
        Paragraph("BridgeTool Ergebnisbericht", title_style),
        Paragraph(
            (
                "Automatisierte statische Wanderlastanalyse "
                "einer Eisenbahnbrücke"
                if summary.analysis_type == "static"
                else "Automatisierte dynamische Analyse einer Eisenbahnbrücke"
            ),
            styles["Heading3"],
        ),
        Spacer(1, 8),
    ]

    case_data = [
        ["Parameter", "Wert"],
        ["RST-Datei", summary.rst_file],
        [
            "Analyseart",
            "Statisch (Wanderlast)"
            if summary.analysis_type == "static"
            else "Transient (dynamisch)",
        ],
        ["Brückenmodell", str(parameters.get("bridge_model", ""))],
        ["Zugmodell", str(parameters.get("train", ""))],
        ["Geschwindigkeit", f"{parameters.get('speed_kmh', '')} km/h"],
        ["Gleis", str(parameters.get("track_name", parameters.get("track", "")))],
        ["Ergebnissätze", str(summary.number_of_result_sets)],
        ["Knoten / Elemente", f"{summary.number_of_nodes} / {summary.number_of_elements}"],
        ["Balkenergebnisse", summary.beam_smisc_source or "nicht verfügbar"],
    ]

    case_table = Table(case_data, colWidths=[45 * mm, 125 * mm], repeatRows=1)
    case_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#44558F")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C8CEDA")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F5FA")]),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.extend([case_table, Spacer(1, 14), Paragraph("Maximalwerte", heading_style)])

    parameter_header = (
        "Lastparameter [s]"
        if summary.analysis_type == "static"
        else "Zeit [s]"
    )
    result_data = [["Ergebnis", "Maximum", "Einheit", "Set", parameter_header]]
    for name, value, unit, result_set, time_s, _section in _summary_rows(summary, parameters):
        result_data.append(
            [
                name,
                "-" if value is None else f"{float(value):.6f}",
                unit,
                "-" if result_set is None else str(result_set),
                "-" if time_s is None else f"{float(time_s):.6f}",
            ]
        )

    result_table = Table(
        result_data,
        colWidths=[68 * mm, 30 * mm, 20 * mm, 20 * mm, 30 * mm],
        repeatRows=1,
    )
    result_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#44558F")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C8CEDA")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F5FA")]),
                ("FONTSIZE", (0, 0), (-1, -1), 7.6),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story.append(result_table)

    amplification_rows = _amplification_rows(summary, parameters)
    if amplification_rows:
        story.extend(
            [
                Spacer(1, 14),
                Paragraph("Dynamische Vergrößerungsfaktoren", heading_style),
            ]
        )
        comparison_data = [
            ["Ergebnis", "Dynamisch", "Statisch", "φ"]
        ]
        comparison_data.extend(
            [
                [
                    label,
                    f"{dynamic_value:.6f}",
                    f"{static_value:.6f}",
                    f"{factor:.6f}",
                ]
                for label, dynamic_value, static_value, factor
                in amplification_rows
            ]
        )
        comparison_table = Table(
            comparison_data,
            colWidths=[65 * mm, 35 * mm, 35 * mm, 25 * mm],
            repeatRows=1,
        )
        comparison_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#44558F")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C8CEDA")),
                    ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story.append(comparison_table)

    images = _create_plot_images(summary, temp_directory)

    if images:
        story.append(PageBreak())
        story.append(Paragraph("Zeitverläufe", heading_style))

        for title, image_path in images:
            story.append(Paragraph(title, body_style))
            story.append(Image(str(image_path), width=170 * mm, height=70 * mm))
            story.append(Spacer(1, 8))

    document.build(story)

    for _, image_path in images:
        image_path.unlink(missing_ok=True)

    try:
        temp_directory.rmdir()
    except OSError:
        pass

    return output_file


def export_master_excel(rows: list[dict], output_file: Path, messages=()) -> Path:
    """Master-Tabelle exportieren und maßgebende Uz/Az-Diagramme ablegen."""
    output_file = Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        from .results_aggregator import (
            CaseResult, _master_case_rows, _governing_master_rows,
        )
    except ImportError as exc:
        raise ExportError(f"Master-Export vorbereiten fehlgeschlagen: {exc}") from exc

    cases = [CaseResult(**row) for row in rows]
    case_rows = _master_case_rows(cases)
    governing_rows = _governing_master_rows(cases)
    chart_rows, chart_dir, chart_messages = _master_chart_manifest(cases, output_file)
    all_messages = list(messages) + list(chart_messages)

    com_error: Exception | None = None
    if sys.platform.startswith("win"):
        try:
            return _export_master_excel_excel_com(
                rows, output_file, all_messages, case_rows, governing_rows, chart_rows
            )
        except Exception as exc:
            com_error = exc

    try:
        import tempfile
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.drawing.image import Image as XLImage
    except ImportError as exc:
        if com_error is not None:
            raise ExportError(
                "Master-Excel konnte weder über Excel-COM noch über OpenPyXL "
                f"erzeugt werden. Excel-COM: {com_error}; OpenPyXL: {exc}"
            ) from exc
        raise ExportError(
            "openpyxl ist nicht installiert und Excel-COM ist nicht verfügbar."
        ) from exc

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Lastfälle"
    case_fields = list(case_rows[0]) if case_rows else [
        "Zugmodell", "Geschwindigkeit [km/h]", "Analyseart", "Gleis",
        "Suchschritt", "Δt [s]", "Ergebnissätze", "Uz max [mm]",
        "Uz Node", "Uz Set", "Uz t [s]", "Az max [m/s²]",
        "Az Node", "Az Set", "Az t [s]", "R max [kN]", "R Node",
        "R Set", "R t [s]", "RST",
    ]
    sheet.append(case_fields)
    for row in case_rows:
        sheet.append([row.get(key) for key in case_fields])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="234765")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for i, key in enumerate(case_fields, 1):
        width = 18
        if key == "RST":
            width = 55
        elif "[" in key or "Schritt" in key:
            width = max(width, len(key) + 2)
        sheet.column_dimensions[get_column_letter(i)].width = min(60, width)

    governing = workbook.create_sheet("Maßgebend")
    governing_fields = list(governing_rows[0]) if governing_rows else [
        "Zugmodell", "Analyseart", "Gleis",
        "v Uz max [km/h]", "Uz max [mm]", "Uz Node", "Uz Set", "Uz t [s]", "Uz Schritt",
        "v Az max [km/h]", "Az max [m/s²]", "Az Node", "Az Set", "Az t [s]", "Az Schritt",
        "v R max [km/h]", "R max [kN]", "R Node", "R Set", "R t [s]", "R Schritt",
    ]
    governing.append(governing_fields)
    for row in governing_rows:
        governing.append([row.get(key) for key in governing_fields])
    for cell in governing[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="234765")
    governing.freeze_panes = "A2"
    governing.auto_filter.ref = governing.dimensions
    for i, key in enumerate(governing_fields, 1):
        governing.column_dimensions[get_column_letter(i)].width = min(24, max(15, len(key) + 2))

    chart_index = workbook.create_sheet("Diagramm-Pfade")
    chart_fields = list(chart_rows[0]) if chart_rows else [
        "Zugmodell", "Analyseart", "Gleis", "Größe", "Geschwindigkeit [km/h]", "Kontrollknoten", "PNG"
    ]
    chart_index.append(chart_fields)
    for row in chart_rows:
        chart_index.append([row.get(key) for key in chart_fields])
    for cell in chart_index[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="234765")
    chart_index.freeze_panes = "A2"
    chart_index.auto_filter.ref = chart_index.dimensions
    for i, key in enumerate(chart_fields, 1):
        chart_index.column_dimensions[get_column_letter(i)].width = min(80, max(14, len(key) + 2))

    charts_sheet = workbook.create_sheet("Diagramme")
    charts_sheet.column_dimensions["A"].width = 24
    charts_sheet.column_dimensions["B"].width = 80
    row_cursor = 1
    for item in chart_rows:
        charts_sheet.cell(row_cursor, 1, f"{item.get('Zugmodell')} · {item.get('Analyseart')} · {item.get('Größe')} @ {item.get('Geschwindigkeit [km/h]')} km/h")
        charts_sheet.cell(row_cursor, 1).font = Font(bold=True)
        png = Path(str(item.get("PNG", "")))
        if png.is_file():
            try:
                image = XLImage(str(png))
                image.width = 720
                image.height = 360
                charts_sheet.add_image(image, f"A{row_cursor + 1}")
                row_cursor += 22
            except Exception:
                charts_sheet.cell(row_cursor + 1, 1, str(png))
                row_cursor += 4
        else:
            charts_sheet.cell(row_cursor + 1, 1, str(png))
            row_cursor += 4

    notes = workbook.create_sheet("Hinweise")
    for note in (
        "Lastfälle werden unabhängig von früheren Schnellscan/Standard/Fein-Bezeichnungen verwaltet.",
        "Maßgebend enthält je Zugmodell, Gleis und Analyseart die tatsächlich berechneten Maxima für Uz, Az und R.",
        "Ab Schritt 2 wird die Geschwindigkeitsverfeinerung als adaptive Nachbarsuche ausgeführt; Suchfenster begrenzen nur den zulässigen Bereich.",
        "Diagramm-Pfade listet die exportierten PNG-Dateien; Diagramme bettet diese zusätzlich in die Arbeitsmappe ein.",
        "Leere Zellen bedeuten: Ergebnis nicht verfügbar bzw. für diese Analyseart nicht definiert.",
        *all_messages,
    ):
        notes.append([note])
    notes.column_dimensions["A"].width = 120
    with tempfile.NamedTemporaryFile(suffix=".xlsx", dir=output_file.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        workbook.save(temporary)
        temporary.replace(output_file)
    finally:
        temporary.unlink(missing_ok=True)
    return output_file


def _export_master_excel_excel_com(rows: list[dict], output_file: Path, messages=(), case_rows=None, governing_rows=None, chart_rows=None) -> Path:
    """Excel-COM-Fallback für ``results_master.xlsx`` ohne OpenPyXL."""
    import tempfile
    from .results_aggregator import (
        CaseResult, _master_case_rows, _governing_master_rows,
    )

    if case_rows is None or governing_rows is None:
        cases = [CaseResult(**row) for row in rows]
        case_rows = _master_case_rows(cases)
        governing_rows = _governing_master_rows(cases)
    case_fields = list(case_rows[0]) if case_rows else []
    governing_fields = list(governing_rows[0]) if governing_rows else []
    chart_rows = chart_rows or []
    chart_fields = list(chart_rows[0]) if chart_rows else []
    payload = {
        "case_fields": case_fields,
        "case_rows": case_rows,
        "governing_fields": governing_fields,
        "governing_rows": governing_rows,
        "chart_fields": chart_fields,
        "chart_rows": chart_rows,
        "messages": [str(value) for value in messages],
    }
    with tempfile.TemporaryDirectory(prefix="bridgetool_master_excel_") as tmp:
        tmpdir = Path(tmp)
        json_file = tmpdir / "master.json"
        ps_file = tmpdir / "master.ps1"
        json_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        script = r'''param([string]$JsonPath,[string]$OutputPath)
$ErrorActionPreference = "Stop"
$data = Get-Content -Raw -Encoding UTF8 $JsonPath | ConvertFrom-Json
$excel = $null; $wb = $null
function Fill-Sheet($ws, $fields, $rows) {
  for($c=0; $c -lt $fields.Count; $c++){
    $cell=$ws.Cells.Item(1,$c+1); $cell.Value2=[string]$fields[$c]
    $cell.Font.Bold=$true; $cell.Font.Color=16777215; $cell.Interior.Color=6636321
  }
  $r=2
  foreach($item in @($rows)){
    for($c=0; $c -lt $fields.Count; $c++){
      $name=[string]$fields[$c]; $value=$item.$name
      if($null -eq $value){ continue }
      if($value -is [byte] -or $value -is [int16] -or $value -is [int32] -or $value -is [int64] -or $value -is [single] -or $value -is [double] -or $value -is [decimal]){
        $ws.Cells.Item($r,$c+1).Value2=[double]$value
      } else { $ws.Cells.Item($r,$c+1).Value2=[string]$value }
    }
    $r++
  }
  $lastRow=[math]::Max(1,$r-1); $lastCol=[math]::Max(1,$fields.Count)
  if($lastCol -gt 0){
    $range=$ws.Range($ws.Cells.Item(1,1),$ws.Cells.Item($lastRow,$lastCol)); $range.AutoFilter() | Out-Null
    for($c=1;$c -le $lastCol;$c++){ $ws.Columns.Item($c).ColumnWidth=18 }
  }
}
try {
  $excel=New-Object -ComObject Excel.Application; $excel.Visible=$false; $excel.DisplayAlerts=$false
  $wb=$excel.Workbooks.Add()
  $last=$wb.Worksheets.Item(1); $last.Name="Lastfälle"
  Fill-Sheet $last @($data.case_fields) @($data.case_rows)
  $gov=$wb.Worksheets.Add(); $gov.Name="Maßgebend"
  Fill-Sheet $gov @($data.governing_fields) @($data.governing_rows)
  $charts=$wb.Worksheets.Add(); $charts.Name="Diagramm-Pfade"
  Fill-Sheet $charts @($data.chart_fields) @($data.chart_rows)
  $notes=$wb.Worksheets.Add(); $notes.Name="Hinweise"
  $defaultNotes=@(
    "Lastfälle werden unabhängig von früheren Schnellscan/Standard/Fein-Bezeichnungen verwaltet.",
    "Maßgebend enthält je Zugmodell, Gleis und Analyseart die tatsächlich berechneten Maxima für Uz, Az und R.",
    "Peak-Geschwindigkeiten stammen ausschließlich aus berechneten Lastfällen; keine Interpolation.",
    "Ab Schritt 2 wird die Geschwindigkeitsverfeinerung als adaptive Nachbarsuche ausgeführt; Suchfenster begrenzen nur den zulässigen Bereich.",
    "Diagramm-Pfade listet die exportierten PNG-Dateien für PPT/Weiterverwendung.",
    "Leere Zellen bedeuten: Ergebnis nicht verfügbar bzw. für diese Analyseart nicht definiert."
  )
  $nr=1
  foreach($note in $defaultNotes + @($data.messages)){ $notes.Cells.Item($nr,1).Value2=[string]$note; $nr++ }
  $notes.Columns.Item(1).ColumnWidth=120
  $last.Activate() | Out-Null; $excel.ActiveWindow.SplitRow=1; $excel.ActiveWindow.FreezePanes=$true
  $wb.SaveAs($OutputPath,51)
} finally {
  if($wb -ne $null){ $wb.Close($false) | Out-Null }
  if($excel -ne $null){ $excel.Quit() }
  [GC]::Collect(); [GC]::WaitForPendingFinalizers()
}
'''
        ps_file.write_text(script, encoding="utf-8-sig")
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(ps_file), "-JsonPath", str(json_file),
                "-OutputPath", str(output_file),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if completed.returncode != 0 or not output_file.is_file():
            message = (completed.stderr or completed.stdout or "Master-Excel-COM Export fehlgeschlagen").strip()
            raise ExportError(message)
    return output_file

def _load_master_summary(case) -> ResultSummary | None:
    path = Path(getattr(case, "result_json_path", ""))
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    summary = payload.get("summary", payload) if isinstance(payload, dict) else {}
    if not isinstance(summary, dict) or not summary:
        return None
    if not summary.get("rst_file"):
        summary = dict(summary)
        summary["rst_file"] = str(getattr(case, "rst_path", ""))
    try:
        return ResultSummary.from_dict(summary)
    except Exception:
        return None


def _choose_peak_case(cases, attr: str):
    available = [c for c in cases if getattr(c, attr) is not None]
    if not available:
        return None
    return max(available, key=lambda c: abs(float(getattr(c, attr))))


def _master_chart_manifest(cases, output_file: Path):
    chart_dir = output_file.parent / "results_master_charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    manifest = []
    warnings = []
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:
        return [], chart_dir, [f"Diagramme nicht erzeugt: matplotlib fehlt ({exc})."]

    grouped = {}
    for case in cases:
        grouped.setdefault((case.train, case.track, case.analysis_type), []).append(case)

    def save_chart(*, title: str, xlabel: str, ylabel: str, times, values, peak_time, peak_value, path: Path):
        if not times or not values or len(times) != len(values):
            return False
        try:
            fig, ax = plt.subplots(figsize=(9, 4.5))
            ax.plot(times, values, linewidth=1.5)
            if peak_time is not None and peak_value is not None:
                ax.plot([peak_time], [peak_value], marker='o')
                ax.annotate(
                    f"max = {peak_value:.4g}\n@ t = {peak_time:.4g} s",
                    xy=(peak_time, peak_value),
                    xytext=(8, 8),
                    textcoords='offset points',
                    fontsize=9,
                )
            ax.set_title(title)
            ax.set_xlabel(xlabel)
            ax.set_ylabel(ylabel)
            ax.grid(True, alpha=0.35)
            fig.tight_layout()
            fig.savefig(path, dpi=160)
            plt.close(fig)
            return True
        except Exception as exc:
            warnings.append(f"Diagramm fehlgeschlagen ({path.name}): {exc}")
            try:
                plt.close('all')
            except Exception:
                pass
            return False

    for (train, track, analysis_type), group in sorted(grouped.items()):
        analysis_label = "dynamisch" if analysis_type == "transient" else "statisch"
        uz_case = _choose_peak_case(group, "maximum_displacement_z_mm")
        az_case = None if analysis_type == "static" else _choose_peak_case(group, "maximum_acceleration_m_s2")

        if uz_case is not None:
            summary = _load_master_summary(uz_case)
            if summary is not None and summary.uz_control_history_mm and summary.result_times_s:
                path = chart_dir / f"{train}_{track}_{analysis_label}_Uz.png"
                peak_value = float(uz_case.maximum_displacement_z_mm) if uz_case.maximum_displacement_z_mm is not None else None
                peak_time = float(uz_case.displacement_z_time_s) if uz_case.displacement_z_time_s is not None else None
                ok = save_chart(
                    title=f"{train} · {analysis_label} · {track} · Uz-Kontrollpunkt @ {uz_case.speed_kmh:g} km/h",
                    xlabel="t [s]",
                    ylabel="Uz [mm]",
                    times=list(summary.result_times_s),
                    values=list(summary.uz_control_history_mm),
                    peak_time=peak_time,
                    peak_value=peak_value,
                    path=path,
                )
                if ok:
                    manifest.append({
                        "Zugmodell": train,
                        "Analyseart": analysis_label,
                        "Gleis": track,
                        "Größe": "Uz",
                        "Geschwindigkeit [km/h]": uz_case.speed_kmh,
                        "Kontrollknoten": uz_case.displacement_z_node_id,
                        "PNG": str(path),
                    })

        if az_case is not None:
            summary = _load_master_summary(az_case)
            if summary is not None and summary.az_control_history_m_s2 and summary.result_times_s:
                path = chart_dir / f"{train}_{track}_{analysis_label}_Az.png"
                peak_value = float(az_case.maximum_acceleration_m_s2) if az_case.maximum_acceleration_m_s2 is not None else None
                peak_time = float(az_case.acceleration_time_s) if az_case.acceleration_time_s is not None else None
                ok = save_chart(
                    title=f"{train} · {analysis_label} · {track} · Az-Kontrollpunkt @ {az_case.speed_kmh:g} km/h",
                    xlabel="t [s]",
                    ylabel="Az [m/s²]",
                    times=list(summary.result_times_s),
                    values=list(summary.az_control_history_m_s2),
                    peak_time=peak_time,
                    peak_value=peak_value,
                    path=path,
                )
                if ok:
                    manifest.append({
                        "Zugmodell": train,
                        "Analyseart": analysis_label,
                        "Gleis": track,
                        "Größe": "Az",
                        "Geschwindigkeit [km/h]": az_case.speed_kmh,
                        "Kontrollknoten": az_case.acceleration_node_id,
                        "PNG": str(path),
                    })

    return manifest, chart_dir, warnings


def _hslm_speed_report_rows(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Bereitet Geschwindigkeitsdaten für den HSLM-Bericht auf.

    Für Diagramme und Haupttabelle wird je Geschwindigkeit nur die zuletzt
    maßgebende bzw. präzisere vorhandene Berechnung verwendet. Suchschritte
    sind Metadaten und keine getrennten Lastfallklassen.
    """
    priority = {"fast": 1, "schnellscan": 1, "standard": 2, "fine": 3, "fein": 3}
    chosen: dict[float, dict] = {}
    raw: list[dict] = []

    for source in rows:
        row = dict(source)
        try:
            speed = float(row.get("speed_kmh"))
        except (TypeError, ValueError):
            continue
        mode = str(row.get("mode", "")).strip().lower()
        row["speed_kmh"] = speed
        row["mode"] = mode
        raw.append(row)
        old = chosen.get(speed)
        new_rank = (
            int(row.get("search_step_index", 0) or 0),
            priority.get(mode, 0),
        )
        old_rank = (
            int(old.get("search_step_index", 0) or 0) if old else -1,
            priority.get(str(old.get("mode", "")).lower(), 0) if old else -1,
        )
        if old is None or new_rank >= old_rank:
            chosen[speed] = row

    return [chosen[s] for s in sorted(chosen)], sorted(
        raw,
        key=lambda r: (
            float(r.get("speed_kmh", 0.0)),
            int(r.get("search_step_index", 0) or 0),
            priority.get(str(r.get("mode", "")).lower(), 0),
        ),
    )


def _hslm_mode_label(mode: str) -> str:
    return {
        "fast": "Schnellscan",
        "schnellscan": "Schnellscan",
        "standard": "Standard",
        "fine": "Fein",
        "fein": "Fein",
    }.get(str(mode).strip().lower(), str(mode) or "Berechnung")


def export_hslm_speed_report(
    *,
    train: str,
    rows: list[dict],
    output_file: Path,
    track: str | None = None,
    fine_speeds: list[float] | tuple[float, ...] | None = None,
) -> Path:
    """Erzeugt pro HSLM-A-Zugmodell eine Geschwindigkeitsauswertung.

    Unter Windows wird bewusst zuerst die lokal installierte Excel-Anwendung
    verwendet. Damit hängt die automatische A1–A10-Auswertung nicht von
    ``openpyxl`` in der BridgeTool-venv ab. Falls Excel-COM nicht verfügbar ist,
    bleibt OpenPyXL als Fallback bestehen.
    """
    output_file = Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    report_rows, raw_rows = _hslm_speed_report_rows(rows)
    if not report_rows:
        raise ExportError(f"Keine Geschwindigkeitsdaten für {train} vorhanden.")

    com_error: Exception | None = None
    if sys.platform.startswith("win"):
        try:
            return _export_hslm_speed_report_excel_com(
                train=train,
                report_rows=report_rows,
                raw_rows=raw_rows,
                output_file=output_file,
                track=track,
                fine_speeds=fine_speeds,
            )
        except Exception as exc:
            com_error = exc

    try:
        return _export_hslm_speed_report_openpyxl(
            train=train,
            report_rows=report_rows,
            raw_rows=raw_rows,
            output_file=output_file,
            track=track,
            fine_speeds=fine_speeds,
        )
    except ImportError as exc:
        if com_error is not None:
            raise ExportError(
                "Geschwindigkeits-Excel konnte weder über Excel-COM noch über "
                f"OpenPyXL erzeugt werden. Excel-COM: {com_error}; OpenPyXL: {exc}"
            ) from exc
        raise ExportError(
            "openpyxl ist nicht installiert und Excel-COM ist nicht verfügbar."
        ) from exc


def export_existing_hslm_speed_report(
    *,
    output_directory: str | Path,
    train: str,
    track: str = "track1",
    only_if_missing: bool = True,
) -> Path | None:
    """Erzeugt einen fehlenden HSLM-Bericht nur aus vorhandenen Summaries.

    Es wird weder MAPDL gestartet noch eine RST-Datei mit DPF geöffnet. Diese
    Funktion ist speziell für bereits vollständig berechnete Modelle gedacht,
    deren Excel-Datei z. B. wegen eines früheren Exportfehlers fehlt.
    """
    from .result_paths import analysis_root, mode_name, train_name
    from .results_aggregator import case_metadata, find_summary

    root = analysis_root(output_directory)
    model_root = root / train
    output_file = model_root / f"{train}_Geschwindigkeitsauswertung.xlsx"
    if only_if_missing and output_file.is_file():
        return output_file
    from .result_series import sources_for_root
    rows: list[dict] = []
    for rst in sorted(sources_for_root(root, require_rst=True)):
        # Verteilte MAPDL-Teildateien wie *_0.rst / *_1.rst nie als Lastfall lesen.
        if re.search(r"_\d+\.rst$", rst.name, flags=re.IGNORECASE):
            continue
        try:
            meta = case_metadata(rst.parent, rst)
            if train_name(str(meta.get("train", ""))) != train_name(train):
                continue
            if str(meta.get("track", track)).lower() != str(track).lower():
                continue
            if str(meta.get("analysis_type", "transient")).lower() != "transient":
                continue
            summary, _source = find_summary(rst)
            if not summary:
                continue

            peaks = summary.get("displacement_peaks")
            peaks = peaks if isinstance(peaks, dict) else {}
            z_peak = peaks.get("Z") if isinstance(peaks.get("Z"), dict) else {}
            total_peak = peaks.get("TOTAL") if isinstance(peaks.get("TOTAL"), dict) else {}

            z_value = z_peak.get("maximum_mm")
            total_value = total_peak.get("maximum_mm")
            fallback = summary.get("maximum_displacement_mm")
            summary_mode = str(summary.get("displacement_mode", "")).upper()
            if z_value is None and summary_mode == "Z":
                z_value = fallback
            if total_value is None and summary_mode == "TOTAL":
                total_value = fallback
            if z_value is None:
                continue
            if total_value is None:
                total_value = z_value

            acceleration = summary.get("maximum_acceleration_m_s2")
            if acceleration is None:
                continue

            rows.append({
                "speed_kmh": float(meta["speed_kmh"]),
                "mode": str(meta.get("calculation_mode", "")),
                "search_step_name": str(
                    meta.get("search_step")
                    or meta.get("calculation_mode_name")
                    or "Berechnung"
                ),
                "displacement_z_mm": abs(float(z_value)),
                "displacement_total_mm": abs(float(total_value)),
                "acceleration_m_s2": abs(float(acceleration)),
                "acceleration_source": summary.get("acceleration_source", "Quelle unbekannt"),
                "rst_file": str(rst.resolve()),
            })
        except (KeyError, TypeError, ValueError, OSError):
            continue

    if not rows:
        return None

    fine_speeds = sorted({
        float(row["speed_kmh"])
        for row in rows
        if mode_name(str(row.get("mode", ""))) == "Fein"
    })
    # Nur abgeschlossene/nahezu abgeschlossene Modelle automatisch nacherzeugen.
    # Ohne wenigstens einen Feinlastfall könnte sonst ein Zwischenstand wie ein
    # endgültiger Bericht aussehen.
    if not fine_speeds:
        return None

    model_root.mkdir(parents=True, exist_ok=True)
    return export_hslm_speed_report(
        train=train,
        rows=rows,
        output_file=output_file,
        track=track,
        fine_speeds=fine_speeds,
    )

def _export_hslm_speed_report_openpyxl(
    *,
    train: str,
    report_rows: list[dict],
    raw_rows: list[dict],
    output_file: Path,
    track: str | None,
    fine_speeds: list[float] | tuple[float, ...] | None,
) -> Path:
    import tempfile
    from openpyxl import Workbook
    from openpyxl.chart import ScatterChart, Reference, Series
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    data_sheet = workbook.active
    data_sheet.title = "Geschwindigkeiten"

    dark_fill = PatternFill("solid", fgColor="1F1F1F")
    fine_fill = PatternFill("solid", fgColor="E7E7E7")
    light_fill = PatternFill("solid", fgColor="F2F2F2")
    thin = Side(style="thin", color="D0D0D0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    data_sheet.merge_cells("A1:F1")
    data_sheet["A1"] = f"{train} – Geschwindigkeitsauswertung"
    data_sheet["A1"].font = Font(size=16, bold=True, color="FFFFFF")
    data_sheet["A1"].fill = dark_fill
    data_sheet["A1"].alignment = Alignment(horizontal="center")
    data_sheet.row_dimensions[1].height = 26

    data_sheet["A2"] = "Gleis"
    data_sheet["B2"] = track or ""
    data_sheet["D2"] = "Auswahlregel"
    data_sheet["E2"] = "präziseste/letzte Berechnung je Geschwindigkeit"

    headers = [
        "Geschwindigkeit [km/h]",
        "Quelle / Suchschritt",
        "max. |Uz| [mm]",
        "max. Gesamtverschiebung [mm]",
        "max. |Az| [m/s²]",
        "RST-Datei",
        "Beschleunigungsquelle",
    ]
    for col, header in enumerate(headers, start=1):
        cell = data_sheet.cell(4, col, header)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = dark_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for row_index, row in enumerate(report_rows, start=5):
        values = [
            float(row["speed_kmh"]),
            str(row.get("search_step_name") or _hslm_mode_label(row.get("mode", ""))),
            float(row.get("displacement_z_mm", row.get("displacement_mm", 0.0))),
            float(row.get("displacement_total_mm", row.get("displacement_mm", 0.0))),
            float(row.get("acceleration_m_s2", 0.0)),
            str(row.get("rst_file", "")),
            str(row.get("acceleration_source", "Quelle unbekannt")),
        ]
        for col, value in enumerate(values, start=1):
            cell = data_sheet.cell(row_index, col, value)
            cell.border = border
            if col in (1, 3, 4, 5):
                cell.number_format = "0.000"
            if str(row.get("mode", "")).lower() in ("fine", "fein"):
                cell.fill = fine_fill

    data_sheet.freeze_panes = "A5"
    data_sheet.auto_filter.ref = f"A4:G{4 + len(report_rows)}"
    widths = [22, 20, 18, 30, 18, 72, 42]
    for index, width in enumerate(widths, start=1):
        data_sheet.column_dimensions[get_column_letter(index)].width = width

    # Zusammenfassung
    summary_sheet = workbook.create_sheet("Zusammenfassung")
    summary_sheet.merge_cells("A1:D1")
    summary_sheet["A1"] = f"{train} – Zusammenfassung"
    summary_sheet["A1"].font = Font(size=16, bold=True, color="FFFFFF")
    summary_sheet["A1"].fill = dark_fill
    summary_sheet["A1"].alignment = Alignment(horizontal="center")

    uz_peak = max(report_rows, key=lambda r: abs(float(r.get("displacement_z_mm", r.get("displacement_mm", 0.0)))))
    az_peak = max(report_rows, key=lambda r: abs(float(r.get("acceleration_m_s2", 0.0))))
    summary_rows = [
        ("Zugmodell", train, "", ""),
        ("Gleis", track or "", "", ""),
        ("Ausgewertete Geschwindigkeiten", len(report_rows), "", ""),
        ("Uz-Peak", abs(float(uz_peak.get("displacement_z_mm", uz_peak.get("displacement_mm", 0.0)))), "mm", float(uz_peak["speed_kmh"])),
        ("Az-Peak", abs(float(az_peak.get("acceleration_m_s2", 0.0))), "m/s²", float(az_peak["speed_kmh"])),
        ("Endauswertung", ", ".join(f"{float(v):g}" for v in (fine_speeds or [])), "km/h", ""),
    ]
    summary_sheet.append([None, None, None, None])
    summary_sheet.append(["Kenngröße", "Wert", "Einheit", "Geschwindigkeit [km/h]"])
    for cell in summary_sheet[3]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = dark_fill
        cell.border = border
    for row in summary_rows:
        summary_sheet.append(list(row))
    for row in summary_sheet.iter_rows(min_row=4, max_row=3 + len(summary_rows), min_col=1, max_col=4):
        for cell in row:
            cell.border = border
    summary_sheet.column_dimensions["A"].width = 30
    summary_sheet.column_dimensions["B"].width = 24
    summary_sheet.column_dimensions["C"].width = 16
    summary_sheet.column_dimensions["D"].width = 26

    # Diagramme
    # Die Achsen werden bewusst auf den tatsächlich berechneten Bereich
    # zugeschnitten. Dadurch nutzt der Gesamtplot die verfügbare Fläche besser,
    # ohne die numerische Geschwindigkeitsachse zu verfälschen.
    def _nice_axis(values: list[float], *, prefer_zero: bool = False) -> tuple[float, float, float]:
        finite = [float(v) for v in values if math.isfinite(float(v))]
        if not finite:
            return 0.0, 1.0, 0.2
        lo = min(finite)
        hi = max(finite)
        if math.isclose(lo, hi, rel_tol=1e-12, abs_tol=1e-12):
            pad = max(1.0, abs(hi) * 0.10)
            lo -= pad
            hi += pad
        else:
            span = hi - lo
            pad = span * 0.08
            lo -= pad
            hi += pad
        if prefer_zero and min(finite) >= 0.0 and min(finite) <= 0.15 * max(1e-12, max(finite)):
            lo = 0.0
        raw_step = max((hi - lo) / 5.0, 1e-12)
        magnitude = 10.0 ** math.floor(math.log10(raw_step))
        normalized = raw_step / magnitude
        if normalized <= 1.0:
            factor = 1.0
        elif normalized <= 2.0:
            factor = 2.0
        elif normalized <= 5.0:
            factor = 5.0
        else:
            factor = 10.0
        step = factor * magnitude
        axis_min = math.floor(lo / step) * step
        axis_max = math.ceil(hi / step) * step
        if min(finite) >= 0.0 and axis_min < 0.0:
            axis_min = 0.0
        if axis_max <= axis_min:
            axis_max = axis_min + step
        return float(axis_min), float(axis_max), float(step)

    speeds = [float(r["speed_kmh"]) for r in report_rows]
    uz_values = [abs(float(r.get("displacement_z_mm", r.get("displacement_mm", 0.0)))) for r in report_rows]
    az_values = [abs(float(r.get("acceleration_m_s2", 0.0))) for r in report_rows]
    speed_min = math.floor((min(speeds) - 2.0) / 5.0) * 5.0
    speed_max = math.ceil((max(speeds) + 2.0) / 5.0) * 5.0
    speed_major = 20.0 if speed_max - speed_min >= 120.0 else 10.0
    uz_ymin, uz_ymax, uz_major = _nice_axis(uz_values, prefer_zero=False)
    az_ymin, az_ymax, az_major = _nice_axis(az_values, prefer_zero=True)

    chart_sheet = workbook.create_sheet("Diagramme")
    chart_sheet["A1"] = f"{train} – Geschwindigkeitsdiagramme"
    chart_sheet["A1"].font = Font(size=16, bold=True)
    first_data_row = 5
    last_data_row = 4 + len(report_rows)
    x_values = Reference(data_sheet, min_col=1, min_row=first_data_row, max_row=last_data_row)

    main_blue = "1F77B4"
    peak_red = "FF0000"

    def _style_blue_circle_series(chart_series, *, marker_size: int = 5) -> None:
        """Einheitliche wissenschaftliche Darstellung: blaue Kreis-Marker."""
        chart_series.marker.symbol = "circle"
        chart_series.marker.size = marker_size
        try:
            chart_series.marker.graphicalProperties.solidFill = main_blue
            chart_series.marker.graphicalProperties.line.solidFill = main_blue
            chart_series.graphicalProperties.line.solidFill = main_blue
        except Exception:
            # Ältere openpyxl-Versionen unterstützen nicht jede Marker-Eigenschaft.
            pass

    def _add_red_peak_series(chart, *, value_col: int, peak_row: dict, title: str) -> None:
        peak_speed = float(peak_row["speed_kmh"])
        peak_pos = next(
            i for i, row in enumerate(report_rows)
            if math.isclose(float(row["speed_kmh"]), peak_speed, abs_tol=1e-9)
        )
        excel_row = first_data_row + peak_pos
        peak_x = Reference(data_sheet, min_col=1, min_row=excel_row, max_row=excel_row)
        peak_y = Reference(data_sheet, min_col=value_col, min_row=excel_row, max_row=excel_row)
        peak_series = Series(peak_y, peak_x, title=title)
        peak_series.marker.symbol = "circle"
        peak_series.marker.size = 9
        try:
            peak_series.marker.graphicalProperties.solidFill = peak_red
            peak_series.marker.graphicalProperties.line.solidFill = peak_red
            peak_series.graphicalProperties.line.noFill = True
        except Exception:
            pass
        chart.series.append(peak_series)
        chart.legend = None

    displacement_chart = ScatterChart()
    displacement_chart.title = f"{train}: Geschwindigkeit – vertikale Verschiebung Uz"
    displacement_chart.style = 13
    displacement_chart.x_axis.title = "Geschwindigkeit [km/h]"
    displacement_chart.y_axis.title = "max. |Uz| [mm]"
    displacement_chart.height = 9
    displacement_chart.width = 17
    y_values = Reference(data_sheet, min_col=3, min_row=first_data_row, max_row=last_data_row)
    series = Series(y_values, x_values, title="Uz")
    # Alle regulären Punkte als gut erkennbare blaue Kreise.
    _style_blue_circle_series(series, marker_size=5)
    displacement_chart.series.append(series)
    _add_red_peak_series(
        displacement_chart, value_col=3, peak_row=uz_peak, title="Uz-Peak"
    )
    displacement_chart.x_axis.scaling.min = speed_min
    displacement_chart.x_axis.scaling.max = speed_max
    displacement_chart.x_axis.majorUnit = speed_major
    displacement_chart.y_axis.scaling.min = uz_ymin
    displacement_chart.y_axis.scaling.max = uz_ymax
    displacement_chart.y_axis.majorUnit = uz_major
    chart_sheet.add_chart(displacement_chart, "A3")

    acceleration_chart = ScatterChart()
    acceleration_chart.title = f"{train}: Geschwindigkeit – vertikale Beschleunigung Az"
    acceleration_chart.style = 13
    acceleration_chart.x_axis.title = "Geschwindigkeit [km/h]"
    acceleration_chart.y_axis.title = "max. |Az| [m/s²]"
    acceleration_chart.height = 9
    acceleration_chart.width = 17
    ay_values = Reference(data_sheet, min_col=5, min_row=first_data_row, max_row=last_data_row)
    series2 = Series(ay_values, x_values, title="Az")
    _style_blue_circle_series(series2, marker_size=5)
    acceleration_chart.series.append(series2)
    _add_red_peak_series(
        acceleration_chart, value_col=5, peak_row=az_peak, title="Az-Peak"
    )
    acceleration_chart.x_axis.scaling.min = speed_min
    acceleration_chart.x_axis.scaling.max = speed_max
    acceleration_chart.x_axis.majorUnit = speed_major
    acceleration_chart.y_axis.scaling.min = az_ymin
    acceleration_chart.y_axis.scaling.max = az_ymax
    acceleration_chart.y_axis.majorUnit = az_major
    chart_sheet.add_chart(acceleration_chart, "A22")

    # Detaildiagramme um die tatsächlich ermittelten Peaks. Dadurch bleiben
    # adaptive 1-km/h-Punkte (z. B. 168/169 km/h) klar unterscheidbar, ohne die
    # numerische Geschwindigkeitsachse des Gesamtplots künstlich zu verzerren.
    def add_peak_detail_chart(*, title: str, value_col: int, peak_speed: float,
                              y_title: str, anchor: str) -> None:
        window = 6.0
        local_rows = [
            r for r in report_rows
            if abs(float(r["speed_kmh"]) - float(peak_speed)) <= window
        ]
        if len(local_rows) < 2:
            return
        local_min = min(float(r["speed_kmh"]) for r in local_rows)
        local_max = max(float(r["speed_kmh"]) for r in local_rows)
        # report_rows sind nach Geschwindigkeit sortiert; der lokale Bereich ist
        # deshalb ein zusammenhängender Zellbereich in der Haupttabelle.
        start_pos = next(i for i, r in enumerate(report_rows) if float(r["speed_kmh"]) == local_min)
        end_pos = next(i for i, r in enumerate(report_rows) if float(r["speed_kmh"]) == local_max)
        start_row = first_data_row + start_pos
        end_row = first_data_row + end_pos

        detail = ScatterChart()
        detail.title = title
        detail.style = 13
        detail.x_axis.title = "Geschwindigkeit [km/h]"
        detail.y_axis.title = y_title
        detail.height = 9
        detail.width = 17
        detail.x_axis.scaling.min = local_min
        detail.x_axis.scaling.max = local_max
        detail.x_axis.majorUnit = 1
        local_values = [
            abs(float(r.get(
                "displacement_z_mm" if value_col == 3 else "acceleration_m_s2",
                r.get("displacement_mm", 0.0) if value_col == 3 else 0.0,
            )))
            for r in local_rows
        ]
        local_ymin, local_ymax, local_major = _nice_axis(
            local_values,
            prefer_zero=(value_col == 5),
        )
        detail.y_axis.scaling.min = local_ymin
        detail.y_axis.scaling.max = local_ymax
        detail.y_axis.majorUnit = local_major
        detail_x = Reference(data_sheet, min_col=1, min_row=start_row, max_row=end_row)
        detail_y = Reference(data_sheet, min_col=value_col, min_row=start_row, max_row=end_row)
        detail_series = Series(detail_y, detail_x, title=y_title)
        _style_blue_circle_series(detail_series, marker_size=6)
        detail.series.append(detail_series)
        _add_red_peak_series(
            detail,
            value_col=value_col,
            peak_row=uz_peak if value_col == 3 else az_peak,
            title="Uz-Peak" if value_col == 3 else "Az-Peak",
        )
        chart_sheet.add_chart(detail, anchor)

    add_peak_detail_chart(
        title=f"{train}: Detailbereich Uz-Peak",
        value_col=3,
        peak_speed=float(uz_peak["speed_kmh"]),
        y_title="max. |Uz| [mm]",
        anchor="J3",
    )
    add_peak_detail_chart(
        title=f"{train}: Detailbereich Az-Peak",
        value_col=5,
        peak_speed=float(az_peak["speed_kmh"]),
        y_title="max. |Az| [m/s²]",
        anchor="J22",
    )

    # Alle tatsächlich berechneten Fälle, inklusive doppelter Geschwindigkeit
    # aus verschiedenen Genauigkeitsstufen.
    raw_sheet = workbook.create_sheet("Alle Berechnungen")
    raw_headers = [
        "Geschwindigkeit [km/h]",
        "Stufe",
        "max. |Uz| [mm]",
        "max. Gesamtverschiebung [mm]",
        "max. |Az| [m/s²]",
        "RST-Datei",
        "Beschleunigungsquelle",
    ]
    raw_sheet.append(raw_headers)
    for cell in raw_sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = dark_fill
        cell.border = border
    for row in raw_rows:
        raw_sheet.append([
            float(row.get("speed_kmh", 0.0)),
            _hslm_mode_label(row.get("mode", "")),
            float(row.get("displacement_z_mm", row.get("displacement_mm", 0.0))),
            float(row.get("displacement_total_mm", row.get("displacement_mm", 0.0))),
            float(row.get("acceleration_m_s2", 0.0)),
            str(row.get("rst_file", "")),
            str(row.get("acceleration_source", "Quelle unbekannt")),
        ])
    raw_sheet.freeze_panes = "A2"
    raw_sheet.auto_filter.ref = raw_sheet.dimensions
    for index, width in enumerate(widths, start=1):
        raw_sheet.column_dimensions[get_column_letter(index)].width = width
    for row in raw_sheet.iter_rows(min_row=2, max_row=raw_sheet.max_row, min_col=1, max_col=5):
        for cell in row:
            if isinstance(cell.value, (int, float)):
                cell.number_format = "0.000"

    # Hinweise
    notes = workbook.create_sheet("Hinweise")
    notes["A1"] = "Hinweise zur Auswertung"
    notes["A1"].font = Font(size=14, bold=True)
    notes.column_dimensions["A"].width = 110
    for idx, text in enumerate([
        "Die Geschwindigkeitsdiagramme verwenden max. |Uz| und max. |Az|.",
        "Je Geschwindigkeit wird für die Hauptauswertung die präziseste vorhandene Stufe verwendet: Fein > Standard > Schnellscan.",
        "Die Kurven verbinden ausschließlich tatsächlich berechnete Geschwindigkeiten; es wird kein zusätzlicher Peak interpoliert.",
        "Gesamtverschiebung bleibt als zusätzliche Kontrollgröße in der Tabelle erhalten.",
        "Gesamt- und Detaildiagramme verwenden automatisch angepasste Achsgrenzen; Detaildiagramme zeigen ±6 km/h um den Uz- bzw. Az-Peak mit 1-km/h-Raster.",
    ], start=3):
        notes.cell(idx, 1, text)
        notes.cell(idx, 1).alignment = Alignment(wrap_text=True)

    with tempfile.NamedTemporaryFile(suffix=".xlsx", dir=output_file.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        workbook.save(temporary)
        temporary.replace(output_file)
    finally:
        temporary.unlink(missing_ok=True)
    return output_file


def _export_hslm_speed_report_excel_com(
    *,
    train: str,
    report_rows: list[dict],
    raw_rows: list[dict],
    output_file: Path,
    track: str | None,
    fine_speeds: list[float] | tuple[float, ...] | None,
) -> Path:
    """Windows-Export über die lokal installierte Excel-Anwendung.

    Dieser Pfad benötigt kein OpenPyXL. Die Achsenwerte werden vor der
    COM-Zuweisung explizit in ``double`` umgewandelt; dadurch tritt der frühere
    ``InvalidCastException`` bei MaximumScale/MajorUnit nicht mehr auf.
    """
    import tempfile

    def _payload_row(row: dict) -> dict:
        return {
            "speed": float(row["speed_kmh"]),
            "mode": _hslm_mode_label(row.get("mode", "")),
            "uz": float(row.get("displacement_z_mm", row.get("displacement_mm", 0.0))),
            "utotal": float(row.get("displacement_total_mm", row.get("displacement_mm", 0.0))),
            "az": float(row.get("acceleration_m_s2", 0.0)),
            "rst": str(row.get("rst_file", "")),
            "azsource": str(row.get("acceleration_source", "Quelle unbekannt")),
        }

    payload = {
        "train": train,
        "track": track or "",
        "fine_speeds": [float(v) for v in (fine_speeds or [])],
        "rows": [_payload_row(r) for r in report_rows],
        "raw_rows": [_payload_row(r) for r in raw_rows],
    }
    with tempfile.TemporaryDirectory(prefix="bridgetool_excel_") as tmp:
        tmpdir = Path(tmp)
        json_file = tmpdir / "report.json"
        ps_file = tmpdir / "report.ps1"
        json_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        script = r'''param([string]$JsonPath,[string]$OutputPath)
$ErrorActionPreference = "Stop"
$data = Get-Content -Raw -Encoding UTF8 $JsonPath | ConvertFrom-Json
$excel = $null; $wb = $null

function SetHeader($range){
  $range.Font.Bold=$true
  $range.Font.Color=16777215
  $range.Interior.Color=2039583
  $range.HorizontalAlignment=-4108
}

function NiceAxis([object[]]$values,[bool]$preferZero=$false){
  $numbers=@()
  foreach($value in @($values)){
    if($null -ne $value){ $numbers += [double]$value }
  }
  if($numbers.Count -eq 0){
    return [pscustomobject]@{ Min=[double]0.0; Max=[double]1.0; Major=[double]0.2 }
  }
  [double]$vmin=[double](($numbers | Measure-Object -Minimum).Minimum)
  [double]$vmax=[double](($numbers | Measure-Object -Maximum).Maximum)
  if([math]::Abs($vmax-$vmin) -lt 1e-12){
    [double]$pad=[math]::Max(1.0,[math]::Abs($vmax)*0.10)
    [double]$lo=$vmin-$pad; [double]$hi=$vmax+$pad
  } else {
    [double]$span=$vmax-$vmin; [double]$pad=$span*0.08
    [double]$lo=$vmin-$pad; [double]$hi=$vmax+$pad
  }
  if($preferZero -and $vmin -ge 0.0 -and $vmin -le 0.15*[math]::Max(1e-12,$vmax)){ [double]$lo=0.0 }
  [double]$raw=[math]::Max(($hi-$lo)/5.0,1e-12)
  [double]$mag=[math]::Pow(10,[math]::Floor([math]::Log10($raw)))
  [double]$norm=$raw/$mag
  if($norm -le 1.0){[double]$fac=1.0}elseif($norm -le 2.0){[double]$fac=2.0}elseif($norm -le 5.0){[double]$fac=5.0}else{[double]$fac=10.0}
  [double]$step=$fac*$mag
  [double]$amin=[math]::Floor($lo/$step)*$step
  [double]$amax=[math]::Ceiling($hi/$step)*$step
  if($vmin -ge 0.0 -and $amin -lt 0.0){[double]$amin=0.0}
  if($amax -le $amin){[double]$amax=$amin+$step}
  return [pscustomobject]@{ Min=[double]$amin; Max=[double]$amax; Major=[double]$step }
}

function SetScale($axis,[double]$minimum,[double]$maximum,[double]$major){
  $axis.MinimumScale=[double]$minimum
  $axis.MaximumScale=[double]$maximum
  $axis.MajorUnit=[double]$major
}

function StyleBlueCircles($series,[int]$size=5){
  # Excel XlMarkerStyleCircle = 8; ColorIndex 5 = blau.
  $series.MarkerStyle=8
  $series.MarkerSize=$size
  $series.MarkerForegroundColorIndex=5
  $series.MarkerBackgroundColorIndex=5
}

function AddRedPeak($chart,$xCell,$yCell,[string]$name){
  # Eigene Ein-Punkt-Serie, damit der Peak eindeutig rot hervorgehoben wird.
  $peak=$chart.SeriesCollection().NewSeries()
  $peak.Name=$name
  $peak.XValues=$xCell
  $peak.Values=$yCell
  $peak.MarkerStyle=8
  $peak.MarkerSize=9
  $peak.MarkerForegroundColorIndex=3
  $peak.MarkerBackgroundColorIndex=3
  try { $peak.Format.Line.Visible=0 } catch {}
  $chart.HasLegend=$false
}

try {
  $excel = New-Object -ComObject Excel.Application
  $excel.Visible = $false
  $excel.DisplayAlerts = $false
  $wb = $excel.Workbooks.Add()

  # ------------------------------------------------------------------
  # 1) Haupttabelle
  # ------------------------------------------------------------------
  $ws = $wb.Worksheets.Item(1); $ws.Name = "Geschwindigkeiten"
  $ws.Range("A1:F1").Merge()
  $ws.Range("A1").Value2 = "$($data.train) – Geschwindigkeitsauswertung"
  $ws.Range("A1").Font.Bold = $true; $ws.Range("A1").Font.Size = 16
  $ws.Range("A1").Font.Color=16777215; $ws.Range("A1").Interior.Color=2039583
  $ws.Cells.Item(2,1).Value2="Gleis"; $ws.Cells.Item(2,2).Value2=[string]$data.track
  $ws.Cells.Item(2,4).Value2="Auswahlregel"; $ws.Cells.Item(2,5).Value2="Fein > Standard > Schnellscan"
  $headers = @("Geschwindigkeit [km/h]","Berechnungsstufe","max. |Uz| [mm]","max. Gesamtverschiebung [mm]","max. |Az| [m/s²]","RST-Datei","Beschleunigungsquelle")
  for($c=0;$c -lt $headers.Count;$c++){ $ws.Cells.Item(4,$c+1).Value2=$headers[$c] }
  SetHeader ($ws.Range("A4:G4"))
  $r=5
  foreach($item in @($data.rows)){
    $ws.Cells.Item($r,1).Value2=[double]$item.speed
    $ws.Cells.Item($r,2).Value2=[string]$item.mode
    $ws.Cells.Item($r,3).Value2=[double]$item.uz
    $ws.Cells.Item($r,4).Value2=[double]$item.utotal
    $ws.Cells.Item($r,5).Value2=[double]$item.az
    $ws.Cells.Item($r,6).Value2=[string]$item.rst
    $ws.Cells.Item($r,7).Value2=[string]$item.azsource
    if(([string]$item.mode) -eq "Fein"){ $ws.Range("A$r:F$r").Interior.Color=15132390 }
    $r++
  }
  $last=$r-1
  $ws.Columns.Item(1).ColumnWidth=22; $ws.Columns.Item(2).ColumnWidth=20
  $ws.Columns.Item(3).ColumnWidth=18; $ws.Columns.Item(4).ColumnWidth=30
  $ws.Columns.Item(5).ColumnWidth=18; $ws.Columns.Item(6).ColumnWidth=70
  $ws.Range("A4:G$last").AutoFilter() | Out-Null
  $ws.Activate() | Out-Null
  $excel.ActiveWindow.SplitRow=4; $excel.ActiveWindow.FreezePanes=$true

  # ------------------------------------------------------------------
  # 2) Zusammenfassung
  # ------------------------------------------------------------------
  $sum = $wb.Worksheets.Add(); $sum.Name="Zusammenfassung"
  $sum.Range("A1:D1").Merge(); $sum.Range("A1").Value2="$($data.train) – Zusammenfassung"
  $sum.Range("A1").Font.Bold=$true; $sum.Range("A1").Font.Size=16
  $sum.Range("A1").Font.Color=16777215; $sum.Range("A1").Interior.Color=2039583
  $sumHeaders=@("Kenngröße","Wert","Einheit","Geschwindigkeit [km/h]")
  for($c=0;$c -lt $sumHeaders.Count;$c++){ $sum.Cells.Item(3,$c+1).Value2=$sumHeaders[$c] }
  SetHeader ($sum.Range("A3:D3"))
  $uzPeak = @($data.rows) | Sort-Object {[math]::Abs([double]$_.uz)} -Descending | Select-Object -First 1
  $azPeak = @($data.rows) | Sort-Object {[math]::Abs([double]$_.az)} -Descending | Select-Object -First 1
  $sum.Cells.Item(4,1).Value2="Zugmodell"; $sum.Cells.Item(4,2).Value2=[string]$data.train
  $sum.Cells.Item(5,1).Value2="Gleis"; $sum.Cells.Item(5,2).Value2=[string]$data.track
  $sum.Cells.Item(6,1).Value2="Ausgewertete Geschwindigkeiten"; $sum.Cells.Item(6,2).Value2=[double](@($data.rows).Count)
  $sum.Cells.Item(7,1).Value2="Uz-Peak"; $sum.Cells.Item(7,2).Value2=[double][math]::Abs([double]$uzPeak.uz); $sum.Cells.Item(7,3).Value2="mm"; $sum.Cells.Item(7,4).Value2=[double]$uzPeak.speed
  $sum.Cells.Item(8,1).Value2="Az-Peak"; $sum.Cells.Item(8,2).Value2=[double][math]::Abs([double]$azPeak.az); $sum.Cells.Item(8,3).Value2="m/s²"; $sum.Cells.Item(8,4).Value2=[double]$azPeak.speed
  $sum.Cells.Item(9,1).Value2="Fein-Geschwindigkeiten"; $sum.Cells.Item(9,2).Value2=([string]::Join(", ", @($data.fine_speeds | ForEach-Object { ([double]$_).ToString("0.###") }))); $sum.Cells.Item(9,3).Value2="km/h"
  $sum.Columns.Item(1).ColumnWidth=30; $sum.Columns.Item(2).ColumnWidth=24; $sum.Columns.Item(3).ColumnWidth=16; $sum.Columns.Item(4).ColumnWidth=26

  # ------------------------------------------------------------------
  # 3) Diagramme
  # ------------------------------------------------------------------
  [double[]]$speeds=@($data.rows | ForEach-Object {[double]$_.speed})
  [double[]]$uzVals=@($data.rows | ForEach-Object {[math]::Abs([double]$_.uz)})
  [double[]]$azVals=@($data.rows | ForEach-Object {[math]::Abs([double]$_.az)})
  [double]$speedMinRaw=[double](($speeds|Measure-Object -Minimum).Minimum)
  [double]$speedMaxRaw=[double](($speeds|Measure-Object -Maximum).Maximum)
  [double]$xmin=[math]::Floor(($speedMinRaw-2.0)/5.0)*5.0
  [double]$xmax=[math]::Ceiling(($speedMaxRaw+2.0)/5.0)*5.0
  [double]$xmajor=20.0; if(($xmax-$xmin) -lt 120.0){[double]$xmajor=10.0}
  $uzAxis=NiceAxis -values $uzVals -preferZero $false
  $azAxis=NiceAxis -values $azVals -preferZero $true

  $charts = $wb.Worksheets.Add(); $charts.Name="Diagramme"
  $obj1=$charts.ChartObjects().Add(20,40,720,330); $ch1=$obj1.Chart; $ch1.ChartType=74
  $s1=$ch1.SeriesCollection().NewSeries(); $s1.Name="Uz"; $s1.XValues=$ws.Range("A5:A$last"); $s1.Values=$ws.Range("C5:C$last")
  StyleBlueCircles -series $s1 -size 5
  AddRedPeak -chart $ch1 -xCell ($sum.Range("D7")) -yCell ($sum.Range("B7")) -name "Uz-Peak"
  $ch1.HasTitle=$true; $ch1.ChartTitle.Text="$($data.train): Geschwindigkeit – Uz"
  $ch1.Axes(1).HasTitle=$true; $ch1.Axes(1).AxisTitle.Text="Geschwindigkeit [km/h]"
  $ch1.Axes(2).HasTitle=$true; $ch1.Axes(2).AxisTitle.Text="max. |Uz| [mm]"
  SetScale -axis ($ch1.Axes(1)) -minimum ([double]$xmin) -maximum ([double]$xmax) -major ([double]$xmajor)
  SetScale -axis ($ch1.Axes(2)) -minimum ([double]$uzAxis.Min) -maximum ([double]$uzAxis.Max) -major ([double]$uzAxis.Major)

  $obj2=$charts.ChartObjects().Add(20,400,720,330); $ch2=$obj2.Chart; $ch2.ChartType=74
  $s2=$ch2.SeriesCollection().NewSeries(); $s2.Name="Az"; $s2.XValues=$ws.Range("A5:A$last"); $s2.Values=$ws.Range("E5:E$last")
  StyleBlueCircles -series $s2 -size 5
  AddRedPeak -chart $ch2 -xCell ($sum.Range("D8")) -yCell ($sum.Range("B8")) -name "Az-Peak"
  $ch2.HasTitle=$true; $ch2.ChartTitle.Text="$($data.train): Geschwindigkeit – Az"
  $ch2.Axes(1).HasTitle=$true; $ch2.Axes(1).AxisTitle.Text="Geschwindigkeit [km/h]"
  $ch2.Axes(2).HasTitle=$true; $ch2.Axes(2).AxisTitle.Text="max. |Az| [m/s²]"
  SetScale -axis ($ch2.Axes(1)) -minimum ([double]$xmin) -maximum ([double]$xmax) -major ([double]$xmajor)
  SetScale -axis ($ch2.Axes(2)) -minimum ([double]$azAxis.Min) -maximum ([double]$azAxis.Max) -major ([double]$azAxis.Major)

  # Detailbereiche ±6 km/h; 1-km/h-Punkte bleiben echte numerische Abstände.
  [double]$uzPeakSpeed=[double]$uzPeak.speed
  [double]$uzXMin=$uzPeakSpeed-6.0; [double]$uzXMax=$uzPeakSpeed+6.0
  $uzLocal=@($data.rows | Where-Object {[math]::Abs(([double]$_.speed)-$uzPeakSpeed) -le 6.0} | ForEach-Object {[math]::Abs([double]$_.uz)})
  $uzLocalAxis=NiceAxis -values $uzLocal -preferZero $false
  $obj3=$charts.ChartObjects().Add(770,40,720,330); $ch3=$obj3.Chart; $ch3.ChartType=74
  $s3=$ch3.SeriesCollection().NewSeries(); $s3.Name="Uz Detail"; $s3.XValues=$ws.Range("A5:A$last"); $s3.Values=$ws.Range("C5:C$last")
  StyleBlueCircles -series $s3 -size 6
  AddRedPeak -chart $ch3 -xCell ($sum.Range("D7")) -yCell ($sum.Range("B7")) -name "Uz-Peak"
  $ch3.HasTitle=$true; $ch3.ChartTitle.Text="$($data.train): Detailbereich Uz-Peak"
  $ch3.Axes(1).HasTitle=$true; $ch3.Axes(1).AxisTitle.Text="Geschwindigkeit [km/h]"
  $ch3.Axes(2).HasTitle=$true; $ch3.Axes(2).AxisTitle.Text="max. |Uz| [mm]"
  SetScale -axis ($ch3.Axes(1)) -minimum ([double]$uzXMin) -maximum ([double]$uzXMax) -major ([double]1.0)
  SetScale -axis ($ch3.Axes(2)) -minimum ([double]$uzLocalAxis.Min) -maximum ([double]$uzLocalAxis.Max) -major ([double]$uzLocalAxis.Major)

  [double]$azPeakSpeed=[double]$azPeak.speed
  [double]$azXMin=$azPeakSpeed-6.0; [double]$azXMax=$azPeakSpeed+6.0
  $azLocal=@($data.rows | Where-Object {[math]::Abs(([double]$_.speed)-$azPeakSpeed) -le 6.0} | ForEach-Object {[math]::Abs([double]$_.az)})
  $azLocalAxis=NiceAxis -values $azLocal -preferZero $true
  $obj4=$charts.ChartObjects().Add(770,400,720,330); $ch4=$obj4.Chart; $ch4.ChartType=74
  $s4=$ch4.SeriesCollection().NewSeries(); $s4.Name="Az Detail"; $s4.XValues=$ws.Range("A5:A$last"); $s4.Values=$ws.Range("E5:E$last")
  StyleBlueCircles -series $s4 -size 6
  AddRedPeak -chart $ch4 -xCell ($sum.Range("D8")) -yCell ($sum.Range("B8")) -name "Az-Peak"
  $ch4.HasTitle=$true; $ch4.ChartTitle.Text="$($data.train): Detailbereich Az-Peak"
  $ch4.Axes(1).HasTitle=$true; $ch4.Axes(1).AxisTitle.Text="Geschwindigkeit [km/h]"
  $ch4.Axes(2).HasTitle=$true; $ch4.Axes(2).AxisTitle.Text="max. |Az| [m/s²]"
  SetScale -axis ($ch4.Axes(1)) -minimum ([double]$azXMin) -maximum ([double]$azXMax) -major ([double]1.0)
  SetScale -axis ($ch4.Axes(2)) -minimum ([double]$azLocalAxis.Min) -maximum ([double]$azLocalAxis.Max) -major ([double]$azLocalAxis.Major)

  # ------------------------------------------------------------------
  # 4) Alle tatsächlich berechneten Fälle
  # ------------------------------------------------------------------
  $raw=$wb.Worksheets.Add(); $raw.Name="Alle Berechnungen"
  for($c=0;$c -lt $headers.Count;$c++){ $raw.Cells.Item(1,$c+1).Value2=$headers[$c] }
  SetHeader ($raw.Range("A1:G1"))
  $rr=2
  foreach($item in @($data.raw_rows)){
    $raw.Cells.Item($rr,1).Value2=[double]$item.speed
    $raw.Cells.Item($rr,2).Value2=[string]$item.mode
    $raw.Cells.Item($rr,3).Value2=[double]$item.uz
    $raw.Cells.Item($rr,4).Value2=[double]$item.utotal
    $raw.Cells.Item($rr,5).Value2=[double]$item.az
    $raw.Cells.Item($rr,6).Value2=[string]$item.rst
    $raw.Cells.Item($rr,7).Value2=[string]$item.azsource
    $rr++
  }
  $raw.Columns.Item(1).ColumnWidth=22; $raw.Columns.Item(2).ColumnWidth=20; $raw.Columns.Item(3).ColumnWidth=18; $raw.Columns.Item(4).ColumnWidth=30; $raw.Columns.Item(5).ColumnWidth=18; $raw.Columns.Item(6).ColumnWidth=70

  # ------------------------------------------------------------------
  # 5) Hinweise
  # ------------------------------------------------------------------
  $notes=$wb.Worksheets.Add(); $notes.Name="Hinweise"
  $noteText=@(
    "Die Geschwindigkeitsdiagramme verwenden max. |Uz| und max. |Az|.",
    "Je Geschwindigkeit wird die präziseste vorhandene Stufe verwendet: Fein > Standard > Schnellscan.",
    "Die Kurven verbinden ausschließlich tatsächlich berechnete Geschwindigkeiten; es wird kein Peak interpoliert.",
    "Gesamtverschiebung bleibt als zusätzliche Kontrollgröße in der Tabelle erhalten.",
    "Gesamt- und Detaildiagramme verwenden automatisch angepasste Achsgrenzen; Detaildiagramme zeigen ±6 km/h um den Uz- bzw. Az-Peak mit 1-km/h-Raster."
  )
  $nr=1
  foreach($note in $noteText){ $notes.Cells.Item($nr,1).Value2=[string]$note; $nr++ }
  $notes.Columns.Item(1).ColumnWidth=110

  $wb.SaveAs($OutputPath,51)
} finally {
  if($wb -ne $null){ $wb.Close($false) | Out-Null }
  if($excel -ne $null){ $excel.Quit() }
  [GC]::Collect(); [GC]::WaitForPendingFinalizers()
}
'''
        ps_file.write_text(script, encoding="utf-8-sig")
        command = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps_file), "-JsonPath", str(json_file), "-OutputPath", str(output_file),
        ]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=180)
        if completed.returncode != 0 or not output_file.is_file():
            message = (completed.stderr or completed.stdout or "Excel-COM Export fehlgeschlagen").strip()
            raise ExportError(message)
    return output_file

