from __future__ import annotations

import bisect
import copy
import csv
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Callable, Optional

from runtime_paths import project_root, resource_root, worker_command
from input_controls import NoWheelComboBox, NoWheelSpinBox, NoWheelDoubleSpinBox
from models.damping import RayleighDamping, damping_output_base, model_digest
from models.queue_persistence import load_queue, save_queue, pending_task_ids
from modal_preview_widget import ModalPreviewWidget
from models.apdl_generator import (
    APDLGeneratorError,
    resolve_rail_coordinates,
    HSLM_A_TABLE,
    hslm_a_axles, hslm_b_axles,
    build_rails,
    parse_apdl_keypoints,
    read_rail_nodes,
    rails_from_fe_nodes,
)
from models.result_paths import analysis_root, is_convergence_path
from models.browser_peaks import governing_groups, peak_dots, peak_summary_html
from models.result_series import (discover_series, project_result_root, undamped_output_base,
    browser_cases, browser_case_choices, browser_choice_labels)
from models.load_visualization import (
    LoadCase,
    LoadSnapshot,
    build_load_case,
)
from models.model_inspector import ModelInspection, inspect_apdl_model
from models.catalog_preview import lm71_preview
from models.lm71 import AXLE_LOAD_KN as LM71_P, UDL_KN_M as LM71_Q, AXLE_OFFSETS_M as LM71_OFFSETS
from models.modal_analysis import (
    ModeCharacteristic,
    calculate_hslm_resonance_candidates,
    read_modal_frequencies, read_modal_characteristics,
)

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, QSettings, QTimer, QProcess, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QFont, QIcon, QImage, QPainter, QPalette, QPen, QPixmap, QPolygonF, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QSizePolicy,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from message_dialogs import MessageBox as QMessageBox, choose_message, standard_message


class AnalysisTaskTree(QTreeWidget):
    """Fixed category navigation; execution order belongs to the right table."""
    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDragDropMode(QAbstractItemView.NoDragDrop)
        self.setDragEnabled(False)
        self.setAcceptDrops(False)


class AnalysisPlanTable(QTableWidget):
    """Drag complete task rows by immutable ID, never by display number."""
    def __init__(self, owner, parent=None):
        super().__init__(0, 6, parent)
        self.owner = owner
        self._drag_task = None
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropOverwriteMode(False)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSortingEnabled(False)
        self.setToolTip("Zeilen nach oben/unten ziehen: Ausführungsreihenfolge ändern. Während der Berechnung nur wartende Aufträge.")

    def _task_at_row(self, row):
        item = self.item(row, 0) if row >= 0 else None
        return item.data(Qt.UserRole) if item else None

    def startDrag(self, actions):
        ident = self._task_at_row(self.currentRow())
        if not self.owner._analysis_task_can_move(ident):
            return
        self._drag_task = ident
        try:
            # Own QDrag prevents Qt from removing the source row on MoveAction.
            drag = QDrag(self)
            drag.setMimeData(self.mimeData(self.selectedItems()))
            drag.exec(Qt.MoveAction, Qt.MoveAction)
        finally:
            self._drag_task = None

    def _drop_target(self, event):
        point = event.position().toPoint()
        row = self.rowAt(point.y())
        if row < 0:
            ids = [self._task_at_row(r) for r in range(self.rowCount())]
            ids = [ident for ident in ids if self.owner._analysis_task_can_move(ident)]
            return (ids[-1], True) if ids else (None, False)
        after = point.y() >= self.rowViewportPosition(row) + self.rowHeight(row) / 2
        return self._task_at_row(row), after

    def dragEnterEvent(self, event):
        if event.source() is self and self.owner._analysis_task_can_move(self._drag_task):
            event.setDropAction(Qt.MoveAction); event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        target, _ = self._drop_target(event)
        if (event.source() is not self or self._drag_task == target
                or not self.owner._analysis_task_can_move(self._drag_task)
                or not self.owner._analysis_task_can_move(target)):
            event.ignore(); return
        super().dragMoveEvent(event)
        event.setDropAction(Qt.MoveAction); event.accept()

    def dropEvent(self, event):
        target, after = self._drop_target(event)
        source = self._drag_task
        if event.source() is self and self.owner._move_analysis_task(source, target, after):
            event.setDropAction(Qt.MoveAction); event.accept()
            QTimer.singleShot(0, self.owner._refresh_analysis_plan)
        else:
            event.ignore()


class LoadCatalogDiagram(QWidget):
    """Read-only longitudinal loading schematic, using the existing axle generator."""
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(190)
        self.axles = []
        self.udl = None
        self.gaps = None

    def set_loads(self, axles, udl=None, gaps=None):
        self.axles, self.udl, self.gaps = list(axles), udl, gaps
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor("#FFFFFF"))
        if not self.axles:
            p.end()
            return
        w, h = self.width(), self.height()
        last = self.axles[-1][0]
        lo, hi = (-3.0, last + 3.0) if self.udl is not None else (0.0, max(1.0, last))
        left, right = 42.0, max(43.0, w - 42.0)
        def x(v): return left + (v - lo) / (hi - lo) * (right-left)
        y = h * 0.62
        top = max(40.0, y - 64.0)
        p.setPen(QPen(QColor("#444444"), 2))
        p.drawLine(QPointF(left-12,y), QPointF(right+12,y))
        def arrow(px, start):
            p.drawLine(QPointF(px,start), QPointF(px,y-3))
            p.drawLine(QPointF(px-3,y-9), QPointF(px,y-3))
            p.drawLine(QPointF(px+3,y-9), QPointF(px,y-3))
        p.setPen(QPen(QColor("#303030"), 1.4))
        for offset, load in self.axles:
            arrow(x(offset), top)
        if self.udl is not None:
            a, b = self.gaps
            p.setPen(QPen(QColor("#666666"), 1.2))
            for start, end in ((lo, -a), (b, hi)):
                p.drawLine(QPointF(x(start), top+19), QPointF(x(end), top+19))
                for i in range(7):
                    arrow(x(start+(end-start)*i/6), top+19)
            p.drawText(QRectF(8, 8, w-16, 22), Qt.AlignCenter,
                       f"P = {self.axles[0][1]:g} kN    |    q = {self.udl:g} kN/m (schematisch fortgesetzt)")
        else:
            p.drawText(QRectF(8, 8, w-16, 22), Qt.AlignCenter,
                       f"{len(self.axles)} Einzellasten  ·  P = {self.axles[0][1]:g} kN")
        p.setPen(QPen(QColor("#555555"), 1))
        yd = y+30
        p.drawLine(QPointF(x(0),yd), QPointF(x(last),yd))
        for v in (0,last):
            p.drawLine(QPointF(x(v),yd-5), QPointF(x(v),yd+5))
        p.drawText(QRectF(x(0), yd+5, max(10,x(last)-x(0)), 24), Qt.AlignCenter, f"{last:.3f} m")
        p.end()


class PlainCheckBox(QCheckBox):
    """Weiße Checkbox mit dunklem Haken ohne farbige Füllung."""

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        box_size = 16.0
        box_x = 1.0
        box_y = (self.height() - box_size) / 2.0
        box = QRectF(box_x, box_y, box_size, box_size)

        enabled = self.isEnabled()
        border = QColor("#6E6E6E" if enabled else "#B8B8B8")
        text_color = QColor("#202020" if enabled else "#8A8A8A")

        painter.setPen(QPen(border, 1.0))
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawRoundedRect(box, 3.0, 3.0)

        if self.isChecked():
            check_pen = QPen(QColor("#202020" if enabled else "#8A8A8A"), 1.8)
            check_pen.setCapStyle(Qt.RoundCap)
            check_pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(check_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawLine(
                QPointF(box.left() + 3.4, box.top() + 8.3),
                QPointF(box.left() + 6.8, box.top() + 11.4),
            )
            painter.drawLine(
                QPointF(box.left() + 6.8, box.top() + 11.4),
                QPointF(box.left() + 13.1, box.top() + 4.7),
            )

        painter.setFont(self.font())
        painter.setPen(text_color)
        text_rect = QRectF(
            box.right() + 9.0,
            0.0,
            max(0.0, self.width() - box.right() - 9.0),
            float(self.height()),
        )
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, self.text())
        painter.end()


class ModelGeometryPreview(QWidget):
    """Interaktive 3D-Drahtmodellansicht der APDL-Keypoints und -Linien."""

    beam_selection_changed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.inspection: ModelInspection | None = None
        self._beam_selection = frozenset()
        self._beam_selection_label = ""
        self.setMinimumHeight(330)
        self.setMouseTracking(True)
        self._view = "3D"
        self._yaw = math.radians(-38.0)
        self._pitch = math.radians(24.0)
        self._zoom = 1.0
        self._pan = QPointF()
        self._drag_position: QPoint | None = None
        self._drag_button = Qt.NoButton
        self._dragging_axis = False
        self._axis_origin: QPointF | None = None
        self._axis_relative_pos: QPointF | None = None
        self.train_info: dict[str, str] = {}
        self._load_case: LoadCase | None = None
        self._load_snapshot: LoadSnapshot | None = None
        self._load_visible = False
        self._lm71_preview = None
        self.catalog_preview = False
        self._fe_nodes_visible = True
        self._rst_fe_nodes: tuple[tuple[int, float, float, float], ...] = ()
        self._fe_node_source = ""
        self._load_hover_items: list[tuple[QPointF, float, str]] = []
        self._force_hover_items: list[tuple[QPointF, float, str]] = []
        self._hovered_load_label: tuple[QPointF, str] | None = None

    def set_inspection(self, inspection: ModelInspection | None) -> None:
        self.inspection = inspection
        self.clear_rst_fe_nodes()
        self._hovered_load_label = None
        self._load_hover_items = []
        self._force_hover_items = []
        self.clear_beam_selection()
        self.reset_view()
        self.update()

    def set_beam_selection(self, keys, label="") -> None:
        self._beam_selection = frozenset(keys)
        self._beam_selection_label = str(label)
        self.beam_selection_changed.emit(bool(self._beam_selection))
        self.update()

    def clear_beam_selection(self) -> None:
        self.set_beam_selection(())

    def set_train_info(self, info: dict[str, str] | None) -> None:
        """Aktualisiert die eingeblendeten HSLM-/Lastfallinformationen."""
        self.train_info = dict(info or {})
        self.update()

    def set_load_state(
        self,
        load_case: LoadCase | None,
        snapshot: LoadSnapshot | None,
    ) -> None:
        """Setzt den aktuell visualisierten Lastzustand."""
        self._lm71_preview = None
        self._load_case = load_case
        self._load_snapshot = snapshot
        self._hovered_load_label = None
        self.update()

    def set_lm71_preview(self, state) -> None:
        self.clear_load_state()
        self._lm71_preview = state
        self.update()

    def set_load_visible(self, visible: bool) -> None:
        self._load_visible = bool(visible)
        self.update()

    def set_fe_nodes_visible(self, visible: bool) -> None:
        self._fe_nodes_visible = bool(visible)
        self.update()

    def set_rst_fe_nodes(
        self,
        nodes: tuple[tuple[int, float, float, float], ...] | list[
            tuple[int, float, float, float]
        ],
        *, source: str = "RST",
    ) -> None:
        """Setzt exakte Node-IDs und Koordinaten aus MAPDL oder RST."""
        self._rst_fe_nodes = tuple(nodes or ())
        self._fe_node_source = source if self._rst_fe_nodes else ""
        self._hovered_load_label = None
        self._load_hover_items = []
        self._force_hover_items = []
        self.update()

    def clear_rst_fe_nodes(self) -> None:
        self._rst_fe_nodes = ()
        self._fe_node_source = ""
        self.update()

    def clear_load_state(self) -> None:
        self._lm71_preview = None
        self._load_case = None
        self._load_snapshot = None
        self._load_hover_items = []
        self._force_hover_items = []
        self._hovered_load_label = None
        self.update()

    def set_view(self, view: str) -> None:
        self._view = view
        presets = {
            "3D": (math.radians(-38.0), math.radians(24.0)),
            "XZ": (0.0, 0.0),
            "XY": (0.0, math.radians(90.0)),
            "YZ": (math.radians(-90.0), 0.0),
        }
        self._yaw, self._pitch = presets.get(view, presets["3D"])
        self._pan = QPointF()
        self.update()

    def reset_view(self) -> None:
        self._zoom = 1.0
        self._pan = QPointF()
        self._axis_origin = None
        self.set_view("3D")

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() not in (Qt.LeftButton, Qt.RightButton):
            return

        position = event.position()
        self._drag_position = position.toPoint()
        self._drag_button = event.button()

        # Linksklick in der Nähe des Koordinatensystems verschiebt nur
        # das Koordinatensystem; außerhalb davon dreht die linke Maustaste
        # weiterhin das Modell.
        if event.button() == Qt.LeftButton and self._axis_origin is not None:
            dx = position.x() - self._axis_origin.x()
            dy = position.y() - self._axis_origin.y()
            self._dragging_axis = (dx * dx + dy * dy) <= 65.0 * 65.0
        else:
            self._dragging_axis = False

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_position is None:
            position = event.position()
            hovered: tuple[QPointF, str] | None = None
            best_distance_sq: float | None = None

            # A loaded node takes precedence over an ordinary FE dot or wheel.
            for items in (self._force_hover_items, self._load_hover_items):
                for point, radius, label in items:
                    dx = position.x() - point.x()
                    dy = position.y() - point.y()
                    distance_sq = dx * dx + dy * dy
                    if distance_sq <= radius * radius and (
                        best_distance_sq is None or distance_sq < best_distance_sq
                    ):
                        best_distance_sq = distance_sq
                        hovered = (point, label)
                if hovered is not None:
                    break

            if hovered != self._hovered_load_label:
                self._hovered_load_label = hovered
                self.update()

            return

        current = event.position().toPoint()
        delta = current - self._drag_position
        self._drag_position = current

        if self._dragging_axis and self._axis_origin is not None:
            x = self._axis_origin.x() + delta.x()
            y = self._axis_origin.y() + delta.y()

            # Koordinatensystem vollständig innerhalb der Zeichenfläche halten.
            margin = 65.0
            x = max(margin, min(self.width() - margin, x))
            y = max(margin, min(self.height() - margin, y))
            self._axis_origin = QPointF(x, y)
            self._axis_relative_pos = QPointF(
                x / max(self.width(), 1),
                y / max(self.height(), 1),
            )
        elif self._drag_button == Qt.RightButton:
            self._view = "3D"
            self._yaw += delta.x() * 0.009
            self._pitch = max(-1.48, min(1.48, self._pitch + delta.y() * 0.009))
        else:
            self._pan += QPointF(delta.x(), delta.y())

        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == self._drag_button:
            self._drag_position = None
            self._drag_button = Qt.NoButton
            self._dragging_axis = False

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        if self._hovered_load_label is not None:
            self._hovered_load_label = None
            self.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._axis_relative_pos is not None:
            margin = 32.0
            x = self._axis_relative_pos.x() * self.width()
            y = self._axis_relative_pos.y() * self.height()
            x = max(margin, min(self.width() - margin, x))
            y = max(margin, min(self.height() - margin, y))
            self._axis_origin = QPointF(x, y)

    def wheelEvent(self, event) -> None:  # noqa: N802
        factor = 1.12 if event.angleDelta().y() > 0 else 1 / 1.12
        self._zoom = max(0.2, min(8.0, self._zoom * factor))
        self.update()

    def _rotate(self, point: tuple[float, float, float]) -> tuple[float, float, float]:
        x, y, z = point
        cy, sy = math.cos(self._yaw), math.sin(self._yaw)
        cp, sp = math.cos(self._pitch), math.sin(self._pitch)
        x1, y1 = cy * x - sy * y, sy * x + cy * y
        return x1, cp * z - sp * y1, sp * z + cp * y1

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#F4F4F4"))
        painter.setPen(QColor("#5B5B5B"))
        if self.inspection is None:
            painter.drawText(self.rect(), Qt.AlignCenter, "APDL-Modell auswählen")
            return

        points = self.inspection.keypoints
        # The real mesh can contain nodes beyond the geometric keypoints,
        # or a model can define nodes without any keypoints at all.
        node_xyz = [tuple(n[1:]) for n in self._rst_fe_nodes]
        if not node_xyz and not points:
            node_xyz = [xyz for _, xyz in self.inspection.visual_fe_nodes]
        extent = list(points.values()) + node_xyz
        if not extent:
            painter.drawText(self.rect(), Qt.AlignCenter, "Keine Geometrie / FE-Knoten verfügbar")
            return
        center = tuple(
            (min(p[i] for p in extent) + max(p[i] for p in extent)) / 2
            for i in range(3)
        )
        rotated = {
            key: self._rotate(tuple(value[i] - center[i] for i in range(3)))
            for key, value in points.items()
        }
        rotated_extent = list(rotated.values()) + [
            self._rotate(tuple(value[i] - center[i] for i in range(3))) for value in node_xyz
        ]
        px = [p[0] for p in rotated_extent]
        py = [p[1] for p in rotated_extent]
        span_x = max(max(px) - min(px), 1e-9)
        span_y = max(max(py) - min(py), 1e-9)

        # Oberhalb des Modells bleibt ein fester Informationsbereich frei,
        # damit Zugmodell-/Lastfallangaben nicht durch die Geometrie verdeckt
        # werden. Besonders die Stirnansicht Y-Z würde sonst wegen der nahezu
        # quadratischen Abmessungen sehr stark aufgezogen.
        info_area_height = 165
        side_margin = 76
        bottom_margin = 70

        available_width = max(120, self.width() - side_margin)
        available_height = max(
            120,
            self.height() - info_area_height - bottom_margin,
        )

        scale = min(
            available_width / span_x,
            available_height / span_y,
        ) * self._zoom

        # Die Y-Z-Stirnansicht bewusst kleiner darstellen. So bleibt der
        # Querschnitt gut lesbar und kollidiert nicht mit den Informationen
        # am oberen Rand.
        if self._view == "YZ":
            scale *= 0.55

        drawing_top = info_area_height
        drawing_bottom = self.height() - bottom_margin
        origin = QPointF(
            self.width() / 2,
            (drawing_top + drawing_bottom) / 2,
        ) + self._pan

        def screen_xyz(value: tuple[float, float, float]) -> QPointF:
            rx, ry, _ = self._rotate(value)
            # Gewünschte Z-Richtung: positives Z zeigt auf dem Bildschirm nach unten.
            return QPointF(origin.x() + rx * scale, origin.y() + ry * scale)

        def screen(kp: int) -> QPointF:
            rx, ry, _ = rotated[kp]
            return QPointF(origin.x() + rx * scale, origin.y() + ry * scale)

        def world_screen(x: float, y: float, z: float) -> QPointF:
            relative = (
                x - center[0],
                y - center[1],
                z - center[2],
            )
            rx, ry, _ = self._rotate(relative)
            return QPointF(
                origin.x() + rx * scale,
                origin.y() + ry * scale,
            )

        self._load_hover_items = []
        self._force_hover_items = []

        segments = []
        for start, end in self.inspection.lines:
            if start in points and end in points:
                depth = (rotated[start][2] + rotated[end][2]) / 2
                segments.append((depth, start, end))
        # Selection mode only: mute the original red wireframe, then draw
        # selected geometry on top. Normal model styling remains unchanged.
        selected = self._beam_selection
        painter.setPen(QPen(QColor("#A5A9AD" if selected else "#C8102E"), 1.0 if selected else 1.25))
        for _, start, end in sorted(segments):
            painter.drawLine(screen(start), screen(end))
        if selected:
            from models.beam_scope import _key
            painter.setPen(QPen(QColor("#C8102E"), 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for _, start, end in sorted(segments):
                if _key(points[start], points[end]) in selected:
                    painter.drawLine(screen(start), screen(end))
            painter.setPen(QColor("#C8102E"))
            painter.drawText(QRectF(22, 126, max(1,self.width()-44), 24), Qt.AlignLeft | Qt.AlignVCenter,
                             self._beam_selection_label or f"{len(selected)} Balken ausgewählt")

        # --------------------------------------------------------------
        # FE-Knoten
        # --------------------------------------------------------------
        # Priorität 1: exakte Node-ID + XYZ direkt aus der berechneten RST.
        # Nur wenn noch keine RST gelesen wurde, fällt die Anzeige auf die
        # aus dem APDL ableitbaren Netzpositionen zurück.
        if self._fe_nodes_visible:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#B3B7BA" if selected else "#505050"))

            if self._rst_fe_nodes:
                for node_id, nx, ny, nz in self._rst_fe_nodes:
                    point = world_screen(nx, ny, nz)
                    painter.drawEllipse(point, 1.3 if selected else 2.3, 1.3 if selected else 2.3)
                    self._load_hover_items.append(
                        (
                            point,
                            7.0,
                            (
                                f"Node {node_id} ({self._fe_node_source})  |  "
                                f"x={nx:.3f}, y={ny:.3f}, z={nz:.3f} m"
                            ),
                        )
                    )
            elif self.inspection is not None:
                for node_id, xyz in self.inspection.visual_fe_nodes:
                    point = world_screen(*xyz)
                    painter.drawEllipse(point, 1.3 if selected else 2.3, 1.3 if selected else 2.3)

                    if node_id is not None:
                        label = (
                            f"Node {node_id} (APDL)  |  "
                            f"x={xyz[0]:.3f}, y={xyz[1]:.3f}, "
                            f"z={xyz[2]:.3f} m"
                        )
                    else:
                        label = (
                            "FE-Knoten (APDL-Vorschau)  |  "
                            f"x={xyz[0]:.3f}, y={xyz[1]:.3f}, "
                            f"z={xyz[2]:.3f} m"
                        )

                    self._load_hover_items.append(
                        (point, 7.0, label)
                    )

        # --------------------------------------------------------------
        # Lastaufbringung: Lastknoten, Achsenpositionen und Verteilung.
        # Die Visualisierung verwendet dieselben Stationen/Interpolationen
        # wie der APDL-Generator.
        # --------------------------------------------------------------
        if (
            self._load_visible
            and self._load_case is not None
        ):
            load_case = self._load_case

            # Alle Lastknoten des gewählten Gleises als dezente Punkte.
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#707070"))
            for rail in load_case.rails:
                for x in rail.stations:
                    point = world_screen(x, rail.y, rail.z)
                    painter.drawEllipse(point, 2.2, 2.2)

            snapshot = self._load_snapshot
            if snapshot is not None:
                # Aktuell belastete Knoten rot hervorheben.
                # Wichtig: Die Darstellungsgröße bleibt in Bildschirm-Pixeln
                # konstant und ändert sich daher nicht beim Zoomen.
                node_marker_radius = 5.0
                node_hover_radius = 12.0
                loaded_points = []
                for node in snapshot.node_loads:
                    point = world_screen(node.x_m, node.y_m, node.z_m)
                    loaded_points.append((point, node))
                    self._force_hover_items.append((
                        point, node_hover_radius,
                        f"{node.reference} | FZ = {node.fz_kN:+.2f} kN | "
                        f"x={node.x_m:.3f}, y={node.y_m:.3f}, z={node.z_m:.3f} m"
                    ))

                # Achsen oberhalb der Schiene darstellen und mit den
                # tatsächlich belasteten Stationen verbinden.
                rail_y = sum(rail.y for rail in load_case.rails) / len(load_case.rails)
                rail_z = load_case.rails[0].z

                # Fahrzeugdarstellung vertikal so absenken, dass die Räder
                # auf der oberen Schienenlinie aufliegen. Der schwarze Punkt
                # bleibt der Last-/Achsbezugspunkt, die visuelle Rad-/Wagenlage
                # wird jedoch konsistent an die Schiene gekoppelt.
                wheel_radius_m = 0.24
                wheel_width_m = 0.16
                axle_z = rail_z - wheel_radius_m

                display_states = sorted(
                    snapshot.axles,
                    key=lambda axle: axle.index,
                )
                active_states = [
                    axle for axle in display_states
                    if axle.on_bridge
                ]
                label_font = QFont(painter.font())
                label_font.setPointSizeF(
                    max(7.0, min(9.0, self.width() * 0.007))
                )
                label_font.setBold(True)

                small_label_font = QFont(label_font)
                small_label_font.setPointSizeF(
                    max(6.5, label_font.pointSizeF() - 0.8)
                )

                badge_rects = []

                def draw_value_badge(
                    center_x: float,
                    center_y: float,
                    text_value: str,
                    pen_color: QColor,
                    fill_color: QColor,
                    font: QFont,
                    *, avoid_overlap=False,
                ) -> None:
                    painter.save()
                    painter.setFont(font)
                    metrics = painter.fontMetrics()
                    text_width = metrics.horizontalAdvance(text_value)
                    box_w = text_width + 10
                    box_h = metrics.height() + 4
                    rect = QRectF(
                        center_x - box_w / 2.0,
                        center_y - box_h / 2.0,
                        box_w,
                        box_h,
                    )
                    rect.moveLeft(max(2.0, min(rect.left(), self.width() - rect.width() - 2)))
                    rect.moveTop(max(2.0, min(rect.top(), self.height() - rect.height() - 2)))
                    if avoid_overlap and any(rect.intersects(other) for other in badge_rects):
                        painter.restore()
                        return
                    badge_rects.append(rect)
                    painter.setPen(QPen(pen_color, 0.8))
                    painter.setBrush(fill_color)
                    painter.drawRoundedRect(rect, 4.0, 4.0)
                    painter.setPen(pen_color)
                    painter.drawText(
                        rect,
                        Qt.AlignCenter,
                        text_value,
                    )
                    painter.restore()

                # 只显示当前真正位于桥面范围内的轴。
                # display_states 仍保留完整列车信息，供车厢分组/几何使用；
                # 但轴点、车轮、轴号、170 kN 标签和悬停信息只对
                # on_bridge=True 的轴绘制。
                axle_screen_points = [
                    (
                        axle,
                        world_screen(
                            axle.position_m,
                            rail_y,
                            axle_z,
                        ),
                    )
                    for axle in active_states
                ]

                # ----------------------------------------------------------
                # Wagenkästen – auf Basis der tatsächlichen HSLM-Geometrie
                # ----------------------------------------------------------
                # Die Wagenkästen werden nicht mehr heuristisch aus Lücken
                # zwischen aktiven Achsen geschätzt, sondern aus der echten
                # HSLM-Achsfolge aufgebaut. Dadurch stimmen Anzahl,
                # Wagenlängen und Übergänge mit dem zugrunde liegenden
                # Lastmodell überein.
                if active_states:
                    all_states = display_states

                    rail_ys = [rail.y for rail in load_case.rails]
                    y_center = sum(rail_ys) / len(rail_ys)
                    rail_gauge = max(rail_ys) - min(rail_ys) if len(rail_ys) >= 2 else 1.5
                    body_half_width = max(1.25, 0.5 * rail_gauge + 0.55)

                    body_height_m = 1.50
                    body_clearance_above_wheel_m = 0.02
                    z_bottom = axle_z - wheel_radius_m - body_clearance_above_wheel_m
                    z_top = z_bottom - body_height_m

                    train_key = (
                        str(load_case.train)
                        .upper()
                        .replace("HSLM-", "")
                        .replace("HSLM_", "")
                        .strip()
                    )
                    transition_distance = 3.525

                    car_specs = []

                    def append_car_spec_centered(state_slice, target_length):
                        members = list(state_slice)
                        if not members:
                            return
                        active_members = [ax for ax in members if ax.on_bridge]
                        if not active_members:
                            return

                        x_front = max(ax.position_m for ax in members)
                        x_rear = min(ax.position_m for ax in members)
                        axle_span = max(0.0, x_front - x_rear)
                        group_center = 0.5 * (x_front + x_rear)
                        car_length = max(float(target_length), axle_span + 0.9)
                        half_length = 0.5 * car_length
                        x_left = group_center - half_length
                        x_right = group_center + half_length

                        car_specs.append(
                            {
                                "x_left": x_left,
                                "x_right": x_right,
                                "axle_left": x_rear,
                                "axle_right": x_front,
                                "y_front": y_center + body_half_width,
                                "y_back": y_center - body_half_width,
                                "z_bottom": z_bottom,
                                "z_top": z_top,
                            }
                        )

                    if train_key in HSLM_A_TABLE:
                        params = HSLM_A_TABLE[train_key]
                        N = int(params["N"])
                        d = float(params["d"])
                        D = float(params["D"])

                        # HSLM-A: Wagenkasten über den zugehörigen Achsgruppen
                        # zentrieren. Die Wagenlänge wird über feste,
                        # plausible Geometrieparameter vorgegeben, statt nur
                        # aus Achslücken heuristisch aufgebaut zu werden.
                        head_length = max(10.0, 3.0 * d + 2.8)
                        end_length = max(8.5, 2.0 * d + 2.2)
                        middle_length = max(D, d + 8.0)

                        append_car_spec_centered(all_states[0:4], head_length)
                        append_car_spec_centered(all_states[4:7], end_length)

                        middle_start = 7
                        for i in range(N):
                            s = middle_start + 2 * i
                            append_car_spec_centered(all_states[s:s + 2], middle_length)

                        rear_end_start = middle_start + 2 * N
                        append_car_spec_centered(all_states[rear_end_start:rear_end_start + 3], end_length)
                        append_car_spec_centered(all_states[rear_end_start + 3:rear_end_start + 7], head_length)
                    else:
                        # Generische Fallback-Darstellung: jeweils zwei
                        # aufeinanderfolgende Achsen bilden einen Wagen.
                        temp_group = []
                        for axle in all_states:
                            temp_group.append(axle)
                            if len(temp_group) == 2:
                                append_car_spec_centered(temp_group, 9.0)
                                temp_group = []
                        if temp_group:
                            append_car_spec_centered(temp_group, 9.0)

                    car_specs.sort(key=lambda spec: spec["x_left"])

                    # Einheitlicher, rein schematischer Wagenkastenabstand.
                    # Die HSLM-Achspositionen bleiben unverändert. Nur die unbekannten
                    # Wagenkastenenden werden an jeder Schnittstelle so gesetzt, dass
                    # zwischen zwei Wagen immer derselbe sichtbare Abstand entsteht.
                    uniform_body_gap = 0.90  # m, nur Visualisierung
                    minimum_axle_overhang = 0.30  # m
                    for left_car, right_car in zip(car_specs, car_specs[1:]):
                        last_axle_left = left_car["axle_right"]
                        first_axle_right = right_car["axle_left"]
                        axle_gap = first_axle_right - last_axle_left
                        if axle_gap <= 0.0:
                            continue

                        # Schnittstelle exakt in der Mitte der benachbarten Achsen.
                        interface_x = 0.5 * (last_axle_left + first_axle_right)
                        max_gap = max(
                            0.20,
                            axle_gap - 2.0 * minimum_axle_overhang,
                        )
                        body_gap = min(uniform_body_gap, max_gap)
                        left_car["x_right"] = interface_x - 0.5 * body_gap
                        right_car["x_left"] = interface_x + 0.5 * body_gap

                    connector_specs = []
                    # Einheitlicher Verbindungskörper: ein etwas kleinerer Quader,
                    # mittig in jedem Wagenkastenabstand. Dadurch bleibt sichtbar,
                    # dass es sich um eine schematische Verbindung handelt.
                    body_height = abs(z_bottom - z_top)
                    body_z_center = 0.5 * (z_bottom + z_top)
                    connector_half_height = 0.5 * body_height * 0.82
                    connector_half_width = body_half_width * 0.86
                    connector_end_clearance = 0.08

                    for left_car, right_car in zip(car_specs, car_specs[1:]):
                        gap = right_car["x_left"] - left_car["x_right"]
                        if gap <= 2.0 * connector_end_clearance:
                            continue

                        center_x = 0.5 * (left_car["x_right"] + right_car["x_left"])
                        connector_length = gap - 2.0 * connector_end_clearance
                        connector_specs.append(
                            {
                                "x_left": center_x - 0.5 * connector_length,
                                "x_right": center_x + 0.5 * connector_length,
                                "y_front": y_center + connector_half_width,
                                "y_back": y_center - connector_half_width,
                                "z_bottom": body_z_center + connector_half_height,
                                "z_top": body_z_center - connector_half_height,
                            }
                        )

                    painter.save()

                    main_edge_pen = QPen(QColor(55, 55, 55, 255), 1.15)
                    connector_edge_pen = QPen(QColor(70, 70, 70, 255), 1.0)
                    face_back_fill = QColor(158, 158, 158, 255)
                    face_front_fill = QColor(180, 180, 180, 255)
                    face_top_fill = QColor(208, 208, 208, 255)
                    face_left_fill = QColor(146, 146, 146, 255)
                    face_right_fill = QColor(132, 132, 132, 255)
                    face_bottom_fill = QColor(120, 120, 120, 255)
                    connector_back_fill = QColor(138, 138, 138, 255)
                    connector_front_fill = QColor(155, 155, 155, 255)
                    connector_top_fill = QColor(178, 178, 178, 255)
                    connector_left_fill = QColor(128, 128, 128, 255)
                    connector_right_fill = QColor(116, 116, 116, 255)
                    connector_bottom_fill = QColor(105, 105, 105, 255)

                    carriage_anchor_ranges = []

                    def draw_cuboid(spec, edge_pen, fill_colors):
                        x_left = spec["x_left"]
                        x_right = spec["x_right"]
                        y_front = spec["y_front"]
                        y_back = spec["y_back"]
                        z_bottom = spec["z_bottom"]
                        z_top = spec["z_top"]

                        p000 = world_screen(x_left,  y_front, z_bottom)
                        p100 = world_screen(x_right, y_front, z_bottom)
                        p110 = world_screen(x_right, y_back,  z_bottom)
                        p010 = world_screen(x_left,  y_back,  z_bottom)

                        p001 = world_screen(x_left,  y_front, z_top)
                        p101 = world_screen(x_right, y_front, z_top)
                        p111 = world_screen(x_right, y_back,  z_top)
                        p011 = world_screen(x_left,  y_back,  z_top)

                        (
                            back_color,
                            front_color,
                            top_color,
                            left_color,
                            right_color,
                            bottom_color,
                        ) = fill_colors

                        painter.setPen(Qt.NoPen)
                        # Alle Flächen deckend zeichnen (keine Transparenz).
                        face_sequence = [
                            (bottom_color, [p000, p100, p110, p010]),
                            (back_color, [p010, p110, p111, p011]),
                            (left_color, [p000, p010, p011, p001]),
                            (front_color, [p000, p100, p101, p001]),
                            (right_color, [p100, p110, p111, p101]),
                            (top_color, [p001, p101, p111, p011]),
                        ]
                        for color, polygon in face_sequence:
                            painter.setBrush(color)
                            painter.drawPolygon(QPolygonF(polygon))

                        # Nur gut lesbare Außenkanten nach den deckenden Flächen.
                        # Verdeckte hintere Vertikalkanten werden nicht noch einmal
                        # darüber gezeichnet (verhindert herausragende schwarze Linien).
                        painter.setBrush(Qt.NoBrush)
                        painter.setPen(edge_pen)
                        for a, b in (
                            (p000, p100), (p100, p101), (p101, p001), (p001, p000),
                            (p001, p011), (p011, p111), (p111, p101),
                            (p000, p010), (p100, p110), (p010, p110),
                        ):
                            painter.drawLine(a, b)

                        return (p000, p100, p110, p010, p001, p101, p111, p011)

                    for spec in car_specs:
                        points = draw_cuboid(
                            spec,
                            main_edge_pen,
                            (
                                face_back_fill,
                                face_front_fill,
                                face_top_fill,
                                face_left_fill,
                                face_right_fill,
                                face_bottom_fill,
                            ),
                        )
                        p000, p100 = points[0], points[1]
                        x_screen_values = [
                            world_screen(axle.position_m, rail_y, axle_z).x()
                            for axle in active_states
                            if spec["x_left"] <= axle.position_m <= spec["x_right"]
                        ]
                        if x_screen_values:
                            carriage_anchor_ranges.append(
                                (
                                    min(x_screen_values),
                                    max(x_screen_values),
                                    min(p000.y(), p100.y()),
                                )
                            )

                    for spec in connector_specs:
                        draw_cuboid(
                            spec,
                            connector_edge_pen,
                            (
                                connector_back_fill,
                                connector_front_fill,
                                connector_top_fill,
                                connector_left_fill,
                                connector_right_fill,
                                connector_bottom_fill,
                            ),
                        )

                    painter.setPen(QPen(QColor(80, 80, 80), 0.8))
                    for axle, axle_point in axle_screen_points:
                        body_y = axle_point.y() - 10.0
                        for x_min, x_max, candidate_y in carriage_anchor_ranges:
                            if x_min - 14.0 <= axle_point.x() <= x_max + 14.0:
                                body_y = candidate_y
                                break

                        painter.drawLine(
                            QPointF(axle_point.x(), body_y),
                            axle_point,
                        )

                    painter.restore()

                # ------------------------------------------------------
                # Räder – performante 3D-Darstellung
                # ------------------------------------------------------
                # Während einer Mausbewegung wird eine vereinfachte Vorschau
                # verwendet. Nach dem Loslassen erscheinen die vollständigen
                # Radbreiten automatisch wieder.
                half_wheel_width_m = wheel_width_m * 0.5
                interactive_wheel_lod = self._drag_position is not None
                wheel_segments = 10 if interactive_wheel_lod else 16
                wheel_circle = [
                    (
                        math.cos(2.0 * math.pi * i / wheel_segments),
                        math.sin(2.0 * math.pi * i / wheel_segments),
                    )
                    for i in range(wheel_segments)
                ]

                def wheel_polygon_fast(
                    center_world: tuple[float, float, float],
                    radius_m: float,
                    y_offset_m: float = 0.0,
                ) -> QPolygonF:
                    cx, cy_, cz = center_world
                    return QPolygonF([
                        world_screen(
                            cx + radius_m * cos_a,
                            cy_ + y_offset_m,
                            cz + radius_m * sin_a,
                        )
                        for cos_a, sin_a in wheel_circle
                    ])

                def draw_outer_wheel_body(
                    center_world: tuple[float, float, float],
                ) -> None:
                    # Beim interaktiven Drehen reicht die vordere Stirnfläche.
                    # Das spart pro Rad viele Seitenflächen und hält die Bewegung
                    # flüssig. Im Ruhezustand wird wieder die volle Breite gezeigt.
                    if interactive_wheel_lod:
                        painter.setPen(QPen(QColor(35, 35, 35), max(0.7, 0.018 * scale)))
                        painter.setBrush(QColor(55, 55, 55))
                        painter.drawPolygon(
                            wheel_polygon_fast(
                                center_world,
                                wheel_radius_m,
                                +half_wheel_width_m,
                            )
                        )
                        return

                    back_face = wheel_polygon_fast(
                        center_world,
                        wheel_radius_m,
                        -half_wheel_width_m,
                    )
                    front_face = wheel_polygon_fast(
                        center_world,
                        wheel_radius_m,
                        +half_wheel_width_m,
                    )
                    painter.setPen(QPen(QColor(35, 35, 35), max(0.7, 0.018 * scale)))
                    painter.setBrush(QColor(55, 55, 55))

                    count = min(back_face.count(), front_face.count())
                    for i in range(count):
                        painter.drawPolygon(QPolygonF([
                            back_face.at(i),
                            back_face.at((i + 1) % count),
                            front_face.at((i + 1) % count),
                            front_face.at(i),
                        ]))
                    painter.drawPolygon(back_face)
                    painter.drawPolygon(front_face)

                for axle, axle_point in axle_screen_points:
                    axle_total_force = sum(
                        share.force_kN for share in axle.station_shares
                    )

                    wheel_world_centers = [
                        (axle.position_m, rail.y, axle_z)
                        for rail in load_case.rails[:2]
                    ]
                    wheel_centers = [
                        world_screen(x, y, z)
                        for x, y, z in wheel_world_centers
                    ]

                    painter.save()

                    # Reale Achse zwischen Schiene 1 und Schiene 2.
                    if len(wheel_world_centers) >= 2:
                        axle_start = world_screen(*wheel_world_centers[0])
                        axle_end = world_screen(*wheel_world_centers[-1])
                        axle_width = max(1.3, 0.042 * scale)
                        axle_line_pen = QPen(QColor(60, 60, 60), axle_width)
                        axle_line_pen.setCapStyle(Qt.RoundCap)
                        painter.setPen(axle_line_pen)
                        painter.setBrush(Qt.NoBrush)
                        painter.drawLine(axle_start, axle_end)

                    for wheel_world in wheel_world_centers:
                        # Nur der Reifen besitzt echte 3D-Breite. Felge und Nabe
                        # werden auf der Stirnfläche gezeichnet – optisch nahezu
                        # identisch, aber deutlich günstiger beim Rotieren.
                        draw_outer_wheel_body(wheel_world)

                        front_offset = +half_wheel_width_m
                        painter.setPen(
                            QPen(QColor(80, 80, 80), max(0.55, 0.012 * scale))
                        )
                        painter.setBrush(QColor(120, 120, 120))
                        painter.drawPolygon(
                            wheel_polygon_fast(
                                wheel_world,
                                wheel_radius_m * 0.70,
                                front_offset,
                            )
                        )

                        painter.setPen(
                            QPen(QColor(70, 70, 70), max(0.5, 0.010 * scale))
                        )
                        painter.setBrush(QColor(190, 190, 190))
                        painter.drawPolygon(
                            wheel_polygon_fast(
                                wheel_world,
                                wheel_radius_m * 0.31,
                                front_offset,
                            )
                        )

                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(65, 65, 65))
                        painter.drawPolygon(
                            wheel_polygon_fast(
                                wheel_world,
                                wheel_radius_m * 0.12,
                                front_offset,
                            )
                        )

                    painter.restore()

                    # Schwarzer Punkt bleibt der Last-/Achsbezugspunkt.
                    painter.setPen(QPen(QColor("#202020"), 1.5))
                    painter.setBrush(QColor("#202020"))
                    painter.drawEllipse(axle_point, 4.0, 4.0)

                    painter.setFont(label_font)
                    painter.setPen(QColor("#202020"))
                    painter.drawText(
                        axle_point + QPointF(6.0, -10.0),
                        f"A{axle.index}",
                    )

                    rail_count = max(1, len(load_case.rails))
                    per_rail_total = axle_total_force / rail_count

                    axle_hover_text = (
                        f"A{axle.index}  |  {axle_total_force:.0f} kN  |  "
                        f"x={axle.position_m:.3f}, "
                        f"y={rail_y:.3f}, "
                        f"z={axle_z:.3f} m"
                    )
                    self._load_hover_items.append((axle_point, 11.0, axle_hover_text))
                    wheel_hover_radius = max(
                        8.0,
                        wheel_radius_m * scale + 4.0,
                    )
                    for wheel_center in wheel_centers:
                        self._load_hover_items.append(
                            (wheel_center, wheel_hover_radius, axle_hover_text)
                        )

                    # Gesamtachslast dauerhaft an der Achse anzeigen.
                    draw_value_badge(
                        axle_point.x() + 28.0,
                        axle_point.y() + 4.0,
                        f"{axle_total_force:.0f} kN",
                        QColor("#202020"),
                        QColor(255, 255, 255, 225),
                        label_font,
                    )

                    # Lineare Lastverteilung sichtbar machen:
                    # Achse -> linke/rechte Station auf beiden Schienen.
                    painter.setPen(QPen(QColor("#C8102E"), 1.0))
                    share_points_first_rail = []
                    for share in axle.station_shares:
                        for rail_id, rail in enumerate(load_case.rails):
                            node_point = world_screen(
                                share.x_m,
                                rail.y,
                                rail.z,
                            )
                            painter.drawLine(axle_point, node_point)
                            if rail_id == 0:
                                share_points_first_rail.append(
                                    (share, node_point)
                                )

                # Draw points above the train; show actual nodal values when
                # adjacent projected stations have enough space for labels.
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#C8102E"))
                for point, node in loaded_points:
                    painter.drawEllipse(point, node_marker_radius, node_marker_radius)
                rail = load_case.rails[0]
                dx = min(b-a for a,b in zip(rail.stations, rail.stations[1:]))
                a = world_screen(rail.stations[0], rail.y, rail.z)
                b = world_screen(rail.stations[0]+dx, rail.y, rail.z)
                if math.hypot(a.x()-b.x(), a.y()-b.y()) >= 40:
                    for point, node in loaded_points:
                        if 0 <= point.x() <= self.width() and 0 <= point.y() <= self.height():
                            draw_value_badge(point.x(), point.y()+17,
                                f"{node.fz_kN:.2f} kN", QColor("#C8102E"),
                                QColor(255,255,255,235), small_label_font, avoid_overlap=True)

                if self._hovered_load_label is not None:
                    hover_point, hover_text = self._hovered_load_label
                    draw_value_badge(
                        hover_point.x(),
                        hover_point.y() - 16.0,
                        hover_text,
                        QColor("#C8102E"),
                        QColor(255, 255, 255, 235),
                        small_label_font,
                    )

                # Kleine Legende für eine intuitivere Erklärung.
                # Kleine Legende ohne zusätzliche Rechteck-Geometrie.
                # Dadurch kann ein Fehler in der Legende das weitere Zeichnen
                # (Koordinatensystem und HSLM-Informationen) nicht unterbrechen.
                legend_x = max(20.0, self.width() - 205.0)
                legend_y = 24.0
                painter.setFont(label_font)

                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#202020"))
                painter.drawEllipse(
                    QPointF(legend_x, legend_y),
                    4.0,
                    4.0,
                )
                painter.setPen(QColor("#202020"))
                painter.drawText(
                    QPointF(legend_x + 12.0, legend_y + 4.0),
                    "Achse",
                )

                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#C8102E"))
                painter.drawEllipse(
                    QPointF(legend_x, legend_y + 19.0),
                    4.0,
                    4.0,
                )
                painter.setPen(QColor("#202020"))
                painter.drawText(
                    QPointF(legend_x + 12.0, legend_y + 23.0),
                    "belasteter Knoten",
                )

                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#707070"))
                painter.drawEllipse(
                    QPointF(legend_x, legend_y + 38.0),
                    2.8,
                    2.8,
                )
                painter.setPen(QColor("#202020"))
                painter.drawText(
                    QPointF(legend_x + 12.0, legend_y + 42.0),
                    "möglicher Lastknoten",
                )
                painter.drawText(QPointF(legend_x, legend_y + 61.0),
                    f"FE: {load_case.node_source}" if load_case.node_source != "APDL-Vorschau" else "APDL-Vorschau (Keypoints)")

                # Zustandsangabe nicht mehr direkt im Modellbild zeichnen,
                # damit sie nicht mit den Bedienhinweisen überlappt.

        if self._load_visible and self._lm71_preview is not None:
            state = self._lm71_preview
            y = sum(r.y for r in state.rails) / len(state.rails)
            z = state.rails[0].z
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#707070"))
            for rail in state.rails:
                for x in rail.stations:
                    painter.drawEllipse(world_screen(x, rail.y, rail.z), 2.2, 2.2)
            painter.setBrush(QColor("#C8102E"))
            for node in state.node_loads:
                pt = world_screen(node.x_m, node.y_m, node.z_m)
                painter.drawEllipse(pt, 3.5, 3.5)
                self._force_hover_items.append((pt, 10.0, f"{node.reference} | FZ = {node.fz_kN:+.2f} kN | x={node.x_m:.3f}, y={node.y_m:.3f}, z={node.z_m:.3f} m"))

            def arrow(x, height, color):
                start = world_screen(x, y, z-height)
                end = world_screen(x, y, z)
                painter.setPen(QPen(QColor(color), 1.5))
                painter.drawLine(start, end)
                vx, vy = end.x()-start.x(), end.y()-start.y()
                norm = math.hypot(vx, vy)
                if norm > 2:
                    ux, uy = vx/norm, vy/norm
                    for sign in (-1, 1):
                        painter.drawLine(end, QPointF(end.x()-7*ux+sign*3*uy, end.y()-7*uy-sign*3*ux))
                else:
                    painter.drawEllipse(end, 3, 3)

            for a, b in state.placement.udl_intervals_m:
                painter.setPen(QPen(QColor("#777777"), 2))
                painter.drawLine(world_screen(a,y,z-2.0), world_screen(b,y,z-2.0))
                n = max(1, min(30, math.ceil((b-a)/2.5)))
                for i in range(n+1):
                    arrow(a+(b-a)*i/n, 2.0, "#777777")
            for x in state.placement.axles_m:
                arrow(x, 4.0, "#202020")
            painter.setPen(QColor("#202020"))
            painter.drawText(QRectF(self.width()-225, 15, 215, 22), Qt.AlignLeft, f"Einzellast: {LM71_P:g} kN")
            painter.drawText(QRectF(self.width()-225, 35, 215, 22), Qt.AlignLeft, f"Streckenlast: {LM71_Q:g} kN/m")
            painter.drawText(QRectF(self.width()-225, 55, 215, 22), Qt.AlignLeft, "Rot: belastete Knoten")
            painter.drawText(QRectF(self.width()-225, 75, 215, 22), Qt.AlignLeft, state.node_source)
            if self._hovered_load_label is not None:
                pt, label = self._hovered_load_label
                painter.drawText(pt + QPointF(8, -8), label)

        axis_length = min(span_x, span_y) * 0.16 if min(span_x, span_y) > 1e-6 else max(span_x, span_y) * 0.12
        axis_length = max(axis_length, max(span_x, span_y) * 0.06)
        axes = [
            ((axis_length, 0.0, 0.0), "X", QColor("#C8102E")),
            ((0.0, axis_length, 0.0), "Y", QColor("#202020")),
            ((0.0, 0.0, axis_length), "Z", QColor("#777777")),
        ]
        # Standardposition unten links. Nach dem ersten Zeichnen bleibt die
        # Position erhalten und kann mit der linken Maustaste verschoben werden.
        if self._axis_origin is None:
            self._axis_origin = QPointF(72, self.height() - 72)
            self._axis_relative_pos = QPointF(
                self._axis_origin.x() / max(self.width(), 1),
                self._axis_origin.y() / max(self.height(), 1),
            )

        # Die Position bei jedem Zeichnen auf den sichtbaren Bereich begrenzen.
        # Damit bleibt das Koordinatensystem auch nach Splitter-/Fensteränderungen
        # garantiert sichtbar.
        axis_margin = 32.0
        self._axis_origin = QPointF(
            max(
                axis_margin,
                min(self.width() - axis_margin, self._axis_origin.x()),
            ),
            max(
                axis_margin,
                min(self.height() - axis_margin, self._axis_origin.y()),
            ),
        )
        self._axis_relative_pos = QPointF(
            self._axis_origin.x() / max(self.width(), 1),
            self._axis_origin.y() / max(self.height(), 1),
        )

        axis_origin = self._axis_origin
        axis_scale = 1.0 / max(scale, 1e-9) * 15
        for vector, label, color in axes:
            end_delta = screen_xyz(tuple(v * axis_scale for v in vector)) - origin
            end = axis_origin + end_delta
            painter.setPen(QPen(color, 2.0))
            painter.drawLine(axis_origin, end)
            painter.drawText(end + QPointF(3, 3), label)
        if self.train_info:
            # Kompakte Lastfallinformationen oben links:
            # - kein "Zugmodell"-Label
            # - Modellname hervorgehoben
            # - drei Angaben pro Zeile
            model_name = str(self.train_info.get("model", "—"))
            item_groups = [
                [("N", self.train_info.get("n", "—")),
                 ("D", self.train_info.get("D", "—")),
                 ("d", self.train_info.get("d", "—"))],
                [("P", self.train_info.get("P", "—")),
                 ("Achsen", self.train_info.get("axles", "—")),
                 ("v", self.train_info.get("speed", "—"))],
            ]

            if self.train_info.get("model") == "LM71":
                item_groups = [[("P", f"{LM71_P:g} kN"), ("q", f"{LM71_Q:g} kN/m"), ("d", f"{LM71_OFFSETS[1]:g} m")],
                               [("Achsen", str(len(LM71_OFFSETS))), ("α / Φ", "1 / 1"), ("Typ", "Statisch")]]
            overlay_left = 22
            overlay_top = 22
            overlay_width = max(250, min(self.width() - (240 if self.catalog_preview else 44), 700))

            base_font = painter.font()
            base_size = max(8.0, min(11.0, self.width() * 0.009))
            value_size = max(8.5, min(12.0, self.width() * 0.010))
            title_size = max(value_size + 1.2, min(16.0, self.width() * 0.014))

            title_font = QFont(base_font)
            title_font.setBold(True)
            title_font.setPointSizeF(title_size)

            label_font = QFont(base_font)
            label_font.setBold(False)
            label_font.setPointSizeF(base_size)

            value_font = QFont(base_font)
            value_font.setBold(False)
            value_font.setPointSizeF(value_size)

            painter.setBrush(Qt.NoBrush)

            # Standalone model name on the first line
            painter.setFont(title_font)
            painter.setPen(QColor("#111111"))
            painter.drawText(
                overlay_left,
                overlay_top + painter.fontMetrics().ascent(),
                model_name,
            )

            y = overlay_top + 34
            column_width = overlay_width / 3.0
            pair_offset = min(74, column_width * 0.42)
            row_gap = 28

            for row in item_groups:
                for col, (key, value) in enumerate(row):
                    x = overlay_left + int(col * column_width)

                    painter.setFont(label_font)
                    painter.setPen(QColor("#666666"))
                    painter.drawText(
                        x,
                        y + painter.fontMetrics().ascent(),
                        str(key),
                    )

                    painter.setFont(value_font)
                    painter.setPen(QColor("#111111"))
                    painter.drawText(
                        x + pair_offset,
                        y + painter.fontMetrics().ascent(),
                        str(value),
                    )
                y += row_gap

        painter.setPen(QColor("#666666"))
        painter.drawText(
            16, self.height() - 12,
            "Linke Maustaste: Modell verschieben  ·  Koordinatensystem ziehen: verschieben  ·  "
            "Rechte Maustaste: drehen  ·  Mausrad: zoomen",
        )


class BridgePreview(QWidget):
    """Technische Vorschau des Brückenmodells und des aktuellen Lastfalls."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(280)
        self.train_name = "HSLM-A1"
        self.speed_kmh = 300.0
        self.track_name = "Gleis 1"
        self.model_name = "—"
        self.max_displacement_mm: float | None = None
        self.max_stress_mpa: float | None = None
        self.max_reaction_kN: float | None = None
        self.current_result_set = 1
        self.current_time_s = 0.0
        self.number_of_result_sets = 1
        self.current_displacement_mm: float | None = None
        self.show_deformed_shape = True

    def set_case_info(
        self,
        *,
        train_name: str,
        speed_kmh: float,
        track_name: str,
        model_name: str,
    ) -> None:
        self.train_name = train_name
        self.speed_kmh = speed_kmh
        self.track_name = track_name
        self.model_name = model_name
        self.update()

    def set_results(
        self,
        *,
        max_displacement_mm: float | None = None,
        max_stress_mpa: float | None = None,
        max_reaction_kN: float | None = None,
    ) -> None:
        self.max_displacement_mm = max_displacement_mm
        self.max_stress_mpa = max_stress_mpa
        self.max_reaction_kN = max_reaction_kN
        self.update()

    def set_current_step(
        self,
        *,
        result_set: int,
        time_s: float,
        number_of_sets: int,
        displacement_mm: float | None,
    ) -> None:
        self.current_result_set = max(1, int(result_set))
        self.current_time_s = float(time_s)
        self.number_of_result_sets = max(1, int(number_of_sets))
        self.current_displacement_mm = displacement_mm
        self.update()

    @staticmethod
    def _arch_y(
        x: float,
        *,
        left: float,
        right: float,
        deck_y: float,
        rise: float,
    ) -> float:
        t = (x - left) / max(right - left, 1.0)
        return deck_y - rise * (1.0 - (2.0 * t - 1.0) ** 2)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)

        rect = self.rect()
        painter.fillRect(rect, QColor("#FFFFFF"))

        # Dezentes technisches Raster.
        painter.setPen(QPen(QColor("#E2E2E2"), 1))
        grid = 36
        for x in range(0, rect.width(), grid):
            painter.drawLine(x, 0, x, rect.height())
        for y in range(0, rect.height(), grid):
            painter.drawLine(0, y, rect.width(), y)

        margin_x = 58
        left = float(margin_x)
        right = float(rect.width() - margin_x)
        deck_y = float(int(rect.height() * 0.66))
        rise = min(105.0, rect.height() * 0.36)

        # Titel und Status-Badge.
        painter.setFont(QFont("Segoe UI", 11, QFont.Bold))
        painter.setPen(QColor("#111827"))
        painter.drawText(18, 28, "Brückenvorschau")

        has_results = self.max_displacement_mm is not None
        badge_text = "ERGEBNISSE GELADEN" if has_results else "MODELLVORSCHAU"
        badge_width = 126 if has_results else 112
        badge_rect = rect.adjusted(
            rect.width() - badge_width - 18,
            12,
            -18,
            -(rect.height() - 36),
        )
        badge_color = QColor("#FCE8EC") if has_results else QColor("#F1F1F1")
        badge_border = QColor("#C8102E") if has_results else QColor("#B8B8B8")
        badge_text_color = QColor("#A50E27") if has_results else QColor("#333333")
        painter.setBrush(badge_color)
        painter.setPen(QPen(badge_border, 1))
        painter.drawRoundedRect(badge_rect, 9, 9)
        painter.setFont(QFont("Segoe UI", 7, QFont.Bold))
        painter.setPen(badge_text_color)
        painter.drawText(
            badge_rect,
            Qt.AlignCenter,
            badge_text,
        )

        # Lager und Widerlager.
        support_pen = QPen(QColor("#C8102E"), 3)
        painter.setPen(support_pen)
        painter.drawLine(int(left), int(deck_y), int(left - 18), int(deck_y + 28))
        painter.drawLine(int(left), int(deck_y), int(left + 18), int(deck_y + 28))
        painter.drawLine(int(right), int(deck_y), int(right - 18), int(deck_y + 28))
        painter.drawLine(int(right), int(deck_y), int(right + 18), int(deck_y + 28))

        # Fahrbahnträger.
        painter.setPen(QPen(QColor("#555555"), 5))
        painter.drawLine(int(left), int(deck_y), int(right), int(deck_y))

        # Bogen.
        arch_points: list[tuple[int, int]] = []
        segments = 120
        for index in range(segments + 1):
            x = left + (right - left) * index / segments
            y = self._arch_y(
                x,
                left=left,
                right=right,
                deck_y=deck_y,
                rise=rise,
            )
            arch_points.append((int(x), int(y)))

        painter.setPen(QPen(QColor("#C8102E"), 5))
        for point_a, point_b in zip(arch_points, arch_points[1:]):
            painter.drawLine(
                point_a[0],
                point_a[1],
                point_b[0],
                point_b[1],
            )

        # Hänger.
        painter.setPen(QPen(QColor("#A9A9A9"), 1.5))
        for index in range(1, 14):
            x = left + (right - left) * index / 14
            arch_y = self._arch_y(
                x,
                left=left,
                right=right,
                deck_y=deck_y,
                rise=rise,
            )
            painter.drawLine(
                int(x),
                int(arch_y),
                int(x),
                int(deck_y),
            )

        # Überhöhte verformte Linie, sobald Ergebnisse vorhanden sind.
        if has_results and self.show_deformed_shape:
            amplification = 17.0
            deformation_px = min(
                18.0,
                max(
                    1.5,
                    abs(
                        self.current_displacement_mm
                        if self.current_displacement_mm is not None
                        else (self.max_displacement_mm or 0.0)
                    )
                    * amplification
                    / 12.0,
                ),
            )

            deformed_points: list[tuple[int, int]] = []
            for index in range(121):
                t = index / 120
                x = left + (right - left) * t
                shape = 4.0 * t * (1.0 - t)
                y = deck_y + deformation_px * shape
                deformed_points.append((int(x), int(y)))

            painter.setPen(
                QPen(
                    QColor("#E25353"),
                    2,
                    Qt.DashLine,
                )
            )
            for point_a, point_b in zip(
                deformed_points,
                deformed_points[1:],
            ):
                painter.drawLine(
                    point_a[0],
                    point_a[1],
                    point_b[0],
                    point_b[1],
                )

        # Vereinfachter Zug auf dem gewählten Gleis.
        train_y = deck_y - 17
        car_width = max(22, int((right - left) / 18))
        car_height = 12
        step_fraction = (
            (self.current_result_set - 1)
            / max(self.number_of_result_sets - 1, 1)
        )
        train_start = int(
            left - 5 * (car_width + 3)
            + (right - left + 10 * (car_width + 3)) * step_fraction
        )

        painter.setPen(QPen(QColor("#3C4351"), 1))
        painter.setBrush(QColor("#C8C8C8"))
        for car_index in range(5):
            x = train_start + car_index * (car_width + 3)
            painter.drawRoundedRect(
                x,
                int(train_y - car_height),
                car_width,
                car_height,
                3,
                3,
            )
            painter.setBrush(QColor("#C8102E"))
            painter.drawEllipse(
                x + 4,
                int(train_y - 1),
                3,
                3,
            )
            painter.drawEllipse(
                x + car_width - 7,
                int(train_y - 1),
                3,
                3,
            )
            painter.setBrush(QColor("#C8C8C8"))

        # Maßlinie.
        dimension_y = int(deck_y + 43)
        painter.setPen(QPen(QColor("#777777"), 1))
        painter.drawLine(int(left), dimension_y, int(right), dimension_y)
        painter.drawLine(int(left), dimension_y - 4, int(left), dimension_y + 4)
        painter.drawLine(int(right), dimension_y - 4, int(right), dimension_y + 4)

        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor("#555555"))
        painter.drawText(
            int((left + right) / 2 - 38),
            dimension_y - 5,
            "Modellspannweite",
        )

        # Legende.
        legend_y = rect.height() - 48
        painter.setPen(QPen(QColor("#C8102E"), 3))
        painter.drawLine(18, legend_y, 42, legend_y)
        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor("#333333"))
        painter.drawText(48, legend_y + 4, "Unverformt")

        if has_results:
            painter.setPen(QPen(QColor("#E25353"), 2, Qt.DashLine))
            painter.drawLine(112, legend_y, 136, legend_y)
            painter.setPen(QColor("#333333"))
            painter.drawText(142, legend_y + 4, "Verformt (überhöht)")

        # Lastfall- und Ergebnisinformationen.
        info_text = (
            f"{self.train_name}  ·  {self.speed_kmh:.1f} km/h  ·  "
            f"{self.track_name}  ·  {self.model_name}  ·  "
            f"Set {self.current_result_set}/{self.number_of_result_sets}  ·  "
            f"t = {self.current_time_s:.4f} s"
        )
        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor("#555555"))
        painter.drawText(
            18,
            rect.height() - 16,
            info_text,
        )

        if has_results:
            result_text = (
                f"wmax = {self.max_displacement_mm:.3f} mm"
                if self.max_displacement_mm is not None
                else ""
            )
            if self.max_stress_mpa is not None:
                result_text += (
                    f"   σmax = {self.max_stress_mpa:.1f} MPa"
                )
            if self.max_reaction_kN is not None:
                result_text += (
                    f"   Rmax = {self.max_reaction_kN:.1f} kN"
                )

            painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
            painter.setPen(QColor("#1A1A1A"))
            painter.drawText(
                rect.width() - 335,
                rect.height() - 16,
                result_text,
            )


class TimeHistoryPlotWidget(QWidget):
    """2D-Zeitverlaufsansicht mit optionalem Dynamik-/Statikvergleich."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(330)
        self.setMouseTracking(True)
        self._title = "Zeitverlauf"
        self._y_label = "Wert"
        self._x_label = "Zeit [s]"
        self._series: list[dict] = []
        self._info_lines: list[str] = []
        self._chart_metadata: dict = {}
        self._hover_pos: QPointF | None = None
        self._plot_rect: QRectF | None = None
        self._plot_t_min: float | None = None
        self._plot_t_max: float | None = None
        self._plot_v_min: float | None = None
        self._plot_v_max: float | None = None

    def clear_plot(self) -> None:
        self._series = []
        self._info_lines = []
        self._chart_metadata = {}
        self._hover_pos = None
        self.update()

    def has_valid_plot(self) -> bool:
        """True, wenn die aktuell dargestellte Grafik exportierbare Rohdaten besitzt."""
        return any(
            bool(entry.get("times"))
            and len(entry.get("times", [])) == len(entry.get("values", []))
            for entry in self._series
        )

    def current_chart_payload(self) -> dict | None:
        """Liefert exakt die aktuell gezeichneten Rohdaten plus Metadaten.

        Es werden weder Hüllkurven neu berechnet noch Daten aus Pixeln/Screenshots
        rekonstruiert. Die zurückgegebenen Arrays sind Kopien der Werte, die
        ``paintEvent`` tatsächlich verwendet.
        """
        if not self.has_valid_plot():
            return None
        return {
            "title": self._title,
            "x_label": self._x_label,
            "y_label": self._y_label,
            "info_lines": list(self._info_lines),
            "metadata": dict(self._chart_metadata),
            "series": [
                {
                    "label": str(entry.get("label", "Ergebnis")),
                    "times": list(entry.get("times", [])),
                    "values": list(entry.get("values", [])),
                    "metadata": dict(entry.get("metadata") or {}),
                }
                for entry in self._series
                if entry.get("times")
                and len(entry.get("times", [])) == len(entry.get("values", []))
            ],
        }

    @staticmethod
    def _export_number(value) -> str:
        if value is None or value == "":
            return ""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        if not math.isfinite(number):
            return str(number)
        # 17 signifikante Stellen erhalten einen IEEE-754-double verlustfrei.
        return format(number, ".17g")

    def export_png(self, file_path: Path, *, scale: float = 3.0) -> Path:
        """Rendert die aktuelle Grafik hochauflösend ohne Hover-Overlay."""
        if not self.has_valid_plot():
            raise ValueError("Keine gültige Grafik zum Exportieren vorhanden.")
        file_path = Path(file_path)
        scale = max(1.0, float(scale))
        width = max(1, int(round(self.width() * scale)))
        height = max(1, int(round(self.height() * scale)))
        image = QImage(width, height, QImage.Format_ARGB32)
        image.fill(QColor("#F4F4F4"))
        old_hover = self._hover_pos
        self._hover_pos = None
        try:
            painter = QPainter(image)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.scale(scale, scale)
            self.render(painter, QPoint(0, 0))
            painter.end()
        finally:
            self._hover_pos = old_hover
        if not image.save(str(file_path), "PNG"):
            raise OSError(f"PNG konnte nicht gespeichert werden: {file_path}")
        return file_path

    def export_csv(self, file_path: Path) -> Path:
        """Exportiert exakt die aktuell gezeichneten Kurvendaten als UTF-8-BOM CSV."""
        payload = self.current_chart_payload()
        if payload is None:
            raise ValueError("Keine gültige Grafik zum Exportieren vorhanden.")

        chart_meta = dict(payload.get("metadata") or {})
        is_convergence = str(payload.get("x_label", "")).strip().startswith("Δt")
        quantity = str(chart_meta.get("quantity", "")).strip().lower()
        if quantity not in {"uz", "az"}:
            y_label = str(payload.get("y_label", "")).lower()
            quantity = "az" if "az" in y_label else "uz"

        if quantity == "az":
            value_column = "Az_peak_m_s2" if is_convergence else "Az_m_s2"
        else:
            value_column = "Uz_peak_mm" if is_convergence else "Uz_mm"
        is_speed = str(payload.get("x_label", "")).startswith("Geschwindigkeit")
        x_column = "dt_s" if is_convergence else "velocity_kmh" if is_speed else "time_s"
        if is_speed: value_column = "Az_peak_m_s2" if quantity == "az" else "Uz_peak_mm"

        fieldnames = [
            "train_model",
            "speed_kmh",
            "track",
            "node_id",
            "analysis_type",
            "quantity",
            "unit",
            "source_file",
            "result_series",
            "acceleration_source",
            x_column,
            value_column,
        ]
        file_path = Path(file_path)
        with file_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore", delimiter=";")
            writer.writeheader()
            for entry in payload.get("series", []):
                meta = dict(chart_meta)
                meta.update(entry.get("metadata") or {})
                row_base = {
                    "train_model": meta.get("train_model", ""),
                    "speed_kmh": self._export_number(meta.get("speed_kmh")),
                    "track": meta.get("track", ""),
                    "node_id": str(int(meta["node_id"])) if meta.get("node_id") not in (None, "") else "",
                    "analysis_type": meta.get("analysis_type", ""),
                    "quantity": meta.get("quantity", chart_meta.get("quantity", quantity.upper())),
                    "unit": meta.get("unit", chart_meta.get("unit", "")),
                    "source_file": meta.get("source_file", chart_meta.get("source_file", "")),
                    "result_series": meta.get("result_series", ""),
                    "acceleration_source": meta.get("acceleration_source", ""),
                }
                for i,(x_value, y_value) in enumerate(zip(entry.get("times", []), entry.get("values", []))):
                    row = dict(row_base)
                    sources = meta.get("source_files",[])
                    if is_speed:
                        row["speed_kmh"] = self._export_number(x_value)
                        if i < len(sources): row["source_file"] = sources[i]
                    row[x_column] = self._export_number(x_value)
                    row[value_column] = self._export_number(y_value)
                    writer.writerow(row)
        return file_path

    def set_series(
        self,
        *,
        title: str,
        y_label: str,
        times: list[float],
        values: list[float],
        info_lines: list[str] | None = None,
        accent: QColor | None = None,
        x_label: str = "Zeit [s]",
        label: str = "Ergebnis",
        metadata: dict | None = None,
        series_metadata: dict | None = None,
    ) -> None:
        self.set_series_collection(
            title=title,
            y_label=y_label,
            x_label=x_label,
            series=[{
                "label": label,
                "times": times,
                "values": values,
                "color": accent or QColor("#C8102E"),
                "dash": False,
                "metadata": dict(series_metadata or {}),
            }],
            info_lines=info_lines,
            metadata=metadata,
        )

    def set_series_collection(
        self,
        *,
        title: str,
        y_label: str,
        series: list[dict],
        info_lines: list[str] | None = None,
        x_label: str = "Zeit [s]",
        metadata: dict | None = None,
    ) -> None:
        cleaned: list[dict] = []
        for entry in series:
            times = [float(v) for v in entry.get("times", [])]
            values = [float(v) for v in entry.get("values", [])]
            if not times or len(times) != len(values):
                continue
            cleaned.append({
                "label": str(entry.get("label", "Ergebnis")),
                "times": times,
                "values": values,
                "color": entry.get("color") or QColor("#C8102E"),
                "dash": bool(entry.get("dash", False)),
                "metadata": dict(entry.get("metadata") or {}),
            })
        self._title = title
        self._y_label = y_label
        self._x_label = x_label
        self._series = cleaned
        self._info_lines = list(info_lines or [])
        self._chart_metadata = dict(metadata or {})
        self._hover_pos = None
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor("#F4F4F4"))

        outer = self.rect().adjusted(0, 0, -1, -1)
        painter.setPen(QPen(QColor("#D0D0D0"), 1))
        painter.drawRoundedRect(outer, 12, 12)

        painter.setPen(QColor("#111827"))
        painter.setFont(QFont("Segoe UI", 11, QFont.Bold))
        painter.drawText(18, 28, self._title)

        if not self._series:
            painter.setFont(QFont("Segoe UI", 10))
            painter.setPen(QColor("#555555"))
            painter.drawText(
                self.rect().adjusted(0, 16, 0, 0),
                Qt.AlignCenter,
                "Kein Zeitverlauf verfügbar",
            )
            return

        info_top = 42
        for idx, line in enumerate(self._info_lines[:3]):
            painter.setFont(QFont("Segoe UI", 8))
            painter.setPen(QColor("#555555"))
            painter.drawText(18, info_top + idx * 16, line)

        # Legende rechts oben.
        legend_x = max(210, self.width() - 310)
        for idx, entry in enumerate(self._series):
            y = 28 + idx * 18
            pen = QPen(entry["color"], 2.2)
            if entry["dash"]:
                pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            painter.drawLine(legend_x, y - 4, legend_x + 24, y - 4)
            painter.setPen(QColor("#333333"))
            painter.setFont(QFont("Segoe UI", 8))
            painter.drawText(legend_x + 31, y, entry["label"])

        left = 72
        right = 24
        top = max(102, 42 + len(self._series)*18)
        bottom = 52
        plot = QRectF(
            left,
            top,
            max(80.0, self.width() - left - right),
            max(80.0, self.height() - top - bottom),
        )

        painter.setPen(QPen(QColor("#E2E2E2"), 1))
        grid_count = 5
        for i in range(grid_count + 1):
            x = plot.left() + plot.width() * i / grid_count
            y = plot.top() + plot.height() * i / grid_count
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))

        painter.setPen(QPen(QColor("#333333"), 1.4))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        painter.drawLine(plot.bottomLeft(), plot.topLeft())

        all_times = [v for entry in self._series for v in entry["times"]]
        all_values = [v for entry in self._series for v in entry["values"]]
        t_min = min(all_times)
        t_max = max(all_times)
        if abs(t_max - t_min) < 1e-12:
            t_max = t_min + 1.0

        v_min = min(all_values)
        v_max = max(all_values)
        if abs(v_max - v_min) < 1e-12:
            pad = abs(v_max) * 0.05 if abs(v_max) > 1e-12 else 1.0
            v_min -= pad
            v_max += pad
        else:
            pad = (v_max - v_min) * 0.08
            v_min -= pad
            v_max += pad

        # Aktuelle Achsengeometrie für die leichte Hover-Abfrage merken.
        self._plot_rect = QRectF(plot)
        self._plot_t_min = float(t_min)
        self._plot_t_max = float(t_max)
        self._plot_v_min = float(v_min)
        self._plot_v_max = float(v_max)

        def map_point(time_value: float, result_value: float) -> QPointF:
            x = plot.left() + (time_value - t_min) / (t_max - t_min) * plot.width()
            y = plot.bottom() - (result_value - v_min) / (v_max - v_min) * plot.height()
            return QPointF(x, y)

        painter.setFont(QFont("Segoe UI", 8))
        painter.setPen(QColor("#666666"))
        for i in range(grid_count + 1):
            tx = t_min + (t_max - t_min) * i / grid_count
            px = plot.left() + plot.width() * i / grid_count
            painter.drawText(QRectF(px - 26, plot.bottom() + 6, 52, 16), Qt.AlignCenter, f"{tx:.3f}")

            tv = v_max - (v_max - v_min) * i / grid_count
            py = plot.top() + plot.height() * i / grid_count
            painter.drawText(QRectF(8, py - 8, left - 16, 16), Qt.AlignRight | Qt.AlignVCenter, f"{tv:.3f}")

        painter.save()
        painter.translate(18, plot.center().y())
        painter.rotate(-90)
        painter.setPen(QColor("#555555"))
        painter.drawText(QRectF(-90, -14, 180, 20), Qt.AlignCenter, self._y_label)
        painter.restore()
        painter.drawText(QRectF(plot.left(), self.height() - 28, plot.width(), 18), Qt.AlignCenter, self._x_label)

        for series_index, entry in enumerate(self._series):
            polyline = [
                map_point(t, v)
                for t, v in zip(entry["times"], entry["values"])
            ]
            pen = QPen(entry["color"], 2.2)
            if entry["dash"]:
                pen.setStyle(Qt.DashLine)
            painter.setPen(pen)
            for a, b in zip(polyline, polyline[1:]):
                painter.drawLine(a, b)

            if polyline:
                is_dt_axis = self._x_label.strip().startswith("Δt")
                if is_dt_axis:
                    # Für eine Konvergenzkurve ist der feinste Δt-Punkt die
                    # relevante Referenz, nicht das betragsmäßig größte Ergebnis.
                    peak_index = min(
                        range(len(entry["times"])),
                        key=lambda idx: entry["times"][idx],
                    )
                else:
                    peak_index = max(
                        range(len(entry["values"])),
                        key=lambda idx: abs(entry["values"][idx]),
                    )
                peak_point = polyline[peak_index]
                painter.setPen(Qt.NoPen)
                painter.setBrush(entry["color"])
                painter.drawEllipse(peak_point, 4.0, 4.0)
                # Den maßgebenden Wert jeder Kurve direkt markieren. Bei
                # Vergleichskurven werden die Texte leicht gegeneinander
                # versetzt, damit Dynamik und Statik lesbar bleiben.
                painter.setPen(QPen(entry["color"], 1))
                painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
                unit = self._y_label.split("[", 1)[1].rstrip("]") if "[" in self._y_label else ""
                if len(self._series) == 1:
                    x_name = "Δt" if self._x_label.strip().startswith("Δt") else "v" if self._x_label.startswith("Geschwindigkeit") else "t"
                    prefix = "Feinst" if x_name == "Δt" else "Peak"
                    decimals = 6 if x_name == "Δt" else 2 if x_name == "v" else 4
                    axis_unit = "km/h" if x_name == "v" else "s"
                    label_text = (
                        f"{prefix}: {x_name} = {entry['times'][peak_index]:.{decimals}f} {axis_unit}\n"
                        f"{entry['values'][peak_index]:.4f} {unit}"
                    ).strip()
                    dx, dy, width, height = 8, -18, 205, 36
                else:
                    short_label = entry["label"] if self._chart_metadata.get("chart_type", "").startswith("damping_") else entry["label"].split(" · ", 1)[0]
                    label_text = (
                        f"{short_label}: {entry['values'][peak_index]:.4f} {unit}"
                    ).strip()
                    dx = 8
                    dy = -22 if series_index % 2 == 0 else 8
                    width, height = 205, 20
                label_rect = QRectF(
                    peak_point.x() + dx,
                    peak_point.y() + dy,
                    width,
                    height,
                )
                # Beschriftung innerhalb der Zeichenfläche halten.
                if label_rect.right() > plot.right():
                    label_rect.moveRight(peak_point.x() - 8)
                if label_rect.top() < plot.top():
                    label_rect.moveTop(plot.top() + 2)
                if label_rect.bottom() > plot.bottom():
                    label_rect.moveBottom(plot.bottom() - 2)
                painter.drawText(
                    label_rect,
                    Qt.AlignLeft | Qt.AlignVCenter,
                    label_text,
                )

        self._draw_hover_overlay(
            painter=painter,
            plot=plot,
            t_min=t_min,
            t_max=t_max,
            v_min=v_min,
            v_max=v_max,
        )

    @staticmethod
    def _nearest_index(values: list[float], target: float) -> int:
        """O(log n): Index des zeitlich nächsten Datenpunkts."""
        if not values:
            return 0
        pos = bisect.bisect_left(values, target)
        if pos <= 0:
            return 0
        if pos >= len(values):
            return len(values) - 1
        before = pos - 1
        return pos if abs(values[pos] - target) < abs(values[before] - target) else before

    def _draw_hover_overlay(
        self,
        *,
        painter: QPainter,
        plot: QRectF,
        t_min: float,
        t_max: float,
        v_min: float,
        v_max: float,
    ) -> None:
        """Zeigt einen magnetisch auf echte Datenpunkte einrastenden Hover-Cursor.

        Der Mauszeiger bestimmt nur, *welcher* Datenpunkt ausgewählt wird.
        Kreuzlinie, Marker und Tooltip verwenden anschließend ausschließlich
        die exakten gespeicherten x-/y-Werte dieses Datenpunkts. Dadurch werden
        bei diskreten Δt-Konvergenzkurven keine interpolierten bzw. nur aus der
        Mausposition abgeleiteten Werte mehr angezeigt.
        """
        pos = self._hover_pos
        if pos is None or not plot.contains(pos):
            return
        if t_max <= t_min or v_max <= v_min or not self._series:
            return

        # Die Mausposition dient nur zur Auswahl des nächstgelegenen realen
        # x-Werts. Die erste sichtbare Kurve ist die Referenz für die
        # magnetische Einrastposition. Bei Vergleichskurven liegen die
        # Zeit-/Δt-Stützstellen normalerweise identisch.
        target_t = t_min + (pos.x() - plot.left()) / plot.width() * (t_max - t_min)
        anchor_entry = next(
            (entry for entry in self._series if entry.get("times")),
            None,
        )
        if anchor_entry is None:
            return

        anchor_times = anchor_entry["times"]
        anchor_values = anchor_entry["values"]
        anchor_idx = self._nearest_index(anchor_times, target_t)
        snap_t = float(anchor_times[anchor_idx])
        anchor_value = float(anchor_values[anchor_idx])

        snap_x = plot.left() + (snap_t - t_min) / (t_max - t_min) * plot.width()
        anchor_y = plot.bottom() - (anchor_value - v_min) / (v_max - v_min) * plot.height()
        anchor_point = QPointF(snap_x, anchor_y)

        # Kreuzlinie rastet exakt am gespeicherten Datenpunkt ein. Bei nur
        # einer Kurve wird zusätzlich eine dezente horizontale Hilfslinie
        # gezeichnet, wodurch das Einrasten visuell klar erkennbar ist.
        guide_pen = QPen(QColor("#9A9A9A"), 1, Qt.DashLine)
        painter.setPen(guide_pen)
        painter.drawLine(QPointF(snap_x, plot.top()), QPointF(snap_x, plot.bottom()))
        if len(self._series) == 1:
            painter.setPen(QPen(QColor("#C4C4C4"), 1, Qt.DashLine))
            painter.drawLine(QPointF(plot.left(), anchor_y), QPointF(plot.right(), anchor_y))

        rows: list[tuple[str, float, float, QColor, QPointF]] = []
        for entry in self._series:
            times = entry["times"]
            values = entry["values"]
            # Nicht erneut auf die freie Mausposition beziehen: alle Kurven
            # werden zum bereits eingerasteten x-Wert abgefragt.
            idx = self._nearest_index(times, snap_t)
            t_val = float(times[idx])
            value = float(values[idx])
            point_x = plot.left() + (t_val - t_min) / (t_max - t_min) * plot.width()
            point_y = plot.bottom() - (value - v_min) / (v_max - v_min) * plot.height()
            point = QPointF(point_x, point_y)

            # Deutlicher aktiver Marker: weißer Außenring + farbiger Kern.
            painter.setPen(QPen(QColor("#FFFFFF"), 2.0))
            painter.setBrush(entry["color"])
            painter.drawEllipse(point, 6.0, 6.0)
            painter.setPen(Qt.NoPen)
            painter.setBrush(entry["color"])
            painter.drawEllipse(point, 3.5, 3.5)
            rows.append((entry["label"], t_val, value, entry["color"], point))

        if not rows:
            return

        unit = self._y_label.split("[", 1)[1].rstrip("]") if "[" in self._y_label else ""
        x_name = "Δt" if self._x_label.strip().startswith("Δt") else "v" if self._x_label.startswith("Geschwindigkeit") else "t"
        x_decimals = 6 if x_name == "Δt" else 2 if x_name == "v" else 4
        axis_unit = "km/h" if x_name == "v" else "s"

        # Wichtig: kein ≈ mehr. Angezeigt wird der exakte gespeicherte
        # Datenpunkt, nicht die kontinuierliche Mauskoordinate.
        lines = [f"{x_name} = {snap_t:.{x_decimals}f} {axis_unit}"]
        for label, t_val, value, _color, _point in rows:
            short_label = label if self._chart_metadata.get("chart_type", "").startswith("damping_") else label.split(" · ", 1)[0]
            suffix = f" {unit}" if unit else ""
            if abs(t_val - snap_t) <= max(1e-12, abs(snap_t) * 1e-9):
                lines.append(f"{short_label}: {value:.4f}{suffix}")
            else:
                lines.append(
                    f"{short_label}: {value:.4f}{suffix}  "
                    f"({x_name}={t_val:.{x_decimals}f} {axis_unit})"
                )

        painter.setFont(QFont("Segoe UI", 8))
        fm = painter.fontMetrics()
        text_width = max(fm.horizontalAdvance(line) for line in lines)
        line_h = fm.height()
        box_w = min(max(175, text_width + 24), 360)
        box_h = len(lines) * line_h + 18

        # Tooltip folgt dem eingerasteten Punkt und bleibt dadurch beim kleinen
        # Bewegen der Maus stabil, solange derselbe Datenpunkt aktiv ist.
        box_x = anchor_point.x() + 14
        box_y = anchor_point.y() - box_h - 12
        if box_x + box_w > plot.right() - 4:
            box_x = anchor_point.x() - box_w - 14
        if box_x < plot.left() + 4:
            box_x = plot.left() + 4
        if box_y < plot.top() + 4:
            box_y = anchor_point.y() + 14
        if box_y + box_h > plot.bottom() - 4:
            box_y = plot.bottom() - box_h - 4

        box = QRectF(box_x, box_y, box_w, box_h)
        painter.setPen(QPen(QColor("#B8B8B8"), 1))
        painter.setBrush(QColor(255, 255, 255, 245))
        painter.drawRoundedRect(box, 7, 7)

        text_y = box.top() + 6 + line_h
        for row_index, line in enumerate(lines):
            if row_index == 0:
                painter.setPen(QColor("#555555"))
                painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
            else:
                painter.setPen(rows[row_index - 1][3])
                painter.setFont(QFont("Segoe UI", 8))
            painter.drawText(QPointF(box.left() + 10, text_y), line)
            text_y += line_h

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        plot = self._plot_rect
        if plot is not None and plot.contains(pos) and self._series:
            self._hover_pos = QPointF(pos)
        else:
            self._hover_pos = None
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_pos = None
        self.update()
        super().leaveEvent(event)


class ResultCard(QFrame):
    """Karte für einen einzelnen Ergebniswert."""

    clicked = Signal()
    doubleClicked = Signal()

    def __init__(self, title: str, unit: str) -> None:
        super().__init__()
        self.setObjectName("resultCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(
            "Einmal klicken: Ergebnis auswählen. "
            "Doppelklicken: zum maßgebenden Ergebnissatz springen."
        )
        self.setProperty("selected", False)
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(max(180, QApplication.doubleClickInterval() - 40))
        self._click_timer.timeout.connect(self.clicked.emit)
        self.setMinimumHeight(104)
        self.setMaximumHeight(118)
        self.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Fixed,
        )

        layout = QVBoxLayout(self)
        self.content_layout = layout
        layout.setContentsMargins(13, 10, 13, 10)
        layout.setSpacing(3)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("resultTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setMinimumHeight(24)
        self.title_label.setAlignment(
            Qt.AlignLeft | Qt.AlignVCenter
        )

        self.value_label = QLabel("—")
        self.value_label.setObjectName("resultValue")
        self.value_label.setMinimumHeight(26)
        self.value_label.setAlignment(
            Qt.AlignLeft | Qt.AlignVCenter
        )

        unit_label = QLabel(unit)
        unit_label.setObjectName("resultUnit")
        unit_label.setMinimumHeight(15)
        unit_label.setAlignment(
            Qt.AlignLeft | Qt.AlignVCenter
        )

        self.detail_label = QLabel("Set —  ·  t = — s")
        self.detail_label.setObjectName("resultDetail")
        self.detail_label.setMinimumHeight(15)
        self.detail_label.setAlignment(
            Qt.AlignLeft | Qt.AlignVCenter
        )
        self.detail_label.setToolTip(
            "Ergebnissatz und Zeitpunkt des Maximums"
        )

        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)
        self.unit_label = unit_label
        self._unit = unit
        layout.addWidget(unit_label)
        layout.addWidget(self.detail_label)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._click_timer.start()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._click_timer.stop()
            self.doubleClicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", bool(selected))
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def set_selector_widget(self, widget: QWidget) -> None:
        """Bindet einen kompakten Ergebniswahlschalter direkt in die Karte ein."""
        widget.setObjectName("resultDisplacementCombo")
        widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        widget.setFixedHeight(32)
        self.content_layout.insertWidget(1, widget)
        self.setMinimumHeight(140)
        self.setMaximumHeight(154)

    def set_title(self, title: str) -> None:
        self.title_label.setText(title)

    def set_value(self, value: str) -> None:
        self.value_label.setText(value)

    def set_beam_section(self, section: str | None) -> None:
        self.unit_label.setText(f"{self._unit}  ·  Element {section}" if section else self._unit)
        self.unit_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse if section else Qt.NoTextInteraction
        )
        self.unit_label.setToolTip(
            "Element-ID und I/J-Ende; für LM71 in „Balkenschnitte“ übernehmen."
            if section else ""
        )

    def set_peak_location(
        self,
        result_set: int | None,
        time_s: float | None,
    ) -> None:
        if result_set is None or time_s is None:
            self.detail_label.setText("Set —  ·  t = — s")
        else:
            self.detail_label.setText(
                f"Set {result_set}  ·  t = {time_s:.4f} s"
            )


class BridgeToolWindow(QMainWindow):
    # Keep the original internal IDs (0 model, 1 modal, 2 analysis, 3 results).
    WORKFLOW_ORDER = (0, 1, 2, 3)
    WORKFLOW_TITLES = {0: "MODELL", 1: "MODAL", 2: "ANALYSE", 3: "ERGEBNISSE"}
    modal_run_requested = Signal(dict)
    mode_shape_requested = Signal(int, str)
    mapdl_run_requested = Signal(dict)
    auto_scan_requested = Signal(dict)
    batch_scan_requested = Signal(dict)
    analysis_stop_requested = Signal()
    results_read_requested = Signal(dict)
    excel_export_requested = Signal(dict)
    animation_export_requested = Signal(dict)
    report_chart_requested = Signal(str)
    mapdl_open_result_requested = Signal()
    dt_convergence_chart_requested = Signal(str)
    convergence_archive_requested = Signal(dict)
    result_cleanup_requested = Signal()
    result_card_selected = Signal(str)
    result_step_changed = Signal(int)
    damping_changed = Signal()
    result_series_comparison_requested = Signal()

    def __init__(self) -> None:
        super().__init__()

        self.setWindowTitle("BridgeTool")
        self.setWindowIcon(QIcon(str(resource_root() / "icons" / "BridgeTool.ico")))
        self.resize(1480, 920)
        self.setMinimumSize(1240, 800)

        self.settings = QSettings(
            "BridgeTool",
            "BridgeTool",
        )
        self._modal_rows: list[tuple[int, float]] = []
        self._modal_model_hash = ""
        self._damping_calibration = None
        self._damping_model_hash = ""
        self._model_preview_widgets: list[ModelGeometryPreview] = []
        self._mesh_preview_timer = QTimer(self)
        self._mesh_preview_timer.setSingleShot(True)
        self._mesh_preview_timer.setInterval(300)
        self._mesh_preview_timer.timeout.connect(self._auto_load_model_mesh)
        self._real_mesh_source = ""
        self._real_mesh_identity = None
        self._mesh_preview_status = ""

        self._modal_result_directory = ""
        self._shutdown_handler: Callable[[], bool] | None = None
        self._modal_characteristics_by_mode: dict[int, ModeCharacteristic] = {}
        self._modal_mass_component = "Z"
        self._modal_displacement_component = "Z"
        self._current_model_overlay_info: dict[str, str] = {}
        # Erweiterte Analysekonfiguration. Die Einzelmodell-Auswahl bleibt
        # für Vorschau/Einzelfall erhalten; Serienanalysen verwenden diese
        # separate Mehrfachauswahl.
        self._selected_trains: list[str] = ["HSLM-A1"]
        self._result_checkboxes: dict[str, QCheckBox] = {}
        # Zwei fachlich getrennte Analyse-Workflows:
        #  - cases: vorgegebene Lastfälle/Serien
        #  - search: adaptive Zugmodellanalyse zur Ermittlung maßgebender Geschwindigkeiten
        self._analysis_workflow_mode = "cases"
        self._analysis_running = False
        self._analysis_paused = False
        self._analysis_stop_pending = False

        self.result_timer = QTimer(self)
        self.result_timer.setInterval(45)
        self.result_timer.timeout.connect(
            self._advance_result_animation
        )

        self.load_timer = QTimer(self)
        self.load_timer.setInterval(35)
        self.load_timer.timeout.connect(
            self._advance_load_animation
        )
        self._load_visualization_case: LoadCase | None = None

        self._queue_persistence_ready = False
        self._queue_storage_path = project_root() / "analysis_queue.json"
        self._build_ui()
        self._apply_speed_expression(show_error=False, normalize=True)
        self._connect_signals()
        self._apply_style()
        QApplication.instance().installEventFilter(self)
        QTimer.singleShot(0, self._apply_all_dark_title_bars)
        self._restore_last_paths()
        self._restore_saved_analysis_queue()
        self._update_summary()
        self._update_model_overlay_info()
        self._update_train_batch_button()
        self._update_analysis_workload()

        self.append_log("BridgeTool wurde gestartet.")
        self.set_status("Bereit", 0)

    @staticmethod
    def _apply_dark_title_bar(window: QWidget) -> None:
        """Setzt unter Windows eine schwarze native Titelleiste."""
        if not sys.platform.startswith("win"):
            return

        try:
            import ctypes
            from ctypes import wintypes

            hwnd = wintypes.HWND(int(window.winId()))
            dwm = ctypes.windll.dwmapi

            enabled = ctypes.c_int(1)
            # Windows 11 verwendet Attribut 20, ältere Windows-10-Builds 19.
            result = dwm.DwmSetWindowAttribute(
                hwnd,
                20,
                ctypes.byref(enabled),
                ctypes.sizeof(enabled),
            )
            if result != 0:
                dwm.DwmSetWindowAttribute(
                    hwnd,
                    19,
                    ctypes.byref(enabled),
                    ctypes.sizeof(enabled),
                )

            for attribute, colour in (
                (34, 0x00000000),  # Rahmen
                (35, 0x00000000),  # Titelleiste
                (36, 0x00FFFFFF),  # Titeltext
            ):
                colour_value = ctypes.c_uint(colour)
                dwm.DwmSetWindowAttribute(
                    hwnd,
                    attribute,
                    ctypes.byref(colour_value),
                    ctypes.sizeof(colour_value),
                )
        except (AttributeError, OSError, TypeError, ValueError):
            # Auf nicht unterstützten Windows-Versionen bleibt die
            # systemseitig gewählte Titelleistenfarbe erhalten.
            return

    def eventFilter(self, watched, event):
        if sys.platform.startswith("win") and event.type() == QEvent.Show and isinstance(watched, (QDialog, QMainWindow)) and watched.isWindow():
            # Native windows may receive their final HWND only at Show.
            def apply_title():
                try:
                    if watched.isVisible():
                        self._apply_dark_title_bar(watched)
                except RuntimeError:
                    pass  # Qt may have deleted a short-lived dialog.
            QTimer.singleShot(0, apply_title)
        return super().eventFilter(watched, event)

    def _apply_all_dark_title_bars(self) -> None:
        self._apply_dark_title_bar(self)

    def _build_ui(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)

        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        analysis_page = self._build_analysis_page()
        result_page = self._build_workspace()

        # Existing work areas become a dock-like panel in the main window.
        self.page_stack = QStackedWidget()
        self.page_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.page_stack.addWidget(self._build_model_page())
        self.page_stack.addWidget(self._build_modal_page())
        self.page_stack.addWidget(analysis_page)
        self.page_stack.addWidget(result_page)
        self._active_workflow_id = 0
        self._build_workflow_panel()

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_workflow_navigation())

        work_container = QWidget()
        work_container_layout = QVBoxLayout(work_container)
        work_container_layout.setContentsMargins(10, 10, 10, 10)
        work_container_layout.setSpacing(10)

        model_row = QHBoxLayout()
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(10)

        fixed_preview_card, self.model_geometry_preview = (
            self._build_shared_model_preview_card(show_controls=True)
        )
        fixed_preview_card.setObjectName("fixedPreviewCard")
        fixed_preview_card.setMinimumWidth(260)
        fixed_preview_card.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Expanding,
        )

        # Two columns: Navigator / workspace.
        # The left column alone is vertically split; the log never spans the model.
        protocol_panel = self._build_main_protocol_panel()
        self.sidebar_splitter = QSplitter(Qt.Vertical)
        self.sidebar_splitter.setObjectName("sidebarSplitter")
        self.sidebar_splitter.setChildrenCollapsible(False)
        self.sidebar_splitter.setHandleWidth(6)
        self.sidebar_splitter.addWidget(self.workflow_panel)
        self.sidebar_splitter.addWidget(protocol_panel)
        self.sidebar_splitter.setStretchFactor(0, 1)
        self.sidebar_splitter.setStretchFactor(1, 0)
        self.sidebar_splitter.setSizes([540, 180])

        self._merge_load_summary()
        self.main_splitter = QSplitter(Qt.Horizontal)
        self.main_splitter.setObjectName("mainSplitter")
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(6)
        self.main_splitter.splitterMoved.connect(lambda *_: self._resize_report_result_cards() if getattr(self, "_report_overview_active", False) else None)
        self.main_splitter.addWidget(self.sidebar_splitter)
        self.main_splitter.addWidget(fixed_preview_card)
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setSizes([345, 1140])
        for splitter, key in (
            (self.main_splitter, "layout/main_splitter_state_workflow4_two_columns_v1"),
            (self.sidebar_splitter, "layout/protocol_splitter_state_workflow5_left"),
        ):
            state = self.settings.value(key)
            if state:
                splitter.restoreState(state)
        self._update_workflow_title(0)

        model_row.addWidget(self.main_splitter, 1)
        work_container_layout.addLayout(model_row, 1)
        body.addWidget(work_container, 1)
        root_layout.addLayout(body, 1)
        root_layout.addWidget(self._build_status_bar())
        self.load_control_frame.hide()
        self.preview_stack.currentChanged.connect(self._sync_view_toolbar)
        self.model_geometry_preview.beam_selection_changed.connect(self._sync_view_toolbar)
        self.load_catalog_preview.beam_selection_changed.connect(self._sync_view_toolbar)
        self._sync_view_toolbar()

    def _build_workflow_panel(self) -> None:
        """One shared, collapsible work area; the model stays visible beside it."""
        self.workflow_panel = QFrame()
        self.workflow_panel.setObjectName("workflowPanel")
        self.workflow_panel.setMinimumWidth(265)
        self.workflow_panel.setMinimumHeight(140)
        self.workflow_panel.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        layout = QVBoxLayout(self.workflow_panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        header = QHBoxLayout()
        self.workflow_panel_title = QLabel("Navigator · Modell")
        self.workflow_panel_title.setObjectName("panelTitle")
        self.workflow_panel_title.setWordWrap(True)
        header.addWidget(self.workflow_panel_title, 1)
        collapse = QPushButton("‹")
        collapse.setObjectName("protocolClearButton")
        collapse.setFixedSize(32, 27)
        collapse.setToolTip("Arbeitsbereich ausblenden; über das Menüband wieder öffnen")
        collapse.clicked.connect(self.workflow_panel.hide)
        header.addWidget(collapse)
        layout.addLayout(header)
        layout.addWidget(self.page_stack, 1)

    def _merge_load_summary(self) -> None:
        """The original summary labels remain live inside the analysis form."""
        host = self.analysis_load_host.layout()
        self.case_properties_card = self._build_summary_card()
        toggle = QToolButton()
        toggle.setText("Lastmodell · Details")
        toggle.setCheckable(True)
        toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        toggle.setArrowType(Qt.RightArrow)
        host.addWidget(toggle)
        host.addWidget(self.case_properties_card)
        self.case_properties_card.hide()
        def show_details(visible):
            self.case_properties_card.setVisible(visible)
            toggle.setArrowType(Qt.DownArrow if visible else Qt.RightArrow)
            QTimer.singleShot(0, self._refresh_sidebar_geometry)
        toggle.toggled.connect(show_details)
        QTimer.singleShot(0, self._refresh_sidebar_geometry)

    def _update_workflow_title(self, index: int) -> None:
        # No redundant workspace heading on MODELL, MODAL or ANALYSE.
        # Hide the entire row, including its layout spacing; ERGEBNISSE keeps
        # the case-specific title and control-node selector.
        self.workspace_header.setVisible(index == 3)
        if index == 3:
            self.workspace_title.setText("Berechnungsergebnisse · Lastfall auswählen")

    def _build_workflow_navigation(self) -> QWidget:
        """Kompakte Office-ähnliche Ribbon-Navigation.

        Die vorhandenen Seiten und Signale bleiben unverändert. Die Befehle
        im Ribbon lösen ausschließlich bereits vorhandene GUI-Aktionen aus.
        Dadurch bleibt die Controller-Schnittstelle kompatibel.
        """
        frame = QFrame()
        frame.setObjectName("workflowNavigation")

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Four workflow tabs; settings and collapse controls stay on the right.
        tab_bar = QFrame()
        tab_bar.setObjectName("ribbonTabBar")
        tab_layout = QHBoxLayout(tab_bar)
        tab_layout.setContentsMargins(12, 3, 12, 0)
        tab_layout.setSpacing(0)

        steps = tuple((str(i + 1), self.WORKFLOW_TITLES[page_id])
                      for i, page_id in enumerate(self.WORKFLOW_ORDER))

        self.workflow_buttons: list[QPushButton] = []

        for index, (number, title) in enumerate(steps):
            button = QPushButton(f"{number}  {title}")
            button.setObjectName("workflowButton")
            button.setCheckable(True)
            button.setMinimumHeight(34)
            button.clicked.connect(
                lambda checked=False, page=self.WORKFLOW_ORDER[index]:
                    self._show_workflow_page(page)
            )
            button.setFixedWidth(144)
            tab_layout.addWidget(button)
            self.workflow_buttons.append(button)

        # Do not spread the navigation tabs across large monitors.
        tab_layout.addStretch(1)
        tab_layout.addSpacing(8)

        self.ribbon_collapse_button = QPushButton("⌃")
        self.ribbon_collapse_button.setObjectName(
            "ribbonCollapseButton"
        )
        self.ribbon_collapse_button.setToolTip(
            "Menüband ein- oder ausblenden"
        )
        self.ribbon_collapse_button.setFixedSize(32, 28)
        self.ribbon_collapse_button.clicked.connect(
            self._toggle_ribbon_collapsed
        )
        tab_layout.addWidget(self.ribbon_collapse_button)

        self.settings_button = QPushButton("⚙")
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setToolTip("Einstellungen")
        self.settings_button.setFixedSize(34, 28)
        self.settings_button.clicked.connect(
            self._show_settings_dialog
        )
        tab_layout.addSpacing(4)
        tab_layout.addWidget(self.settings_button)
        layout.addWidget(tab_bar)

        self.ribbon_stack = QStackedWidget()
        self.ribbon_stack.setObjectName("ribbonStack")
        self.ribbon_stack.setFixedHeight(132)
        self.ribbon_stack.addWidget(self._build_model_ribbon_page())
        self.ribbon_stack.addWidget(self._build_modal_ribbon_page())
        self.ribbon_stack.addWidget(self._build_analysis_ribbon_page())
        self.ribbon_stack.addWidget(self._build_report_ribbon_page())
        layout.addWidget(self.ribbon_stack)
        self.ribbon_stack.currentChanged.connect(self._sync_view_toolbar)

        ribbon_collapsed = self.settings.value(
            "layout/ribbon_collapsed",
            False,
            type=bool,
        )
        self.ribbon_stack.setVisible(not ribbon_collapsed)
        self.ribbon_collapse_button.setText(
            "⌄" if ribbon_collapsed else "⌃"
        )

        self.workflow_buttons[0].setChecked(True)
        return frame

    def _create_ribbon_command(
        self,
        text: str,
        callback: Callable[[], None],
        *,
        tooltip: str = "",
        accent: bool = False,
        checkable: bool = False,
        width: int = 144,
    ) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        button.setIcon(self._ribbon_command_icon(text))
        button.setIconSize(QSize(26, 26))
        button.setObjectName(
            "ribbonCommandAccent" if accent else "ribbonCommand"
        )
        button.setCheckable(checkable)
        # Equal fixed command cells: extra screen width belongs to the spacer.
        button.setFixedSize(width, 82)
        button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        if tooltip:
            button.setToolTip(tooltip)
        if checkable:
            button.toggled.connect(callback)
        else:
            button.clicked.connect(
                lambda _checked=False: callback()
            )
        return button

    @staticmethod
    def _ribbon_command_icon(text: str, color: str = "#E3E7EB") -> QIcon:
        """Small monochrome vector icons, no external assets or fonts."""
        t = text.lower().replace("\n", " ")
        pix = QPixmap(32, 32)
        pix.fill(Qt.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(color), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        def line(*points):
            painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in points]))
        def rect(x, y, w, h):
            painter.drawRoundedRect(QRectF(x, y, w, h), 1.5, 1.5)
        if "neu einlesen" in t:
            painter.drawArc(QRectF(5, 5, 22, 22), 45*16, 265*16)
            line((27,3),(27,11),(19,11))
        elif "speichern" in t:
            rect(4,4,24,24); rect(10,4,12,8); rect(9,18,14,10)
        elif "zuganimation" in t or "einzelberechnung" in t or "stapelberechnung" in t or "einzelfall" in t:
            painter.drawEllipse(QRectF(3,3,26,26)); line((12,9),(23,16),(12,23),(12,9))
        elif "abbrechen" in t or "stop" in t:
            painter.drawEllipse(QRectF(3,3,26,26)); painter.setBrush(QColor("#E3E7EB")); rect(11,11,10,10)
        elif "parameter" in t or "gleisdefinition" in t or "lastfälle" in t:
            for y,x in ((7,12),(16,21),(25,10)):
                line((3,y),(29,y)); painter.drawEllipse(QRectF(x-3,y-3,6,6))
        elif any(k in t for k in ("export", "erzeugen")):
            line((7,21),(7,27),(25,27),(25,21)); line((16,4),(16,21)); line((10,15),(16,21),(22,15))
        elif any(k in t for k in ("öffnen", "wählen", "integrieren")):
            line((3,24),(3,7),(12,7),(15,11),(28,11),(28,24),(3,24)); line((3,15),(28,15))
        elif any(k in t for k in ("start", "▶", "modalanalyse", "fortsetzen")):
            painter.drawEllipse(QRectF(3,3,26,26)); line((12,9),(23,16),(12,23),(12,9))
        elif "eigenfrequenz" in t or "eigenform" in t:
            for y in (8,16,24):
                line((3,y),(7,y-2),(12,y+2),(17,y-2),(22,y+2),(29,y))
        elif "resonanz" in t:
            for x,y in ((6,19),(12,15),(18,18),(24,9)):
                line((x,28),(x,y))
            line((3,15),(11,7),(18,12),(29,2))
        elif any(k in t for k in ("frequenz", "dämpfung", "uz", "az", "konvergenz")):
            line((4,16),(8,16),(12,5),(18,27),(22,10),(26,16),(29,16))
        elif any(k in t for k in ("geschwindigkeit", "resonanz", "scan", "vergleich")):
            line((5,5),(5,27),(28,27)); line((8,23),(13,15),(18,21),(24,7),(28,12))
        elif t in ("x–z", "x–y", "y–z"):
            # Distinct plane icons using the same cube outline as 3D.
            faces = {
                "x–z": ((4,10),(16,17),(16,30),(4,23)),
                "x–y": ((16,3),(28,10),(16,17),(4,10)),
                "y–z": ((16,17),(28,10),(28,23),(16,30)),
            }
            painter.setBrush(QColor(227,231,235,85))
            painter.drawPolygon(QPolygonF([QPointF(x,y) for x,y in faces[t]]))
            painter.setBrush(Qt.NoBrush)
            line((16,3),(28,10),(28,23),(16,30),(4,23),(4,10),(16,3))
            line((4,10),(16,17),(28,10)); line((16,17),(16,30))
        elif t in ("fe-knoten", "fe-netz laden"):
            for a,b in (((5,5),(27,27)),((27,5),(5,27)),((5,5),(27,5)),((5,27),(27,27)),((5,5),(5,27)),((27,5),(27,27))):
                line(a,b)
            painter.setBrush(QColor(color))
            for x,y in ((5,5),(27,5),(16,16),(5,27),(27,27)):
                painter.drawEllipse(QRectF(x-2,y-2,4,4))
        elif t == "auswahl löschen":
            line((7,7),(25,25)); line((25,7),(7,25))
        elif any(k in t for k in ("modell", "grafikstudio", "3d", "ansicht", "seite", "knoten")):
            line((16,3),(28,10),(28,23),(16,30),(4,23),(4,10),(16,3)); line((4,10),(16,17),(28,10)); line((16,17),(16,30))
        elif any(k in t for k in ("last", "hslm", "lm71")):
            rect(5,6,22,17); line((5,13),(27,13)); painter.drawEllipse(QRectF(7,23,4,4)); painter.drawEllipse(QRectF(21,23,4,4))
        elif "bereinigen" in t:
            line((5,8),(27,8)); line((10,8),(11,27),(21,27),(22,8)); line((12,8),(12,4),(20,4),(20,8))
        else:
            rect(5,5,22,22)
            for y in (11,16,21): line((9,y),(23,y))
        painter.end()
        return QIcon(pix)

    def _create_ribbon_group(
        self,
        title: str,
        commands: list[QWidget],
    ) -> QFrame:
        group = QFrame()
        group.setObjectName("ribbonGroup")
        group_layout = QVBoxLayout(group)
        group.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        group_layout.setContentsMargins(8, 4, 8, 4)
        group_layout.setSpacing(3)

        command_row = QHBoxLayout()
        command_row.setContentsMargins(0, 0, 0, 0)
        command_row.setSpacing(4)
        for command in commands:
            command_row.addWidget(command, 0, Qt.AlignTop)
        group_layout.addLayout(command_row)
        group_layout.addStretch(1)

        label = QLabel(title)
        label.setObjectName("ribbonGroupLabel")
        label.setAlignment(Qt.AlignCenter)
        group_layout.addWidget(label)
        return group

    def _create_ribbon_page(
        self,
        groups: list[QFrame],
    ) -> QWidget:
        page = QWidget()
        page.setObjectName("ribbonPage")
        page_layout = QHBoxLayout(page)
        page_layout.setContentsMargins(10, 4, 10, 4)
        page_layout.setSpacing(4)

        # Left-aligned compact ribbon. Never assign horizontal stretch to a group.
        # Keep the existing horizontal scrolling when the window is too narrow.
        for i, group in enumerate(groups):
            page_layout.addWidget(group, 0)
            if i == len(groups)-1:
                group.setProperty("lastRibbonGroup", True)
        page_layout.addStretch(1)
        # Wider result ribbons remain accessible at small window widths / high DPI.
        scroll = QScrollArea()
        scroll.setObjectName("workflowRibbonScroll")
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setWidget(page)
        return scroll

    _VIEW_PRESETS = (
        ("3D", "3D", "Isometrische 3D-Ansicht"),
        ("X–Z", "XZ", "Seitenansicht X–Z"),
        ("X–Y", "XY", "Draufsicht X–Y"),
        ("Y–Z", "YZ", "Stirnansicht Y–Z"),
    )

    def _build_view_toolbar(self) -> QFrame:
        """Ansicht ribbon group for MODELL; shares actions with the shortcuts."""
        commands = [
            self._create_ribbon_command(label,
                lambda k=key: self._apply_preview_action("set_view", k),
                tooltip=tooltip, width=96)
            for label, key, tooltip in self._VIEW_PRESETS
        ]
        self.ribbon_fe_nodes_button = self._create_ribbon_command(
            "FE-Knoten", lambda checked: self._apply_preview_action("set_fe_nodes_visible", checked),
            tooltip="FE-Knoten ein-/ausblenden", checkable=True, width=96)
        self.ribbon_fe_nodes_button.setChecked(True)
        self.clear_view_selection_button = self._create_ribbon_command(
            "Auswahl\nlöschen", lambda: self._apply_preview_action("clear_beam_selection"),
            tooltip="Auswahlmarkierung löschen (keine Elemente löschen)", width=96)
        self.clear_view_selection_button.hide()
        group = self._create_ribbon_group("Ansicht", commands + [
            self.ribbon_fe_nodes_button, self.clear_view_selection_button])
        group.hide()
        return group

    def _build_view_overlay(self) -> QFrame:
        """One compact shortcut strip shared by both geometry previews."""
        toolbar = QFrame()
        toolbar.setObjectName("viewOverlayBar")
        toolbar.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        toolbar.setFixedWidth(52)
        layout = QVBoxLayout(toolbar)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(2)

        def button(text, tooltip):
            control = QPushButton(text)
            control.setObjectName("viewToolButton")
            control.setFixedSize(40, 30)
            control.setToolTip(tooltip)
            layout.addWidget(control)
            return control

        for label, key, tooltip in self._VIEW_PRESETS:
            control = button(label, tooltip)
            control.clicked.connect(lambda _checked=False, k=key: self._apply_preview_action("set_view", k))
        self.overlay_fe_nodes_button = button("", "FE-Knoten ein-/ausblenden")
        self.overlay_fe_nodes_button.setIcon(self._ribbon_command_icon("FE-Knoten", "#303030"))
        self.overlay_fe_nodes_button.setIconSize(QSize(23, 23))
        self.overlay_fe_nodes_button.setCheckable(True)
        self.overlay_fe_nodes_button.toggled.connect(
            lambda checked: self._apply_preview_action("set_fe_nodes_visible", checked))
        self.overlay_clear_selection_button = button("×", "Auswahlmarkierung löschen")
        self.overlay_clear_selection_button.clicked.connect(
            lambda _checked=False: self._apply_preview_action("clear_beam_selection"))
        self.overlay_clear_selection_button.hide()
        toolbar.hide()
        return toolbar

    def _active_geometry_preview(self):
        stack = getattr(self, "preview_stack", None)
        current = stack.currentWidget() if stack is not None else None
        if isinstance(current, ModelGeometryPreview):
            return current
        if current is not None and current is getattr(self, "load_catalog_page", None):
            return self.load_catalog_preview
        return None

    def _apply_preview_action(self, method, *args):
        preview = self._active_geometry_preview()
        if preview is not None:
            getattr(preview, method)(*args)
            if method == "set_fe_nodes_visible":
                self._sync_view_toolbar()

    def _sync_view_toolbar(self, _unused=None):
        preview = self._active_geometry_preview()
        group = self.view_toolbar
        if not hasattr(self, "view_overlay_bar"):
            return
        if preview is not None:
            for button in (self.ribbon_fe_nodes_button, self.overlay_fe_nodes_button):
                previous = button.blockSignals(True)
                button.setChecked(preview._fe_nodes_visible)
                button.blockSignals(previous)
        selected = preview is not None and bool(preview._beam_selection)
        self.clear_view_selection_button.setVisible(selected)
        self.overlay_clear_selection_button.setVisible(selected)
        group.setVisible(preview is not None and self.ribbon_stack.currentIndex() == 0)
        self.view_overlay_bar.setVisible(preview is not None)

    def _build_main_protocol_panel(self) -> QFrame:
        """Kompaktes Laufzeitprotokoll unter der Modell-/Diagrammansicht."""
        panel = QFrame()
        panel.setObjectName("mainProtocolPanel")
        # Keine feste Maximalhöhe: über den Splitter kann der Benutzer
        # das Protokoll jederzeit größer oder kleiner ziehen.
        panel.setMinimumHeight(100)
        panel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 7, 10, 8)
        layout.setSpacing(5)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)

        title = QLabel("PROTOKOLL")
        title.setObjectName("mainProtocolTitle")
        header.addWidget(title)
        header.addStretch(1)

        clear_button = QPushButton("Leeren")
        clear_button.setObjectName("protocolClearButton")
        clear_button.setToolTip("Protokollinhalt löschen")
        clear_button.setFixedSize(60, 23)
        clear_button.clicked.connect(self.clear_log)
        header.addWidget(clear_button)
        self._protocol_collapsed = False
        self._protocol_expanded_height = 155
        self.protocol_toggle_button = QPushButton("−")
        self.protocol_toggle_button.setObjectName("protocolClearButton")
        self.protocol_toggle_button.setFixedSize(26, 23)
        self.protocol_toggle_button.setToolTip("Protokoll ein-/ausklappen")
        self.protocol_toggle_button.clicked.connect(self._toggle_protocol_panel)
        header.addWidget(self.protocol_toggle_button)
        layout.addLayout(header)

        self.log_edit = QPlainTextEdit()
        self.log_edit.setObjectName("mainProtocolLog")
        self.log_edit.setReadOnly(True)
        self.log_edit.setPlaceholderText(
            "Programmmeldungen werden hier angezeigt..."
        )
        self.log_edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.log_edit.setWordWrapMode(
            QTextOption.WrapAtWordBoundaryOrAnywhere
        )
        self.log_edit.setMinimumHeight(96)
        layout.addWidget(self.log_edit, 1)

        self.main_protocol_panel = panel
        return panel

    def _toggle_protocol_panel(self) -> None:
        sizes = self.sidebar_splitter.sizes()
        total = sum(sizes)
        if self._protocol_collapsed:
            self._protocol_collapsed = False
            self.log_edit.show()
            self.main_protocol_panel.setMaximumHeight(16777215)
            self.main_protocol_panel.setMinimumHeight(100)
            self.protocol_toggle_button.setText("−")
            height = min(max(145, self._protocol_expanded_height), max(100, total - 140))
            self.sidebar_splitter.setSizes([max(0, total - height), height])
        else:
            self._protocol_collapsed = True
            self._protocol_expanded_height = sizes[1]
            self.log_edit.hide()
            self.main_protocol_panel.setMinimumHeight(36)
            self.main_protocol_panel.setMaximumHeight(40)
            self.protocol_toggle_button.setText("+")
            self.sidebar_splitter.setSizes([max(0, total - 40), 40])

    def _ribbon_menu(self, button, entries):
        """Use existing actions without duplicating their parameters or state."""
        menu = QMenu(button)
        menu.setObjectName("reportModeMenu")
        callbacks = {}
        for label, callback, source in entries:
            action = menu.addAction(label)
            if isinstance(source, bool):
                action.setEnabled(source)
            elif source is not None:
                action.setEnabled(source.isEnabled())
            callbacks[action] = callback
        chosen = menu.exec(button.mapToGlobal(QPoint(0, button.height())))
        callback = callbacks.get(chosen)
        menu.deleteLater()
        if callback is not None:
            callback()

    def _create_ribbon_menu_command(self, text, entries, *, tooltip=""):
        button = self._create_ribbon_command(text, lambda: self._ribbon_menu(button, entries()), tooltip=tooltip)
        return button

    def _build_model_ribbon_page(self) -> QWidget:
        model_commands = [
            self._create_ribbon_command("Modell öffnen", self._browse_bridge_model),
            self._create_ribbon_command("Neu einlesen", self._inspect_current_model,
                tooltip="Aktuell gewählte APDL-Modelldatei erneut einlesen und Modellansicht sowie Modelldaten aktualisieren"),
            self._create_ribbon_command("FE-Netz laden", self._manual_load_model_mesh,
                tooltip="Tatsächliche FE-Knoten aus MAPDL laden, ohne eine Lösung zu berechnen"),
            self._create_ribbon_command("Netz verfeinern", self._create_mesh_variant,
                tooltip="Geprüfte FE-Netzvariante eines geeigneten Balkenmodells mit eigener Ergebnisablage erstellen"),
        ]
        self.view_toolbar = self._build_view_toolbar()
        return self._create_ribbon_page([
            self._create_ribbon_group("Modell", model_commands),
            self.view_toolbar,
        ])

    def _build_modal_ribbon_page(self) -> QWidget:
        count_widget = QFrame()
        count_widget.setObjectName("ribbonInlineControl")
        count_widget.setFixedSize(144, 82)
        count_widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        count_layout = QVBoxLayout(count_widget)
        count_layout.setContentsMargins(5, 7, 5, 5)
        count_layout.setSpacing(5)

        count_label = QLabel("Anzahl Eigenformen")
        count_label.setObjectName("ribbonInlineLabel")
        count_label.setAlignment(Qt.AlignCenter)

        self.modal_modes_spin.setParent(count_widget)
        self.modal_modes_spin.setObjectName("ribbonModalSpin")
        self.modal_modes_spin.setFixedSize(126, 36)
        self.modal_modes_spin.setAlignment(Qt.AlignCenter)
        self.modal_modes_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)

        count_layout.addWidget(self.modal_modes_spin, 0, Qt.AlignCenter)
        count_layout.addWidget(count_label)
        count_layout.addStretch(1)

        # Modalanalyse steht als primäre Aktion links; die Zahl der Eigenformen
        # folgt direkt daneben. Das entspricht dem restlichen Ribbon-Aufbau.
        calculation_commands = [
            self._create_ribbon_command(
                "Modalanalyse starten",
                lambda: self.modal_run_button.click(),
                accent=True,
            ),
            count_widget,
        ]
        result_commands = [
            self._create_ribbon_command(
                "Eigenfrequenzen &\nEigenformen",
                lambda: self._show_modal_result_dialog("modes"),
            ),
            self._create_ribbon_command(
                "Resonanz-\ngeschwindigkeiten",
                lambda: self._show_modal_result_dialog("resonance"),
            ),
        ]
        return self._create_ribbon_page([
            self._create_ribbon_group("Berechnung", calculation_commands),
            self._create_ribbon_group("Auswertung", result_commands),
            self._create_ribbon_group("Visualisierung", [
                self._create_ribbon_command("Grafikstudio", self._open_grafikstudio,
                    tooltip="Grafikstudio öffnen; dort Modal-RST auswählen"),
            ]),
        ])

    def _build_analysis_ribbon_page(self) -> QWidget:
        self.analysis_run_button = self._create_ribbon_command(
            "Analyse starten", self._on_analysis_run_command,
            tooltip="Alle Aufträge der Reihe nach starten; während der Berechnung sicher stoppen")
        return self._create_ribbon_page([
            self._create_ribbon_group("Lasten", [
                self._create_ribbon_command("Lastmodelle", self._show_load_catalog),
            ]),
            self._create_ribbon_group("Analyseart", [
                self._create_ribbon_command("Konvergenz", lambda: self._show_analysis_interface("convergence"),
                    tooltip="Neuen Auftrag hinzufügen: Konvergenz"),
                self._create_ribbon_command("Geschwindigkeits-\nscan", lambda: self._show_analysis_interface("search"),
                    tooltip="Neuen Auftrag hinzufügen: Geschwindigkeitsscan"),
                self._create_ribbon_command("Einzelfall", lambda: self._show_analysis_interface("cases"),
                    tooltip="Neuen Auftrag hinzufügen: Einzelfall"),
                self._create_ribbon_command("LM71", self._open_lm71_queue_dialog,
                    tooltip="LM71 berechnen und Schnittgrößen im gewählten Bereich auswerten"),
            ]),
            self._create_ribbon_group("Berechnung", [
                self.analysis_run_button,
                self._create_ribbon_command("Aufträge", self._show_task_catalog),
                self._create_ribbon_command("Abbrechen", self._stop_workflow_analysis),
            ]),
        ])

    _ANALYSIS_KIND_NAMES = {"convergence": "Konvergenz", "search": "Geschwindigkeitsscan", "cases": "Einzelfall", "lm71": "LM71"}

    def _analysis_kind(self):
        if self._analysis_workflow_mode == "search":
            return "search"
        return "convergence" if self.time_step_mode_combo.currentData() == "convergence" else "cases"

    def _analysis_snapshot(self):
        self._capture_analysis_profile_controls()
        return dict(kind=self._analysis_kind(), train=self.train_selection_edit.text(),
                    speed=self.speed_expression_edit.text(), track=self.track_combo.currentIndex(),
                    axles=self.hslm_b_axles_spin.value(), spacing=self.hslm_b_spacing_spin.value(),
                    load=self.hslm_b_load_spin.value(), speed_step=self.speed_step_spin.value(),
                    types=tuple(self._selected_analysis_types()), case=copy.deepcopy(self._case_settings),
                    search=copy.deepcopy(self._search_steps), step=self._profile_editor_current,
                    damping=self._damping_calibration, damping_hash=self._damping_model_hash,
                    dt_count=self.dt_convergence_count_edit.value(),
                    dt_sync=getattr(self, "_dt_convergence_sync_source", "count"))

    def _restore_analysis_snapshot(self, state):
        # Restore the same controls used by collect_parameters; no solver is called.
        previous_damping = (self._damping_calibration, self._damping_model_hash)
        self._profile_editor_loading = True
        try:
            self.train_selection_edit.setText(state["train"])
            self._apply_train_expression(show_error=False)
            self.track_combo.setCurrentIndex(state["track"])
            self.hslm_b_axles_spin.setValue(state["axles"])
            self.hslm_b_spacing_spin.setValue(state["spacing"])
            self.hslm_b_load_spin.setValue(state["load"])
            self.speed_expression_edit.setText(state["speed"])
            self._apply_speed_expression(show_error=False, normalize=True)
            self.speed_step_spin.setValue(state["speed_step"])
            # Restore both checkboxes atomically, before loading their profile.
            for checkbox, key in ((self.analysis_transient_checkbox, "transient"), (self.analysis_static_checkbox, "static")):
                blocked = checkbox.blockSignals(True)
                checkbox.setChecked(key in state["types"])
                checkbox.blockSignals(blocked)
        finally:
            self._profile_editor_loading = False
        self._case_settings = copy.deepcopy(state["case"])
        self._search_steps = copy.deepcopy(state["search"])
        self._profile_editor_current = state["step"]
        self._analysis_workflow_mode = "search" if state["kind"] == "search" else "cases"
        self._damping_calibration = state["damping"]
        self._damping_model_hash = state["damping_hash"]
        d = self._damping_calibration
        self.damping_button.setText(f"Rayleigh · ζ = {d.zeta_percent:g} % · Einstellen …" if d else "Ohne Rayleigh-Dämpfung · Einstellen …")
        # Avoid capturing the previous task's visible step during the mode switch.
        self._profile_editor_loading = True
        self._dt_convergence_sync_guard = True
        try:
            self._update_analysis_interface()
            self._apply_speed_expression(show_error=False, normalize=True)
            self._update_analysis_type_controls()
            self._dt_convergence_sync_source = state["dt_sync"]
            self._set_dt_convergence_count_silent(state["dt_count"])
            self._set_dt_convergence_step_silent(state["case"]["dt_convergence_step_s"] if state["kind"] != "search" else state["search"][state["step"]]["dt_convergence_step_s"])
        finally:
            self._profile_editor_loading = False
            self._dt_convergence_sync_guard = False
        self._update_time_step_controls()
        self._capture_analysis_profile_controls()
        self._update_analysis_workload()
        self._update_summary()
        self._update_model_overlay_info()
        self._invalidate_load_visualization()
        # Record the normalized form so merely selecting a restored task
        # cannot invalidate its completed status.
        self._analysis_live_baseline = self._analysis_snapshot()
        if previous_damping != (self._damping_calibration, self._damping_model_hash):
            self.damping_changed.emit()
            self._refresh_result_browser(reset=True)

    def _analysis_edit_allowed(self):
        return not (getattr(self, "_queue_active", False) or self._analysis_running or self._analysis_paused or not self.analysis_start_button.isEnabled())

    def _persist_analysis_queue(self):
        """Save committed tasks immediately, never the temporary dialog or worker."""
        if not getattr(self, "_queue_persistence_ready", False):
            return
        try:
            context = (self.bridge_model_edit.text().strip(), self.output_dir_edit.text().strip())
            previous = getattr(self, "_queue_project_context", context)
            if context != previous and not self._queue_active:
                for ident, status in list(self._queue_states.items()):
                    if status == "Abgeschlossen":
                        self._queue_states[ident] = "Bereit"
                self._queue_project_context = context
                self._analysis_tree_signature = None
            save_queue(self._queue_storage_path, self._analysis_tasks,
                       self._ordered_analysis_task_ids(), self._queue_states,
                       self._analysis_task_serial, self._active_analysis_task_id,
                       model=context[0], output=context[1])
            self._queue_save_error = None
        except (OSError, ValueError, TypeError) as error:
            message = str(error)
            if message != getattr(self, "_queue_save_error", None):
                self._queue_save_error = message
                self.append_log(f"WARNUNG: Auftragsliste konnte nicht gespeichert werden: {error}")

    def _restore_saved_analysis_queue(self):
        """Restore only data, never automatically dispatch a task on startup."""
        path = self._queue_storage_path
        if not path.exists():
            self._queue_persistence_ready = True
            self._queue_project_context = (self.bridge_model_edit.text().strip(), self.output_dir_edit.text().strip())
            return
        initial = (self._analysis_tasks, self._analysis_task_order, self._queue_states,
                   self._analysis_task_serial, self._active_analysis_task_id)
        initial_snapshot = self._analysis_snapshot()
        original_model = self.bridge_model_edit.text()
        original_output = self.output_dir_edit.text()
        self._analysis_dialog_open = True
        try:
            saved = load_queue(path)
            self._analysis_tasks = saved["tasks"]
            self._analysis_task_order = saved["order"]
            self._queue_states = saved["states"]
            self._analysis_task_serial = saved["serial"]
            self._active_analysis_task_id = saved["active"]
            self._analysis_tasks_initialized = True
            # Restore project paths as stored, not a different last-used model.
            # Missing paths remain visible and normal solver validation rejects them.
            self.bridge_model_edit.setText(saved["model"])
            self.output_dir_edit.setText(saved["output"])
            if self._active_analysis_task_id is not None:
                self._restore_analysis_snapshot(self._analysis_tasks[self._active_analysis_task_id])
            self._queue_project_context = (saved["model"], saved["output"])
            self._queue_persistence_ready = True
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as error:
            (self._analysis_tasks, self._analysis_task_order, self._queue_states,
             self._analysis_task_serial, self._active_analysis_task_id) = initial
            self.bridge_model_edit.setText(original_model)
            self.output_dir_edit.setText(original_output)
            self._restore_analysis_snapshot(initial_snapshot)
            # Preserve the damaged/incompatible file rather than overwriting it.
            self._queue_persistence_ready = False
            self.append_log(f"WARNUNG: Auftragsliste nicht geladen. Datei bleibt erhalten: {path} ({error}). Bitte sichern/umbenennen und neu starten.")
        finally:
            self._analysis_dialog_open = False
        self._analysis_tree_signature = None
        self._refresh_analysis_plan()
        if self._queue_persistence_ready:
            interrupted = sum(status == "Unterbrochen" for status in self._queue_states.values())
            self.append_log(f"Auftragsliste wiederhergestellt: {len(self._analysis_tasks)} Aufträge, {interrupted} unterbrochen. Kein automatischer Start.")
            self._persist_analysis_queue()

    def _reset_completed_analysis_task(self, task_id):
        from models.lm71_queue import reference_ids
        if self._analysis_edit_allowed() and self._queue_states.get(task_id) == "Abgeschlossen":
            self._queue_states[task_id] = "Bereit"
            for ident, st in self._analysis_tasks.items():
                if task_id in reference_ids(st):
                    self._queue_states[ident] = "Bereit"
            self._persist_analysis_queue()
            self._refresh_analysis_plan()

    def _remember_active_analysis_task(self):
        from models.lm71_queue import reference_ids
        task_id = self._active_analysis_task_id
        if task_id in self._analysis_tasks and not getattr(self, "_queue_active", False):
            snapshot = self._analysis_snapshot()
            baseline = getattr(self, "_analysis_live_baseline", self._analysis_tasks[task_id])
            if snapshot != baseline:
                if snapshot != self._analysis_tasks[task_id]:
                    self._queue_states.pop(task_id, None)
                    self._analysis_tasks[task_id] = snapshot
                    for ident, st in self._analysis_tasks.items():
                        if task_id in reference_ids(st):
                            self._queue_states[ident] = "Bereit"
                self._analysis_live_baseline = snapshot
            self._persist_analysis_queue()

    def _add_analysis_task_snapshot(self, state, *, activate=True):
        active_queue = getattr(self, "_queue_active", False)
        explicit_order = getattr(self, "_analysis_task_order", None)
        order = self._ordered_analysis_task_ids() if active_queue or explicit_order is not None else None
        self._analysis_task_serial += 1
        task_id = self._analysis_task_serial
        self._analysis_tasks[task_id] = copy.deepcopy(state)
        if order is not None:
            self._analysis_task_order = order + [task_id]
        if active_queue:
            if not self._queue_stop:
                self._queue_ids.append(task_id)
                self._queue_states[task_id] = "Wartend"
            else:
                self._queue_states[task_id] = "Nicht gestartet"
        elif activate:
            self._active_analysis_task_id = task_id
            self._analysis_live_baseline = copy.deepcopy(state)
        self._persist_analysis_queue()
        return task_id

    def _analysis_task_can_move(self, task_id):
        if task_id not in self._analysis_tasks:
            return False
        if getattr(self, "_queue_active", False):
            return task_id in self._queue_ids and not self._queue_stop
        return self._analysis_edit_allowed()

    def _move_analysis_task(self, source, target, after=False):
        if source == target or not self._analysis_task_can_move(source) or not self._analysis_task_can_move(target):
            return False
        order = self._ordered_analysis_task_ids()
        if getattr(self, "_queue_active", False):
            pending = list(self._queue_ids)
            pending.remove(source)
            pending.insert(pending.index(target) + int(after), source)
            pending_set = set(pending)
            iterator = iter(pending)
            order = [next(iterator) if ident in pending_set else ident for ident in order]
        else:
            order.remove(source)
            order.insert(order.index(target) + int(after), source)
        if any(st.get("kind") == "lm71" for st in self._analysis_tasks.values()):
            from models.lm71_queue import valid_order
            if not valid_order(self._analysis_tasks, order):
                self.set_status("LM71 muss hinter seinem Referenzauftrag bleiben.", None)
                return False
        if getattr(self, "_queue_active", False):
            self._queue_ids = pending
        self._analysis_task_order = order
        self._persist_analysis_queue()
        return True

    def _open_new_analysis_task_menu(self):
        menu = QMenu(self)
        actions = {menu.addAction(name): kind for kind, name in self._ANALYSIS_KIND_NAMES.items()}
        action = menu.exec(self.analysis_add_task_button.mapToGlobal(QPoint(0, self.analysis_add_task_button.height())))
        if action in actions:
            self._open_combined_analysis_dialog(actions[action], create=True)

    def _open_queued_task_draft(self, kind, template_id=None):
        if getattr(self, "_queue_draft_open", False) or getattr(self, "_analysis_dialog_open", False):
            return
        if getattr(self, "_queue_active", False) and self._queue_stop:
            self.set_status("Auftragsliste stoppt; bitte danach einen Auftrag hinzufügen.", None)
            return
        if not self._ensure_track_confirmation():
            return
        from queued_task_dialog import QueuedTaskDialog
        idle = self._analysis_edit_allowed()
        if idle:
            self._remember_active_analysis_task()
        templates = [st for st in self._analysis_tasks.values() if st["kind"] != "lm71"]
        template = self._analysis_tasks.get(template_id)
        if template is None or template["kind"] != kind:
            template = next((st for st in reversed(templates) if st["kind"] == kind), None)
        if template is None:
            template = self._analysis_tasks.get(self._active_analysis_task_id)
        if template is None:
            if not idle:
                self.set_status("Kein Auftragsvorlage verfügbar.", None)
                return
            template = self._analysis_snapshot()
        # A modal draft uses only a copied snapshot. Hold dispatch between
        # tasks while the draft is open, but do not pause the active worker.
        self._queue_draft_open = True
        dialog = None
        try:
            try:
                dialog = QueuedTaskDialog(self, template, kind, templates)
            except Exception as error:
                import traceback
                message = f"{self._ANALYSIS_KIND_NAMES[kind]}-Dialog konnte nicht geöffnet werden: {error}"
                self.append_log(message + "\n" + traceback.format_exc())
                QMessageBox.warning(self, self._ANALYSIS_KIND_NAMES[kind], message)
                return
            if dialog.exec() == QDialog.Accepted and dialog.result_state is not None:
                self._analysis_task_order = self._ordered_analysis_task_ids()
                ident = self._add_analysis_task_snapshot(dialog.result_state, activate=False)
                if idle:
                    self._select_analysis_task_id(ident)
                self.append_log(f"Auftrag {ident} hinzugefügt.")
                self._refresh_analysis_plan()
        finally:
            self._queue_draft_open = False
            if dialog is not None:
                dialog.deleteLater()

    def _refresh_analysis_task_tree(self):
        tree = getattr(self, "analysis_task_tree", None)
        if tree is None or getattr(self, "_analysis_dialog_open", False) or not hasattr(self, "analysis_start_button"):
            return
        if not self._analysis_tasks_initialized:
            self._analysis_tasks_initialized = True
            self._add_analysis_task_snapshot(self._analysis_snapshot())
        tasks = self._analysis_tasks
        active = (getattr(self, "_queue_current", None) if getattr(self, "_queue_active", False) else None) or self._active_analysis_task_id
        entries = []
        order = self._ordered_analysis_task_ids()
        positions = {ident: index + 1 for index, ident in enumerate(order)}
        for task_id in tasks:
            state = tasks[task_id]
            live = task_id == active and not getattr(self, "_queue_active", False) and not self._analysis_running and not self._analysis_paused
            train = self.train_selection_edit.text() if live else state["train"]
            speed = self.speed_expression_edit.text() if live else state["speed"]
            entries.append((task_id, state["kind"], train, speed))
        signature = (active, tuple(order), tuple(entries), tuple(getattr(self, "_queue_states", {}).items()),
                     getattr(self, "_queue_active", False), getattr(self, "_queue_stop", False),
                     self._analysis_running, self._analysis_paused)
        if signature == self._analysis_tree_signature:
            return
        expanded = {}
        for i in range(tree.topLevelItemCount()):
            group = tree.topLevelItem(i)
            expanded[group.data(0, Qt.UserRole)] = group.isExpanded()
        self._analysis_tree_signature = signature
        blocked = tree.blockSignals(True)
        try:
            tree.clear()
            # Fixed category/insertion layout; displayed numbers follow the right table.
            runs = [(key, [entry for entry in entries if entry[1] == key]) for key in self._ANALYSIS_KIND_NAMES]
            for key, members in runs:
                name = self._ANALYSIS_KIND_NAMES[key]
                group = QTreeWidgetItem([name, ""])
                group.setFlags(group.flags() & ~Qt.ItemIsDragEnabled)
                group.setToolTip(0, name)
                group.setData(0, Qt.UserRole, key)
                tree.addTopLevelItem(group)
                group.setText(1, f"{len(members)} Aufträge" if len(members) != 1 else "1 Auftrag")
                for task_id, _, train, speed in members:
                    speed_label = speed if key == "lm71" and speed == "—" else speed + " km/h"
                    child = QTreeWidgetItem([f"{positions[task_id]}. {train}", speed_label])
                    child.setFlags(child.flags() & ~Qt.ItemIsDragEnabled & ~Qt.ItemIsDropEnabled)
                    child.setToolTip(0, f"Nr. {positions[task_id]} · {train}" + (" · Aktiv" if task_id == active else ""))
                    status = getattr(self, "_queue_states", {}).get(task_id, "Bereit")
                    child.setToolTip(1, speed_label + " · " + status)
                    if status != "Bereit":
                        child.setText(1, f"{speed} · {status}")
                    child.setData(0, Qt.UserRole, key)
                    child.setData(0, Qt.UserRole + 1, task_id)
                    group.addChild(child)
                    if task_id == active:
                        child.setText(0, f"▶ {positions[task_id]}. {train}")
                        tree.setCurrentItem(child)
                group.setExpanded(expanded.get(key, True) or any(entry[0] == active for entry in members))
        finally:
            tree.blockSignals(blocked)

    def _select_analysis_task_id(self, task_id):
        if (task_id not in self._analysis_tasks or not self._analysis_edit_allowed()
                or getattr(self, "_analysis_dialog_open", False)):
            return
        if self._analysis_tasks[task_id].get("kind") == "lm71" or task_id == self._active_analysis_task_id:
            return
        self._remember_active_analysis_task()
        self._analysis_dialog_open = True
        try:
            self._restore_analysis_snapshot(self._analysis_tasks[task_id])
            self._active_analysis_task_id = task_id
        finally:
            self._analysis_dialog_open = False
        self._persist_analysis_queue()
        self._refresh_analysis_task_tree()
        self._refresh_analysis_plan()

    def _activate_analysis_task(self, item, _column=0):
        task_id = item.data(0, Qt.UserRole + 1)
        if task_id is not None:
            # Defer rebuilding the tree until the mouse event has finished.
            QTimer.singleShot(0, lambda ident=task_id: self._select_analysis_task_id(ident))

    def _edit_analysis_task(self, item, _column=0):
        key = item.data(0, Qt.UserRole)
        task_id = item.data(0, Qt.UserRole + 1)
        if key in self._ANALYSIS_KIND_NAMES:
            self._open_combined_analysis_dialog(key, task_id=task_id, create=task_id is None)

    def _analysis_task_context_menu(self, pos):
        if getattr(self, "_analysis_dialog_open", False) or getattr(self, "_queue_draft_open", False):
            return
        tree = self.analysis_task_tree
        item = tree.itemAt(pos)
        if item is None:
            return
        kind = item.data(0, Qt.UserRole)
        task_id = item.data(0, Qt.UserRole + 1)
        if kind not in self._ANALYSIS_KIND_NAMES:
            return
        menu = QMenu(tree)
        menu.setStyleSheet("QMenu {background: white; color: #20252A;} QMenu::item:selected {background: #E4E4E4; color: #20252A;}")
        add = menu.addAction("Auftrag hinzufügen …")
        add.setEnabled(not (getattr(self, "_queue_active", False) and self._queue_stop))
        edit = remove = rerun = None
        if task_id in self._analysis_tasks and self._analysis_edit_allowed():
            edit = menu.addAction("Auftrag bearbeiten …")
            remove = menu.addAction("Auftrag löschen")
            if self._queue_states.get(task_id) == "Abgeschlossen":
                rerun = menu.addAction("Erneut ausführen (Bereit)")
        action = menu.exec(tree.viewport().mapToGlobal(pos))
        if action is None:
            return
        if action == add:
            self._open_combined_analysis_dialog(kind, create=True, template_id=task_id)
        elif edit is not None and action == edit:
            self._open_combined_analysis_dialog(kind, task_id=task_id)
        elif remove is not None and action == remove:
            self._delete_analysis_task(task_id)
        elif rerun is not None and action == rerun:
            self._reset_completed_analysis_task(task_id)

    def _delete_analysis_task(self, task_id):
        from models.lm71_queue import reference_ids
        if task_id not in self._analysis_tasks or not self._analysis_edit_allowed():
            return
        if any(task_id in reference_ids(st) for st in self._analysis_tasks.values()):
            self.set_status("Zuerst abhängige LM71-Aufträge entfernen.", None)
            return
        active = self._active_analysis_task_id
        kind = self._analysis_tasks[task_id]["kind"]
        del self._analysis_tasks[task_id]
        if getattr(self, "_analysis_task_order", None) is not None:
            self._analysis_task_order = [i for i in self._analysis_task_order if i != task_id]
        self._queue_states.pop(task_id, None)
        if active == task_id:
            self._active_analysis_task_id = None
            remaining = [ident for ident, state in self._analysis_tasks.items() if state["kind"] == kind]
            if not remaining:
                remaining = list(self._analysis_tasks)
            if remaining:
                self._select_analysis_task_id(remaining[0])
        self._persist_analysis_queue()
        self._refresh_analysis_task_tree()
        self._refresh_analysis_plan()

    def _open_analysis_load_dialog(self):
        self._open_combined_analysis_dialog(self._analysis_kind(), load_only=True,
            task_id=self._active_analysis_task_id, create=self._active_analysis_task_id is None)

    @staticmethod
    def _apply_analysis_dialog_theme(dialog):
        """Use the original shared BridgeTool dialog style, not a local theme."""
        if dialog.objectName() != "workflowDialog":
            dialog.setObjectName("settingsDialog")
        palette = dialog.palette()
        for role, color in ((QPalette.Window, "#FFFFFF"), (QPalette.Base, "#FFFFFF"),
                            (QPalette.AlternateBase, "#F3F3F3"), (QPalette.WindowText, "#111111"),
                            (QPalette.Text, "#111111"), (QPalette.Button, "#F4F4F4"),
                            (QPalette.ButtonText, "#111111"), (QPalette.Highlight, "#E4E4E4"),
                            (QPalette.HighlightedText, "#202020")):
            palette.setColor(role, QColor(color))
        for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
            palette.setColor(QPalette.Disabled, role, QColor("#999999"))
        dialog.setPalette(palette)

    def _normalize_analysis_dialog_layout(self, dialog, form, cards, *, independent=False):
        """One sizing contract for the reused analysis forms, independent of DPI.

        Scope the styles to this form so nested dialogs and the ribbon keep
        their existing appearance. All input widgets retain their identity.
        """
        dialog.setStyleSheet("""
            QWidget#analysisDialogForm QLineEdit,
            QWidget#analysisDialogForm QComboBox,
            QWidget#analysisDialogForm QSpinBox,
            QWidget#analysisDialogForm QDoubleSpinBox {
                background: #F7F7F7; color: #111111;
                border: 1px solid #D4D4D4; border-radius: 9px;
                min-height: 40px; max-height: 40px;
                padding: 0px 10px; font-size: 13px;
            }
            QWidget#analysisDialogForm QComboBox { padding-right: 32px; }
            QWidget#analysisDialogForm QComboBox::drop-down { width: 30px; }
            QWidget#analysisDialogForm QAbstractSpinBox { padding-right: 32px; }
            QWidget#analysisDialogForm QAbstractSpinBox QLineEdit {
                border: none; background: transparent; padding: 0px;
                min-height: 0px; max-height: 16777215px;
            }
            QWidget#analysisDialogForm QLineEdit:focus,
            QWidget#analysisDialogForm QComboBox:focus,
            QWidget#analysisDialogForm QAbstractSpinBox:focus {
                border-color: #999999; background: #FFFFFF;
            }
            QWidget#analysisDialogForm QAbstractSpinBox QLineEdit:focus {
                border: none; background: transparent;
            }
            QWidget#analysisDialogForm QPushButton#trainSelectButton,
            QWidget#analysisDialogForm QPushButton#analysisDampingButton {
                min-height: 40px; max-height: 40px;
                padding: 0px 10px; font-size: 13px;
                background: #F4F4F4; color: #111111;
                border: 1px solid #D4D4D4; border-radius: 9px;
                font-weight: 500;
            }
            QWidget#analysisDialogForm QPushButton#trainSelectButton { min-width: 96px; max-width: 96px; }
            QWidget#analysisDialogForm QPushButton#trainSelectButton:hover,
            QWidget#analysisDialogForm QPushButton#analysisDampingButton:hover {
                background: #EAEAEA;
            }
            QWidget#analysisDialogForm QLabel { font-size: 13px; }
            QWidget#analysisDialogForm QLabel#sectionLabel { font-size: 11px; }
            QWidget#analysisDialogForm QLabel#inputHintLabel { font-size: 11px; color: #666666; }
        """)
        # The same style is used for independent queue drafts. Never resize or
        # reparent live controls while MAPDL is running.
        if not independent:
            self.damping_button.setObjectName("analysisDampingButton")
        # QSS uses content height; 40 + two 1px borders = 42 logical px.
        # Never let the global dialog padding enlarge the train row.
        for card in cards:
            card.setMinimumHeight(0)
            card.setMaximumHeight(16777215)
            card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
            # Collect only public parameter fields, before changing geometry.
            # Never keep wrappers for Qt's replaceable internal line editors.
            from shiboken6 import isValid
            fields = card.findChildren(QAbstractSpinBox) + card.findChildren(QComboBox)
            fields += [field for field in card.findChildren(QLineEdit)
                       if isValid(field) and not isinstance(field.parentWidget(), (QAbstractSpinBox, QComboBox))]
            for field in fields:
                if not isValid(field):
                    continue
                field.setFixedHeight(42)
                field.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                field.setMinimumWidth(0)
            card.layout().invalidate()
            card.updateGeometry()
        if independent:
            form.layout().invalidate()
            return
        for field in (self.train_batch_button, self.damping_button):
            field.setFixedHeight(42)
        self.train_selection_row.layout().setContentsMargins(0, 0, 0, 0)
        self.train_selection_row.layout().setSpacing(8)
        self.train_selection_row.setFixedHeight(42)
        self.search_window_stack.setFixedHeight(42)
        self.step_editor_row.setMinimumHeight(42)
        self.analysis_type_widget.setMinimumHeight(42)
        self.analysis_type_widget.setMaximumHeight(16777215)
        self.analysis_type_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        form.layout().invalidate()

    def _open_combined_analysis_dialog(self, kind, *, load_only=False, task_id=None, create=False, template_id=None):
        if getattr(self, "_analysis_dialog_open", False) or getattr(self, "_queue_draft_open", False):
            return
        if kind == "lm71":
            self._open_lm71_queue_dialog(None if create else task_id)
            return
        if create and not load_only:
            self._open_queued_task_draft(kind, template_id)
            return
        if not self._analysis_edit_allowed():
            return
        self._show_workflow_page(2)
        before = self._analysis_snapshot()
        previous_id = self._active_analysis_task_id
        self._remember_active_analysis_task()
        if not create and task_id is None:
            if previous_id in self._analysis_tasks and before["kind"] == kind:
                task_id = previous_id
            else:
                task_id = next((ident for ident, state in self._analysis_tasks.items() if state["kind"] == kind), None)
        if task_id not in self._analysis_tasks:
            task_id = None
        saved = self._analysis_tasks.get(template_id if create else task_id)
        if saved is not None and saved["kind"] != kind:
            saved = None
        try:
            damping_key = f"damping/{model_digest(self.bridge_model_edit.text().strip())}"
        except (OSError, ValueError):
            damping_key = None
        damping_saved = self.settings.value(damping_key) if damping_key else None
        self._analysis_dialog_open = True
        dialog = QDialog(self)
        self._apply_analysis_dialog_theme(dialog)
        dialog.setWindowTitle("Lastmodell und Gleis" if load_only else
                              ("Auftrag hinzufügen · " if create else "") + self._ANALYSIS_KIND_NAMES[kind])
        dialog.setModal(True)
        screen = self.screen().availableGeometry()
        dialog.resize(min(730, screen.width() - 48), min(820 if not load_only else 440, screen.height() - 80))
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)
        scroll = QScrollArea(dialog)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer.addWidget(scroll, 1)
        form = QWidget()
        form.setObjectName("analysisDialogForm")
        form_layout = QVBoxLayout(form)
        form_layout.setContentsMargins(0, 0, 8, 0)
        form_layout.setSpacing(8)
        form_layout.setSizeConstraint(QLayout.SetMinimumSize)
        scroll.setWidget(form)
        cards = [self.load_input_card] if load_only else [self.load_input_card, self.input_card, self.speed_range_card, self.time_settings_card, self.result_settings_card]
        locations = [(card, card.parentWidget().layout(), card.parentWidget().layout().indexOf(card)) for card in cards]
        accepted = False
        mode_item = self.time_step_mode_combo.model().item(self.time_step_mode_combo.findData("convergence"))
        try:
            if not load_only and saved is not None:
                self._restore_analysis_snapshot(saved)
            elif not load_only and kind != before["kind"]:
                if saved is None:
                    self._analysis_workflow_mode = "search" if kind == "search" else "cases"
                    self._profile_editor_loading = True
                    try:
                        self._update_analysis_interface()
                    finally:
                        self._profile_editor_loading = False
                    if kind == "search" and self.analysis_scope_combo.currentData() != "range":
                        self.speed_expression_edit.setText("144-360")
                    if kind == "convergence":
                        self.time_step_mode_combo.setCurrentIndex(self.time_step_mode_combo.findData("convergence"))
                        self.analysis_transient_checkbox.setChecked(True)
                    elif self.time_step_mode_combo.currentData() == "convergence":
                        self.time_step_mode_combo.setCurrentIndex(self.time_step_mode_combo.findData("auto"))
            for card, _, _ in locations:
                form_layout.addWidget(card)
                card.show()
            if not load_only:
                self._update_analysis_scope_controls()
                self._update_time_step_controls()
                self.time_step_label.setVisible(kind != "convergence")
                self.time_step_mode_combo.setVisible(kind != "convergence")
                if mode_item is not None: mode_item.setEnabled(kind == "convergence")
            self._normalize_analysis_dialog_layout(dialog, form, cards)
            form_layout.addStretch(1)
            buttons = QHBoxLayout()
            buttons.addStretch(1)
            cancel = QPushButton("Abbrechen")
            ok = QPushButton("Hinzufügen" if create else "Übernehmen")
            ok.setObjectName("fineButton")
            cancel.clicked.connect(dialog.reject)
            def apply():
                if not self._apply_train_expression(show_error=True) or not self._apply_speed_expression(show_error=True, normalize=True): return
                if kind == "search" and self.analysis_scope_combo.currentData() != "range":
                    self._show_compact_message(QMessageBox.Warning, "Geschwindigkeitsscan", "Bitte einen Geschwindigkeitsbereich eingeben.")
                    return
                if kind == "convergence" and (len(self._selected_trains) != 1 or self.analysis_scope_combo.currentData() != "single" or not self.analysis_transient_checkbox.isChecked() or len(self._dt_convergence_values()) < 2):
                    self._show_compact_message(QMessageBox.Warning, "Konvergenz", "Bitte genau ein Zugmodell, eine Geschwindigkeit, transiente Analyse und mindestens zwei Δt-Punkte wählen.")
                    return
                dialog.accept()
            ok.clicked.connect(apply)
            for button in (cancel, ok):
                button.setFixedSize(126, 42)
                button.setStyleSheet("padding: 0px 12px;")
            buttons.addWidget(cancel); buttons.addWidget(ok); outer.addLayout(buttons)
            accepted = dialog.exec() == QDialog.Accepted
        finally:
            # Reparent before dialog destruction; original signal connections survive.
            if mode_item is not None: mode_item.setEnabled(True)
            self.time_step_label.show(); self.time_step_mode_combo.show()
            for card, old_layout, index in locations:
                form_layout.removeWidget(card)
                old_layout.insertWidget(index, card)
                card.show()
            if not accepted:
                if damping_key:
                    if damping_saved is None: self.settings.remove(damping_key)
                    else: self.settings.setValue(damping_key, damping_saved)
                    self.settings.sync()
                self._restore_analysis_snapshot(before)
            else:
                self._capture_analysis_profile_controls()
                state = self._analysis_snapshot()
                if create or task_id is None:
                    # Preserve the visible execution order and append the new task.
                    self._analysis_task_order = self._ordered_analysis_task_ids()
                    self._add_analysis_task_snapshot(state)
                else:
                    self._analysis_tasks[task_id] = state
                    self._queue_states.pop(task_id, None)
                    from models.lm71_queue import reference_ids
                    for ident, st in self._analysis_tasks.items():
                        if task_id in reference_ids(st):
                            self._queue_states[ident] = "Bereit"
                    self._active_analysis_task_id = task_id
                    self._analysis_live_baseline = copy.deepcopy(state)
            self._analysis_dialog_open = False
            if accepted:
                self._persist_analysis_queue()
            self._refresh_analysis_task_tree()
            self._refresh_analysis_plan()
            self._refresh_sidebar_geometry()
            if accepted and self._active_workflow_id == 2 and self._analysis_sidebar_kind == "loads":
                self._show_analysis_workspace("loads")
            dialog.deleteLater()

    def _refresh_analysis_summary_cards(self):
        # Compatibility with older GUI update paths.
        self._refresh_analysis_task_tree()

    def _stop_workflow_analysis(self):
        if self._queue_active:
            self._request_analysis_queue_stop()
        elif self._analysis_running:
            self._on_analysis_run_command()
        else:
            self.set_status("Keine laufende Analyse", 0)

    def _open_lm71_queue_dialog(self, task_id=None):
        if isinstance(task_id, bool): task_id = None
        if getattr(self, "_queue_draft_open", False) or getattr(self, "_analysis_dialog_open", False) or (self._queue_active and self._queue_stop):
            return
        if task_id is not None and not self._analysis_edit_allowed():
            return
        if not self._ensure_track_confirmation():
            return
        from lm71_queue_dialog import LM71QueueDialog
        if self._analysis_edit_allowed(): self._remember_active_analysis_task()
        candidates = {}
        order = self._ordered_analysis_task_ids()
        for ident, state in self._analysis_tasks.items():
            if state['kind'] != 'cases' or 'transient' not in state['types'] or (task_id in order and order.index(ident) >= order.index(task_id)):
                continue
            try:
                if len(self._parse_train_expression(state['train'])) == 1 and self._parse_train_expression(state['train'])[0].startswith("HSLM-A") and self._parse_speed_expression(state['speed'])['scope'] == 'single':
                    candidates[ident] = state
            except ValueError:
                pass
        initial = self._analysis_tasks.get(task_id, {}).get('lm71')
        self._queue_draft_open = True
        run_id = None
        dialog = None
        try:
            try:
                dialog = LM71QueueDialog(self, candidates, initial, editing=task_id is not None)
            except Exception as error:
                message = f"LM71-Dialog konnte nicht geöffnet werden: {error}"
                import traceback
                self.append_log(message + "\n" + traceback.format_exc())
                QMessageBox.warning(self, "LM71", message)
                return
            if dialog.exec() == QDialog.Accepted and dialog.result_state:
                if task_id in self._analysis_tasks:
                    self._analysis_tasks[task_id] = dialog.result_state
                    self._queue_states[task_id] = 'Bereit'
                else:
                    self._analysis_task_order = order
                    new_id = self._add_analysis_task_snapshot(dialog.result_state, activate=False)
                    if dialog.run_immediately:
                        run_id = new_id
                self._persist_analysis_queue()
                self._refresh_analysis_plan()
        finally:
            self._queue_draft_open = False
            if dialog is not None:
                dialog.deleteLater()
        if run_id is not None:
            self._start_analysis_queue(only_task_id=run_id)

    def _open_lm71(self) -> None:
        from lm71_results_dialog import LM71ResultsDialog
        previous = getattr(self, "_lm71_result_dialog", None)
        if previous is not None and previous.isVisible():
            from window_controls import restore_window
            restore_window(previous)
            return
        if previous is not None:
            previous.deleteLater()
        dialog = LM71ResultsDialog(self, self.output_dir_edit.text().strip())
        self._lm71_result_dialog = dialog
        dialog.show()

    def _open_grafikstudio(self) -> None:
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.open_grafikstudio()

    def _open_node_speed_scan(self) -> None:
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.open_node_speed_scan()

    def _open_beam_scope(self) -> None:
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.open_beam_scope()

    def _build_report_ribbon_page(self) -> QWidget:
        self.series_compare_button = self._create_ribbon_command("Dämpfung\nvergleichen", self.result_series_comparison_requested.emit, tooltip="Geschwindigkeitskurven oder Zeitverläufe am selben Knoten vergleichen")
        self.report_mapdl_button = self._create_ribbon_command(
            "In MAPDL\nöffnen", self.mapdl_open_result_requested.emit,
            tooltip="Aktuell geladenen RST-Lastfall in MAPDL /POST1 öffnen",
        )
        self.report_control_node_spin = NoWheelSpinBox()
        self.report_control_node_spin.setObjectName("ribbonNodeSelector")
        self.report_control_node_spin.setRange(0, 99999999)
        self.report_control_node_spin.setSpecialValueText("Node: Auto")
        self.report_control_node_spin.setPrefix("Node: ")
        self.report_control_node_spin.setValue(0)
        self.report_control_node_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.report_control_node_spin.setAlignment(Qt.AlignCenter)
        self.report_control_node_spin.setFixedSize(104, 54)
        self.report_control_node_spin.setToolTip(
            "Kontrollpunkt für Uz/Az. Auto verwendet den maßgebenden dynamischen "
            "Knoten; eine eingegebene Node-ID wird für alle verglichenen Kurven verwendet."
        )
        self.report_graphic_export_button = self._create_ribbon_command(
            "Grafik\nexportieren",
            self._export_current_chart_png,
            tooltip=(
                "Die aktuell sichtbare Berichtsgrafik als hochauflösende PNG "
                "exportieren. Hover-Markierung und Tooltip werden nicht mit exportiert."
            ),
        )
        self.report_curve_export_button = self._create_ribbon_command(
            "Kurvendaten\nexportieren",
            self._export_current_chart_csv,
            tooltip=(
                "Die Rohdaten der aktuell sichtbaren Kurve(n) unverändert als "
                "UTF-8-BOM CSV exportieren."
            ),
        )
        self.report_graphic_export_button.setEnabled(False)
        self.report_curve_export_button.setEnabled(False)
        excel_command = self._create_ribbon_command(
            "Excel\nexportieren", lambda: self.excel_button.click(), accent=True,
        )
        # Menu targets retain their enabled state; the MAPDL button is visible.
        self._report_ribbon_targets = QWidget(self)
        self._report_ribbon_targets.hide()
        solver_locked = (excel_command, self.series_compare_button)
        for target in (*solver_locked, self.report_graphic_export_button,
                       self.report_curve_export_button):
            target.setParent(self._report_ribbon_targets)

        def from_button(label, button):
            enabled = False if self._solver_ui_locked() and button in solver_locked else button
            return label, button.click, enabled

        self.report_time_menu_button = self._create_ribbon_menu_command("Zeitverlauf", lambda: [
            ("Uz", lambda: self._show_report_chart_mode_menu("uz", self.report_time_menu_button), None),
            ("Az", lambda: self._show_report_chart_mode_menu("az", self.report_time_menu_button), None)])
        self.report_convergence_menu_button = self._create_ribbon_command("Konvergenz", lambda: self._show_dt_convergence_menu(self.report_convergence_menu_button))
        page = self._create_ribbon_page([
            self._create_ribbon_group("Ergebnisse", [
                self._create_ribbon_command(
                    "Berechnungs-\nergebnisse", self._show_result_overview,
                    tooltip="Zur Ergebnisübersicht des geladenen Lastfalls zurückkehren (ohne erneutes RST-Lesen)"),
                self.report_mapdl_button,
            ]),
            self._create_ribbon_group("Diagramme", [self.report_time_menu_button,
                self._create_ribbon_command("Geschwindigkeits-\nverlauf", self._open_node_speed_scan,
                    tooltip="Kontrollknoten · Uz / Az und globale Maxima"),
                self.report_convergence_menu_button,
            ]),
            self._create_ribbon_group("Vergleich", [
                self._create_ribbon_menu_command("Vergleiche", lambda: [
                    ("Uz – Vergleich", lambda: self.report_chart_requested.emit("uz:compare"), None),
                    from_button("Dämpfung / Serien vergleichen", self.series_compare_button)]),
                self._create_ribbon_command("Dynamische\nBeiwerte", self._open_lm71,
                    tooltip="Gespeicherte LM71-Ergebnisse und HSLM-Vergleiche anzeigen"),
            ]),
            self._create_ribbon_group("Ausgabe", [
                self._create_ribbon_command("Grafikstudio", self._open_grafikstudio),
                self._create_ribbon_menu_command("Export", lambda: [
                    from_button("Grafik exportieren (PNG)", self.report_graphic_export_button),
                    from_button("Kurvendaten exportieren (CSV)", self.report_curve_export_button),
                    from_button("Excel exportieren", excel_command)]),
            ]),
        ])
        QTimer.singleShot(0, self._refresh_result_browser)
        return page

    def _effective_damping_output(self, base: str) -> str:
        d = self._damping_calibration
        if not base:
            return base
        if d is None:
            return str(undamped_output_base(base))
        return str(damping_output_base(base, self._damping_model_hash, d))

    def _result_project_base(self):
        output_edit=getattr(self,"output_dir_edit",None)
        base=str(output_edit.text()).strip() if output_edit is not None else ""
        if not base:
            model_edit=getattr(self,"bridge_model_edit",None)
            if model_edit is not None and model_edit.text().strip():
                base=str(Path(model_edit.text().strip()).parent)
        return base

    def _update_result_series_choices(self):
        # No global selector: the catalog is only used for hierarchical browsing
        # and the currently opened case's report context.
        base = self._result_project_base()
        self._result_series_catalog = discover_series(base) if base else []
        roots = {item.root for item in self._result_series_catalog}
        if getattr(self, "_active_result_series_root", None) not in roots:
            self._active_result_series_root = next(
                (item.root for item in self._result_series_catalog if item.series_id == 'Ohne_Daempfung'),
                next((item.root for item in self._result_series_catalog if item.series_id == 'legacy'), None))

    def _result_archive_root(self) -> Path | None:
        return getattr(self, "_active_result_series_root", None)

    def _activate_browser_case(self, case):
        if case["analysis"] == "transient":
            self._active_result_series_root = case["series_root"]
            return
        # Static is shared. Keep a previous damping context only if this same
        # speed/track actually has that transient series; otherwise prefer the
        # undamped counterpart, or the one unambiguous available series.
        dynamic = browser_case_choices(self._result_browser_data.get(case['train'], []),
                                       case['speed'], case['track'], 'transient')
        roots = list(dict.fromkeys(r['series_root'] for r in dynamic))
        if self._result_archive_root() in roots:
            return
        self._active_result_series_root = next((r['series_root'] for r in dynamic
            if r['series_id'] in ('Ohne_Daempfung','legacy')),
            roots[0] if len(roots) == 1 else case['series_root'])

    def select_result_series_for_rst(self, rst_file):
        """Synchronize report context after a read; never open the RST twice."""
        rst_file = Path(rst_file).resolve()
        self._update_result_series_choices()
        self._result_browser_data = self._scan_result_archive()
        self._rebuild_result_tree()
        for records in self._result_browser_data.values():
            for case in records:
                if case.get('convergence_rst') and Path(case['convergence_rst']).resolve() == rst_file:
                    self._activate_browser_case(case)
                    self._show_result_browser_detail(dict(case, view_rst=rst_file, convergence_view=True), reveal_tree=False)
                    return
                if case['rst_file'].resolve() == rst_file:
                    self._activate_browser_case(case)
                    self._show_result_browser_detail(case, reveal_tree=False)
                    return
        # Non-catalog RST (e.g. user-selected external result).
        self._active_result_series_root = analysis_root(rst_file.parent)
        self._report_external_rst = rst_file
        self._result_browser_current_rst = rst_file
        self._result_browser_convergence_view = False
        for card in self._result_cards_by_key.values():
            card.show()
        self._layout_report_result_cards()
        if self._active_workflow_id == 3:
            self._show_result_overview("results")

    def _scan_result_archive(self) -> dict[str, list[dict]]:
        return browser_cases(getattr(self, "_result_series_catalog", []))

    @staticmethod
    def _clear_layout_widgets(layout: QLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.deleteLater()
            elif child_layout is not None:
                BridgeToolWindow._clear_layout_widgets(child_layout)

    def _refresh_result_browser(self, reset: bool = False) -> None:
        if not hasattr(self, "result_browser_stack"):
            return
        self._update_result_series_choices()
        self._result_browser_data = self._scan_result_archive()
        self._rebuild_result_tree()
        if reset or self.result_browser_stack.currentIndex() == 0:
            self._show_result_browser_models()
            return
        train = getattr(self, "_result_browser_train", None)
        if train not in self._result_browser_data:
            self._show_result_browser_models()
            return
        speed = getattr(self, "_result_browser_speed", None)
        track = getattr(self, "_result_browser_track", None)
        kind = getattr(self, "_result_browser_analysis", None)
        candidates = browser_case_choices(self._result_browser_data[train], speed, track)
        selected = getattr(self, "_result_browser_selected_case", {}) or {}
        matched = next((r for r in candidates if r['analysis']==selected.get('analysis') and r['series_root']==selected.get('series_root')), None)
        if self.result_browser_stack.currentIndex() == 2:
            current = getattr(self, "_result_browser_current_rst", None)
            if matched and getattr(self, "_result_browser_convergence_view", False) and matched.get('convergence_directory'):
                if getattr(self, "_convergence_retained_open", False) and matched.get('convergence_rst') == current:
                    return
                # Background refresh must not open a new live-report window.
                if not self._solver_ui_locked():
                    self._open_convergence_archive(matched, reveal_tree=False)
                return
            if current and any(r['rst_file'].resolve()==Path(current).resolve() for r in candidates):
                self._result_browser_selected_case = matched or selected
                return  # Keep the already loaded formal result visible.
        elif getattr(self, "_result_browser_types_active", False) and matched:
            self._show_result_browser_result_types(matched)
            return
        if not candidates or speed is None:
            self._show_result_browser_speeds(train)
        elif kind is None or not any(r['analysis']==kind for r in candidates):
            self._show_result_browser_analysis(train, speed, track)
        else:
            self._show_result_browser_damping(train, speed, track, kind)

    def _sync_result_tree_controls(self, *_args):
        if not hasattr(self, "result_case_tree"):
            return
        self.result_tree_retained.setVisible(self.result_browser_stack.currentIndex() == 2 and not self.result_browser_retained_button.isHidden())

    def _show_result_extrema(self):
        self._show_workflow_page(3)
        if self.result_browser_stack.currentIndex() != 2 and not getattr(self, "_report_external_rst", None):
            self.set_status("Bitte zuerst einen berechneten Lastfall auswählen.", 0)
            return False
        self._sync_result_tree_controls()
        self._show_result_overview("extrema")
        self.result_properties_scroll.setFocus()
        return True

    def _rebuild_result_tree(self):
        if not hasattr(self, "result_case_tree"):
            return
        data = getattr(self, "_result_browser_data", {})
        if data == self._result_tree_snapshot:
            return
        self._result_tree_snapshot = data
        tree = self.result_case_tree
        # Search temporarily expands branches. Keep the pre-search state for
        # rebuilding, including the valid state where every branch is closed.
        baseline = getattr(self, "_result_tree_search_expansion", None)
        expanded = self._result_tree_expanded_keys() if baseline is None else baseline
        tree.setUpdatesEnabled(False)
        tree.blockSignals(True)
        try:
            tree.clear()
            self._result_tree_actions = {}
            self._result_tree_leaf_items = {}
            def branch(parent, text, key):
                item = QTreeWidgetItem(parent, [text])
                item.setData(0, Qt.UserRole+1, key)
                return item
            def leaf(parent, text, case, kind):
                item = QTreeWidgetItem(parent, [text])
                identity = (str(case["rst_file"]), str(case["series_root"]), kind)
                index = len(self._result_tree_actions)
                item.setData(0, Qt.UserRole, index)
                item.setToolTip(0, str(case.get("convergence_directory") if kind == "convergence" else case["rst_file"]))
                self._result_tree_actions[index] = (case, kind)
                self._result_tree_leaf_items[identity] = item
                return item
            for train, cases in sorted(data.items(), key=lambda pair: (0, int(pair[0][1:])) if pair[0].startswith("A") and pair[0][1:].isdigit() else (1, pair[0])):
                root = branch(tree, f"HSLM-{train}", f"train:{train}")
                for speed, track in sorted({(c["speed"], c["track"]) for c in cases}):
                    skey = f"{train}:{speed:g}:{track}"
                    speed_item = branch(root, f"{speed:g} km/h · {track.replace('track','Gleis ')}", skey)
                    for kind, title in (("transient", "Dynamisch"), ("static", "Statisch")):
                        subset = browser_case_choices(cases, speed, track, kind)
                        if not subset:
                            continue
                        group = branch(speed_item, title, skey+":"+kind)
                        for case, label in zip(subset, browser_choice_labels(subset)):
                            parent = group
                            if kind == "transient" or len(subset) > 1:
                                parent = branch(group, label, skey+":"+kind+":"+str(case["series_root"]))
                            if Path(case["rst_file"]).is_file():
                                leaf(parent, "Berechnungsergebnisse", case, "result")
                            if case.get("convergence_directory"):
                                leaf(parent, "Δt-Konvergenz", case, "convergence")
            if not data:
                item = QTreeWidgetItem(tree, ["Keine berechneten Lastfälle"])
                item.setFlags(Qt.ItemIsEnabled)
            self._restore_result_tree_expansion(expanded)
            self._filter_result_tree(self.result_tree_search.text())
            selected = getattr(self, "_result_browser_selected_case", None)
            if selected and self.result_browser_stack.currentIndex() == 2:
                self._select_result_tree_case(selected, reveal=False)
        finally:
            tree.blockSignals(False)
            tree.setUpdatesEnabled(True)

    def _result_tree_expanded_keys(self):
        """Remember branch identities, even when the resulting set is empty."""
        tree = self.result_case_tree
        expanded = set()
        def visit(item):
            key = item.data(0, Qt.UserRole+1)
            if key is not None and item.isExpanded():
                expanded.add(key)
            for i in range(item.childCount()):
                visit(item.child(i))
        for i in range(tree.topLevelItemCount()):
            visit(tree.topLevelItem(i))
        return expanded

    def _restore_result_tree_expansion(self, expanded):
        tree = self.result_case_tree
        def visit(item):
            key = item.data(0, Qt.UserRole+1)
            if key is not None:
                item.setExpanded(key in expanded)
            for i in range(item.childCount()):
                visit(item.child(i))
        for i in range(tree.topLevelItemCount()):
            visit(tree.topLevelItem(i))

    def _filter_result_tree(self, text):
        query = str(text).casefold().strip()
        tree = self.result_case_tree
        baseline = getattr(self, "_result_tree_search_expansion", None)
        if query:
            if baseline is None:
                baseline = self._result_tree_expanded_keys()
                self._result_tree_search_expansion = baseline
            self._restore_result_tree_expansion(baseline)
        elif baseline is not None:
            self._restore_result_tree_expansion(baseline)
            self._result_tree_search_expansion = None
        def visit(item, prefix=""):
            path = prefix+" "+item.text(0)
            own = not query or all(word in path.casefold() for word in query.split())
            child_match = False
            for i in range(item.childCount()):
                child_match = visit(item.child(i), path) or child_match
            match = own or child_match
            item.setHidden(not match)
            if query and child_match:
                item.setExpanded(True)
            return match
        for i in range(tree.topLevelItemCount()):
            visit(tree.topLevelItem(i))

    def _activate_result_tree_item(self, item, _col=0):
        if item is None or not self.result_browser_stack.isEnabled():
            return
        index = item.data(0, Qt.UserRole)
        entry = self._result_tree_actions.get(index)
        if entry is None:
            return
        case, kind = entry
        if kind == "convergence":
            self._open_convergence_archive(case)
        else:
            self._open_result_browser_case(case)

    def _activate_result_tree_keyboard(self, item, column=0):
        entry = self._result_tree_actions.get(item.data(0, Qt.UserRole)) if item else None
        if entry:
            case, kind = entry
            current = getattr(self, "_result_browser_current_rst", None)
            current_kind = "convergence" if getattr(self, "_result_browser_convergence_view", False) else "result"
            if current is not None and Path(current) == Path(case["rst_file"]) and kind == current_kind:
                return  # The mouse-click handler has already opened this result.
        self._activate_result_tree_item(item, column)

    def _select_result_tree_case(self, case, *, reveal=True):
        if not hasattr(self, "_result_tree_leaf_items"):
            return
        kind = "convergence" if case.get("convergence_view") or getattr(self, "_result_browser_convergence_view", False) else "result"
        identity = (str(case["rst_file"]), str(case["series_root"]), kind)
        item = self._result_tree_leaf_items.get(identity)
        if item is None:
            return
        # Automatic result refresh must not reopen a manually closed branch.
        # Explicit user navigation may still reveal the selected case.
        if item.isHidden():
            return
        parent = item.parent()
        while parent is not None:
            if parent.isHidden() or (not reveal and not parent.isExpanded()):
                return
            if reveal:
                parent.setExpanded(True)
            parent = parent.parent()
        self.result_case_tree.setCurrentItem(item)
        if reveal:
            self.result_case_tree.scrollToItem(item)

    def _show_result_browser_models(self) -> None:
        if not hasattr(self, "result_browser_model_layout"):
            return
        self._clear_layout_widgets(self.result_browser_model_layout)
        data = getattr(self, "_result_browser_data", {}) or self._scan_result_archive()
        self._result_browser_data = data
        self._result_browser_train = None
        self._result_browser_speed = None
        self._result_browser_track = None
        self._result_browser_analysis = None
        self._result_browser_current_rst = None

        if not data:
            label = QLabel("Keine berechneten Lastfälle")
            label.setObjectName("resultBrowserPlaceholder")
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignCenter)
            self.result_browser_model_layout.addWidget(label, 0, 0)
        else:
            trains = sorted(
                data,
                key=lambda name: (99 if name == "B" else int(name[1:])),
            )
            for index, train in enumerate(trains):
                cases = {(c["speed"],c["track"]) for c in data[train]}
                button = QPushButton()
                button.setObjectName("resultBrowserButton")
                button.setCursor(Qt.PointingHandCursor)
                button.setMinimumHeight(42)
                button.setMaximumHeight(46)

                row = QHBoxLayout(button)
                row.setContentsMargins(12, 0, 12, 0)
                row.setSpacing(8)

                train_label = QLabel(f"HSLM-{train}")
                train_label.setObjectName("resultBrowserButtonTitle")
                count_label = QLabel(
                    f"{len(cases)} Lastfall"
                    + ("" if len(cases) == 1 else "e")
                )
                count_label.setObjectName("resultBrowserButtonCount")
                count_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

                row.addWidget(train_label)
                row.addStretch(1)
                row.addWidget(count_label)

                button.clicked.connect(
                    lambda _checked=False, selected=train:
                        self._show_result_browser_speeds(selected)
                )
                self.result_browser_model_layout.addWidget(button, index, 0)

            self.result_browser_model_layout.setColumnStretch(0, 1)
            self.result_browser_model_layout.setRowStretch(len(trains), 1)

        self.result_browser_stack.setCurrentIndex(0)

    def _result_browser_peak_groups(self, train):
        # Reuse JSON-only peaks during navigation; the browser refresh replaces
        # _result_browser_data and thus invalidates this small in-memory cache.
        data = self._result_browser_data
        if getattr(self, "_peak_browser_data", None) is not data:
            self._peak_browser_data = data
            self._peak_browser_groups = {}
        if train not in self._peak_browser_groups:
            self._peak_browser_groups[train] = governing_groups(data.get(train, []))
        return self._peak_browser_groups[train]

    def _show_browser_peak_summary(self, groups, cases=None):
        summary = peak_summary_html(groups, cases)
        if summary:
            self.result_browser_peak_summary.setText(summary)
            self.result_browser_peak_summary.show()

    def _browser_list_header(self, title, back):
        self._result_browser_types_active = False
        self._clear_layout_widgets(self.result_browser_speed_layout)
        self.result_browser_speed_title.setText(title)
        self.result_browser_peak_summary.hide()
        self._result_browser_list_back = back
        self.result_browser_stack.setCurrentIndex(1)

    def _browser_list_button(self, title, callback, *, subtitle="", tooltip="", dots=()):
        button = QPushButton()
        button.setObjectName("resultBrowserButton")
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(42 if not subtitle else 52)
        # Child labels are mouse-transparent; put the full legend on the button.
        button.setToolTip("\n\n".join(filter(None, [tooltip] + [text for text, _ in dots])))
        row=QHBoxLayout(button);row.setContentsMargins(10,4,10,4);row.setSpacing(6)
        if dots:
            balance = QWidget(); balance.setFixedWidth(9*len(dots)+6*(len(dots)-1))
            balance.setAttribute(Qt.WA_TransparentForMouseEvents,True);row.addWidget(balance)
        col=QVBoxLayout();col.setContentsMargins(0,0,0,0);col.setSpacing(3)
        label=QLabel(title);label.setObjectName("resultBrowserSpeedText")
        label.setWordWrap(True);label.setAlignment(Qt.AlignCenter)
        label.setAttribute(Qt.WA_TransparentForMouseEvents,True);col.addWidget(label)
        if subtitle:
            sub=QLabel(subtitle);sub.setObjectName("resultBrowserButtonCount")
            sub.setWordWrap(True);sub.setAlignment(Qt.AlignCenter)
            sub.setAttribute(Qt.WA_TransparentForMouseEvents,True);col.addWidget(sub)
        row.addLayout(col,1)
        for label, name in dots:
            dot=QLabel();dot.setObjectName(name);dot.setFixedSize(9,9)
            dot.setToolTip(label);dot.setAttribute(Qt.WA_TransparentForMouseEvents,True);row.addWidget(dot)
        button.clicked.connect(lambda _checked=False: callback())
        self.result_browser_speed_layout.addWidget(button)

    def _result_browser_back(self):
        back=getattr(self,"_result_browser_list_back",None)
        (back or self._show_result_browser_models)()

    def _show_result_browser_speeds(self, train: str) -> None:
        self._result_browser_train = train
        self._result_browser_speed = self._result_browser_track = self._result_browser_analysis = None
        self._result_browser_current_rst = None
        self._browser_list_header(f"HSLM-{train} · Geschwindigkeit und Gleis",self._show_result_browser_models)
        cases=self._result_browser_data.get(train,[])
        groups=self._result_browser_peak_groups(train)
        self._show_browser_peak_summary(groups)
        for speed,track in sorted({(c['speed'],c['track']) for c in cases}):
            subset=browser_case_choices(cases,speed,track)
            self._browser_list_button(f"{speed:g} km/h · {track.replace('track','Gleis ')}",
                lambda s=speed,t=track:self._show_result_browser_analysis(train,s,t),
                dots=peak_dots(groups,subset))
        if not cases:
            label=QLabel("Keine Lastfälle für dieses Zugmodell");label.setObjectName("resultBrowserPlaceholder");self.result_browser_speed_layout.addWidget(label)
        self.result_browser_speed_layout.addStretch(1)

    def _show_result_browser_analysis(self, train, speed, track):
        self._result_browser_train=train;self._result_browser_speed=speed;self._result_browser_track=track
        self._result_browser_analysis=None;self._result_browser_current_rst=None
        heading=f"HSLM-{train} · {speed:g} km/h · {track.replace('track','Gleis ')}"
        self._browser_list_header(heading+"\nAnalyseart",lambda:self._show_result_browser_speeds(train))
        cases=browser_case_choices(self._result_browser_data.get(train,[]),speed,track)
        groups=self._result_browser_peak_groups(train)
        self._show_browser_peak_summary(groups,cases)
        for kind, label in (("static","Statisch"),("transient","Dynamisch")):
            subset=[c for c in cases if c['analysis']==kind]
            if not subset: continue
            if kind=='static' and len(subset)==1:
                action=lambda c=subset[0]:self._open_result_browser_case(c)
            else:
                action=lambda k=kind:self._show_result_browser_damping(train,speed,track,k)
            self._browser_list_button(label,action,dots=peak_dots(groups,subset))
        self.result_browser_speed_layout.addStretch(1)

    def _show_result_browser_damping(self, train, speed, track, kind='transient'):
        self._result_browser_train=train;self._result_browser_speed=speed;self._result_browser_track=track
        self._result_browser_analysis=kind;self._result_browser_current_rst=None
        heading=f"HSLM-{train} · {speed:g} km/h · {track.replace('track','Gleis ')}"
        self._browser_list_header(heading+("\nDynamisch · Dämpfung" if kind=='transient' else "\nStatische Ergebnisse"),
                                  lambda:self._show_result_browser_analysis(train,speed,track))
        cases=browser_case_choices(self._result_browser_data.get(train,[]),speed,track,kind)
        groups=self._result_browser_peak_groups(train)
        self._show_browser_peak_summary(groups,cases)
        for case,label in zip(cases,browser_choice_labels(cases)):
            title, sep, detail = label.partition(' · f₁=')
            self._browser_list_button(title,lambda c=case:(self._show_result_browser_result_types(c) if c['analysis']=='transient' else self._open_result_browser_case(c)),
                                      subtitle=('f₁='+detail if sep else ''),tooltip=str(case['rst_file']),
                                      dots=peak_dots(groups,[case]))
        self.result_browser_speed_layout.addStretch(1)

    def _show_result_browser_result_types(self, case: dict) -> None:
        self._result_browser_selected_case = case
        self._result_browser_current_rst = None
        self._browser_list_header(case['damping_label'], lambda: self._show_result_browser_damping(case['train'], case['speed'], case['track'], case['analysis']))
        self._result_browser_types_active = True
        if Path(case['rst_file']).is_file():
            self._browser_list_button("Berechnungsergebnisse", lambda: self._open_result_browser_case(case))
        if case.get('convergence_directory'):
            self._browser_list_button("Δt-Konvergenz", lambda: self._open_convergence_archive(case))
        self.result_browser_speed_layout.addStretch(1)

    def _open_convergence_archive(self, case: dict, *, reveal_tree=True) -> None:
        if self._solver_ui_locked():
            self._show_saved_result_dialog(case, convergence=True)
            return
        if not self._report_read_allowed():
            return
        self._prepare_report_case_view()
        self._activate_browser_case(case)
        self._set_model_overlay_from_result_case(case)
        self._show_result_browser_detail(dict(case, convergence_view=True), reveal_tree=reveal_tree)
        self.convergence_archive_requested.emit(case)
        if self._active_workflow_id == 3:
            self._show_result_overview("results")

    def _set_model_overlay_from_result_case(self, case: dict) -> None:
        """Zeigt den im Ergebnisbrowser gewählten Lastfall sofort im Modellkopf."""
        train_key = str(case.get("train", "")).strip().upper()
        if train_key == "B":
            base_values = {
                "model": "HSLM-B",
                "type": "Einzellastzug",
                "n": "—",
                "D": "—",
                "d": "—",
                "P": "—",
                "axles": "—",
            }
        else:
            params = HSLM_A_TABLE.get(train_key)
            if params:
                n = int(params["N"])
                base_values = {
                    "model": f"HSLM-{train_key}",
                    "type": "Universalzug",
                    "n": str(n),
                    "D": f"{float(params['D']):.1f} m",
                    "d": f"{float(params['d']):.1f} m",
                    "P": f"{float(params['P']):.1f} kN",
                    "axles": str(2 * n + 14),
                }
            else:
                base_values = {
                    "model": f"HSLM-{train_key}" if train_key else "—",
                    "type": "—",
                    "n": "—",
                    "D": "—",
                    "d": "—",
                    "P": "—",
                    "axles": "—",
                }

        speed = case.get("speed")
        try:
            speed_text = f"{float(speed):.1f} km/h"
        except (TypeError, ValueError):
            speed_text = "—"
        track = str(case.get("track", "")).lower()
        track_text = track.replace("track", "Gleis ") if track else "—"
        base_values["speed"] = speed_text
        base_values["track"] = track_text
        self._current_model_overlay_info = dict(base_values)
        if hasattr(self, "model_geometry_preview"):
            self.model_geometry_preview.set_train_info(
                self._current_model_overlay_info
            )

    def _show_result_browser_detail(self, case: dict, *, reveal_tree=True) -> None:
        self._result_browser_train = case["train"]
        self._result_browser_speed = case["speed"]
        self._result_browser_track = case["track"]
        self._result_browser_analysis = case["analysis"]
        self._result_browser_selected_case = {k:v for k,v in case.items() if k not in ('view_rst','convergence_view')}
        self._result_browser_types_active = False
        convergence = bool(case.get("convergence_view"))
        self._result_browser_convergence_view = convergence
        self._report_external_rst = None
        self._result_browser_current_rst = Path(case.get("view_rst", case["rst_file"]))
        for key, card in self._result_cards_by_key.items():
            card.setVisible(not convergence or key in {"displacement", "acceleration"})
        self.result_browser_retained_button.setVisible(convergence and bool(case.get("convergence_rst")))
        mode = "Statisch" if case["analysis"] == "static" else "Dynamisch"
        track_text = case["track"].replace("track", "Gleis ")
        title=f"HSLM-{case['train']} · {case['speed']:g} km/h\n{mode} · {track_text}"
        if case['analysis'] != 'static': title += "\n" + case['damping_label']
        title += "\nΔt-Konvergenz" if convergence else "\nBerechnungsergebnisse"
        self.result_browser_detail_title.setText(title)
        self.result_browser_stack.setCurrentIndex(2)
        self._sync_result_tree_controls()
        self._select_result_tree_case(case, reveal=reveal_tree)
        self._layout_report_result_cards()
        self._refresh_report_heading()
        QTimer.singleShot(0, self._refresh_report_heading)
        if self._active_workflow_id == 3 and not getattr(self, "_report_chart_active", False):
            self._show_result_overview("results")

    def _report_read_allowed(self) -> bool:
        controller = getattr(self, "controller", None)
        if getattr(self, "_queue_active", False) or (controller is not None and any(
                getattr(controller, name, None) is not None for name in
                ("_mapdl_thread", "_auto_scan_thread", "_result_thread", "_modal_thread", "_lm71_queue_thread", "_mesh_preview_thread"))):
            self.set_status("Bitte laufenden Vorgang zuerst beenden.", None)
            self.append_log("Lastfallwechsel nicht möglich: laufender Vorgang.")
            return False
        if controller is not None and controller._grafikstudio_busy():
            self.append_log("Lastfallwechsel nicht möglich: Grafikstudio arbeitet noch.")
            return False
        return True

    def _open_result_browser_case(self, case: dict) -> None:
        if self._solver_ui_locked():
            self._show_saved_result_dialog(case)
            return
        if not self._report_read_allowed():
            return
        if not Path(case["rst_file"]).is_file():
            self.set_status("RST-Datei nicht gefunden", 0)
            self.append_log(f"FEHLER: RST-Datei fehlt: {case['rst_file']}")
            return
        self._prepare_report_case_view()
        self._activate_browser_case(case)
        self._show_result_browser_detail(case)
        self._set_model_overlay_from_result_case(case)
        self._open_result_file_direct(Path(case["rst_file"]))

    def _result_browser_back_from_detail(self) -> None:
        train = getattr(self, "_result_browser_train", None)
        speed = getattr(self, "_result_browser_speed", None)
        track = getattr(self, "_result_browser_track", None)
        kind = getattr(self, "_result_browser_analysis", None)
        if train is None or speed is None:
            self._show_result_browser_models()
        elif kind == 'transient' and getattr(self, "_result_browser_selected_case", None):
            case = self._result_browser_selected_case
            self._show_result_browser_result_types(case)
        elif kind == 'transient' or len(browser_case_choices(self._result_browser_data.get(train,[]),speed,track,'static'))>1:
            self._show_result_browser_damping(train,speed,track,kind)
        else:
            self._show_result_browser_analysis(train,speed,track)

    def _open_retained_convergence_rst(self) -> None:
        case = getattr(self, "_result_browser_selected_case", {}) or {}
        rst = case.get("convergence_rst")
        if rst:
            self._open_result_file_direct(Path(rst))

    def _open_result_file_direct(self, rst_file: Path) -> None:
        if not self._report_read_allowed():
            return
        rst_file = Path(rst_file)
        if not rst_file.is_file():
            QMessageBox.warning(
                self,
                "Ergebnis nicht gefunden",
                f"Die RST-Datei existiert nicht mehr:\n{rst_file}",
            )
            self._refresh_result_browser(reset=True)
            return
        self.settings.setValue("paths/last_result_directory", str(rst_file.parent))
        request = {
            "rst_file": str(rst_file),
            "result_directory": str(rst_file.parent),
            "output_dir": str(rst_file.parent),
            "displacement_mode": self.displacement_combo.currentData(),
            "displacement_name": self.displacement_combo.currentText(),
            "bridge_model": (
                self.bridge_model_edit.text().strip()
                if Path(self.bridge_model_edit.text().strip()).is_file()
                else ""
            ),
            "open_existing_result": True,
            "report_browse": True,
        }
        self.append_log(f"Lastfall direkt geöffnet: {rst_file.name}")
        self.results_read_requested.emit(request)

    def _selected_saved_report_case(self):
        item = self.result_case_tree.currentItem() if hasattr(self, "result_case_tree") else None
        entry = self._result_tree_actions.get(item.data(0, Qt.UserRole)) if item is not None else None
        return entry[0] if entry else (getattr(self, "_live_report_case", None) or getattr(self, "_result_browser_selected_case", None))

    def _show_saved_result_dialog(self, case, quantity=None, *, convergence=False):
        """Display signed curves in the existing report; never activate a solver case."""
        from models.live_report import saved_curves, saved_peak_notes
        if not convergence:
            self._live_report_case = dict(case)
        wanted = str(quantity or "uz").lower()
        self._live_report_selection = (str(case.get("rst_file")), wanted, convergence)
        try:
            source, curves, notes = saved_curves(case, wanted, convergence=convergence)
            if not convergence:
                notes = saved_peak_notes(case) + notes
            if notes:
                self.append_log("Gespeicherte Ergebnisse: " + " | ".join(notes))
            if curves:
                self.show_time_history_plot(**curves[0])
                return
            self._show_live_report_notes(case, notes, "Keine gespeicherte Konvergenzkurve verfügbar." if convergence else "Zeitverlauf wird aus der abgeschlossenen RST gelesen …")
            if convergence:
                self.set_status("Keine gespeicherte Konvergenzkurve verfügbar.", None)
                return
            self._read_live_rst_curve(case, wanted)
        except Exception as error:
            self.set_status(str(error), None)
            self.append_log(f"Gespeicherte Ergebnisse: {error}")

    def _show_live_report_notes(self, case, notes, message):
        if self._active_workflow_id != 3:
            return
        panel = getattr(self, "_live_report_notes_panel", None)
        if panel is None:
            panel = QPlainTextEdit(self.preview_stack)
            panel.setReadOnly(True)
            panel.setStyleSheet("QPlainTextEdit { background: white; color: #222; border: 0; padding: 18px; font-size: 13px; }")
            self._live_report_notes_panel = panel
            self.preview_stack.addWidget(panel)
        panel.setPlainText("Lastfall: " + Path(case.get("rst_file", "Ergebnis")).stem + "\n\n" + "\n".join(notes) + "\n\n" + message)
        self._report_chart_active = False
        self._report_overview_active = False
        self._set_chart_export_enabled(False)
        self.preview_stack.setCurrentWidget(panel)
        self.load_control_frame.hide()
        self._refresh_report_curve_stats()

    def _read_live_rst_curve(self, case, quantity):
        """A separate Python/DPF process reads a verified completed RST copy."""
        from models.live_report import live_read_spec
        if getattr(self, "_live_rst_process", None) is not None:
            self._show_live_report_notes(case, [], "Eine RST-Auswertung läuft bereits. Danach erneut auswählen.")
            self.set_status("Eine RST-Auswertung läuft bereits.", None)
            return
        try:
            spec = live_read_spec(case, quantity)
        except (OSError, ValueError, TypeError) as error:
            from models.live_report import saved_peak_notes
            self._show_live_report_notes(case, saved_peak_notes(case), str(error))
            self.set_status(str(error), None)
            self.append_log(f"RST-Lesen nicht möglich: {error}")
            return
        selection = self._live_report_selection
        process = QProcess(self)
        self._live_rst_process = process
        self._live_rst_stdout = bytearray()
        self._live_rst_stderr = bytearray()
        process.setWorkingDirectory(str(project_root()))
        process.readyReadStandardOutput.connect(lambda: self._live_rst_stdout.extend(bytes(process.readAllStandardOutput())))
        process.readyReadStandardError.connect(lambda: self._live_rst_stderr.extend(bytes(process.readAllStandardError())))
        def finish(code=1, *_):
            if getattr(self, "_live_rst_process", None) is not process:
                return
            self._live_rst_stdout.extend(bytes(process.readAllStandardOutput()))
            self._live_rst_stderr.extend(bytes(process.readAllStandardError()))
            self._live_rst_process = None
            try:
                line = next(line for line in reversed(self._live_rst_stdout.decode("utf-8", errors="replace").splitlines()) if line.startswith("BRIDGETOOL_LIVE_RESULT="))
                result = json.loads(line.split("=", 1)[1])
                if code or "error" in result:
                    raise ValueError(result.get("error", "DPF-Auswertung fehlgeschlagen."))
                if self._active_workflow_id == 3 and getattr(self, "_live_report_selection", None) == selection:
                    self.show_time_history_plot(**result["curve"])
                self.append_log("RST-Kontrollknoten-Zeitverlauf gelesen (unabhängige Auswertung).")
            except Exception as error:
                self.append_log(f"RST-Auswertung fehlgeschlagen: {error}; " + self._live_rst_stderr.decode("utf-8", errors="replace")[-600:])
                if self._active_workflow_id == 3 and getattr(self, "_live_report_selection", None) == selection:
                    from models.live_report import saved_peak_notes
                    self._show_live_report_notes(case, saved_peak_notes(case), "RST-Auswertung fehlgeschlagen: " + str(error))
                self.set_status("RST-Auswertung fehlgeschlagen; siehe Protokoll.", None)
            finally:
                process.deleteLater()
        process.finished.connect(finish)
        def failed(error):
            if error == QProcess.ProcessError.FailedToStart:
                finish(1)
        process.errorOccurred.connect(failed)
        program, args = worker_command("models.live_rst_worker", json.dumps(spec))
        process.start(program, args)
        self.append_log("RST-Zeitverlauf wird separat aus einer geprüften Kopie gelesen: " + str(spec["rst"]))

    def _show_report_chart_mode_menu(
        self,
        quantity: str,
        anchor_widget: QWidget,
    ) -> None:
        """Zeigt die Darstellungsart erst beim Klick auf Uz·t bzw. Az·t."""
        quantity = str(quantity).strip().lower()
        if self._solver_ui_locked():
            case = self._selected_saved_report_case()
            if case:
                self._show_saved_result_dialog(case, quantity)
            else:
                self.set_status("Bitte zuerst einen gespeicherten Lastfall im Navigator auswählen.", None)
            return
        menu = QMenu(self)
        menu.setObjectName("reportModeMenu")

        dynamic_action = menu.addAction("Dynamisch")
        static_action = menu.addAction("Statisch")
        compare_action = menu.addAction("Vergleich dynamisch / statisch")

        if quantity == "az":
            static_action.setEnabled(False)
            static_action.setToolTip(
                "Für eine statische Wanderlast ist keine Beschleunigung definiert."
            )

        chosen = menu.exec(
            anchor_widget.mapToGlobal(QPoint(0, anchor_widget.height()))
        )
        if chosen is dynamic_action:
            mode = "dynamic"
        elif chosen is static_action:
            mode = "static"
        elif chosen is compare_action:
            mode = "compare"
        else:
            return

        self.report_chart_requested.emit(f"{quantity}:{mode}")

    def _show_dt_convergence_menu(self, anchor_widget: QWidget) -> None:
        """Wählt die Δt-Konvergenzkurve wie bei Uz·t/Az·t erst beim Klick aus."""
        if self._solver_ui_locked():
            case = self._selected_saved_report_case()
            if case and case.get("convergence_directory"):
                self._show_saved_result_dialog(case, convergence=True)
            else:
                self.set_status("Bitte einen Lastfall mit gespeicherter Δt-Konvergenz auswählen.", None)
            return
        menu = QMenu(self)
        menu.setObjectName("reportModeMenu")
        uz_action = menu.addAction("Uz · Δt")
        az_action = menu.addAction("Az · Δt")

        chosen = menu.exec(
            anchor_widget.mapToGlobal(QPoint(0, anchor_widget.height()))
        )
        if chosen is uz_action:
            self.dt_convergence_chart_requested.emit("uz")
        elif chosen is az_action:
            self.dt_convergence_chart_requested.emit("az")

    def _toggle_ribbon_collapsed(self) -> None:
        collapsed = self.ribbon_stack.isVisible()
        self.ribbon_stack.setVisible(not collapsed)
        self.ribbon_collapse_button.setText("⌄" if collapsed else "⌃")
        self.settings.setValue("layout/ribbon_collapsed", collapsed)

    def _update_ribbon_project_label(self, model_path: str = "") -> None:
        if not hasattr(self, "ribbon_project_label"):
            return
        normalized = str(model_path).strip()
        if not normalized and hasattr(self, "bridge_model_edit"):
            normalized = self.bridge_model_edit.text().strip()
        name = Path(normalized).name if normalized else "Kein Modell ausgewählt"
        self.ribbon_project_label.setText(name)
        self.ribbon_project_label.setToolTip(normalized)

    def _show_settings_dialog(self) -> None:
        existing = getattr(self, "_settings_dialog", None)
        if existing is not None:
            self._settings_cleanup_button.setEnabled(not self._solver_ui_locked())
            existing.exec()
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._settings_dialog = dialog
        dialog.setObjectName("settingsDialog")
        dialog.setWindowTitle("Einstellungen")
        dialog.setModal(True)
        dialog.setMinimumWidth(620)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(16)

        title = QLabel("Einstellungen")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        output_card = QFrame()
        output_card.setObjectName("panelCard")
        output_layout = QVBoxLayout(output_card)
        output_layout.setContentsMargins(16, 16, 16, 16)
        output_layout.setSpacing(10)

        output_title = QLabel("Ausgabeordner")
        output_title.setObjectName("sectionLabel")
        output_layout.addWidget(output_title)

        output_row = QHBoxLayout()
        output_row.setSpacing(8)

        # Die dauerhaft verwendeten Widgets bleiben im wiederverwendbaren Dialog.
        self.output_dir_edit.setParent(output_card)
        output_button = QPushButton("Durchsuchen")
        output_button.clicked.connect(self._browse_output_directory)

        output_row.addWidget(self.output_dir_edit, 1)
        output_row.addWidget(output_button)
        output_layout.addLayout(output_row)
        layout.addWidget(output_card)

        storage_card = QFrame()
        storage_card.setObjectName("panelCard")
        storage_layout = QVBoxLayout(storage_card)
        storage_layout.setContentsMargins(16, 16, 16, 16)
        storage_layout.setSpacing(12)

        storage_title = QLabel("SPEICHERSTRATEGIE")
        storage_title.setObjectName("sectionLabel")
        storage_layout.addWidget(storage_title)

        for checkbox in (
            self.auto_cleanup_checkbox,
            self.keep_db_checkbox,
            self.keep_out_checkbox,
        ):
            checkbox.setParent(storage_card)
            storage_layout.addWidget(checkbox)

        cleanup_button = QPushButton("Ergebnisse bereinigen …")
        self._settings_cleanup_button = cleanup_button
        cleanup_button.setToolTip("Dateien des aktuellen Lastfalls nach Bestätigung bereinigen.")
        cleanup_button.setEnabled(not self._solver_ui_locked())
        cleanup_button.clicked.connect(dialog.accept)
        cleanup_button.clicked.connect(lambda _checked=False: self.result_cleanup_requested.emit())
        storage_layout.addWidget(cleanup_button, 0, Qt.AlignLeft)
        layout.addWidget(storage_card)

        close_button = QPushButton("Schließen")
        close_button.setObjectName("settingsCloseButton")
        close_button.setMinimumHeight(40)
        close_button.clicked.connect(dialog.accept)
        layout.addWidget(close_button)

        QTimer.singleShot(
            0,
            lambda current_dialog=dialog:
                self._apply_dark_title_bar(current_dialog),
        )
        dialog.exec()

    def _show_dialog_page(self, index: int, title: str) -> None:
        """Compatibility entry point: show the work area instead of a dialog."""
        self.page_stack.setCurrentIndex(index)
        self.workflow_panel_title.setText(title)
        self.workflow_panel.show()

    def _show_modal_result_dialog(self, kind: str) -> None:
        self._show_workflow_page(1)
        if kind == "resonance":
            self._update_resonance_candidates()
            dialog = self.modal_resonance_dialog
        else:
            dialog = self.modal_modes_dialog
        from window_controls import restore_window
        restore_window(dialog)

    def _show_workflow_page(self, index: int) -> None:
        """Select a logical page, retaining the existing analysis and result state."""
        if index != 2:
            self._stop_catalog_animation()
        if index not in self.WORKFLOW_ORDER:
            return
        previous = self._active_workflow_id
        self._active_workflow_id = index
        # Keep a generous input form, and a compact navigator on other pages.
        if (previous == 2) != (index == 2):
            available = sum(self.main_splitter.sizes())
            if available > 0:
                left = 345
                left = min(left, max(265, available - 260))
                self.main_splitter.setSizes([left, max(260, available - left)])
        titles = {0: "Modellinformationen", 1: "Modalanalyse",
                  2: "Auftragsliste", 3: "Lastfälle"}
        self._show_dialog_page(index, titles[index])
        if index == 2:
            loads = getattr(self, "_analysis_sidebar_kind", "loads") == "loads"
            self.analysis_sidebar_stack.setCurrentWidget(self.load_catalog_tree if loads else self.analysis_task_tree)
            self.workflow_panel_title.setText("Lastmodelle" if loads else "Auftragsliste")
        self._update_workflow_title(index)
        if hasattr(self, "report_workspace_controls"):
            self.report_workspace_controls.setVisible(index == 3)
            self.modal_workspace_controls.setVisible(index == 1)
            self.report_control_node_spin.setVisible(index == 3)
        if hasattr(self, "preview_stack"):
            if index == 3 and (getattr(self, "_report_overview_active", False) or self.report_view_combo.currentData() == "results" and not getattr(self, "_report_chart_active", False)):
                self._show_result_overview(getattr(self, "_report_overview_kind", "results"))
            elif index == 3 and getattr(self, "_report_chart_active", False):
                self.preview_stack.setCurrentWidget(self.time_history_plot)

                self.load_control_frame.setVisible(False)
                self._set_chart_export_enabled(self.time_history_plot.has_valid_plot())
            else:
                self.show_model_preview(preserve_report=True)
                if index == 2:
                    self._show_analysis_workspace(getattr(self, "_analysis_workspace_kind", "loads"))
                elif index == 1:
                    self._update_modal_workspace_label()
                    self._show_modal_preview_selection()

        ribbon_index = self.WORKFLOW_ORDER.index(index)
        self.ribbon_stack.setCurrentIndex(ribbon_index)
        for number, button in enumerate(self.workflow_buttons):
            button.setChecked(number == ribbon_index)
        if hasattr(self, "model_geometry_preview"):
            self._update_model_overlay_info()
            self.model_geometry_preview.set_train_info(getattr(self, "_current_model_overlay_info", {}))
            self.model_geometry_preview.set_load_visible(index == 2)
        if hasattr(self, "load_control_frame"):
            self.load_control_frame.setVisible(index == 2 and getattr(self, "_analysis_workspace_kind", "loads") == "model")
        if index == 3:
            if not getattr(self, "_queue_active", False):
                self._refresh_result_browser(reset=False)
            self._refresh_report_heading()
            self._refresh_report_curve_stats()

    def _build_analysis_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("analysisPage")

        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        # Load definition and analysis share the original single input form.
        layout.addWidget(self._build_sidebar(), 1)

        return page

    def _build_model_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("modelPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.model_page_path = QLineEdit(page)
        self.model_page_path.setReadOnly(True)
        self.model_page_path.hide()
        tree = self.model_navigator_tree = QTreeWidget()
        tree.setObjectName("workflowTree")
        tree.setHeaderHidden(True)
        tree.setColumnCount(1)
        tree.setRootIsDecorated(True)
        tree.setMouseTracking(True)
        tree.setIndentation(14)
        tree.setUniformRowHeights(False)
        tree.header().setStretchLastSection(False)
        tree.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._model_tree_path = None
        self._model_tree_root = QTreeWidgetItem(tree, ["Kein Modell ausgewählt"])
        self._model_tree_groups = {}
        for label in ("Geometrie & Abmessungen", "Knoten & Elemente", "Materialien",
                      "Querschnitte", "Randbedingungen", "FE-Netz", "Quelldatei"):
            self._model_tree_groups[label] = QTreeWidgetItem(self._model_tree_root, [label])
        self._model_tree_root.setExpanded(True)
        tree.itemClicked.connect(self._expand_model_information)
        tree.itemDoubleClicked.connect(self._edit_model_name)
        tree.itemChanged.connect(self._store_model_name)
        tree.setContextMenuPolicy(Qt.CustomContextMenu)
        tree.customContextMenuRequested.connect(self._model_tree_menu)
        tree.setToolTip("Kategorie anklicken: Details aufklappen. Modellname: Doppelklick oder Rechtsklick zum Umbenennen.")
        layout.addWidget(tree, 1)
        self.model_warning_label = QLabel(page)
        self.model_warning_label.setWordWrap(True)
        self.model_warning_label.hide()
        return page

    def _model_alias_key(self, path):
        return "model_alias/" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()

    def _expand_model_information(self, item, _column):
        if item.childCount():
            item.setExpanded(True)

    def _edit_model_name(self, item, column=0):
        if item is self._model_tree_root and self._model_tree_path is not None:
            self.model_navigator_tree.editItem(item, 0)

    def _store_model_name(self, item, column):
        if item is not self._model_tree_root or column != 0 or self._model_tree_path is None:
            return
        name = item.text(0).strip() or self._model_tree_path.name
        if name != item.text(0):
            self.model_navigator_tree.blockSignals(True)
            item.setText(0, name)
            self.model_navigator_tree.blockSignals(False)
        self.settings.setValue(self._model_alias_key(self._model_tree_path), name)
        self.settings.sync()

    def _model_tree_menu(self, pos):
        tree = self.model_navigator_tree
        item = tree.itemAt(pos)
        if item is None:
            return
        menu = QMenu(tree)
        rename = menu.addAction("Modell umbenennen") if item is self._model_tree_root and self._model_tree_path is not None else None
        copy = menu.addAction("Information kopieren")
        chosen = menu.exec(tree.viewport().mapToGlobal(pos))
        if rename is not None and chosen is rename:
            self._edit_model_name(item)
        elif chosen is copy:
            QApplication.clipboard().setText(item.text(0))
        menu.deleteLater()

    def _populate_model_tree(self, info, rows=()):
        tree = self.model_navigator_tree
        root = self._model_tree_root
        old_path = self._model_tree_path
        expanded = {name for name, item in self._model_tree_groups.items() if item.isExpanded()}
        tree.blockSignals(True)
        try:
            self._model_tree_path = info.path if info is not None else None
            root.setFlags((root.flags() | Qt.ItemIsEditable) if info is not None else (root.flags() & ~Qt.ItemIsEditable))
            root.setText(0, str(self.settings.value(self._model_alias_key(info.path), info.path.name)) if info is not None else "Kein Modell ausgewählt")
            root.setToolTip(0, str(info.path) if info is not None else "")
            groups = self._model_tree_groups
            for item in groups.values():
                item.takeChildren()
            if info is None:
                return
            mapping = {
                "Datei": "Quelldatei", "Abmessungen X × Y × Z": "Geometrie & Abmessungen",
                "Keypoints": "Geometrie & Abmessungen", "Linien": "Geometrie & Abmessungen",
                "Knoten": "Knoten & Elemente", "Balkenelemente": "Knoten & Elemente",
                "Elementtypen": "Knoten & Elemente", "Strukturelemente": "Knoten & Elemente",
                "MASS21-Elemente": "Knoten & Elemente", "Materialnummern": "Materialien",
                "Querschnitte": "Querschnitte", "Randbedingungsbefehle": "Randbedingungen",
                "Netzteilung je Linie": "FE-Netz", "Quellmodell enthält Lösung": "Quelldatei",
            }
            for label, value in rows:
                parent = groups[mapping.get(label, "Quelldatei")]
                detail = QTreeWidgetItem(parent, [f"{label}: {value}"])
                detail.setToolTip(0, f"{label}: {value}")
            # Display literal source definitions, not assumed or evaluated MAPDL properties.
            # Limit only the optional source preview, never the existing model counts.
            try:
                material_nodes = {}
                section_node = None
                command_count = {}
                with info.path.open(encoding="utf-8", errors="ignore") as source:
                    for raw in source:
                        line = raw.split("!", 1)[0].strip().rstrip(",")
                        fields = [part.strip() for part in line.split(",")]
                        cmd = fields[0].upper()
                        parent = None
                        if cmd == "MP" and len(fields) >= 4:
                            key = fields[2]
                            if key not in material_nodes:
                                material_nodes[key] = QTreeWidgetItem(groups["Materialien"], [f"Material {key} · APDL"])
                            parent = material_nodes[key]
                        elif cmd == "SECTYPE" and len(fields) >= 2:
                            section_node = QTreeWidgetItem(groups["Querschnitte"], [f"Querschnitt {fields[1]} · APDL"])
                            parent = section_node
                        elif cmd in {"SECDATA", "SECOFFSET", "SECCONTROL"} and section_node is not None:
                            parent = section_node
                        elif cmd in {"D", "DK"}:
                            parent = groups["Randbedingungen"]
                        elif cmd in {"LESIZE", "ESIZE", "LMESH"}:
                            parent = groups["FE-Netz"]
                        if parent is not None:
                            key = id(parent)
                            count = command_count.get(key, 0)
                            if count < 100:
                                detail = QTreeWidgetItem(parent, [line])
                                detail.setToolTip(0, line)
                            elif count == 100:
                                QTreeWidgetItem(parent, ["Weitere Befehle siehe Quelldatei …"])
                            command_count[key] = count + 1
            except OSError:
                pass
            for name, item in groups.items():
                item.setExpanded(old_path == info.path and name in expanded)
            root.setExpanded(True)
        finally:
            tree.blockSignals(False)

    def _register_model_preview(
        self,
        preview: ModelGeometryPreview,
    ) -> ModelGeometryPreview:
        self._model_preview_widgets.append(preview)
        return preview

    def _set_model_previews_inspection(
        self,
        info: ModelInspection | None,
    ) -> None:
        self._real_mesh_source = ""
        self._real_mesh_identity = None
        self._mesh_preview_status = ""
        for preview in self._model_preview_widgets:
            preview.set_inspection(info)

    def has_mapdl_mesh(self):
        return self._real_mesh_source == "MAPDL"

    def set_mesh_preview_status(self, message):
        self._mesh_preview_status = str(message)
        self.model_navigator_tree.setToolTip(self.model_warning_label.text() + "\n" + self._mesh_preview_status)
        group = self._model_tree_groups["FE-Netz"]
        for index in range(group.childCount()):
            item = group.child(index)
            if item.text(0).startswith("FE-Knoten: "):
                item.setText(0, "FE-Knoten: " + self._mesh_preview_status)
                item.setToolTip(0, self._mesh_preview_status)
                return
        item = QTreeWidgetItem(group, ["FE-Knoten: " + self._mesh_preview_status])
        item.setToolTip(0, self._mesh_preview_status)

    def _auto_load_model_mesh(self):
        if getattr(self, "_queue_closing", False):
            return
        if QApplication.activeModalWidget() is not None:
            self._mesh_preview_timer.start()
            return
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.load_model_mesh()

    def _manual_load_model_mesh(self):
        self._mesh_preview_timer.stop()
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.load_model_mesh(manual=True)

    def set_real_fe_nodes(
        self,
        nodes: tuple[tuple[int, float, float, float], ...] | list[
            tuple[int, float, float, float]
        ],
        *, source: str = "RST",
    ) -> None:
        """Übernimmt exakt die FE-Knoten des aktuellen Modells."""
        self._real_mesh_source = source if nodes else ""
        self._real_mesh_identity = None
        if nodes:
            path = Path(self.bridge_model_edit.text().strip()).resolve()
            try:
                self._real_mesh_identity = (path, hashlib.sha256(path.read_bytes()).hexdigest())
            except OSError:
                nodes = ()
                self._real_mesh_source = ""
        for preview in self._model_preview_widgets:
            preview.set_rst_fe_nodes(nodes, source=source)
        if nodes:
            label = f"{len(nodes)} echte Knoten ({source})"
            group = self._model_tree_groups["Knoten & Elemente"]
            for index in range(group.childCount()):
                item = group.child(index)
                if item.text(0).startswith("Knoten: "):
                    item.setText(0, "Knoten: " + label)
                    item.setToolTip(0, label)
                    break
            self.set_mesh_preview_status(label)
        QTimer.singleShot(0, self._refresh_real_load_previews)

    def _mesh_nodes_for_preview(self, path):
        if not self._real_mesh_identity:
            return (), "APDL-Vorschau"
        try:
            path = Path(path).resolve()
            identity = (path, hashlib.sha256(path.read_bytes()).hexdigest())
            if identity == self._real_mesh_identity:
                return self.model_geometry_preview._rst_fe_nodes, self._real_mesh_source
        except OSError:
            pass
        return (), "APDL-Vorschau"

    def _refresh_real_load_previews(self):
        if getattr(self, "_queue_closing", False):
            return
        if getattr(self, "_load_visualization_case", None) is not None:
            old_time = self._load_visualization_case.dt_s * self.load_slider.value()
            self._invalidate_load_visualization()
            self._prepare_load_visualization(quiet=True)
            if self._load_visualization_case is not None:
                self.load_slider.setValue(round(old_time/self._load_visualization_case.dt_s))
        if hasattr(self, "load_catalog_page") and self.preview_stack.currentWidget() is self.load_catalog_page:
            case = self._catalog_case
            step = self.catalog_slider.value()
            old_time = step * case.dt_s if case is not None else None
            self._show_catalog_load(getattr(self, "_catalog_load_key", "A1"))
            if old_time is not None and self._catalog_case is not None:
                self.catalog_slider.setValue(round(old_time/self._catalog_case.dt_s))
            elif old_time is None and self._catalog_lm71_positions:
                self.catalog_slider.setValue(step)

    def _build_shared_model_preview_card(
        self,
        *,
        show_controls: bool = False,
    ) -> tuple[QFrame, ModelGeometryPreview]:
        card = QFrame()
        card.setObjectName("panelCard")

        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        preview_container = QWidget()
        preview_container.setObjectName("modelPreviewContainer")
        preview_layout = QGridLayout(preview_container)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(0)

        self.preview_stack = QStackedWidget()
        self.preview_stack.setObjectName("previewStack")

        preview = self._register_model_preview(
            ModelGeometryPreview()
        )
        preview.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Expanding,
        )
        self.time_history_plot = TimeHistoryPlotWidget()
        self.preview_stack.addWidget(preview)
        self.preview_stack.addWidget(self.time_history_plot)
        self.preview_stack.addWidget(self.result_properties_scroll)
        preview_layout.addWidget(self.preview_stack, 0, 0)
        self.view_overlay_bar = self._build_view_overlay()
        preview_layout.addWidget(self.view_overlay_bar, 0, 0, Qt.AlignVCenter | Qt.AlignRight)
        self.view_overlay_bar.raise_()

        self.workspace_header = QFrame()
        self.workspace_header.setObjectName("workspaceHeader")
        workspace_header_layout = QHBoxLayout(self.workspace_header)
        workspace_header_layout.setContentsMargins(0, 0, 0, 0)
        workspace_header_layout.setSpacing(8)
        self.workspace_title = QLabel("Berechnungsergebnisse · Lastfall auswählen")
        self.workspace_title.setObjectName("panelTitle")
        self.workspace_title.setWordWrap(True)
        workspace_header_layout.addWidget(self.workspace_title, 1)
        self.report_control_node_spin.setObjectName("workbenchNodeSelector")
        self.report_control_node_spin.setMinimumHeight(30)
        self.report_control_node_spin.setMinimumWidth(96)
        self.report_control_node_spin.setMaximumWidth(130)
        self.report_control_node_spin.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.report_control_node_spin.hide()
        workspace_header_layout.addWidget(self.report_control_node_spin, 0, Qt.AlignRight | Qt.AlignVCenter)
        layout.addWidget(self.workspace_header)
        self.workspace_header.hide()
        self._build_design_workspace_controls(layout)
        layout.addWidget(preview_container, 1)

        if show_controls:
            # Load animation controls for the merged ANALYSE page.
            self.load_control_frame = QFrame()
            self.load_control_frame.setObjectName("loadControlFrame")
            self.load_control_frame.setFixedHeight(42)
            self.load_control_frame.setSizePolicy(
                QSizePolicy.Expanding,
                QSizePolicy.Fixed,
            )

            load_control_layout = QHBoxLayout(self.load_control_frame)
            load_control_layout.setContentsMargins(0, 0, 0, 0)
            load_control_layout.setSpacing(4)

            self.load_step_back_button = QPushButton("«")
            self.load_step_back_button.setFixedSize(32, 34)
            self.load_step_back_button.setEnabled(False)
            self.load_step_back_button.setToolTip("Einen Schritt zurück")
            self.load_step_back_button.clicked.connect(
                self._step_load_backward
            )

            self.load_play_button = QPushButton("▶")
            self.load_play_button.setFixedSize(34, 34)
            self.load_play_button.setEnabled(False)
            self.load_play_button.clicked.connect(
                self._toggle_load_animation
            )

            self.load_step_forward_button = QPushButton("»")
            self.load_step_forward_button.setFixedSize(32, 34)
            self.load_step_forward_button.setEnabled(False)
            self.load_step_forward_button.setToolTip("Einen Schritt vor")
            self.load_step_forward_button.clicked.connect(
                self._step_load_forward
            )

            self.load_speed_edit = QLineEdit("1.0×")
            self.load_speed_edit.setObjectName("loadSpeedEdit")
            self.load_speed_edit.setFixedSize(56, 34)
            self.load_speed_edit.setAlignment(Qt.AlignCenter)
            self.load_speed_edit.setToolTip(
                "Animationsgeschwindigkeit frei eingeben (0.1× bis 2.0×), z. B. 0.25×, 0.5× oder 1.0×"
            )
            self.load_speed_edit.editingFinished.connect(
                self._current_load_animation_speed
            )

            self.load_step_label = QLabel("Schritt — / —  |  t = — s")
            self.load_step_label.setMinimumWidth(110)
            self.load_step_label.setMaximumWidth(190)
            self.load_step_label.setAlignment(Qt.AlignCenter)

            self.load_slider = QSlider(Qt.Horizontal)
            self.load_slider.setRange(0, 0)
            self.load_slider.setEnabled(False)
            self.load_slider.setMinimumWidth(55)
            self.load_slider.setFixedHeight(26)
            self.load_slider.setSizePolicy(
                QSizePolicy.Expanding,
                QSizePolicy.Fixed,
            )
            self.load_slider.valueChanged.connect(
                self._on_load_slider_changed
            )

            # Alle sichtbaren Steuerelemente in einer einzigen, ruhigen Zeile:
            # Schritt zurück | Play | Schritt vor | Tempo | Slider | Status | Excel
            load_control_layout.addWidget(self.load_step_back_button)
            load_control_layout.addWidget(self.load_play_button)
            load_control_layout.addWidget(self.load_step_forward_button)
            load_control_layout.addWidget(self.load_speed_edit)
            load_control_layout.addWidget(self.load_slider, 1)
            load_control_layout.addWidget(self.load_step_label)

            self.load_control_frame.setVisible(False)
            layout.addWidget(self.load_control_frame)

        return card, preview

    def _build_design_workspace_controls(self, layout):
        # MODAL: the existing RST/MAPDL viewer remains authoritative; no fake
        # mode geometry or additional eigensolver is introduced.
        self.modal_workspace_controls = QFrame()
        self.modal_workspace_controls.setObjectName("workbenchControls")
        row = QHBoxLayout(self.modal_workspace_controls)
        row.setContentsMargins(5, 3, 5, 3)
        prev = QPushButton("‹")
        nxt = QPushButton("›")
        for button, step in ((prev, -1), (nxt, 1)):
            button.setFixedWidth(30)
            button.clicked.connect(lambda _checked=False, delta=step: self._step_modal_selection(delta))
        self.modal_workspace_label = QLabel("Eigenform auswählen")
        self.modal_workspace_label.setWordWrap(True)
        view = QPushButton("Eigenform anzeigen")
        view.clicked.connect(self._open_selected_mode_shape)
        row.addWidget(prev)
        row.addWidget(self.modal_workspace_label, 1)
        row.addWidget(nxt)
        row.addWidget(view)
        layout.addWidget(self.modal_workspace_controls)
        self.modal_workspace_controls.hide()
        self.modal_table.currentCellChanged.connect(self._sync_modal_detail_selection)
        self.modal_frequency_list.currentCellChanged.connect(self._on_modal_frequency_selected)
        self.modal_preview = ModalPreviewWidget()
        self.preview_stack.addWidget(self.modal_preview)

        # ANALYSE: a view of the existing input selection, not a second job queue.
        self._analysis_workspace_kind = "loads"
        self.analysis_plan_page = QWidget()
        plan = QVBoxLayout(self.analysis_plan_page)
        plan.setContentsMargins(10, 0, 10, 10)
        title = QLabel("Auftragsliste")
        title.setObjectName("panelTitle")
        plan.addWidget(title)
        self.analysis_plan_table = AnalysisPlanTable(self, self.analysis_plan_page)
        self.analysis_plan_table.setObjectName("workflowTable")
        self.analysis_plan_table.setHorizontalHeaderLabels(["Nr.", "Analyseart", "Lastmodell", "v [km/h]", "Gleis", "Status"])
        self.analysis_plan_table.verticalHeader().hide()
        self.analysis_plan_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.analysis_plan_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.analysis_plan_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        plan.addWidget(self.analysis_plan_table, 1)
        self.analysis_plan_summary = QLabel("")
        self.analysis_plan_summary.setWordWrap(True)
        plan.addWidget(self.analysis_plan_summary)
        action = QPushButton("Offene Aufträge starten")
        action.setObjectName("fineButton")
        action.clicked.connect(lambda: self._on_analysis_run_command())
        self.analysis_plan_start_button = action
        plan.addWidget(action)
        self.preview_stack.addWidget(self.analysis_plan_page)
        self.load_catalog_page = QWidget()
        catalog = QVBoxLayout(self.load_catalog_page)
        catalog.setContentsMargins(12, 0, 12, 12)
        catalog.setSpacing(6)
        viewport = QWidget()
        view_layout = QGridLayout(viewport)
        view_layout.setContentsMargins(0, 0, 0, 0)
        self.load_catalog_preview = ModelGeometryPreview()
        self.load_catalog_preview.catalog_preview = True
        self.load_catalog_preview.set_load_visible(True)
        view_layout.addWidget(self.load_catalog_preview, 0, 0)
        catalog.addWidget(viewport, 1)
        bar = QHBoxLayout()
        self.catalog_play = QPushButton("▶")
        self.catalog_play.setFixedSize(36, 34)
        self.catalog_play.clicked.connect(self._toggle_catalog_animation)
        self.catalog_slider = QSlider(Qt.Horizontal)
        self.catalog_slider.setRange(0, 0)
        self.catalog_slider.valueChanged.connect(self._update_catalog_position)
        self.catalog_position = QLabel("—")
        back = QPushButton("«")
        forward = QPushButton("»")
        for button, step in ((back, -1), (forward, 1)):
            button.setFixedSize(32, 34)
            button.clicked.connect(lambda _checked=False, delta=step: self._step_catalog_position(delta))
        bar.addWidget(back)
        bar.addWidget(self.catalog_play)
        bar.addWidget(forward)
        bar.addWidget(self.catalog_slider, 1)
        bar.addWidget(self.catalog_position)
        catalog.addLayout(bar)
        self.catalog_timer = QTimer(self)
        self.catalog_timer.setInterval(35)
        self.catalog_timer.timeout.connect(self._advance_catalog_animation)
        self._catalog_case = None
        self._catalog_lm71_rails = ()
        self._catalog_lm71_positions = ()
        self.preview_stack.addWidget(self.load_catalog_page)

        # ERGEBNISSE: expose original Uz/Az chart commands and control node in
        # the same central view; other quantities still use their extrema cards.
        self.report_workspace_controls = QFrame()
        self.report_workspace_controls.setObjectName("workbenchControls")
        report = QVBoxLayout(self.report_workspace_controls)
        report.setContentsMargins(0, 0, 0, 0)
        report.setSpacing(5)

        self.report_hidden_top = QWidget()
        hidden_layout = QVBoxLayout(self.report_hidden_top)
        hidden_layout.setContentsMargins(0, 0, 0, 0)
        hidden_layout.setSpacing(0)

        qrow = QHBoxLayout()
        qrow.setSpacing(4)
        self.report_quantity_buttons = {}
        self._report_workspace_quantity = "uz"
        for label, key in (("Uz", "uz"), ("Az", "az"), ("V", "shear"), ("M", "moment"), ("R", "reaction")):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setObjectName("workbenchQuantity")
            button.setMinimumWidth(38)
            button.clicked.connect(lambda _checked=False, k=key: self._select_workspace_quantity(k))
            qrow.addWidget(button)
            self.report_quantity_buttons[key] = button
        qrow.addStretch(1)
        hidden_layout.addLayout(qrow)

        line = QHBoxLayout()
        self.report_view_combo = NoWheelComboBox()
        for label, key in (("Zeitverlauf", "time"), ("Geschwindigkeitsverlauf", "speed"), ("Statisch / Dynamisch", "compare"), ("Δt-Konvergenz", "convergence"), ("Extremwerte", "extrema"), ("Modellansicht", "model"), ("Berechnungsergebnisse", "results")):
            self.report_view_combo.addItem(label, key)
        line.addWidget(self.report_view_combo, 1)
        show = QPushButton("Anzeigen")
        show.clicked.connect(self._show_workspace_result)
        line.addWidget(show)
        hidden_layout.addLayout(line)
        self.report_hidden_top.hide()
        report.addWidget(self.report_hidden_top)
        self.report_view_combo.setCurrentIndex(self.report_view_combo.findData("results"))
        self.report_view_combo.activated.connect(lambda _index: self._show_workspace_result())

        self.report_curve_stats = QWidget()
        stat_row = QHBoxLayout(self.report_curve_stats)
        stat_row.setContentsMargins(0, 2, 0, 0)
        stat_row.setSpacing(8)
        self._report_curve_stat_labels = []
        for name in ("Minimum", "Maximum", "Max. Betrag"):
            tile = QFrame()
            tile.setStyleSheet("QFrame {background: #F1F2F4; border: none; border-radius: 6px;} QLabel {background: transparent; color: #333333;}")
            tile_layout = QVBoxLayout(tile)
            tile_layout.setContentsMargins(12, 8, 12, 8)
            tile_layout.addWidget(QLabel(name))
            value = QLabel("—")
            value.setStyleSheet("font-size: 19px; font-weight: 600;")
            value.setWordWrap(True)
            tile_layout.addWidget(value)
            self._report_curve_stat_labels.append(value)
            stat_row.addWidget(tile, 1)
        report.addWidget(self.report_curve_stats)
        self.report_curve_stats.hide()
        layout.addWidget(self.report_workspace_controls)
        self.report_workspace_controls.hide()
        self.report_quantity_buttons["uz"].setChecked(True)

    def _step_modal_selection(self, step):
        table = self.modal_frequency_list
        if table.rowCount():
            row = table.currentRow()
            table.setCurrentCell(max(0, min(table.rowCount()-1, row + step if row >= 0 else 0)), 0)

    def _refresh_modal_frequency_list(self):
        table = self.modal_frequency_list
        previous = table.item(table.currentRow(), 0)
        previous_mode = previous.data(Qt.UserRole) if previous else None
        self._modal_list_syncing = True
        try:
            table.clearContents()
            rows = list(self._modal_rows)
            table.setRowCount(len(rows) if rows else self.modal_modes_spin.value())
            selected_row = 0
            for row, (mode, freq) in enumerate(rows or [(i, None) for i in range(1, table.rowCount()+1)]):
                item = QTableWidgetItem(str(mode))
                if freq is not None:
                    item.setData(Qt.UserRole, int(mode))
                table.setItem(row, 0, item)
                f = QTableWidgetItem(f"{freq:.6f}" if freq is not None else "—")
                f.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(row, 1, f)
                if mode == previous_mode:
                    selected_row = row
            if table.rowCount():
                table.setCurrentCell(selected_row, 0)
        finally:
            self._modal_list_syncing = False
        self._on_modal_frequency_selected()

    def _on_modal_frequency_selected(self, *_args):
        if getattr(self, "_modal_list_syncing", False):
            return
        item = self.modal_frequency_list.item(self.modal_frequency_list.currentRow(), 0)
        mode = item.data(Qt.UserRole) if item else None
        if mode is not None:
            self._modal_list_syncing = True
            try:
                for row in range(self.modal_table.rowCount()):
                    detail = self.modal_table.item(row, 0)
                    if detail and detail.data(Qt.UserRole) == mode:
                        self.modal_table.setCurrentCell(row, 0)
                        self.mode_shape_spin.setValue(int(mode))
                        break
            finally:
                self._modal_list_syncing = False
        self._update_modal_workspace_label()
        self._show_modal_preview_selection()

    def _sync_modal_detail_selection(self, *_args):
        if getattr(self, "_modal_list_syncing", False):
            return
        item = self.modal_table.item(self.modal_table.currentRow(), 0)
        mode = item.data(Qt.UserRole) if item else None
        if mode is None:
            return
        for row in range(self.modal_frequency_list.rowCount()):
            simple = self.modal_frequency_list.item(row, 0)
            if simple and simple.data(Qt.UserRole) == mode:
                self.modal_frequency_list.setCurrentCell(row, 0)
                break

    def _update_modal_workspace_label(self, *_args):
        if not hasattr(self, "modal_workspace_label"):
            return
        row = self.modal_frequency_list.currentRow()
        mode = self.modal_frequency_list.item(row, 0) if row >= 0 else None
        freq = self.modal_frequency_list.item(row, 1) if row >= 0 else None
        if mode and freq and mode.data(Qt.UserRole) is not None:
            self.modal_workspace_label.setText(f"Mode {mode.data(Qt.UserRole)} · {freq.text()} Hz")
        else:
            self.modal_workspace_label.setText("Eigenform auswählen")

    def _show_modal_preview_selection(self):
        if not hasattr(self, "modal_preview") or getattr(self, "_active_workflow_id", -1) != 1:
            return
        self.preview_stack.setCurrentWidget(self.modal_preview)

        self.load_control_frame.hide()
        item = self.modal_frequency_list.item(self.modal_frequency_list.currentRow(), 0)
        mode = item.data(Qt.UserRole) if item else None
        if not self.modal_run_button.isEnabled():
            self.modal_preview.clear_preview("Modalanalyse / Berechnung läuft …")
            return
        if mode is None or not self._modal_result_directory:
            self.modal_preview.clear_preview("Zuerst eine Modalanalyse ausführen.")
            return
        try:
            if self._modal_model_hash and model_digest(self.bridge_model_edit.text().strip()) != self._modal_model_hash:
                raise ValueError("Modalergebnisse gehören zu einem anderen FE-Modell.")
            directory = Path(self._modal_result_directory)
            rst = next((p for p in (directory / "modal_analysis.rst", directory / "file.rst") if p.is_file()), None)
            if rst is None:
                files = list(directory.glob("*.rst"))
                if len(files) != 1:
                    raise ValueError("Keine eindeutig zuordenbare Modal-RST gefunden.")
                rst = files[0]
            frequency = dict(self._modal_rows)[int(mode)]
        except (OSError, ValueError, KeyError) as exc:
            self.modal_preview.clear_preview(str(exc))
            return
        self.modal_preview.request(rst, int(mode), float(frequency))

    def _show_load_catalog(self):
        self._analysis_sidebar_kind = "loads"
        self._analysis_workspace_kind = "loads"
        self._show_workflow_page(2)

    def _show_task_catalog(self):
        self._analysis_sidebar_kind = "tasks"
        self._analysis_workspace_kind = "plan"
        self._show_workflow_page(2)

    def _select_catalog_load(self, item, _column=0):
        if item is not None:
            self._show_catalog_load(item.data(0, Qt.UserRole))

    def _edit_catalog_load(self):
        if getattr(self, "_catalog_load_key", "A1") == "LM71":
            self._open_lm71_queue_dialog()
        else:
            self._open_analysis_load_dialog()
            if self._active_workflow_id == 2 and self._analysis_sidebar_kind == "loads":
                self._show_catalog_load(self._catalog_load_key)

    def _show_catalog_load(self, key):
        from models.lm71 import AXLE_LOAD_KN, UDL_KN_M, AXLE_OFFSETS_M
        if key == "LM71":
            name = "LM71"
            axles = [(x, AXLE_LOAD_KN) for x in AXLE_OFFSETS_M]
        elif key == "B":
            name = "HSLM-B"
            n, d, P = self.hslm_b_axles_spin.value(), self.hslm_b_spacing_spin.value(), self.hslm_b_load_spin.value()
            axles = [(a.offset_m, a.load_kN) for a in hslm_b_axles(n, d, P)]
        else:
            key = key if key in HSLM_A_TABLE else "A1"
            name = "HSLM-" + key
            axles = [(a.offset_m, a.load_kN) for a in hslm_a_axles(key)]
        self._catalog_load_key = key
        self._analysis_workspace_kind = "loads"
        self.preview_stack.setCurrentWidget(self.load_catalog_page)

        self.load_control_frame.hide()
        self._prepare_catalog_geometry(key, name, axles)

    def _stop_catalog_animation(self):
        if hasattr(self, "catalog_timer"):
            self.catalog_timer.stop()
            self.catalog_play.setText("▶")

    def _prepare_catalog_geometry(self, key, name, axles):
        from models.lm71 import scan_positions
        self._stop_catalog_animation()
        self.load_timer.stop()
        self.load_play_button.setText("▶")
        preview = self.load_catalog_preview
        preview.clear_load_state()
        self._catalog_case = None
        self._catalog_lm71_rails = ()
        self._catalog_lm71_positions = ()
        self.catalog_slider.setEnabled(False)
        self.catalog_slider.blockSignals(True)
        self.catalog_slider.setRange(0, 0)
        self.catalog_slider.blockSignals(False)
        self.catalog_play.setEnabled(False)
        self.catalog_position.setText("—")
        self.catalog_position.setToolTip("")
        params = HSLM_A_TABLE.get(key, {})
        n = len(axles) if key in ("B", "LM71") else params["N"]
        speed = float(self.speed_spin.value())
        info = {"model": name, "n": str(n), "D": f"{params['D']:g} m" if params else "—",
                "d": f"{params['d']:g} m" if params else f"{self.hslm_b_spacing_spin.value():g} m",
                "P": f"{axles[0][1]:g} kN", "axles": str(len(axles)), "speed": f"{speed:g} km/h"}
        preview.set_train_info(info)
        preview.setToolTip("")
        path = Path(self.bridge_model_edit.text().strip())
        track = self.track_combo.currentData()
        try:
            if not path.is_file():
                raise ValueError("Bitte zuerst ein gültiges APDL-Modell auswählen.")
            inspection = self.model_geometry_preview.inspection
            if inspection is None or inspection.path.resolve() != path.resolve():
                inspection = inspect_apdl_model(path)
            if preview.inspection is not inspection:
                preview.set_inspection(inspection)
                main = self.model_geometry_preview
                if main.inspection is inspection and main._rst_fe_nodes:
                    preview.set_rst_fe_nodes(main._rst_fe_nodes, source=main._fe_node_source)
            fe_nodes, node_source = self._mesh_nodes_for_preview(path)
            if not fe_nodes:
                preview.clear_rst_fe_nodes()
            self._catalog_fe_nodes = fe_nodes
            self._catalog_node_source = node_source
            if key == "LM71":
                coordinates = resolve_rail_coordinates(path, track)
                rails = rails_from_fe_nodes(fe_nodes, coordinates) if fe_nodes else build_rails(parse_apdl_keypoints(path), coordinates)
                self._catalog_lm71_rails = tuple(rails)
                self._catalog_lm71_positions = tuple(scan_positions(rails[0].stations, 0.25))
                maximum = len(self._catalog_lm71_positions)-1
                center = (rails[0].stations[0]+rails[0].stations[-1])/2-2.4
                initial = min(range(maximum+1), key=lambda i: abs(self._catalog_lm71_positions[i]-center))
            else:
                # Read existing settings without capturing or mutating the active task.
                settings = self._settings_from_controls()
                self._catalog_case = build_load_case({"bridge_model": str(path), "train": name,
                    "track": track, "speed_kmh": speed, "time_step_mode": settings["time_step_mode"],
                    "spatial_substeps": settings["spatial_substeps"], "max_dt_s": settings["max_dt_s"],
                    "manual_dt_s": settings["manual_dt_s"], "hslm_b_axles": self.hslm_b_axles_spin.value(),
                    "hslm_b_spacing_m": self.hslm_b_spacing_spin.value(), "hslm_b_load_kN": self.hslm_b_load_spin.value()},
                    fe_nodes=fe_nodes, node_source=node_source)
                maximum = self._catalog_case.max_step
                initial = 0
            self.catalog_slider.blockSignals(True)
            try:
                self.catalog_slider.setRange(0, maximum)
                self.catalog_slider.setValue(initial)
            finally:
                self.catalog_slider.blockSignals(False)
            self.catalog_slider.setEnabled(maximum > 0)
            self.catalog_play.setEnabled(key != "LM71" and maximum > 0)
            self._update_catalog_position(initial)
        except (OSError, ValueError, KeyError, APDLGeneratorError) as error:
            preview.clear_load_state()
            if preview.inspection is not None and (not path.is_file() or preview.inspection.path.resolve() != path.resolve()):
                preview.set_inspection(None)
            message = f"{name} · Vorschau nicht verfügbar: {error}"
            self.catalog_position.setText("Vorschau nicht verfügbar")
            self.catalog_position.setToolTip(message)
            preview.setToolTip(message)
            self.append_log(message)

    def _update_catalog_position(self, step):
        if self._catalog_case is not None:
            case = self._catalog_case
            state = case.snapshot(step)
            self.load_catalog_preview.set_load_state(case, state)
            self.catalog_position.setText(f"Schritt {step}/{case.max_step} · t = {state.time_s:.4f} s · n = {state.active_axles}")
        elif self._catalog_lm71_positions:
            x = self._catalog_lm71_positions[step]
            self.load_catalog_preview.set_lm71_preview(lm71_preview(self._catalog_lm71_rails, x, fe_nodes=self._catalog_fe_nodes, node_source=self._catalog_node_source))
            self.catalog_position.setText(f"x₁ = {x:.2f} m · charakteristische Lasten")

    def _step_catalog_position(self, delta):
        self._stop_catalog_animation()
        if self.catalog_slider.isEnabled():
            self.catalog_slider.setValue(self.catalog_slider.value() + delta)

    def _toggle_catalog_animation(self):
        if self._catalog_case is None:
            return
        if self.catalog_timer.isActive():
            self._stop_catalog_animation()
        else:
            if self.catalog_slider.value() >= self.catalog_slider.maximum():
                self.catalog_slider.setValue(0)
            self.catalog_timer.start()
            self.catalog_play.setText("Ⅱ")

    def _advance_catalog_animation(self):
        if self.preview_stack.currentWidget() is not self.load_catalog_page or self.catalog_slider.value() >= self.catalog_slider.maximum():
            self._stop_catalog_animation()
        else:
            self.catalog_slider.setValue(self.catalog_slider.value()+1)

    def _show_analysis_workspace(self, kind):
        if kind == "loads" or self._analysis_sidebar_kind == "loads":
            self._analysis_sidebar_kind = "loads"
            self.analysis_sidebar_stack.setCurrentWidget(self.load_catalog_tree)
            if hasattr(self, "analysis_add_task_button"): self.analysis_add_task_button.hide()
            self.workflow_panel_title.setText("Lastmodelle")
            item = self.load_catalog_tree.currentItem()
            self._show_catalog_load(item.data(0, Qt.UserRole) if item else "A1")
            return
        self._stop_catalog_animation()
        self._analysis_sidebar_kind = "tasks"
        self.analysis_sidebar_stack.setCurrentWidget(self.analysis_task_tree)
        if hasattr(self, "analysis_add_task_button"): self.analysis_add_task_button.show()
        self.workflow_panel_title.setText("Auftragsliste")
        self._analysis_workspace_kind = "model" if kind == "model" else "plan"
        self._refresh_analysis_task_tree()
        if self._analysis_workspace_kind == "model":
            self.show_model_preview(preserve_report=True)
        else:
            self._refresh_analysis_plan()
            self.preview_stack.setCurrentWidget(self.analysis_plan_page)

            self.load_control_frame.hide()

    def _ordered_analysis_task_ids(self):
        default = [ident for kind in self._ANALYSIS_KIND_NAMES
                   for ident, state in self._analysis_tasks.items() if state["kind"] == kind]
        explicit = getattr(self, "_analysis_task_order", None)
        if explicit is None:
            return default
        order = [ident for ident in explicit if ident in self._analysis_tasks]
        return order + [ident for ident in default if ident not in order]

    def _refresh_analysis_plan(self):
        if not hasattr(self, "analysis_plan_table") or not hasattr(self, "_analysis_tasks") or getattr(self, "_analysis_dialog_open", False):
            return
        self._refresh_analysis_task_tree()
        ids = self._ordered_analysis_task_ids()
        table = self.analysis_plan_table
        selected = table.item(table.currentRow(), 0) if table.currentRow() >= 0 else None
        selected_id = selected.data(Qt.UserRole) if selected else None
        if not ids:
            self.analysis_plan_table.setRowCount(0)
        else:
            table.setRowCount(len(ids))
        for row, ident in enumerate(ids):
            state = self._analysis_tasks[ident]
            track = self.track_combo.itemText(state["track"])
            values = (row+1, self._ANALYSIS_KIND_NAMES[state["kind"]], state["train"],
                      state["speed"], track, self._queue_states.get(ident, "Bereit"))
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setData(Qt.UserRole, ident)
                item.setToolTip(f"Nr. {row+1} · {state['train']}")
                if not self._analysis_task_can_move(ident):
                    item.setFlags(item.flags() & ~Qt.ItemIsDragEnabled & ~Qt.ItemIsDropEnabled)
                table.setItem(row, col, item)
        if selected_id in ids:
            table.selectRow(ids.index(selected_id))
        complete = sum(self._queue_states.get(ident) == "Abgeschlossen" for ident in ids)
        self.analysis_plan_summary.setText(f"{complete} / {len(ids)} Aufträge abgeschlossen")

    def _analysis_queue_workers_busy(self):
        controller = getattr(self, "controller", None)
        return controller is not None and any(
            getattr(controller, name, None) is not None for name in
            ("_mapdl_thread", "_auto_scan_thread", "_result_thread", "_modal_thread", "_lm71_queue_thread", "_mesh_preview_thread"))

    def _start_analysis_queue(self, *, only_task_id=None):
        if getattr(self, "_queue_active", False) or self._analysis_queue_workers_busy() or not self.analysis_start_button.isEnabled():
            self.set_status("Bitte laufenden Vorgang zuerst beenden.", None)
            return
        self._refresh_analysis_task_tree()
        self._remember_active_analysis_task()
        ids = pending_task_ids(self._ordered_analysis_task_ids(), self._queue_states)
        if only_task_id is not None:
            from models.lm71_queue import can_run_now, reference_ids
            state = self._analysis_tasks.get(only_task_id, {})
            if state.get("kind") != "lm71" or not can_run_now(state.get("lm71", {}).get("source", "queue"), reference_ids(state), self._queue_states, self._analysis_edit_allowed()):
                self.set_status("LM71: Referenzaufträge nicht bereit.", None)
                return
            ids = [ident for ident in ids if ident == only_task_id]
        if not ids:
            self.set_status("Alle Aufträge abgeschlossen. Für Wiederholung: Rechtsklick auf Auftrag." if self._analysis_tasks else "Keine Aufträge vorhanden.", None)
            return
        if getattr(self, "controller", None) is None:
            self.set_status("Analyse-Controller nicht verfügbar.", None)
            return
        if not self._ensure_track_confirmation():
            return
        for ident in ids:
            state = self._analysis_tasks[ident]
            if not 0 <= state["track"] < self.track_combo.count():
                QMessageBox.warning(self,"Gleiszuordnung",f"Auftrag {ident}: Gleis nicht vorhanden. Bitte Auftrag bearbeiten.")
                return
        self._queue_original_id = self._active_analysis_task_id
        self._queue_ids = list(ids)
        self._queue_states.update(dict.fromkeys(ids, "Wartend"))
        self._queue_active = True
        self._queue_stop = False
        self._queue_current = None
        self._queue_outcome = None
        self._queue_locked_widgets = []
        # Navigation stays available; only commands that can mutate solver
        # state, switch models/results, or start another job are locked.
        self._lock_queue_commands()
        self.append_log(f"Auftragsliste gestartet: {len(ids)} Aufträge.")
        self._launch_next_analysis_task()

    def _solver_ui_locked(self):
        return bool(getattr(self, "_queue_active", False) or self._analysis_queue_workers_busy())

    def _lock_queue_commands(self):
        # Do not lock workflow_buttons: they only navigate between pages.
        safe = {
            0: set(),
            1: {"Eigenfrequenzen &\nEigenformen", "Resonanz-\ngeschwindigkeiten"},
            2: {"Abbrechen", "Aufträge", "Konvergenz", "Geschwindigkeits-\nscan", "Einzelfall", "LM71", "Lastmodelle"},
            3: {"Berechnungs-\nergebnisse", "Zeitverlauf", "Konvergenz", "Export", "Dynamische\nBeiwerte"},
        }
        widgets = [self.settings_button]
        view_group = getattr(self, "view_toolbar", None)
        for page_id in self.WORKFLOW_ORDER:
            page = self.ribbon_stack.widget(self.WORKFLOW_ORDER.index(page_id))
            widgets.extend(w for w in page.findChildren(QAbstractButton)
                           if w is not self.analysis_run_button and w.text() not in safe[page_id]
                           and not (view_group is not None and view_group.isAncestorOf(w)))
        # Also lock actions available outside the ribbon (hidden targets or
        # buttons in model/modal/report panels). Keep the display widgets alive.
        for name in ("bridge_model_edit", "output_dir_edit", "modal_modes_spin",
                     "mode_shape_button", "report_control_node_spin", "track_check_button"):
            widget = getattr(self, name, None)
            if widget is not None:
                widgets.append(widget)
        seen = set()
        for widget in widgets:
            if id(widget) in seen:
                continue
            seen.add(id(widget))
            self._queue_locked_widgets.append((widget, widget.isEnabled()))
            widget.setEnabled(False)

    def _launch_next_analysis_task(self):
        self._queue_timer.stop()
        if self._queue_stop or not self._queue_ids:
            self._finish_analysis_queue("Gestoppt" if self._queue_stop else "Abgeschlossen")
            return
        ident = self._queue_ids.pop(0)
        self._queue_current = ident
        self._queue_outcome = None
        self._queue_states[ident] = "Läuft"
        if self._analysis_tasks[ident].get("kind") == "lm71":
            self._persist_analysis_queue()
            self._refresh_analysis_plan()
            try:
                self.controller.start_queued_lm71(self._analysis_tasks[ident], self._analysis_tasks, self._queue_states)
            except Exception as error:
                self.append_log(f"LM71: {error}")
                self._queue_outcome = "Fehler"
            self._queue_timer.start()
            return
        self._active_analysis_task_id = ident
        self._persist_analysis_queue()
        self._analysis_dialog_open = True
        try:
            self._restore_analysis_snapshot(self._analysis_tasks[ident])
        except Exception as error:
            self.append_log(f"Auftrag {ident}: {error}")
            self._queue_outcome = "Fehler"
        finally:
            self._analysis_dialog_open = False
        self._refresh_analysis_plan()
        self.append_log(f"Auftrag {ident}: {self._ANALYSIS_KIND_NAMES[self._analysis_tasks[ident]['kind']]} gestartet.")
        if self._queue_outcome is None:
            try:
                self._on_analysis_start_clicked()
            except Exception as error:
                self.append_log(f"Auftrag {ident}: {error}")
                self._queue_outcome = "Fehler"
        if self._queue_active:
            # Cached results may finish synchronously; still use the same terminal path.
            self.set_analysis_running(self._analysis_running, paused=self._analysis_paused, stop_pending=self._analysis_stop_pending)
            self._queue_timer.start()

    def _queued_analysis_outcome(self, outcome):
        # Called only by the controller's terminal success/failure paths.
        if self._queue_active and self._queue_current is not None:
            if self._queue_outcome != "Fehler":
                self._queue_outcome = outcome

    def _poll_analysis_queue(self):
        if not self._queue_active:
            self._queue_timer.stop()
            return
        if getattr(self, "_queue_closing", False) or getattr(self, "_queue_draft_open", False):
            return
        # Wait until QThread.finished cleanup, including automatic RST reading.
        if self._analysis_queue_workers_busy():
            return
        outcome = self._queue_outcome or ("Gestoppt" if self._queue_stop else "Fehler")
        self._queue_states[self._queue_current] = outcome
        self._persist_analysis_queue()
        self.append_log(f"Auftrag {self._queue_current}: {outcome}.")
        if outcome != "Abgeschlossen" or self._queue_stop:
            self._finish_analysis_queue("Gestoppt" if self._queue_stop or outcome == "Gestoppt" else "Fehler")
        else:
            self._launch_next_analysis_task()

    def _finish_analysis_queue(self, outcome):
        self._queue_timer.stop()
        for ident in self._queue_ids:
            self._queue_states[ident] = "Nicht gestartet"
        self._queue_ids = []
        self._queue_current = None
        self._analysis_dialog_open = True
        try:
            ident = self._queue_original_id
            if ident in self._analysis_tasks:
                self._active_analysis_task_id = ident
                self._restore_analysis_snapshot(self._analysis_tasks[ident])
        except Exception as error:
            self.append_log(f"Auftragsparameter konnten nicht wiederhergestellt werden: {error}")
        finally:
            self._analysis_dialog_open = False
            self._queue_active = False
        for widget, enabled in self._queue_locked_widgets:
            widget.setEnabled(enabled)
        self._queue_locked_widgets = []
        self.set_busy(False)
        self.set_analysis_running(False)
        self._persist_analysis_queue()
        self._refresh_analysis_plan()
        self.append_log(f"Auftragsliste: {outcome}.")
        self.set_status(f"Auftragsliste: {outcome}", 100 if outcome == "Abgeschlossen" else 0)

    def _request_analysis_queue_stop(self):
        if self._queue_stop:
            return
        self._queue_stop = True
        self.append_log("Auftragsliste: keine weiteren Aufträge werden gestartet.")
        if self._analysis_running and not self._analysis_stop_pending:
            self._analysis_stop_pending = True
            self.set_analysis_running(True, stop_pending=True)
            self.analysis_stop_requested.emit()
        elif not self._analysis_running:
            self.set_analysis_running(False, stop_pending=True)
            self.set_status("Auftragsliste stoppt nach der laufenden Ergebnisauswertung …", None)

    def _layout_report_result_cards(self, columns=None):
        if not hasattr(self, "_report_result_grid"):
            return
        grid = self._report_result_grid
        if columns is None:
            width = self.result_properties_scroll.viewport().width()
            columns = 4 if width >= 1120 else 3 if width >= 790 else 2 if width >= 490 else 1
        for i in range(grid.columnCount()):
            grid.setColumnStretch(i, 0)
        for i in range(grid.rowCount()):
            grid.setRowStretch(i, 0)
        cards = list(self._result_cards_by_key.values())
        for card in cards:
            grid.removeWidget(card)
        visible = [card for card in cards if not card.isHidden()]
        for i, card in enumerate(visible):
            grid.addWidget(card, i // columns, i % columns)
        for i in range(columns):
            grid.setColumnStretch(i, 1)
        grid.setRowStretch((len(visible) + columns - 1) // columns, 1)
        self._report_result_columns = columns

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "_report_overview_active", False):
            QTimer.singleShot(0, self._resize_report_result_cards)

    def _resize_report_result_cards(self):
        if not hasattr(self, "result_properties_scroll"):
            return
        width = self.result_properties_scroll.viewport().width()
        columns = 4 if width >= 1120 else 3 if width >= 790 else 2 if width >= 490 else 1
        if columns != self._report_result_columns:
            self._layout_report_result_cards(columns)

    def _refresh_report_heading(self):
        if not hasattr(self, "workspace_title") or getattr(self, "_active_workflow_id", 0) != 3:
            return
        if self.preview_stack.currentWidget() is self.time_history_plot and self.time_history_plot.has_valid_plot():
            meta = self.time_history_plot._chart_metadata
            train, speed = meta.get("train_model"), meta.get("speed_kmh")
            if train and speed not in (None, ""):
                name = str(train)
                if not name.startswith("HSLM-"):
                    name = "HSLM-" + name
                try:
                    speed = f"{float(speed):g}"
                except (ValueError, TypeError):
                    speed = str(speed)
                self.workspace_title.setText(f"{name} · {speed} km/h")
            else:
                self.workspace_title.setText(self.time_history_plot._title)
        elif getattr(self, "_report_external_rst", None):
            self.workspace_title.setText(Path(self._report_external_rst).name)
        elif self.result_browser_stack.currentIndex() == 2:
            self.workspace_title.setText(self.result_browser_detail_title.text().replace("\n", " · "))
        else:
            self.workspace_title.setText("Berechnungsergebnisse · Lastfall auswählen")

    def _prepare_report_case_view(self):
        self._report_external_rst = None
        # Clear obsolete values before asking the existing reader to load another case.
        self.update_results()
        self._update_displacement_card_title()
        self.time_history_plot.clear_plot()
        self._report_chart_active = False
        self._set_chart_export_enabled(False)
        self._refresh_report_curve_stats()

    def _show_result_overview(self, kind="results"):
        self._report_overview_active = True
        self._report_overview_kind = kind
        self._report_chart_active = False
        self.report_view_combo.setCurrentIndex(self.report_view_combo.findData(kind))
        self.preview_stack.setCurrentWidget(self.result_properties_scroll)

        self.load_control_frame.hide()
        self._set_chart_export_enabled(False)
        self._refresh_report_heading()
        self._refresh_report_curve_stats()
        QTimer.singleShot(0, self._resize_report_result_cards)

    def _sync_report_chart_selector(self):
        if not hasattr(self, "report_view_combo"):
            return
        plot = self.time_history_plot
        meta = plot._chart_metadata
        x = plot._x_label.casefold()
        chart_type = str(meta.get("chart_type", "")).casefold()
        kind = ("convergence" if "δt" in x or "Δt" in plot._x_label else
                "speed" if "geschwindigkeit" in x or "km/h" in x else
                "compare" if "compare" in chart_type or len(plot._series) > 1 else "time")
        self.report_view_combo.setCurrentIndex(self.report_view_combo.findData(kind))
        quantity = str(meta.get("quantity", "")).lower()
        if quantity in ("uz", "az"):
            self._report_workspace_quantity = quantity
            for key, button in self.report_quantity_buttons.items():
                button.setChecked(key == quantity)

    def _refresh_report_curve_stats(self):
        if not hasattr(self, "report_curve_stats"):
            return
        shown = self.preview_stack.currentWidget() is self.time_history_plot
        self.report_curve_stats.setVisible(shown)
        payload = self.time_history_plot.current_chart_payload() if shown else None
        values = [v for series in (payload or {}).get("series", []) for v in series["values"] if math.isfinite(v)]
        result = (min(values), max(values), max(abs(v) for v in values)) if values else (None, None, None)
        unit = re.search(r"\[([^\]]+)\]", (payload or {}).get("y_label", ""))
        for label, value in zip(self._report_curve_stat_labels, result):
            label.setText("—" if value is None else f"{value:.6g}" + (" " + unit.group(1) if unit else ""))
        self.report_curve_stats.setToolTip("Extrema der aktuell dargestellten Kurve(n), nicht der gesamten Brücke.")

    def _select_workspace_quantity(self, key):
        self._report_workspace_quantity = key
        for name, button in self.report_quantity_buttons.items():
            button.setChecked(name == key)
        if key not in ("uz", "az"):
            self._show_result_overview("extrema")
        elif self.preview_stack.currentWidget() is self.time_history_plot:
            self._show_workspace_result()

    def _show_workspace_result(self):
        key = self._report_workspace_quantity
        kind = self.report_view_combo.currentData()
        if self._solver_ui_locked() and kind not in ("results", "model", "extrema", "time", "convergence"):
            self.set_status("Vergleich mit neuer RST-Auswertung erst nach der laufenden Berechnung verfügbar.", None)
            return
        if self._solver_ui_locked() and kind == "convergence":
            self._show_dt_convergence_menu(self.report_view_combo)
            return
        if kind == "results":
            self._show_result_overview("results")
        elif kind == "model":
            self._report_overview_active = False
            self.report_chart_requested.emit("model")
        elif kind == "speed":
            self.result_series_comparison_requested.emit()
        elif kind == "extrema":
            if not self._show_result_extrema():
                return
            if key in ("shear", "moment"):
                self._ribbon_menu(self.report_view_combo, [
                    (f"{'Querkraft' if key == 'shear' else 'Biegemoment'} {direction.upper()}",
                     lambda k=key+"_"+direction: self._select_result_card(k), None)
                    for direction in ("y", "z")])
            else:
                self._select_result_card({"uz": "displacement", "az": "acceleration", "reaction": "reaction"}[key])
        elif key in ("uz", "az"):
            if kind == "time":
                self._show_report_chart_mode_menu(key, self.report_view_combo)
            elif kind == "compare":
                self.report_chart_requested.emit(f"{key}:compare")
            elif kind == "convergence":
                self.dt_convergence_chart_requested.emit(key)
        else:
            self.set_status("Für diese Größe stehen die vorhandenen Extremwerte zur Verfügung.", 0)

    def _build_modal_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("modalPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        right_card = QFrame()
        right_card.setObjectName("panelCard")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(14, 14, 14, 14)
        right_layout.setSpacing(12)

        settings_card = QFrame()
        settings_card.setObjectName("panelCard")
        grid = QGridLayout(settings_card)
        grid.setContentsMargins(12, 12, 12, 12)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)

        modal_count_label = QLabel("Anzahl Eigenformen")
        self.modal_modes_spin = NoWheelSpinBox()

        self.modal_modes_spin.setRange(1, 100)
        self.modal_modes_spin.setValue(20)
        self.modal_modes_spin.setFixedWidth(110)

        self.modal_run_button = QPushButton("Modalanalyse starten")
        self.modal_run_button.setObjectName("fineButton")
        self.modal_run_button.clicked.connect(self._on_modal_run_clicked)
        self.modal_run_button.setMinimumHeight(38)

        # Alles in eine Zeile setzen: Label · Eingabe · Start-Button
        grid.addWidget(modal_count_label, 0, 0)
        grid.addWidget(self.modal_modes_spin, 0, 1)
        grid.addWidget(self.modal_run_button, 0, 2)

        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 0)
        grid.setColumnStretch(2, 1)

        right_layout.addWidget(settings_card)

        self.modal_modes_dialog = QDialog(self)
        self._apply_analysis_dialog_theme(self.modal_modes_dialog)
        self.modal_modes_dialog.setWindowTitle("Eigenfrequenzen & Eigenformen")
        from window_controls import native_window_controls
        native_window_controls(self.modal_modes_dialog, independent=True)
        self.modal_modes_dialog.resize(940, 620)
        modes_layout = QVBoxLayout(self.modal_modes_dialog)
        self.modal_table = QTableWidget(0, 5)
        self.modal_table.setHorizontalHeaderLabels([
            "Mode", "Frequenz [Hz]", "Klassifikation",
            "M_eff Z [%]", "max |UZ|",
        ])
        self.modal_table.horizontalHeader().setStretchLastSection(False)
        self.modal_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.modal_table.horizontalHeader().setMinimumSectionSize(96)
        self.modal_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.modal_table.setMouseTracking(True)
        self.modal_table.setAlternatingRowColors(True)
        self.modal_table.verticalHeader().setDefaultSectionSize(30)
        self.modal_table.horizontalHeader().setSectionsClickable(True)
        self.modal_table.horizontalHeader().sectionClicked.connect(
            self._on_modal_header_clicked
        )
        self.modal_table.verticalHeader().setVisible(False)
        self.modal_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.modal_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.modal_table.itemDoubleClicked.connect(
            lambda _item: self._open_selected_mode_shape()
        )
        self.modal_table.itemClicked.connect(
            self._toggle_modal_mode_selection
        )
        modes_layout.addWidget(self.modal_table, 1)

        # Eigenform-Anzeige: Label und Nummer oben, Aktion darunter über volle Breite.
        # Die separate Eigenform-Nummernauswahl wurde entfernt.
        # Die gewünschte Eigenform wird direkt über die Tabellenzeile gewählt.
        self.mode_shape_spin = NoWheelSpinBox()
        self.mode_shape_spin.setRange(1, 100)
        self.mode_shape_spin.setValue(1)
        self.mode_shape_spin.hide()

        self.mode_shape_button = QPushButton(
            "Gewählte Eigenform in MAPDL anzeigen"
        )
        self.mode_shape_button.clicked.connect(self._open_selected_mode_shape)
        modes_layout.addWidget(self.mode_shape_button)

        mode_hint = QLabel(
            "Hinweis: Die dargestellte Verformung ist normiert und keine reale "
            "Verschiebung. Doppelklick auf eine Tabellenzeile öffnet sie ebenfalls."
        )
        mode_hint.setWordWrap(True)
        mode_hint.hide()
        mode_hint.setParent(self.modal_modes_dialog)
        self.mode_shape_button.setToolTip(mode_hint.text())
        self.modal_resonance_dialog = QDialog(self)
        self._apply_analysis_dialog_theme(self.modal_resonance_dialog)
        self.modal_resonance_dialog.setWindowTitle("HSLM-Resonanzgeschwindigkeiten")
        native_window_controls(self.modal_resonance_dialog, independent=True)
        self.modal_resonance_dialog.resize(820, 500)
        resonance_layout = QVBoxLayout(self.modal_resonance_dialog)
        resonance_layout.setContentsMargins(8, 8, 8, 8)
        resonance_layout.setSpacing(6)

        # Compact filter grid under the table; fits the embedded work area.
        filter_row = QGridLayout()
        filter_row.setHorizontalSpacing(8)
        filter_row.setVerticalSpacing(6)

        self.resonance_min_speed = NoWheelDoubleSpinBox()
        self.resonance_min_speed.setRange(1.0, 1000.0)
        self.resonance_min_speed.setValue(160.0)
        self.resonance_min_speed.setButtonSymbols(
            QAbstractSpinBox.NoButtons
        )
        self.resonance_min_speed.setFixedHeight(34)
        self.resonance_min_speed.setFixedWidth(120)
        self.resonance_min_speed.setStyleSheet("font-size: 12px;")

        self.resonance_max_speed = NoWheelDoubleSpinBox()
        self.resonance_max_speed.setRange(1.0, 1000.0)
        self.resonance_max_speed.setValue(420.0)
        self.resonance_max_speed.setButtonSymbols(
            QAbstractSpinBox.NoButtons
        )
        self.resonance_max_speed.setFixedHeight(34)
        self.resonance_max_speed.setFixedWidth(120)
        self.resonance_max_speed.setStyleSheet("font-size: 12px;")

        self.resonance_harmonic_spin = NoWheelSpinBox()
        self.resonance_harmonic_spin.setRange(1, 20)
        self.resonance_harmonic_spin.setValue(4)
        self.resonance_harmonic_spin.setButtonSymbols(
            QAbstractSpinBox.NoButtons
        )
        self.resonance_harmonic_spin.setFixedHeight(34)
        self.resonance_harmonic_spin.setFixedWidth(80)
        self.resonance_harmonic_spin.setStyleSheet("font-size: 12px;")

        # Resonanzkandidaten werden automatisch aktualisiert, sobald
        # sich einer der Filterwerte ändert. Ein separater Berechnen-Button
        # ist daher nicht mehr nötig.
        self.resonance_min_speed.valueChanged.connect(
            lambda _value: self._update_resonance_candidates()
        )
        self.resonance_max_speed.valueChanged.connect(
            lambda _value: self._update_resonance_candidates()
        )
        self.resonance_harmonic_spin.valueChanged.connect(
            lambda _value: self._update_resonance_candidates()
        )

        # Geschwindigkeitsfelder vereinfachen:
        # "v min" und "v max" ohne doppelte Einheit, nur eine gemeinsame
        # Einheitenangabe [km/h] für beide Felder.
        min_label = QLabel("v min")
        max_label = QLabel("v max")
        speed_unit_label = QLabel("[km/h]")
        harmonic_label = QLabel("Harmonische bis j")
        for _label in (min_label, max_label, speed_unit_label, harmonic_label):
            _label.setStyleSheet("font-size: 12px;")

        min_label.setText("v min [km/h]")
        max_label.setText("v max [km/h]")
        speed_unit_label.hide()
        for col, (label, spin) in enumerate(((min_label, self.resonance_min_speed),
                (max_label, self.resonance_max_speed), (harmonic_label, self.resonance_harmonic_spin))):
            spin.setMinimumWidth(90)
            spin.setMaximumWidth(126)
            spin.setFixedHeight(34)
            spin.setStyleSheet("font-size: 12px; min-height: 32px; max-height: 32px; padding: 0 8px;")
            filter_row.addWidget(label, 0, 2 * col)
            filter_row.addWidget(spin, 0, 2 * col + 1)
        filter_row.setColumnStretch(6, 1)

        self.resonance_table = QTableWidget(0, 5)
        self.resonance_table.setHorizontalHeaderLabels(
            ["HSLM-Modell", "Mode", "j", "f [Hz]", "v_res [km/h]"]
        )
        self.resonance_table.horizontalHeader().setStretchLastSection(False)
        self.resonance_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.resonance_table.horizontalHeader().setMinimumSectionSize(74)
        for col in (1, 2):
            self.resonance_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.resonance_table.setMouseTracking(True)
        self.resonance_table.setAlternatingRowColors(True)
        self.resonance_table.verticalHeader().setDefaultSectionSize(25)
        self.resonance_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.resonance_table.verticalHeader().setVisible(False)
        self.resonance_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.resonance_table.setSortingEnabled(True)
        resonance_layout.addWidget(self.resonance_table, 1)
        resonance_layout.addLayout(filter_row)


        self.resonance_status_label = QLabel(
            "Nach der Modalanalyse werden Kandidaten für HSLM-A1 bis A10 berechnet."
        )
        self.resonance_status_label.setWordWrap(True)
        self.resonance_status_label.setToolTip("Formel: v_res = 3,6 · f · D / j.")
        resonance_layout.addWidget(self.resonance_status_label)


        self.modal_status_label = QLabel("Bereit für die Modalanalyse")
        self.modal_status_label.setObjectName("modalStatusLabel")
        self.modal_status_label.setMinimumHeight(24)
        self.modal_status_label.setWordWrap(True)

        # The detailed tables are now separate, persistent dialogs. The sidebar
        # only selects a mode for display, independent of the resonance filter.
        settings_card.hide()

        heading = QLabel("Eigenfrequenzen")
        heading.setObjectName("panelTitle")
        right_layout.addWidget(heading)
        self.modal_frequency_list = QTableWidget(0, 2)
        table = self.modal_frequency_list
        table.setHorizontalHeaderLabels(["Mode", "f [Hz]"])
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(34)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setShowGrid(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setMouseTracking(True)
        table.setStyleSheet("QTableWidget {border: none; background: transparent;} QHeaderView::section {background: #363636; color: #FFFFFF; border: none; padding: 5px;} QTableWidget::item {padding: 4px; border: none;} QTableWidget::item:selected {background: #E4E4E4; color: #20252a;} QTableWidget::item:hover:!selected {background: #EEEEEE;}")
        right_layout.addWidget(table, 1)
        right_layout.addWidget(self.modal_status_label)
        layout.addWidget(right_card, 1)
        self._refresh_modal_frequency_list()
        self.modal_modes_spin.valueChanged.connect(lambda _v: self._refresh_modal_frequency_list() if not self._modal_rows else None)
        return page


    def _show_compact_message(
        self, icon, title: str, text: str, *, rich_text: bool = False,
        max_text_width: int = 520,
    ) -> int:
        return int(standard_message(self, title, text, icon,
                                    max_text_width=max_text_width, rich_text=rich_text).value)

    def _show_dark_question(
        self, title: str, text: str, *, confirm_label: str = "Ja",
        cancel_label: str = "Nein", icon=QMessageBox.Warning,
    ) -> QMessageBox.StandardButton:
        return choose_message(self, title, text, icon=icon,
                              choices=((QMessageBox.Yes, confirm_label),
                                       (QMessageBox.No, cancel_label)),
                              default=QMessageBox.No, reject=QMessageBox.No)

    def _update_model_overlay_info(
        self,
        base_values: dict[str, str] | None = None,
    ) -> None:
        if not hasattr(self, "model_geometry_preview"):
            return

        if base_values is None:
            train_name = self.train_combo.currentText().strip()
            train_key = train_name.upper().replace("HSLM-", "").strip()

            if train_key == "B":
                base_values = {
                    "model": "HSLM-B",
                    "type": "Einzellastzug",
                    "n": str(int(self.hslm_b_axles_spin.value())),
                    "D": "—",
                    "d": f"{self.hslm_b_spacing_spin.value():.3f} m",
                    "P": f"{self.hslm_b_load_spin.value():.1f} kN",
                    "axles": str(int(self.hslm_b_axles_spin.value())),
                }
            else:
                params = HSLM_A_TABLE.get(train_key)
                if params:
                    n = int(params["N"])
                    base_values = {
                        "model": f"HSLM-{train_key}",
                        "type": "Universalzug",
                        "n": str(n),
                        "D": f"{float(params['D']):.1f} m",
                        "d": f"{float(params['d']):.1f} m",
                        "P": f"{float(params['P']):.1f} kN",
                        "axles": str(2 * n + 14),
                    }
                else:
                    base_values = {
                        "model": train_name or "—",
                        "type": "—",
                        "n": "—",
                        "D": "—",
                        "d": "—",
                        "P": "—",
                        "axles": "—",
                    }
        else:
            base_values = dict(base_values)
            if base_values.get("D") not in (None, "—"):
                base_values["D"] = f"{base_values['D']} m"
            if base_values.get("d") not in (None, "—"):
                base_values["d"] = f"{base_values['d']} m"
            if base_values.get("P") not in (None, "—"):
                base_values["P"] = f"{base_values['P']} kN"

        base_values["speed"] = f"{self.speed_spin.value():.1f} km/h"
        base_values["track"] = self.track_combo.currentText()

        self._current_model_overlay_info = dict(base_values)
        if hasattr(self, "load_properties_info"):
            labels = (("Anzahl N", "n"), ("Wagenlänge D", "D"),
                      ("Achsabstand d", "d"), ("Achslast P", "P"), ("Achsen", "axles"))
            self.load_properties_info.setText("\n\n".join(f"{title}: {base_values.get(key, '—')}" for title, key in labels))

        # The common model view retains its current load/model information
        # when the work area changes page.
        self.model_geometry_preview.set_train_info(
            self._current_model_overlay_info
        )

    def _build_sidebar(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setObjectName("sidebarScroll")
        # Die Breite muss neben den Grid-Spalten auch die äußeren Abstände
        # des Seitenbereichs und die Innenabstände der Eingabekarte enthalten.
        # 560 px lassen den Auswahlfeldern selbst bei hoher Windows-
        # Anzeigeskalierung genug Platz für die vollständigen Bezeichnungen.
        scroll.setMinimumWidth(0)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setFrameShape(QFrame.NoFrame)

        panel = QFrame()
        panel.setObjectName("sidebar")
        panel.setMinimumWidth(540)
        panel.setMaximumWidth(16777215)
        panel.setSizePolicy(
            QSizePolicy.Ignored,
            QSizePolicy.Preferred,
        )
        self.sidebar_panel = panel

        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 18, 18, 30)
        layout.setSpacing(16)

        # Frei editierbare Berechnungseinstellungen. Ergebnisse werden nicht
        # mehr als Schnellscan/Standard/Fein klassifiziert. Für Einzelfälle
        # existiert genau ein Parametersatz; die Zugmodellanalyse besitzt
        # beliebig viele konfigurierbare Suchschritte.
        basic_results = ["displacement", "acceleration", "reaction"]
        self._case_settings = {
            "time_step_mode": "auto",
            "spatial_substeps": 4,
            "max_dt_s": 0.002,
            "manual_dt_s": 0.001,
            "dt_convergence_from_s": 0.001,
            "dt_convergence_to_s": 0.0004,
            "dt_convergence_step_s": 0.0001,
            "dt_convergence_keep_metric": "az",
            "dt_convergence_uz_control_node_id": 0,
            "dt_convergence_uz_tolerance_percent": 1.0,
            "dt_convergence_control_node_id": 0,
            "dt_convergence_tolerance_percent": 2.0,
            "selected_results": list(basic_results),
        }
        self._search_steps = [
            {
                "name": "Schritt 1",
                "speed_step_kmh": 18.0,
                "half_width_kmh": None,
                "time_step_mode": "auto",
                "spatial_substeps": 1,
                "max_dt_s": 0.008,
                "manual_dt_s": 0.002,
                "dt_convergence_from_s": 0.001,
                "dt_convergence_to_s": 0.0004,
                "dt_convergence_step_s": 0.0001,
                "dt_convergence_keep_metric": "az",
                "selected_results": ["displacement", "acceleration"],
            },
            {
                "name": "Schritt 2",
                "speed_step_kmh": 6.0,
                "half_width_kmh": 18.0,
                "time_step_mode": "auto",
                "spatial_substeps": 2,
                "max_dt_s": 0.004,
                "manual_dt_s": 0.002,
                "dt_convergence_from_s": 0.001,
                "dt_convergence_to_s": 0.0004,
                "dt_convergence_step_s": 0.0001,
                "dt_convergence_keep_metric": "az",
                "selected_results": list(basic_results),
            },
            {
                "name": "Schritt 3",
                "speed_step_kmh": 1.0,
                "half_width_kmh": 6.0,
                "time_step_mode": "auto",
                "spatial_substeps": 4,
                "max_dt_s": 0.002,
                "manual_dt_s": 0.001,
                "dt_convergence_from_s": 0.001,
                "dt_convergence_to_s": 0.0004,
                "dt_convergence_step_s": 0.0001,
                "dt_convergence_keep_metric": "az",
                "selected_results": list(basic_results),
            },
        ]
        self._profile_editor_current = 0
        self._profile_editor_loading = False

        # Projekt-/Brückenmodell-Auswahl nicht mehr doppelt in der Analyse
        # anzeigen. Die Modellauswahl befindet sich ausschließlich im Ribbon.
        # bridge_model_edit bleibt als unsichtbarer Zustandsträger erhalten,
        # weil zahlreiche Berechnungs- und Speicherfunktionen darauf zugreifen.
        self.bridge_model_edit = QLineEdit(panel)
        self.bridge_model_edit.setPlaceholderText("bruecke_voll.apdl")
        self.bridge_model_edit.hide()

        input_card = QFrame()
        input_card.setObjectName("inputCard")
        input_card.setMinimumWidth(0)
        input_card.setMaximumWidth(16777215)
        input_card.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Preferred,
        )
        self.input_card = input_card
        self.analysis_scroll = scroll
        load_card = QFrame()
        load_card.setObjectName("inputCard")
        self.load_input_card = load_card
        load_grid = QGridLayout(load_card)
        load_grid.setContentsMargins(14, 14, 14, 14)
        load_grid.setHorizontalSpacing(12)
        load_grid.setVerticalSpacing(8)
        load_grid.setColumnMinimumWidth(0, 176)
        load_grid.setColumnStretch(1, 1)
        load_title = QLabel("LASTMODELL UND GLEIS")
        load_title.setObjectName("sectionLabel")
        load_grid.addWidget(load_title, 0, 0, 1, 2)
        self.analysis_load_host = QWidget(panel)
        self.analysis_load_host.setLayout(QVBoxLayout())
        self.analysis_load_host.layout().setContentsMargins(0, 0, 0, 0)
        self.analysis_load_host.layout().addWidget(load_card)
        layout.addWidget(self.analysis_load_host)

        input_grid = QGridLayout(input_card)
        input_grid.setContentsMargins(14, 14, 14, 14)
        input_grid.setHorizontalSpacing(12)
        input_grid.setVerticalSpacing(8)
        input_grid.setColumnMinimumWidth(0, 176)
        input_grid.setColumnMinimumWidth(1, 120)
        input_grid.setColumnStretch(0, 0)
        input_grid.setColumnStretch(1, 1)

        # Das intern weiterhin verwendete Einzelmodell bleibt als versteckte
        # ComboBox bestehen. Sichtbar ist stattdessen ein frei editierbares
        # Feld, das Einzelmodelle, Bereiche und Listen akzeptiert.
        self.train_combo = NoWheelComboBox(input_card)
        self.train_combo.addItems(
            [f"HSLM-A{i}" for i in range(1, 11)] + ["HSLM-B"]
        )
        self.train_combo.hide()

        self.train_selection_edit = QLineEdit("HSLM-A1")
        self.train_selection_edit.setPlaceholderText(
            "z. B. A1, A1-A10 oder A1,A2,A5"
        )
        self.train_selection_edit.setToolTip(
            "Zugmodelle direkt eingeben. Beispiele: A1, A1-A10, "
            "A1,A2,A5 oder HSLM-A1,HSLM-A3. "
            "Die Eingabe wird automatisch in HSLM-Bezeichnungen umgewandelt."
        )

        self.train_batch_button = QPushButton("Auswahl …")
        self.train_batch_button.setObjectName("trainSelectButton")
        self.train_batch_button.setToolTip(
            "Zugmodelle alternativ über Kontrollkästchen auswählen."
        )
        # Genug Breite für „Auswahl …“ auch bei 125/150-%-Windows-DPI.
        # Der Eingabebereich übernimmt den restlichen Platz flexibel.
        self.train_batch_button.setFixedWidth(118)
        self.train_batch_button.clicked.connect(
            self._show_train_selection_dialog
        )

        self.train_selection_edit.setMinimumWidth(0)
        self.train_selection_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        self.train_selection_row = QWidget()
        self.train_selection_row.setMinimumWidth(0)
        train_selection_layout = QHBoxLayout(self.train_selection_row)
        # Vertikal etwas Luft lassen: Bei Windows-DPI-Skalierung wird die
        # 1-px-Rahmenlinie sonst am unteren Rand des Elternwidgets abgeschnitten.
        train_selection_layout.setContentsMargins(0, 0, 0, 0)
        train_selection_layout.setSpacing(10)
        train_selection_layout.addWidget(
            self.train_selection_edit, 1, Qt.AlignVCenter
        )
        train_selection_layout.addWidget(
            self.train_batch_button, 0, Qt.AlignRight | Qt.AlignVCenter
        )

        self.hslm_b_axles_label = QLabel("HSLM-B Lastanzahl")
        self.hslm_b_axles_spin = NoWheelSpinBox()
        self.hslm_b_axles_spin.setRange(2, 100)
        self.hslm_b_axles_spin.setValue(10)
        self.hslm_b_axles_spin.setSuffix(" Lasten")
        self.hslm_b_axles_spin.setToolTip(
            "Anzahl N der gleichmäßig angeordneten Einzellasten."
        )

        self.hslm_b_spacing_label = QLabel("HSLM-B Abstand d")
        self.hslm_b_spacing_spin = NoWheelDoubleSpinBox()

        self.hslm_b_spacing_spin.setRange(0.1, 50.0)
        self.hslm_b_spacing_spin.setDecimals(3)
        self.hslm_b_spacing_spin.setSingleStep(0.5)
        self.hslm_b_spacing_spin.setValue(3.0)
        self.hslm_b_spacing_spin.setSuffix(" m")
        self.hslm_b_spacing_spin.setToolTip(
            "Gleichmäßiger Abstand d zwischen zwei HSLM-B-Einzellasten."
        )

        self.hslm_b_load_label = QLabel("HSLM-B Einzellast P")
        self.hslm_b_load_spin = NoWheelDoubleSpinBox()

        self.hslm_b_load_spin.setRange(1.0, 1000.0)
        self.hslm_b_load_spin.setDecimals(1)
        self.hslm_b_load_spin.setSingleStep(10.0)
        self.hslm_b_load_spin.setValue(170.0)
        self.hslm_b_load_spin.setSuffix(" kN")
        self.hslm_b_load_spin.setToolTip(
            "Betrag P einer einzelnen vertikalen HSLM-B-Last."
        )

        # Geschwindigkeit wird wie die Zugmodelle intelligent aus einem
        # freien Ausdruck erkannt. speed_spin und analysis_scope_combo bleiben
        # intern als kompatible Zustandsträger bestehen.
        self.speed_expression_edit = QLineEdit("300")
        self.speed_expression_edit.setPlaceholderText(
            "z. B. 300, 140-160, 140-160:5 oder 140,150,180"
        )
        self.speed_expression_edit.setToolTip(
            "Geschwindigkeiten direkt eingeben:\n"
            "• 300 = Einzelgeschwindigkeit\n"
            "• 140-160 = Bereich; danach Scan-Modus wählen\n"
            "• 140-160:5 = Bereich mit festem Δv = 5 km/h\n"
            "• 140,150,180 = explizite Geschwindigkeitsliste"
        )
        self.speed_expression_hint = QLabel(
            "Erkannt: Einzelgeschwindigkeit · 300 km/h"
        )
        self.speed_expression_hint.setObjectName("inputHintLabel")
        self.speed_expression_hint.setWordWrap(True)

        self.speed_spin = NoWheelDoubleSpinBox()

        self.speed_spin.setRange(1.0, 600.0)
        self.speed_spin.setDecimals(3)
        self.speed_spin.setSingleStep(10.0)
        self.speed_spin.setValue(300.0)
        self.speed_spin.setSuffix(" km/h")
        self.speed_spin.hide()

        self.analysis_scope_combo = NoWheelComboBox()
        self.analysis_scope_combo.addItem("Einzelgeschwindigkeit", "single")
        self.analysis_scope_combo.addItem("Geschwindigkeitsbereich", "range")
        self.analysis_scope_combo.addItem("Explizite Geschwindigkeiten", "list")
        self.analysis_scope_combo.hide()
        self._speed_expression_state = {
            "scope": "single",
            "values": [300.0],
            "start": 300.0,
            "end": 300.0,
            "inline_step": None,
        }

        # Analyseart: Transient und Statisch können unabhängig voneinander
        # ausgewählt und bei Bedarf in einem Lauf gemeinsam berechnet werden.
        # Die versteckte Combo bleibt als Kompatibilitätszustand für ältere
        # Controller-/Projektpfade bestehen; maßgebend sind die Checkboxen.
        self.analysis_combo = NoWheelComboBox()
        self.analysis_combo.addItem("Transient (dynamisch)", "transient")
        self.analysis_combo.addItem("Statisch (Wanderlast)", "static")
        self.analysis_combo.hide()

        self.analysis_type_widget = QWidget()
        analysis_type_layout = QHBoxLayout(self.analysis_type_widget)
        analysis_type_layout.setContentsMargins(0, 0, 0, 0)
        analysis_type_layout.setSpacing(18)

        self.analysis_transient_checkbox = PlainCheckBox("Transient (dynamisch)")
        self.analysis_static_checkbox = PlainCheckBox("Statisch (Wanderlast)")
        self.analysis_transient_checkbox.setChecked(True)
        self.analysis_static_checkbox.setChecked(False)
        self.analysis_transient_checkbox.setToolTip(
            "Dynamische Berechnung mit Masse, Trägheit und Dämpfung."
        )
        self.analysis_static_checkbox.setToolTip(
            "Statische Wanderlast: jede Zugposition wird unabhängig gelöst."
        )
        analysis_type_layout.addWidget(self.analysis_transient_checkbox)
        analysis_type_layout.addWidget(self.analysis_static_checkbox)
        analysis_type_layout.addStretch(1)
        self.analysis_type_widget.setFixedHeight(42)

        self.calculation_mode_combo = NoWheelComboBox()
        self.calculation_mode_combo.addItem(
            "Schnellscan (NSOL, grob)", "fast"
        )
        self.calculation_mode_combo.addItem(
            "Standard (NSOL + RSOL)", "standard"
        )
        self.calculation_mode_combo.addItem(
            "Fein (vollständig)", "fine"
        )
        self.calculation_mode_combo.setCurrentIndex(2)
        self.calculation_mode_combo.hide()
        self.calculation_mode_combo.setToolTip(
            "Schnellscan: ca. 1/4 der bisherigen Lastschritte, nur "
            "Knotenergebnisse. Standard: ca. 1/2 der Lastschritte plus "
            "Auflagerreaktionen. Fein: bisherige Zeitschrittweite und "
            "vollständige Balkenergebnisse."
        )

        self.track_combo = NoWheelComboBox()
        self.track_check_button = QPushButton("Prüfen …")
        self.track_check_button.setToolTip("Schienen automatisch erkennen und rot in der Modellansicht prüfen.")
        self.track_check_button.clicked.connect(self._show_track_detection)
        self.track_check_button.setFixedHeight(42)

        self.displacement_combo = NoWheelComboBox()
        self.displacement_combo.addItem(
            "Gesamtverschiebung",
            "TOTAL",
        )
        self.displacement_combo.addItem("Verschiebung Ux", "X")
        self.displacement_combo.addItem("Verschiebung Uy", "Y")
        self.displacement_combo.addItem("Verschiebung Uz", "Z")
        self.displacement_combo.setToolTip(
            "Auswahl der Verschiebungsgröße für Maximum, Set und Zeit."
        )
        # Nur noch interner Zustandsträger. Die sichtbare Auswahl erfolgt
        # durch Klick auf die komplette Verschiebungskarte rechts.
        self.displacement_combo.setParent(input_card)
        self.displacement_combo.hide()
        self.displacement_combo.currentIndexChanged.connect(
            self._update_displacement_card_title
        )

        # Verhindert ein Abschneiden langer Einträge durch den für den
        # Dropdown-Pfeil reservierten Bereich.
        for combo in (
            self.analysis_combo,
            self.calculation_mode_combo,
            self.displacement_combo,
        ):
            combo.setMinimumWidth(240)

        # Do not let Qt compress input controls when the window is not
        # maximized. The sidebar becomes scrollable instead.
        sidebar_inputs = (
            self.bridge_model_edit,
            self.train_selection_edit,
            self.hslm_b_axles_spin,
            self.hslm_b_spacing_spin,
            self.hslm_b_load_spin,
            self.speed_expression_edit,
            self.speed_spin,
            self.analysis_scope_combo,
            self.analysis_combo,
            self.calculation_mode_combo,
            self.track_combo,
        )
        for widget in sidebar_inputs:
            widget.setFixedHeight(42)
            widget.setSizePolicy(
                QSizePolicy.Expanding,
                QSizePolicy.Fixed,
            )
        # The row and both children use the same height, without vertical padding.
        self.train_selection_row.setFixedHeight(42)
        self.train_selection_row.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Fixed
        )
        self.train_batch_button.setFixedHeight(42)

        self.train_selection_label = QLabel("Zugmodell(e)")
        self.speed_expression_label = QLabel("Geschwindigkeit(en)")
        load_grid.addWidget(self.train_selection_label, 1, 0)
        load_grid.addWidget(self.train_selection_row, 1, 1)
        load_grid.addWidget(QLabel("Gleis"), 2, 0)
        track_row = QWidget()
        track_layout = QHBoxLayout(track_row)
        track_layout.setContentsMargins(0,0,0,0)
        track_layout.addWidget(self.track_combo,1)
        track_layout.addWidget(self.track_check_button)
        load_grid.addWidget(track_row, 2, 1)
        load_grid.addWidget(self.speed_expression_label, 3, 0)
        load_grid.addWidget(self.speed_expression_edit, 3, 1)
        load_grid.addWidget(self.speed_expression_hint, 4, 1)
        load_grid.addWidget(self.hslm_b_axles_label, 5, 0)
        load_grid.addWidget(self.hslm_b_axles_spin, 5, 1)
        load_grid.addWidget(self.hslm_b_spacing_label, 6, 0)
        load_grid.addWidget(self.hslm_b_spacing_spin, 6, 1)
        load_grid.addWidget(self.hslm_b_load_label, 7, 0)
        load_grid.addWidget(self.hslm_b_load_spin, 7, 1)
        input_grid.addWidget(QLabel("Analyseart"), 0, 0)
        input_grid.addWidget(self.analysis_type_widget, 0, 1)

        self._update_hslm_b_inputs(self.train_combo.currentText())

        self.damping_button = QPushButton("Ohne Rayleigh-Dämpfung · Einstellen …")
        self.damping_button.setToolTip("Referenzfrequenzen und Lehr’sches Dämpfungsmaß für Transient FULL einstellen.")
        self.damping_button.clicked.connect(self._show_damping_dialog)
        input_grid.addWidget(QLabel("Dämpfung"), 1, 0)
        input_grid.addWidget(self.damping_button, 1, 1)
        layout.addWidget(input_card)

        # --------------------------------------------------------------
        # Geschwindigkeitsbereich / Geschwindigkeitsstufen
        # --------------------------------------------------------------
        speed_card = QFrame()
        speed_card.setObjectName("inputCard")
        self.speed_range_card = speed_card
        speed_grid = QGridLayout(speed_card)
        speed_grid.setContentsMargins(14, 14, 14, 14)
        speed_grid.setHorizontalSpacing(12)
        speed_grid.setVerticalSpacing(8)
        speed_grid.setColumnMinimumWidth(0, 176)
        speed_grid.setColumnStretch(1, 1)

        speed_title = QLabel("GESCHWINDIGKEITEN")
        speed_title.setObjectName("sectionLabel")
        speed_grid.addWidget(speed_title, 0, 0, 1, 2)

        self.speed_range_summary = QLabel("140–160 km/h")
        self.speed_range_summary.setObjectName("inputHintLabel")
        self.speed_range_summary.setWordWrap(True)
        speed_grid.addWidget(self.speed_range_summary, 1, 0, 1, 2)

        self.speed_scan_mode_combo = NoWheelComboBox()
        self.speed_scan_mode_combo.addItem("Feste Lastfälle", "fixed")
        self.speed_scan_mode_combo.addItem("Mehrstufige adaptive Suche", "adaptive")
        self.speed_scan_mode_combo.setCurrentIndex(1)
        self.speed_scan_mode_label = QLabel("Modus")
        speed_grid.addWidget(self.speed_scan_mode_label, 2, 0)
        speed_grid.addWidget(self.speed_scan_mode_combo, 2, 1)

        def make_speed_spin(value: float, step: float = 1.0) -> QDoubleSpinBox:
            spin = NoWheelDoubleSpinBox()

            spin.setRange(1.0, 600.0)
            spin.setDecimals(1)
            spin.setSingleStep(step)
            spin.setValue(value)
            spin.setSuffix(" km/h")
            spin.setFixedHeight(42)
            return spin

        self.speed_start_spin = make_speed_spin(144.0)
        self.speed_end_spin = make_speed_spin(360.0)
        self.speed_step_spin = make_speed_spin(6.0)
        self.speed_coarse_step_spin = make_speed_spin(18.0)
        self.speed_standard_step_spin = make_speed_spin(6.0)
        self.speed_fine_step_spin = make_speed_spin(1.0, 0.5)

        # Start und Ende werden aus dem intelligenten Eingabefeld übernommen.
        # Die SpinBoxen bleiben unsichtbar als kompatible Zustandsträger.
        self.speed_start_spin.hide()
        self.speed_end_spin.hide()

        self.speed_step_label = QLabel("Δv")
        speed_grid.addWidget(self.speed_step_label, 3, 0)
        speed_grid.addWidget(self.speed_step_spin, 3, 1)

        self.speed_coarse_label = QLabel("Schritt 1")
        self.speed_standard_label = QLabel("Schritt 2")
        self.speed_fine_label = QLabel("Schritt 3")
        speed_grid.addWidget(self.speed_coarse_label, 4, 0)
        speed_grid.addWidget(self.speed_coarse_step_spin, 4, 1)
        speed_grid.addWidget(self.speed_standard_label, 5, 0)
        speed_grid.addWidget(self.speed_standard_step_spin, 5, 1)
        speed_grid.addWidget(self.speed_fine_label, 6, 0)
        speed_grid.addWidget(self.speed_fine_step_spin, 6, 1)

        layout.addWidget(speed_card)

        # --------------------------------------------------------------
        # Zeitintegration
        # --------------------------------------------------------------
        time_card = QFrame()
        time_card.setObjectName("inputCard")
        self.time_settings_card = time_card
        time_grid = QGridLayout(time_card)
        time_grid.setContentsMargins(14, 14, 14, 14)
        time_grid.setHorizontalSpacing(12)
        time_grid.setVerticalSpacing(8)
        time_grid.setColumnMinimumWidth(0, 176)
        time_grid.setColumnStretch(1, 1)

        time_title = QLabel("BERECHNUNGSEINSTELLUNGEN")
        time_title.setObjectName("sectionLabel")
        time_grid.addWidget(time_title, 0, 0, 1, 2)

        self.profile_editor_label = QLabel("Schritt bearbeiten")
        self.profile_editor_combo = NoWheelComboBox()
        self._rebuild_search_step_combo()
        self.profile_editor_combo.setToolTip(
            "Wählt den Suchschritt, dessen Geschwindigkeitsschritt, Zeitintegration "
            "und Ergebnisumfang bearbeitet werden."
        )
        self.search_step_add_button = QPushButton("+")
        self.search_step_add_button.setObjectName("resultMiniButton")
        self.search_step_add_button.setFixedSize(32, 28)
        self.search_step_add_button.setToolTip("Neuen Suchschritt hinzufügen")
        self.search_step_remove_button = QPushButton("−")
        self.search_step_remove_button.setObjectName("resultMiniButton")
        self.search_step_remove_button.setFixedSize(32, 28)
        self.search_step_remove_button.setToolTip("Aktuellen Suchschritt entfernen")
        step_editor_row = QWidget()
        self.step_editor_row = step_editor_row
        step_editor_layout = QHBoxLayout(step_editor_row)
        step_editor_layout.setContentsMargins(0, 0, 0, 0)
        step_editor_layout.setSpacing(6)
        step_editor_layout.addWidget(self.profile_editor_combo, 1)
        step_editor_layout.addWidget(self.search_step_add_button)
        step_editor_layout.addWidget(self.search_step_remove_button)
        time_grid.addWidget(self.profile_editor_label, 1, 0)
        time_grid.addWidget(step_editor_row, 1, 1)

        self.search_step_speed_label = QLabel("Δv")
        self.search_step_speed_spin = NoWheelDoubleSpinBox()

        self.search_step_speed_spin.setRange(0.1, 200.0)
        self.search_step_speed_spin.setDecimals(1)
        self.search_step_speed_spin.setSingleStep(1.0)
        self.search_step_speed_spin.setSuffix(" km/h")
        self.search_step_speed_spin.setFixedHeight(42)
        self.search_window_label = QLabel("Suchfenster ±")
        self.search_window_spin = NoWheelDoubleSpinBox()

        self.search_window_spin.setRange(0.1, 300.0)
        self.search_window_spin.setDecimals(1)
        self.search_window_spin.setSingleStep(1.0)
        self.search_window_spin.setSuffix(" km/h")
        self.search_window_spin.setFixedHeight(42)
        self.search_window_spin.setToolTip(
            "Ab Schritt 2: Bereich um die maßgebenden Geschwindigkeiten des vorherigen Schritts."
        )

        # Schritt 1 hat noch keinen vorherigen Peak und verwendet deshalb immer
        # den gesamten oben definierten Suchbereich. Statt eines deaktivierten
        # Zahlenfelds zeigen wir das explizit an. Ab Schritt 2 wird auf den
        # editierbaren Suchfenster-SpinBox umgeschaltet.
        self.search_window_full_range = QLineEdit("Gesamter Suchbereich")
        self.search_window_full_range.setReadOnly(True)
        self.search_window_full_range.setFocusPolicy(Qt.NoFocus)
        self.search_window_full_range.setAlignment(Qt.AlignCenter)
        self.search_window_full_range.setFixedHeight(42)
        self.search_window_full_range.setToolTip(
            "Schritt 1 durchsucht den vollständig eingegebenen Geschwindigkeitsbereich."
        )
        self.search_window_stack = QStackedWidget()
        self.search_window_stack.setFixedHeight(42)
        self.search_window_stack.addWidget(self.search_window_full_range)
        self.search_window_stack.addWidget(self.search_window_spin)

        time_grid.addWidget(self.search_step_speed_label, 2, 0)
        time_grid.addWidget(self.search_step_speed_spin, 2, 1)
        time_grid.addWidget(self.search_window_label, 3, 0)
        time_grid.addWidget(self.search_window_stack, 3, 1)

        self.time_step_mode_combo = NoWheelComboBox()
        self.time_step_mode_combo.addItem("Automatisch (empfohlen)", "auto")
        self.time_step_mode_combo.addItem("Manuell", "manual")
        self.time_step_mode_combo.addItem("Δt-Konvergenz", "convergence")
        self.time_step_label = QLabel("Zeitschritt")
        time_grid.addWidget(self.time_step_label, 4, 0)
        time_grid.addWidget(self.time_step_mode_combo, 4, 1)

        self.spatial_substeps_spin = NoWheelSpinBox()
        self.spatial_substeps_spin.setRange(1, 32)
        self.spatial_substeps_spin.setValue(4)
        self.spatial_substeps_spin.setFixedHeight(42)
        self.spatial_substeps_spin.setToolTip(
            "Mindestanzahl der Zeitschritte pro kürzestem Schienenelement."
        )

        self.max_dt_spin = NoWheelDoubleSpinBox()

        self.max_dt_spin.setRange(0.00001, 0.1)
        self.max_dt_spin.setDecimals(6)
        self.max_dt_spin.setSingleStep(0.0001)
        self.max_dt_spin.setValue(0.002)
        self.max_dt_spin.setSuffix(" s")
        self.max_dt_spin.setFixedHeight(42)

        self.manual_dt_spin = NoWheelDoubleSpinBox()

        self.manual_dt_spin.setRange(0.000001, 0.1)
        self.manual_dt_spin.setDecimals(6)
        self.manual_dt_spin.setSingleStep(0.0001)
        self.manual_dt_spin.setValue(0.001)
        self.manual_dt_spin.setSuffix(" s")
        self.manual_dt_spin.setFixedHeight(42)

        self.spatial_substeps_label = QLabel("nₛ")
        self.max_dt_label = QLabel("Δt max")
        self.manual_dt_label = QLabel("Δt manuell")
        self.effective_dt_label = QLabel("Effektives Δt")
        self.effective_dt_edit = QLineEdit("—")
        self.effective_dt_edit.setReadOnly(True)
        self.effective_dt_edit.setFixedHeight(42)
        self.effective_dt_edit.setFocusPolicy(Qt.NoFocus)
        self.effective_dt_edit.setToolTip(
            "Tatsächlich verwendete Zeitschrittweite aus FE-Schienenabstand, "
            "Geschwindigkeit, nₛ und Δt max."
        )
        time_grid.addWidget(self.spatial_substeps_label, 5, 0)
        time_grid.addWidget(self.spatial_substeps_spin, 5, 1)
        time_grid.addWidget(self.max_dt_label, 6, 0)
        time_grid.addWidget(self.max_dt_spin, 6, 1)
        time_grid.addWidget(self.manual_dt_label, 7, 0)
        time_grid.addWidget(self.manual_dt_spin, 7, 1)
        time_grid.addWidget(self.effective_dt_label, 8, 0)
        time_grid.addWidget(self.effective_dt_edit, 8, 1)

        # Δt-Konvergenz: mehrere manuelle Zeitschritte für exakt denselben
        # transienten Lastfall. Die Reihe wird immer grob -> fein gerechnet,
        # damit nach Abschluss nur die feinste RST im Lastfallordner verbleibt.
        self.dt_convergence_from_label = QLabel("Δt von")
        self.dt_convergence_from_spin = NoWheelDoubleSpinBox()

        self.dt_convergence_from_spin.setRange(0.000001, 0.1)
        self.dt_convergence_from_spin.setDecimals(6)
        self.dt_convergence_from_spin.setSingleStep(0.0001)
        self.dt_convergence_from_spin.setValue(0.001)
        self.dt_convergence_from_spin.setSuffix(" s")
        self.dt_convergence_from_spin.setFixedHeight(42)

        self.dt_convergence_to_label = QLabel("Δt bis")
        self.dt_convergence_to_spin = NoWheelDoubleSpinBox()

        self.dt_convergence_to_spin.setRange(0.000001, 0.1)
        self.dt_convergence_to_spin.setDecimals(6)
        self.dt_convergence_to_spin.setSingleStep(0.0001)
        self.dt_convergence_to_spin.setValue(0.0004)
        self.dt_convergence_to_spin.setSuffix(" s")
        self.dt_convergence_to_spin.setFixedHeight(42)

        self.dt_convergence_step_label = QLabel("Differenz")
        self.dt_convergence_step_spin = NoWheelDoubleSpinBox()

        self.dt_convergence_step_spin.setRange(0.000001, 0.1)
        self.dt_convergence_step_spin.setDecimals(9)
        self.dt_convergence_step_spin.setSingleStep(0.000001)
        self.dt_convergence_step_spin.setValue(0.0001)
        self.dt_convergence_step_spin.setSuffix(" s")
        self.dt_convergence_step_spin.setFixedHeight(42)
        self.dt_convergence_step_spin.setToolTip(
            "Abstand zwischen zwei Δt-Konvergenzpunkten. Die Berechnung läuft automatisch vom gröberen zum feineren Δt."
        )

        self.dt_convergence_count_label = QLabel("Punkte")
        self.dt_convergence_count_edit = NoWheelSpinBox()
        self.dt_convergence_count_edit.setRange(2, 200)
        self.dt_convergence_count_edit.setValue(7)
        self.dt_convergence_count_edit.setAlignment(Qt.AlignCenter)
        self.dt_convergence_count_edit.setFixedHeight(42)
        self.dt_convergence_count_edit.setToolTip(
            "Anzahl der Δt-Punkte einschließlich Start- und Endwert. "
            "Beim Ändern der Punktzahl wird die Differenz automatisch angepasst."
        )
        # Kein zusätzlicher Modus-Schalter: Punkte und Differenz sind direkt
        # miteinander gekoppelt. Welches Feld der Benutzer zuletzt ändert,
        # bestimmt bei einer späteren Bereichsänderung die führende Größe.
        self._dt_convergence_sync_source = "count"

        # Welche Ergebnisgröße entscheidet, welche vollständige RST der
        # Δt-Reihe physisch erhalten bleibt. Alle Δt-Kennwerte bleiben
        # unabhängig davon vollständig in der Excel-Historie archiviert.
        self.dt_convergence_keep_metric_label = QLabel("RST behalten nach")
        self.dt_convergence_keep_metric_combo = NoWheelComboBox()
        self.dt_convergence_keep_metric_combo.addItem("Max. |Az|", "az")
        self.dt_convergence_keep_metric_combo.addItem("Max. |Uz|", "uz")
        self.dt_convergence_keep_metric_combo.setFixedHeight(42)
        self.dt_convergence_keep_metric_combo.setToolTip(
            "Bestimmt nur, welcher Δt-Punkt als vollständige RST erhalten bleibt. "
            "Die Excel-Historie speichert weiterhin Uz und Az für alle Δt-Punkte."
        )

        self.dt_convergence_uz_control_node_label = QLabel("Uz-Kontrollknoten")
        self.dt_convergence_uz_control_node_spin = NoWheelSpinBox()
        self.dt_convergence_uz_control_node_spin.setRange(0, 99999999)
        self.dt_convergence_uz_control_node_spin.setSpecialValueText("Auto (Uz-Peak bei feinster Δt)")
        self.dt_convergence_uz_control_node_spin.setValue(0)
        self.dt_convergence_uz_control_node_spin.setAlignment(Qt.AlignCenter)
        self.dt_convergence_uz_control_node_spin.setFixedHeight(42)
        self.dt_convergence_uz_control_node_spin.setToolTip(
            "0 = automatisch: BridgeTool verwendet den globalen max.-|Uz|-Knoten des feinsten "
            "effektiven Δt als festen Kontrollknoten für die gesamte Δt-Reihe. Alternativ kann "
            "eine feste FE-Node-ID eingetragen werden."
        )

        self.dt_convergence_uz_tolerance_label = QLabel("Uz-Toleranz")
        self.dt_convergence_uz_tolerance_spin = NoWheelDoubleSpinBox()
        self.dt_convergence_uz_tolerance_spin.setRange(0.1, 20.0)
        self.dt_convergence_uz_tolerance_spin.setDecimals(2)
        self.dt_convergence_uz_tolerance_spin.setSingleStep(0.5)
        self.dt_convergence_uz_tolerance_spin.setValue(1.0)
        self.dt_convergence_uz_tolerance_spin.setSuffix(" %")
        self.dt_convergence_uz_tolerance_spin.setFixedHeight(42)
        self.dt_convergence_uz_tolerance_spin.setToolTip(
            "Relative Änderung von max. |Uz| am festen Uz-Kontrollknoten zwischen "
            "zwei aufeinanderfolgenden Δt-Punkten."
        )

        self.dt_convergence_control_node_label = QLabel("Az-Kontrollknoten")
        self.dt_convergence_control_node_spin = NoWheelSpinBox()
        self.dt_convergence_control_node_spin.setRange(0, 99999999)
        self.dt_convergence_control_node_spin.setSpecialValueText("Auto (Az-Peak bei feinster Δt)")
        self.dt_convergence_control_node_spin.setValue(0)
        self.dt_convergence_control_node_spin.setAlignment(Qt.AlignCenter)
        self.dt_convergence_control_node_spin.setFixedHeight(42)
        self.dt_convergence_control_node_spin.setToolTip(
            "0 = automatisch: BridgeTool verwendet den globalen max.-|Az|-Knoten des feinsten "
            "effektiven Δt als festen Kontrollknoten für die gesamte Δt-Reihe. Uz und Az besitzen "
            "weiterhin getrennte Kontrollknoten. Alternativ kann eine feste FE-Node-ID eingetragen werden."
        )

        self.dt_convergence_tolerance_label = QLabel("Az-Toleranz")
        self.dt_convergence_tolerance_spin = NoWheelDoubleSpinBox()
        self.dt_convergence_tolerance_spin.setRange(0.1, 20.0)
        self.dt_convergence_tolerance_spin.setDecimals(2)
        self.dt_convergence_tolerance_spin.setSingleStep(0.5)
        self.dt_convergence_tolerance_spin.setValue(2.0)
        self.dt_convergence_tolerance_spin.setSuffix(" %")
        self.dt_convergence_tolerance_spin.setFixedHeight(42)
        self.dt_convergence_tolerance_spin.setToolTip(
            "Relative Änderung von max. |Az| am festen Kontrollknoten zwischen "
            "zwei aufeinanderfolgenden Δt-Punkten."
        )

        time_grid.addWidget(self.dt_convergence_from_label, 9, 0)
        time_grid.addWidget(self.dt_convergence_from_spin, 9, 1)
        time_grid.addWidget(self.dt_convergence_to_label, 10, 0)
        time_grid.addWidget(self.dt_convergence_to_spin, 10, 1)
        time_grid.addWidget(self.dt_convergence_step_label, 11, 0)
        time_grid.addWidget(self.dt_convergence_step_spin, 11, 1)
        time_grid.addWidget(self.dt_convergence_count_label, 12, 0)
        time_grid.addWidget(self.dt_convergence_count_edit, 12, 1)
        time_grid.addWidget(self.dt_convergence_keep_metric_label, 13, 0)
        time_grid.addWidget(self.dt_convergence_keep_metric_combo, 13, 1)
        time_grid.addWidget(self.dt_convergence_uz_control_node_label, 14, 0)
        time_grid.addWidget(self.dt_convergence_uz_control_node_spin, 14, 1)
        time_grid.addWidget(self.dt_convergence_uz_tolerance_label, 15, 0)
        time_grid.addWidget(self.dt_convergence_uz_tolerance_spin, 15, 1)
        time_grid.addWidget(self.dt_convergence_control_node_label, 16, 0)
        time_grid.addWidget(self.dt_convergence_control_node_spin, 16, 1)
        time_grid.addWidget(self.dt_convergence_tolerance_label, 17, 0)
        time_grid.addWidget(self.dt_convergence_tolerance_spin, 17, 1)

        layout.addWidget(time_card)

        # --------------------------------------------------------------
        # Ergebnisauswahl
        # --------------------------------------------------------------
        result_card = QFrame()
        result_card.setObjectName("inputCard")
        self.result_settings_card = result_card
        result_card.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Preferred,
        )
        result_layout = QVBoxLayout(result_card)
        # Etwas mehr Unterrand verhindert, dass der abgerundete Rahmen
        # bei hoher Windows-Skalierung optisch abgeschnitten wirkt.
        result_layout.setContentsMargins(16, 14, 16, 18)
        result_layout.setSpacing(10)

        self.result_options_title = QLabel("ERGEBNISSE")
        self.result_options_title.setObjectName("sectionLabel")
        result_layout.addWidget(self.result_options_title)

        result_grid = QGridLayout()
        result_grid.setHorizontalSpacing(18)
        result_grid.setVerticalSpacing(7)
        result_specs = (
            ("displacement", "Verschiebung (NSOL)"),
            ("acceleration", "Beschleunigung (A · RST)"),
            ("reaction", "Auflagerreaktion"),
            ("stress", "Balkenspannung"),
            ("axial", "Axialkraft"),
            ("shear_y", "Querkraft Y"),
            ("shear_z", "Querkraft Z"),
            ("moment_y", "Biegemoment Y"),
            ("moment_z", "Biegemoment Z"),
            ("torsion", "Torsionsmoment"),
        )
        for index, (key, label_text) in enumerate(result_specs):
            checkbox = PlainCheckBox(label_text)
            checkbox.setObjectName("resultOptionCheckBox")
            checkbox.setChecked(True)
            checkbox.toggled.connect(self._on_profile_result_changed)
            self._result_checkboxes[key] = checkbox
            result_grid.addWidget(checkbox, index // 2, index % 2)
        result_layout.addLayout(result_grid)

        # Statische Wanderlasten besitzen keine physikalische Beschleunigung.
        # Die Auswahl wird deshalb im statischen Modus deaktiviert, während
        # Verschiebung, Reaktionen und ggf. Balkenergebnisse normal bleiben.
        self.analysis_transient_checkbox.toggled.connect(
            self._update_analysis_type_controls
        )
        self.analysis_static_checkbox.toggled.connect(
            self._update_analysis_type_controls
        )
        self._update_analysis_type_controls()

        result_buttons = QHBoxLayout()
        result_buttons.setContentsMargins(0, 2, 0, 0)
        result_buttons.setSpacing(6)
        result_buttons.addStretch(1)

        select_all_results = QPushButton("Alle")
        select_all_results.setObjectName("resultMiniButton")
        select_all_results.setFixedSize(48, 28)
        select_all_results.clicked.connect(
            lambda: self._set_result_selection(True)
        )

        select_basic_results = QPushButton("Basis")
        select_basic_results.setObjectName("resultMiniButton")
        select_basic_results.setFixedSize(52, 28)
        select_basic_results.setToolTip(
            "Verschiebung, Beschleunigung und Auflagerreaktion auswählen."
        )
        select_basic_results.clicked.connect(self._select_basic_results)

        result_buttons.addWidget(select_all_results)
        result_buttons.addWidget(select_basic_results)
        result_layout.addLayout(result_buttons)

        self.analysis_workload_label = QLabel()
        self.analysis_workload_label.setObjectName("analysisModeText")
        self.analysis_workload_label.setWordWrap(True)
        result_layout.addWidget(self.analysis_workload_label)
        layout.addWidget(result_card)

        self._load_case_settings()
        self._update_analysis_interface()
        self._update_speed_scan_controls()
        self._update_time_step_controls()
        self._update_analysis_scope_controls()
        self._update_analysis_workload()

        # Ausgabeordner und Speicherstrategie werden nicht mehr direkt im
        # Analysebereich angezeigt. Die Widgets bleiben dieselben und werden
        # im Einstellungsdialog verwendet, sodass bestehende Pfad-/Cleanup-
        # Logik unverändert weiterarbeitet.
        self.output_dir_edit = QLineEdit()
        self.output_dir_edit.setPlaceholderText("Ausgabeordner auswählen")
        self.output_dir_edit.setFixedHeight(42)
        self.output_dir_edit.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Fixed,
        )

        self.auto_cleanup_checkbox = PlainCheckBox(
            "Temporäre MAPDL-Dateien automatisch löschen"
        )
        self.auto_cleanup_checkbox.setChecked(
            self.settings.value(
                "cleanup/enabled",
                True,
                type=bool,
            )
        )
        self.auto_cleanup_checkbox.setToolTip(
            "Die Bereinigung erfolgt erst, nachdem die RST-Datei über "
            "„Ergebnisse auslesen“ erfolgreich gelesen wurde."
        )

        self.keep_db_checkbox = PlainCheckBox(
            "MAPDL-Datenbank (*.db) behalten"
        )
        self.keep_db_checkbox.setChecked(
            self.settings.value(
                "cleanup/keep_db",
                True,
                type=bool,
            )
        )

        self.keep_out_checkbox = PlainCheckBox(
            "Berechnungsprotokoll (*.out) behalten"
        )
        self.keep_out_checkbox.setChecked(
            self.settings.value(
                "cleanup/keep_out",
                True,
                type=bool,
            )
        )

        self.analysis_parameters_title = self._section_label("EINZELFÄLLE")
        layout.addWidget(self.analysis_parameters_title)

        mode_card = QFrame()
        mode_card.setObjectName("analysisModeCard")
        mode_layout = QVBoxLayout(mode_card)
        mode_layout.setContentsMargins(14, 12, 14, 12)
        mode_layout.setSpacing(5)

        self.analysis_mode_summary = QLabel()
        self.analysis_mode_summary.setObjectName("analysisModeText")
        self.analysis_mode_summary.setWordWrap(True)
        mode_layout.addWidget(self.analysis_mode_summary)
        layout.addWidget(mode_card)

        # Rechenaktionen bleiben als unsichtbare Befehlsziele für das Ribbon
        # erhalten. Im Analyse-Dialog selbst gibt es nur noch „Übernehmen“.
        self.analysis_start_button = QPushButton("Analyse starten")
        self.analysis_start_button.hide()

        self.auto_scan_button = QPushButton("Geschwindigkeitsbereich analysieren")
        self.auto_scan_button.hide()
        self.run_button = QPushButton("Einzelfall berechnen")
        self.run_button.hide()
        self.batch_scan_button = QPushButton("Serienanalyse starten")
        self.batch_scan_button.hide()

        self.analysis_apply_button = QPushButton("Auftragsliste aktualisieren")
        self.analysis_apply_button.setObjectName("fineButton")
        self.analysis_apply_button.setToolTip(
            "Aktuelle Analyseparameter übernehmen."
        )
        layout.addWidget(self.analysis_apply_button)

        # Erst nachdem alle zustandsabhängigen Widgets existieren, die
        # sichtbare Analyseoberfläche final synchronisieren. Das verhindert
        # Startprobleme bei leerem Ausgabeordner und stellt Titel/Schritte
        # sofort korrekt dar.
        self._update_analysis_interface()

        # Keep the original form alive in a hidden host; move its cards to the
        # combined dialogs when editing. The visible sidebar is only the task tree.
        self._analysis_form_storage = QWidget(panel)
        storage = QVBoxLayout(self._analysis_form_storage)
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                storage.addWidget(item.widget())
        self._analysis_form_storage.hide()
        layout.addWidget(self._analysis_form_storage)
        self._analysis_tasks = {}
        self._queue_active = False
        self._queue_draft_open = False
        self._analysis_dialog_open = False
        self._analysis_task_order = None
        self._queue_states = {}
        self._queue_ids = []
        self._queue_current = None
        self._queue_outcome = None
        self._queue_stop = False
        self._queue_timer = QTimer(self)
        self._queue_timer.setInterval(100)
        self._queue_timer.timeout.connect(self._poll_analysis_queue)
        self._analysis_task_serial = 0
        self._active_analysis_task_id = None
        self._analysis_tasks_initialized = False
        self._analysis_tree_signature = None
        self.analysis_task_tree = AnalysisTaskTree(self, panel)
        self.analysis_task_tree.setObjectName("analysisTaskTree")
        self.analysis_task_tree.setIndentation(14)
        task_palette = self.analysis_task_tree.palette()
        for role, color in ((QPalette.Base, "#FFFFFF"), (QPalette.AlternateBase, "#F5F7F9"),
                            (QPalette.Text, "#20252A"), (QPalette.Window, "#FFFFFF"),
                            (QPalette.WindowText, "#20252A"), (QPalette.Highlight, "#E4E4E4"),
                            (QPalette.HighlightedText, "#20252A")):
            task_palette.setColor(role, QColor(color))
        self.analysis_task_tree.setPalette(task_palette)
        self.analysis_task_tree.setMouseTracking(True)
        self.analysis_task_tree.setAlternatingRowColors(True)
        self.analysis_task_tree.setUniformRowHeights(True)
        self.analysis_task_tree.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.analysis_task_tree.setStyleSheet("""
            QTreeWidget#analysisTaskTree { background: #FFFFFF; alternate-background-color: #F5F7F9;
                color: #20252A; border: 1px solid #D7DCE0; border-radius: 5px;
                font-size: 13px; outline: 0; selection-background-color: #E4E4E4; selection-color: #20252A; }
            QTreeWidget#analysisTaskTree::item { min-height: 28px; padding: 3px 2px; }
            QTreeWidget#analysisTaskTree::item:selected { background: #E4E4E4; color: #20252A; }
            QTreeWidget#analysisTaskTree::item:hover:!selected { background: #EFEFEF; }
            QTreeWidget#analysisTaskTree QHeaderView::section { background: #363636; color: #FFFFFF;
                border: none; border-bottom: 1px solid #CBD2D9; padding: 6px 4px; font-size: 12px; font-weight: 600; }
        """)
        self.analysis_task_tree.setColumnCount(2)
        self.analysis_task_tree.setHeaderLabels(["Analyse / Lastmodell", "Status / v"])
        self.analysis_task_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.analysis_task_tree.header().setStretchLastSection(False)
        self.analysis_task_tree.header().setSectionResizeMode(1, QHeaderView.Interactive)
        self.analysis_task_tree.header().resizeSection(1, 104)
        self.analysis_task_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.analysis_task_tree.customContextMenuRequested.connect(self._analysis_task_context_menu)
        self.analysis_task_tree.itemClicked.connect(self._activate_analysis_task)
        self.analysis_task_tree.itemDoubleClicked.connect(self._edit_analysis_task)
        self.analysis_sidebar_stack = QStackedWidget(panel)
        self.analysis_sidebar_stack.addWidget(self.analysis_task_tree)
        self.load_catalog_tree = QTreeWidget(panel)
        self.load_catalog_tree.setObjectName("workflowTree")
        self.load_catalog_tree.setHeaderHidden(True)
        self.load_catalog_tree.setColumnCount(1)
        self.load_catalog_tree.setIndentation(16)
        self.load_catalog_tree.setMouseTracking(True)
        self.load_catalog_tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        root_a = QTreeWidgetItem(self.load_catalog_tree, ["HSLM-A"])
        root_a.setData(0, Qt.UserRole, "A1")
        for key in HSLM_A_TABLE:
            item = QTreeWidgetItem(root_a, ["HSLM-" + key])
            item.setData(0, Qt.UserRole, key)
        for key, name in (("B", "HSLM-B"), ("LM71", "LM71")):
            item = QTreeWidgetItem(self.load_catalog_tree, [name])
            item.setData(0, Qt.UserRole, key)
        self.load_catalog_tree.itemClicked.connect(self._select_catalog_load)
        self.load_catalog_tree.setCurrentItem(root_a.child(0))
        root_a.setExpanded(True)
        self.analysis_sidebar_stack.addWidget(self.load_catalog_tree)
        self.analysis_sidebar_stack.setCurrentWidget(self.load_catalog_tree)
        self._analysis_sidebar_kind = "loads"
        layout.addWidget(self.analysis_sidebar_stack, 1)
        self.analysis_add_task_button = QPushButton("+ Auftrag hinzufügen", panel)
        self.analysis_add_task_button.clicked.connect(self._open_new_analysis_task_menu)
        layout.addWidget(self.analysis_add_task_button)
        self.analysis_add_task_button.hide()
        hint = QLabel("Feste Analysegruppen. Reihenfolge in der rechten Auftragsliste ändern. Rechtsklick: weitere Optionen.")
        hint.setWordWrap(True)
        hint.setObjectName("inputHintLabel")
        hint.setParent(panel)
        hint.hide()
        self.analysis_task_tree.setToolTip(hint.text())
        panel.setMinimumWidth(280)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(6)
        self._refresh_analysis_task_tree()

        scroll.setWidget(panel)

        return scroll

    def _build_workspace(self) -> QWidget:
        workspace = QWidget()
        workspace.setObjectName("workspace")

        layout = QVBoxLayout(workspace)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # Verdeckte Kompatibilitätslabels: Die sichtbare
        # Lastfallübersicht wurde entfernt, bestehende Update-Logik kann aber
        # weiterhin dieselben Attribute verwenden.
        self.summary_train = QLabel()
        self.summary_speed = QLabel()
        self.summary_track = QLabel()
        self.summary_model = QLabel()

        # Die frühere Ergebnis-Navigationsleiste wird im Bericht nicht mehr
        # angezeigt. Die Widgets bleiben intern erhalten, damit bestehende
        # Controller-/Resultatfunktionen unverändert funktionieren.
        self.step_back_button = QPushButton("◀")
        self.step_back_button.hide()
        self.step_back_button.clicked.connect(
            lambda: self.set_result_step(self.result_slider.value() - 1)
        )

        self.play_button = QPushButton("▶")
        self.play_button.hide()
        self.play_button.clicked.connect(self._toggle_result_animation)

        self.step_forward_button = QPushButton("▶|")
        self.step_forward_button.hide()
        self.step_forward_button.clicked.connect(
            lambda: self.set_result_step(self.result_slider.value() + 1)
        )

        self.result_slider = QSlider(Qt.Horizontal)
        self.result_slider.setRange(1, 1)
        self.result_slider.setValue(1)
        self.result_slider.setEnabled(False)
        self.result_slider.hide()
        self.result_slider.valueChanged.connect(self._on_result_slider_changed)

        self.result_step_label = QLabel("Set — / —  ·  t = — s")
        self.result_step_label.hide()

        # Keep the old BridgePreview object only as an internal state holder so
        # existing controller/GUI result calls remain compatible.
        self.preview = BridgePreview()
        self.preview.hide()

        results_card = QFrame()
        results_card.setObjectName("sidebarResultsPanel")
        results_card.setMinimumWidth(235)
        results_card.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Expanding,
        )
        self.results_card = results_card
        results_layout = QVBoxLayout(results_card)
        results_layout.setContentsMargins(14, 14, 14, 14)
        results_layout.setSpacing(10)

        self.result_tree_search = QLineEdit()
        self.result_tree_search.setPlaceholderText("Lastfall suchen …")
        self.result_tree_search.setClearButtonEnabled(True)
        results_layout.addWidget(self.result_tree_search)
        self.result_case_tree = QTreeWidget()
        self.result_case_tree.setMouseTracking(True)
        self.result_case_tree.setObjectName("workflowTree")
        self.result_case_tree.setStyleSheet("QTreeWidget { background: #FFFFFF; color: #242424; border: 0; } QTreeWidget::item:selected { background: #E4E4E4; color: #202020; } QTreeWidget::item:hover:!selected { background: #EEEEEE; } QTreeWidget::item { min-height: 27px; }")
        self.result_case_tree.setHeaderHidden(True)
        self.result_case_tree.setIndentation(15)
        self.result_case_tree.setUniformRowHeights(True)
        self.result_case_tree.itemClicked.connect(self._activate_result_tree_item)
        self.result_case_tree.itemActivated.connect(self._activate_result_tree_keyboard)
        self.result_tree_search.textChanged.connect(self._filter_result_tree)
        self._result_tree_actions = {}
        self._result_tree_snapshot = None
        self._result_tree_search_expansion = None
        results_layout.addWidget(self.result_case_tree, 1)
        self.result_tree_retained = QPushButton("Gespeicherte Δt-RST öffnen")
        self.result_tree_retained.clicked.connect(self._open_retained_convergence_rst)
        self.result_tree_retained.hide()
        results_layout.addWidget(self.result_tree_retained)
        self._active_result_series_root = None

        self.result_browser_stack = QStackedWidget()
        self.result_browser_stack.setObjectName("resultBrowserStack")

        # Ebene 1: Zugmodell auswählen.
        model_page = QWidget()
        model_page.setObjectName("resultBrowserPage")
        model_page_layout = QVBoxLayout(model_page)
        model_page_layout.setContentsMargins(0, 0, 0, 0)
        model_page_layout.setSpacing(8)
        model_hint = QLabel("Zugmodell auswählen")
        model_hint.setObjectName("resultBrowserSectionTitle")
        model_page_layout.addWidget(model_hint)
        model_scroll = QScrollArea()
        model_scroll.setObjectName("resultBrowserScroll")
        model_scroll.setWidgetResizable(True)
        model_scroll.setFrameShape(QFrame.NoFrame)
        model_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        model_scroll_widget = QWidget()
        model_scroll_widget.setObjectName("resultBrowserScrollContent")
        self.result_browser_model_layout = QGridLayout(model_scroll_widget)
        self.result_browser_model_layout.setContentsMargins(0, 0, 2, 0)
        self.result_browser_model_layout.setHorizontalSpacing(0)
        self.result_browser_model_layout.setVerticalSpacing(7)
        model_scroll.setWidget(model_scroll_widget)
        model_page_layout.addWidget(model_scroll, 1)
        self.result_browser_stack.addWidget(model_page)

        # Ebene 2: Geschwindigkeit / Analyseart auswählen.
        speed_page = QWidget()
        speed_page.setObjectName("resultBrowserPage")
        speed_page_layout = QVBoxLayout(speed_page)
        speed_page_layout.setContentsMargins(0, 0, 0, 0)
        speed_page_layout.setSpacing(8)
        speed_header = QHBoxLayout()
        speed_header.setSpacing(7)
        speed_back = QPushButton("← Zurück")
        speed_back.setObjectName("resultBrowserBackButton")
        speed_back.clicked.connect(self._result_browser_back)
        self.result_browser_speed_title = QLabel("HSLM-A1")
        self.result_browser_speed_title.setObjectName("resultBrowserSectionTitle")
        self.result_browser_speed_title.setWordWrap(True)
        speed_header.addWidget(speed_back)
        speed_header.addWidget(self.result_browser_speed_title, 1)
        speed_page_layout.addLayout(speed_header)

        self.result_browser_peak_summary = QLabel("")
        self.result_browser_peak_summary.setObjectName("resultBrowserPeakSummary")
        self.result_browser_peak_summary.setWordWrap(True)
        self.result_browser_peak_summary.setTextFormat(Qt.RichText)
        self.result_browser_peak_summary.hide()
        speed_page_layout.addWidget(self.result_browser_peak_summary)

        speed_scroll = QScrollArea()
        speed_scroll.setObjectName("resultBrowserScroll")
        speed_scroll.setWidgetResizable(True)
        speed_scroll.setFrameShape(QFrame.NoFrame)
        speed_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        speed_scroll_widget = QWidget()
        speed_scroll_widget.setObjectName("resultBrowserScrollContent")
        self.result_browser_speed_layout = QVBoxLayout(speed_scroll_widget)
        self.result_browser_speed_layout.setContentsMargins(0, 0, 4, 0)
        self.result_browser_speed_layout.setSpacing(7)
        speed_scroll.setWidget(speed_scroll_widget)
        speed_page_layout.addWidget(speed_scroll, 1)
        self.result_browser_stack.addWidget(speed_page)

        # Ebene 3: konkrete Ergebniswerte des gewählten Lastfalls.
        detail_page = QWidget()
        detail_layout = QVBoxLayout(detail_page)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(8)
        detail_header = QHBoxLayout()
        detail_header.setSpacing(7)
        detail_back = QPushButton("← Zurück")
        detail_back.setObjectName("resultBrowserBackButton")
        detail_back.clicked.connect(self._result_browser_back_from_detail)
        self.result_browser_detail_title = QLabel("Lastfall")
        self.result_browser_detail_title.setObjectName("resultBrowserCaseTitle")
        self.result_browser_detail_title.setWordWrap(True)
        detail_header.addWidget(detail_back)
        detail_header.addWidget(self.result_browser_detail_title, 1)
        detail_layout.addLayout(detail_header)
        self.result_browser_retained_button = QPushButton("Gespeicherte Δt-RST öffnen")
        self.result_browser_retained_button.setObjectName("resultBrowserBackButton")
        self.result_browser_retained_button.clicked.connect(self._open_retained_convergence_rst)
        self.result_browser_retained_button.hide()
        detail_layout.addWidget(self.result_browser_retained_button)

        results_scroll = QScrollArea()
        results_scroll.setObjectName("resultsScroll")
        results_scroll.setMinimumWidth(0)
        results_scroll.setWidgetResizable(True)
        results_scroll.setFrameShape(QFrame.NoFrame)
        results_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        results_grid_widget = QWidget()
        result_grid = QGridLayout(results_grid_widget)
        result_grid.setContentsMargins(0, 0, 4, 0)
        result_grid.setHorizontalSpacing(12)
        result_grid.setVerticalSpacing(12)

        self.displacement_card = ResultCard("Max. Verschiebung", "mm")
        self.displacement_card.setToolTip(
            "Klicken, um Gesamtverschiebung, Ux, Uy oder Uz auszuwählen."
        )
        self.acceleration_card = ResultCard("Max. Beschleunigung", "m/s²")
        self.stress_card = ResultCard("Max. Balkenspannung", "MPa")
        self.reaction_card = ResultCard("Max. Reaktionskraft", "kN")
        self.axial_force_card = ResultCard("Max. Axialkraft", "kN")
        self.shear_y_card = ResultCard("Max. Querkraft Y", "kN")
        self.shear_z_card = ResultCard("Max. Querkraft Z", "kN")
        self.moment_y_card = ResultCard("Max. Biegemoment Y", "kN·m")
        self.moment_z_card = ResultCard("Max. Biegemoment Z", "kN·m")
        self.torsion_card = ResultCard("Max. Torsionsmoment", "kN·m")

        result_cards = (
            self.displacement_card,
            self.acceleration_card,
            self.stress_card,
            self.reaction_card,
            self.axial_force_card,
            self.shear_y_card,
            self.shear_z_card,
            self.moment_y_card,
            self.moment_z_card,
            self.torsion_card,
        )
        result_card_keys = (
            "displacement", "acceleration", "stress", "reaction", "axial",
            "shear_y", "shear_z", "moment_y", "moment_z", "torsion",
        )

        self._result_cards_by_key = dict(zip(result_card_keys, result_cards))
        self._selected_result_key = "displacement"

        for card, key in zip(result_cards, result_card_keys):
            card.clicked.connect(
                lambda result_key=key:
                    self._select_result_card(result_key)
            )
            card.doubleClicked.connect(
                lambda result_key=key:
                    self._jump_to_result_card(result_key)
            )

        self.displacement_card.set_selected(True)
        for card in result_cards:
            # Explicit parenting also prevents newly constructed top-level
            # widgets from being mistaken for intentionally hidden cards.
            card.setParent(results_grid_widget)
            card.show()
            card.setMinimumHeight(124)
            card.setMaximumHeight(124)
        results_grid_widget.setObjectName("resultOverviewContent")
        results_grid_widget.setStyleSheet("QWidget#resultOverviewContent { background: #FFFFFF; }")

        self._report_result_grid = result_grid
        self._report_result_columns = 0
        results_scroll.setWidget(results_grid_widget)
        self.result_properties_scroll = results_scroll
        self._layout_report_result_cards(2)
        # Keep the navigator's detail page for legacy list navigation only.
        # The original result cards are owned by the shared right workspace.
        detail_layout.addStretch(1)
        self.result_browser_stack.addWidget(detail_page)

        results_layout.addWidget(self.result_browser_stack, 1)
        self.result_browser_stack.hide()
        self.result_browser_stack.currentChanged.connect(self._sync_result_tree_controls)
        self._result_browser_data = {}
        self._result_browser_train = None
        self._result_browser_current_rst = None
        QTimer.singleShot(0, lambda: self._refresh_result_browser(reset=True))
        layout.addWidget(results_card, 1)

        # Die zusätzliche Exportbox wurde entfernt. Excel- und Animations-
        # export werden ausschließlich über das BERICHT-Ribbon ausgelöst.
        # Unsichtbare Aktionsbuttons bleiben erhalten, damit die bestehenden
        # Signal-/Controller-Verbindungen unverändert weiterarbeiten.
        self.excel_button = QPushButton(workspace)
        self.animation_button = QPushButton(workspace)
        self.excel_button.hide()
        self.animation_button.hide()
        self.excel_button.setToolTip(
            "Aktuell ausgewählten Lastfall als Excel-Arbeitsmappe exportieren. "
            "Falls die Ergebnisse noch nicht geladen sind, werden sie automatisch eingelesen."
        )

        return workspace

    def _build_summary_card(self) -> QWidget:
        card = QFrame()
        card.setObjectName("panelCard")

        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        title = QLabel("Lastfallübersicht")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        self.summary_train = QLabel("HSLM-A1")
        self.summary_speed = QLabel("300.0 km/h")
        self.summary_track = QLabel("Gleis 1")
        self.summary_model = QLabel("—")

        items = [
            ("Zugmodell", self.summary_train),
            ("Geschwindigkeit", self.summary_speed),
            ("Gleis", self.summary_track),
            ("Brückenmodell", self.summary_model),
        ]

        for row, (title_text, value_label) in enumerate(items):
            title_label = QLabel(title_text)
            title_label.setObjectName("summaryTitle")

            value_label.setObjectName("summaryValue")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)

            grid.addWidget(title_label, row * 2, 0)
            grid.addWidget(value_label, row * 2 + 1, 0)

        layout.addLayout(grid)
        self.load_properties_info = QLabel("")
        self.load_properties_info.setWordWrap(True)
        self.load_properties_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.load_properties_info)
        layout.addStretch(1)

        return card

    def _build_status_bar(self) -> QWidget:
        frame = QFrame()
        frame.setObjectName("statusBarFrame")
        frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)

        self._main_status = "Bereit"
        self._main_progress = 0
        self._main_busy = False
        self._status_focus = None
        self._background_snapshots = {}

        self.status_label = QLabel("Bereit")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status_label.setMinimumWidth(0)
        layout.addWidget(self.status_label, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedWidth(160)
        self.progress_bar.setFormat("%p %")
        layout.addWidget(self.progress_bar)
        self.progress_bar.hide()

        self._status_tasks_button = QPushButton("Aufgaben")
        self._status_tasks_button.setObjectName("statusTasksButton")
        self._status_tasks_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        menu = QMenu(self._status_tasks_button)
        self._status_task_actions = {}
        for key, title, action in (
            ("scan", "Kontrollknoten", self._open_node_speed_scan),
            ("studio", "Grafikstudio", self._open_grafikstudio),
        ):
            entry = menu.addAction(title)
            entry.triggered.connect(action)
            self._status_task_actions[key] = entry
        self._status_tasks_button.setMenu(menu)
        layout.addWidget(self._status_tasks_button)
        self._status_tasks_button.hide()

        self._background_status_timer = QTimer(self)
        self._background_status_timer.setInterval(500)
        self._background_status_timer.timeout.connect(self._refresh_background_status)
        self._background_status_timer.start()
        return frame

    def _refresh_background_status(self, *, prefer_main=False):
        """One visible status row; each producer retains its own progress."""
        controller = getattr(self, "controller", None)
        snapshots = {}
        for key, title, attr in (
            ("scan", "Kontrollknoten", "_node_scan_dialog"),
            ("studio", "Grafikstudio", "_grafikstudio_dialog"),
        ):
            dialog = getattr(controller, attr, None)
            entry = self._status_task_actions[key]
            if dialog is None or (getattr(dialog, "_close_pending", False) and dialog.worker is None):
                entry.setVisible(False)
                continue
            running = dialog.worker is not None
            pending = len(getattr(dialog, "pending_jobs", []))
            message = dialog.status.text()
            if pending:
                message += f" · {pending} vorgemerkt"
            source = dialog.progress
            snapshots[key] = (title, message, running, source.minimum(), source.maximum(), source.value())
            entry.setVisible(True)
            entry.setEnabled(not getattr(dialog, "_close_pending", False))
            state = "Läuft" if running else (f"{pending} vorgemerkt" if pending else "Öffnen")
            if running and source.maximum() > source.minimum():
                state += f" · {round(100 * (source.value() - source.minimum()) / (source.maximum() - source.minimum()))} %"
            entry.setText(f"{title} · {state}")
            entry.setToolTip(message)
            if snapshots[key] != self._background_snapshots.get(key) and (running or message != "Bereit"):
                self._status_focus = key

        self._background_snapshots = snapshots
        if prefer_main or self._status_focus not in snapshots:
            self._status_focus = None
        active = [key for key, state in snapshots.items() if state[2]]
        self._status_tasks_button.setVisible(bool(snapshots))
        self._status_tasks_button.setText(f"Aufgaben ({len(active)})" if active else "Aufgaben")
        self._status_tasks_button.setToolTip("\n".join(f"{s[0]}: {s[1]}" for s in snapshots.values()))

        focus = self._status_focus
        if active and focus not in active:
            focus = active[0]
        if self._main_busy or focus is None:
            message = self._main_status
            running = self._main_busy
            minimum, maximum = (0, 0) if self._main_progress is None else (0, 100)
            value = self._main_progress or 0
        else:
            title, detail, running, minimum, maximum, value = snapshots[focus]
            message = f"{title} · {detail}"
        if active and (self._main_busy or len(active) > 1):
            message += f" · {len(active) if self._main_busy else len(active) - 1} weitere Aufgabe(n)"

        # A long export path must never widen the window or wrap into a second row.
        message = " ".join(message.splitlines())
        self.status_label.setToolTip(message)
        self.status_label.setText(self.status_label.fontMetrics().elidedText(
            message, Qt.TextElideMode.ElideRight, max(80, self.status_label.width())))
        self.progress_bar.setRange(minimum, maximum)
        if maximum > minimum:
            self.progress_bar.setValue(value)
        self.progress_bar.setVisible(running)


    @staticmethod
    def _section_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("sectionLabel")
        return label

    def _connect_signals(self) -> None:
        self.analysis_start_button.clicked.connect(
            self._on_analysis_start_clicked
        )
        self.analysis_apply_button.clicked.connect(
            self._on_analysis_apply_clicked
        )
        self.run_button.clicked.connect(self._on_run_clicked)
        self.auto_scan_button.clicked.connect(
            self._on_auto_scan_clicked
        )
        self.batch_scan_button.clicked.connect(
            self._on_batch_scan_clicked
        )
        self.excel_button.clicked.connect(self._on_excel_clicked)
        self.animation_button.clicked.connect(
            self._on_animation_clicked
        )

        self.train_selection_edit.editingFinished.connect(
            lambda: self._apply_train_expression(show_error=True)
        )
        self.speed_expression_edit.textChanged.connect(
            lambda _text: self._apply_speed_expression(
                show_error=False,
                normalize=False,
            )
        )
        self.speed_expression_edit.editingFinished.connect(
            lambda: self._apply_speed_expression(
                show_error=True,
                normalize=True,
            )
        )
        self.analysis_scope_combo.currentIndexChanged.connect(
            lambda _index: self._update_analysis_scope_controls()
        )

        self.train_combo.currentTextChanged.connect(
            self._update_summary
        )
        self.train_combo.currentTextChanged.connect(
            self._update_hslm_b_inputs
        )
        # Qt übergibt bei currentTextChanged/valueChanged automatisch den
        # neuen Wert an den Slot. _update_model_overlay_info() erwartet hier
        # jedoch keine Signal-Nutzdaten, sondern liest alle aktuellen GUI-Werte
        # selbst aus. Deshalb Signalargumente ausdrücklich verwerfen.
        self.train_combo.currentTextChanged.connect(
            lambda _text: self._update_model_overlay_info()
        )
        self.hslm_b_axles_spin.valueChanged.connect(
            lambda _value: self._update_model_overlay_info()
        )
        self.hslm_b_spacing_spin.valueChanged.connect(
            lambda _value: self._update_model_overlay_info()
        )
        self.hslm_b_load_spin.valueChanged.connect(
            lambda _value: self._update_model_overlay_info()
        )
        self.speed_spin.valueChanged.connect(self._update_summary)
        self.speed_spin.valueChanged.connect(
            lambda _value: self._update_model_overlay_info()
        )
        self.track_combo.currentTextChanged.connect(
            self._update_summary
        )
        self.track_combo.currentTextChanged.connect(
            lambda _text: self._update_model_overlay_info()
        )
        self.bridge_model_edit.textChanged.connect(
            self._update_summary
        )
        self.bridge_model_edit.textChanged.connect(
            self._update_ribbon_project_label
        )
        self.bridge_model_edit.textChanged.connect(
            self._inspect_current_model
        )
        self.bridge_model_edit.editingFinished.connect(
            self._save_last_bridge_model
        )
        self.bridge_model_edit.editingFinished.connect(self._persist_analysis_queue)
        self.output_dir_edit.editingFinished.connect(self._persist_analysis_queue)

        # Eine Parameteränderung macht eine vorhandene Lastanimation ungültig.
        self.train_combo.currentTextChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.speed_spin.valueChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.track_combo.currentIndexChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.calculation_mode_combo.currentIndexChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.hslm_b_axles_spin.valueChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.hslm_b_spacing_spin.valueChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.hslm_b_load_spin.valueChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.bridge_model_edit.textChanged.connect(
            lambda _value: self._invalidate_load_visualization()
        )
        self.track_combo.currentIndexChanged.connect(
            lambda _value: self._update_effective_dt_display()
        )
        self.bridge_model_edit.textChanged.connect(
            lambda _value: self._update_effective_dt_display()
        )
        self.output_dir_edit.textChanged.connect(
            lambda _value: self._update_effective_dt_display()
        )
        self.output_dir_edit.textChanged.connect(lambda _: self._refresh_result_browser(reset=True))

        self.speed_scan_mode_combo.currentIndexChanged.connect(
            lambda _index: self._update_speed_scan_controls()
        )
        self.profile_editor_combo.currentIndexChanged.connect(
            self._on_profile_editor_changed
        )
        self.search_step_add_button.clicked.connect(self._add_search_step)
        self.search_step_remove_button.clicked.connect(self._remove_search_step)
        self.search_step_speed_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )
        self.search_window_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )
        self.time_step_mode_combo.currentIndexChanged.connect(
            lambda _index: self._on_profile_control_changed()
        )
        for spin in (
            self.speed_start_spin,
            self.speed_end_spin,
            self.speed_step_spin,
            self.speed_coarse_step_spin,
            self.speed_standard_step_spin,
            self.speed_fine_step_spin,
        ):
            spin.valueChanged.connect(
                lambda _value: self._update_analysis_workload()
            )
        for spin in (
            self.max_dt_spin,
            self.manual_dt_spin,
            self.spatial_substeps_spin,
        ):
            spin.valueChanged.connect(
                lambda _value: self._on_profile_control_changed()
            )

        # Δt-Konvergenz ohne separaten Modus-Schalter:
        # - Punkte geändert  -> Differenz folgt
        # - Differenz geändert -> Punkte folgen
        # - Bereich geändert -> die zuletzt aktiv geänderte Größe bleibt führend
        self.dt_convergence_from_spin.valueChanged.connect(
            lambda _value: self._on_dt_convergence_range_changed()
        )
        self.dt_convergence_to_spin.valueChanged.connect(
            lambda _value: self._on_dt_convergence_range_changed()
        )
        self.dt_convergence_step_spin.valueChanged.connect(
            lambda _value: self._on_dt_convergence_step_changed()
        )
        self.dt_convergence_count_edit.valueChanged.connect(
            lambda _value: self._on_dt_convergence_count_changed()
        )
        self.dt_convergence_keep_metric_combo.currentIndexChanged.connect(
            lambda _index: self._on_profile_control_changed()
        )
        self.dt_convergence_uz_control_node_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )
        self.dt_convergence_uz_tolerance_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )
        self.dt_convergence_control_node_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )
        self.dt_convergence_tolerance_spin.valueChanged.connect(
            lambda _value: self._on_profile_control_changed()
        )

        self._update_analysis_scope_controls()

    def _create_mesh_variant(self) -> None:
        from models.mesh_variant import describe_mesh_source
        from models.mapdl_runner import bridge_tool_mapdl_is_running, clear_bridge_tool_analysis_stop
        from mesh_variant_dialog import MeshVariantProgress, MeshVariantSelection
        if not self._analysis_edit_allowed() or self._analysis_queue_workers_busy() or bridge_tool_mapdl_is_running():
            self.set_status("Bitte laufende oder pausierte Analyse zuerst beenden.", None)
            return
        controller = getattr(self, "controller", None)
        if controller is not None and controller._grafikstudio_busy():
            return
        model = Path(self.bridge_model_edit.text().strip())
        try:
            mesh_source = describe_mesh_source(model)
            if mesh_source.divisions >= 64:
                raise ValueError("Maximale Zielteilung: 64 Elemente je Linie.")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "FE-Netz", str(error))
            return
        selection = MeshVariantSelection(self, original_beams=mesh_source.beams, original_nodes=mesh_source.nodes, current_divisions=mesh_source.divisions)
        if selection.exec() != QDialog.Accepted:
            selection.deleteLater()
            return
        divisions = selection.divisions()
        selection.deleteLater()
        parent_dir = QFileDialog.getExistingDirectory(self, "Ordner für neues Netzprojekt auswählen", str(model.resolve().parent))
        if not parent_dir:
            return
        clear_bridge_tool_analysis_stop()
        dialog = MeshVariantProgress(model, divisions, parent_dir, self)
        dialog.exec()
        dialog.worker.wait()
        result, error = dialog.worker.result, dialog.worker.error
        dialog.deleteLater()
        if error or result is None:
            QMessageBox.warning(self, "FE-Netz nicht freigegeben", error or "Keine Prüfergebnisse vorhanden.")
            self.append_log(f"Netzprüfung fehlgeschlagen: {error}")
            return
        target, original, refined = result
        self.append_log(f"Netzvariante: {original.beams} → {refined.beams} Balkenelemente, {original.nodes} → {refined.nodes} Knoten; MASS21-Anbindungen geprüft. {target}")
        answer = QMessageBox.question(self, "Netzvariante erstellt",
            f"Original: {original.beams} Balkenelemente / {original.nodes} Knoten\n"
            f"Variante: {refined.beams} Balkenelemente / {refined.nodes} Knoten\n"
            f"{len(original.masses)} MASS21-Anbindungen und Attribute stimmen überein.\n"
            + (f"{len(original.supports)} Lagerbedingungen positionsgleich geprüft.\n" if hasattr(original, "supports") else "")
            + f"\n{target}\n\n"
            "Variante jetzt öffnen? Die alte Auftragsliste wird gesichert und eine neue angelegt. "
            "Kontrollknoten und Rayleigh-Dämpfung müssen neu gewählt werden.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self._switch_mesh_project(target, target.parent)

    def _switch_mesh_project(self, model: Path, output: Path) -> bool:
        """Never reuse a node-dependent analysis queue across different meshes."""
        import uuid
        from models.mesh_variant import validate_variant_context
        model, output = model.resolve(), output.resolve()
        try:
            validate_variant_context(model, output)
            if not self._queue_persistence_ready:
                raise ValueError("Auftragsliste kann nicht sicher gesichert werden. Bitte zuerst die gespeicherte Auftragsliste prüfen.")
            backup = self._queue_storage_path.with_name(f"analysis_queue_before_mesh_{uuid.uuid4().hex[:12]}.json")
            save_queue(backup, self._analysis_tasks, self._ordered_analysis_task_ids(), self._queue_states,
                self._analysis_task_serial, self._active_analysis_task_id,
                model=self.bridge_model_edit.text().strip(), output=self.output_dir_edit.text().strip())
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self, "FE-Netz", str(error))
            return False
        self._analysis_dialog_open = True
        try:
            self._analysis_tasks = {}
            self._analysis_task_order = []
            self._queue_states = {}
            self._active_analysis_task_id = None
            self._analysis_task_serial = 0
            self._analysis_tasks_initialized = True
            self._analysis_tree_signature = None
            self._damping_calibration = None
            self._damping_model_hash = ""
            self.damping_button.setText("Ohne Rayleigh-Dämpfung · Einstellen …")
            for profile in [self._case_settings, *self._search_steps]:
                profile["dt_convergence_uz_control_node_id"] = 0
                profile["dt_convergence_control_node_id"] = 0
            self.dt_convergence_uz_control_node_spin.setValue(0)
            self.dt_convergence_control_node_spin.setValue(0)
            self.report_control_node_spin.setValue(0)
            self._modal_model_hash = ""
            self._modal_rows = []
            self._modal_characteristics_by_mode = {}
            self.modal_table.setRowCount(0)
            self.output_dir_edit.setText(str(output))
            self.bridge_model_edit.setText(str(model))
            self._analysis_live_baseline = self._analysis_snapshot()
            self.settings.setValue("paths/last_bridge_model", str(model))
            self.settings.setValue("paths/last_output_directory", str(output))
            self.settings.sync()
        finally:
            self._analysis_dialog_open = False
        self.damping_changed.emit()
        self._persist_analysis_queue()
        self._refresh_analysis_plan()
        self._refresh_result_browser(reset=True)
        self._update_effective_dt_display()
        self.append_log(f"Alte Auftragsliste gesichert: {backup}")
        self.set_status("Neues Netzprojekt geöffnet. Dämpfung und Kontrollorte neu festlegen.", None)
        return True

    def _browse_bridge_model(self) -> None:
        if self._solver_ui_locked():
            self.set_status("Bitte laufende Auftragsliste zuerst beenden.", None)
            return
        current_model = self.bridge_model_edit.text().strip()

        if current_model:
            start_path = str(Path(current_model).parent)
        else:
            saved_model = str(
                self.settings.value(
                    "paths/last_bridge_model",
                    "",
                )
            ).strip()

            start_path = (
                str(Path(saved_model).parent)
                if saved_model
                else ""
            )

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "APDL-Brückenmodell auswählen",
            start_path,
            "APDL-Dateien (*.apdl *.mac *.txt);;Alle Dateien (*.*)",
        )

        if file_path:
            from models.mesh_variant import MANIFEST, VARIANT
            target = Path(file_path).resolve()
            current = Path(current_model).resolve() if current_model else None
            target_is_variant = target.name == VARIANT or (target.parent / MANIFEST).is_file()
            current_is_variant = current is not None and (current.name == VARIANT or (current.parent / MANIFEST).is_file())
            if target_is_variant or current_is_variant:
                if current == target:
                    return
                if not self._analysis_edit_allowed() or self._analysis_queue_workers_busy():
                    self.set_status("Bitte laufende Analyse zuerst beenden.", None)
                    return
                if self._show_dark_question("Netzprojekt wechseln",
                        "Die bisherigen Aufträge werden gesichert. Sie werden nicht auf das andere Netz übertragen.\n\nNetzprojekt jetzt wechseln?",
                        confirm_label="Wechseln", cancel_label="Abbrechen", icon=QMessageBox.Question) != QMessageBox.Yes:
                    return
                if self._switch_mesh_project(target, target.parent):
                    self._ensure_track_confirmation()
                return
            normalized_path = str(Path(file_path))
            if current is not None and current != target and self._analysis_tasks:
                if self._show_dark_question("Modell wechseln",
                        "Die Aufträge des bisherigen Modells werden gesichert.\n"
                        "Das neue Modell erhält eine eigene Auftragsliste und einen eigenen Ausgabeordner.\n\n"
                        "Modell jetzt wechseln?",
                        confirm_label="Wechseln", cancel_label="Abbrechen", icon=QMessageBox.Question) != QMessageBox.Yes:
                    return
                new_output = target.parent / (target.stem + "_BridgeTool")
                new_output.mkdir(parents=True, exist_ok=True)
                if self._switch_mesh_project(target,new_output):
                    self._ensure_track_confirmation()
                return
            self.bridge_model_edit.setText(normalized_path)
            self.settings.setValue(
                "paths/last_bridge_model",
                normalized_path,
            )

            if current is not None and current != target:
                new_output = target.parent / (target.stem + "_BridgeTool")
                new_output.mkdir(parents=True, exist_ok=True)
                self.output_dir_edit.setText(str(new_output))
            elif not self.output_dir_edit.text().strip():
                self.output_dir_edit.setText(str(target.parent))
            self.settings.sync()
            self._persist_analysis_queue()
            self._ensure_track_confirmation()

    def _refresh_track_choices(self):
        from models.track_detection import track_items, selection
        combo = self.track_combo
        previous = combo.currentData()
        blocked = combo.blockSignals(True)
        combo.clear()
        path = self.bridge_model_edit.text().strip()
        try:
            if not path:
                raise ValueError("Kein Modell ausgewählt.")
            for label, key, tooltip in track_items(path):
                combo.addItem(label, key)
                combo.setItemData(combo.count()-1, tooltip, Qt.ToolTipRole)
            _, confirmed = selection(path)
            combo.setToolTip("Gleise bestätigt" if confirmed else "Vorschlag – bitte Gleise prüfen und bestätigen.")
            self.track_check_button.setText("Prüfen …" if confirmed else "Bestätigen …")
        except (OSError, ValueError) as error:
            combo.setToolTip(str(error))
            self.track_check_button.setText("Prüfen …")
        combo.setCurrentIndex(combo.findData(previous) if combo.findData(previous)>=0 else (0 if combo.count() else -1))
        combo.blockSignals(blocked)

    def _show_track_detection(self, *_):
        if self._solver_ui_locked():
            self.set_status("Bitte laufende Analyse zuerst beenden.", None)
            return False
        path = self.bridge_model_edit.text().strip()
        if not path or not Path(path).is_file():
            self._show_compact_message(QMessageBox.Warning, "Gleiserkennung", "Bitte zuerst ein gültiges APDL-Modell auswählen.")
            return False
        try:
            from track_detection_dialog import TrackDetectionDialog
            dialog = TrackDetectionDialog(self,path)
            self._apply_analysis_dialog_theme(dialog)
            QTimer.singleShot(0,lambda:self._apply_dark_title_bar(dialog))
            if dialog.exec() != QDialog.Accepted:
                return False
            self._refresh_track_choices()
            self._update_effective_dt_display()
            self._update_summary()
            self._invalidate_load_visualization()
            self.append_log(f"Gleiserkennung: {len(dialog.result_tracks)} Gleis(e) bestätigt.")
            for i,pair in enumerate(dialog.result_tracks,1):
                self.append_log(f"Gleis {i}: {pair.label}")
            return True
        except (OSError, ValueError) as error:
            self._show_compact_message(QMessageBox.Warning, "Gleiserkennung", str(error))
            return False

    def _ensure_track_confirmation(self):
        from models.track_detection import selection
        path = self.bridge_model_edit.text().strip()
        try:
            _, confirmed = selection(path)
            if confirmed:
                return True
        except (OSError,ValueError) as error:
            self._show_compact_message(QMessageBox.Warning,"Gleiserkennung",str(error))
            return False
        return self._show_track_detection()

    def _inspect_current_model(self) -> None:
        if self._solver_ui_locked():
            self.set_status("Bitte laufende Auftragsliste zuerst beenden.", None)
            return
        self._mesh_preview_timer.stop()
        model_path = self.bridge_model_edit.text().strip()
        self._refresh_track_choices()
        self.model_page_path.setText(model_path)
        if not model_path or not Path(model_path).is_file():
            self._set_model_previews_inspection(None)
            if hasattr(self, "load_catalog_preview"):
                self._stop_catalog_animation()
                self.load_catalog_preview.clear_load_state()
                self.load_catalog_preview.set_inspection(None)
                self._catalog_case = None
                self._catalog_lm71_positions = ()
                self.catalog_slider.setEnabled(False)
                self.catalog_play.setEnabled(False)
            self._populate_model_tree(None)
            self.model_warning_label.setText("Noch kein gültiges Modell eingelesen.")
            self.model_navigator_tree.setToolTip(self.model_warning_label.text())
            return
        try:
            info = inspect_apdl_model(model_path)
        except (OSError, ValueError) as error:
            self._populate_model_tree(None)
            self._set_model_previews_inspection(None)
            self.model_warning_label.setText(f"Modell konnte nicht gelesen werden: {error}")
            self.model_navigator_tree.setToolTip(self.model_warning_label.text())
            return

        bounds = info.bounds
        size_text = "—"
        if bounds:
            size_text = (
                f"{bounds[1] - bounds[0]:.3f} × "
                f"{bounds[3] - bounds[2]:.3f} × "
                f"{bounds[5] - bounds[4]:.3f} m"
            )
        node_text = (
            str(info.estimated_mesh_nodes)
            if info.explicit_nodes
            else (
                f"ca. {info.estimated_mesh_nodes} (aus Keypoints)"
                if info.estimated_mesh_nodes is not None else "erst nach MAPDL-Netzprüfung"
            )
        )
        element_text = (
            str(info.estimated_beam_elements)
            if info.explicit_structural_elements
            else (
                f"ca. {info.estimated_beam_elements} (aus Linien × Teilung)"
                if info.estimated_beam_elements is not None
                else "erst nach MAPDL-Netzprüfung"
            )
        )
        rows = [
            ("Datei", info.path.name),
            ("Abmessungen X × Y × Z", size_text),
            ("Keypoints", str(len(info.keypoints))),
            ("Knoten", node_text),
            ("Linien", str(len(info.lines))),
            ("Balkenelemente", element_text),
            ("Elementtypen", ", ".join(
                f"ET {key}: {value}" for key, value in sorted(info.element_types.items())
            ) or "—"),
            ("Strukturelemente", ", ".join(info.structural_element_types) or "—"),
            ("MASS21-Elemente", str(info.mass_elements)),
            ("Materialnummern", ", ".join(map(str, sorted(info.materials))) or "—"),
            ("Querschnitte", ", ".join(map(str, sorted(info.sections))) or "—"),
            ("Randbedingungsbefehle", str(info.constraints)),
            ("Netzteilung je Linie", str(info.mesh_divisions or "variabel/unbekannt")),
            ("Quellmodell enthält Lösung", "Ja" if info.has_solution else "Nein"),
        ]
        self._populate_model_tree(info, rows)
        self._set_model_previews_inspection(info)
        if hasattr(self, "load_catalog_preview") and self.preview_stack.currentWidget() is self.load_catalog_page:
            self._show_catalog_load(getattr(self, "_catalog_load_key", "A1"))
        self.model_warning_label.setText(
            "  ·  ".join(info.warnings) if info.warnings else "Modellprüfung ohne Hinweis abgeschlossen."
        )
        self.model_navigator_tree.setToolTip(self.model_warning_label.text() + "\nKategorie anklicken; Modellname per Doppelklick ändern.")
        self.set_mesh_preview_status("APDL-Vorschau · echte Knoten werden eingelesen")
        self._mesh_preview_timer.start()

    def _on_modal_run_clicked(self) -> None:
        parameters = self.collect_parameters(ignore_damping=True)
        if parameters is None:
            return
        parameters["modal_modes"] = int(self.modal_modes_spin.value())
        if hasattr(self, "modal_preview"):
            self.modal_preview.clear_preview("Modalanalyse wird vorbereitet …")
        self.modal_status_label.setText("Modalanalyse wird vorbereitet …")
        self.modal_run_button.setText("Modalanalyse wird vorbereitet …")
        self.modal_run_button.setEnabled(False)
        QApplication.processEvents()
        self.modal_run_requested.emit(parameters)

    def show_modal_results(
        self,
        rows: list[tuple[int, float]],
        csv_file: str,
        result_directory: str = "",
        characteristics: dict[int, ModeCharacteristic] | None = None,
        model_hash: str = "",
    ) -> None:
        self._modal_model_hash = model_hash
        self._modal_rows = list(rows)
        self._modal_result_directory = str(result_directory)
        self._modal_list_syncing = True
        self.modal_table.setRowCount(len(rows))
        characteristics = characteristics or {}
        self._modal_characteristics_by_mode = dict(characteristics)

        for row, (mode, frequency) in enumerate(rows):
            characteristic = characteristics.get(mode)

            is_vertical = bool(
                characteristic and characteristic.recommended_vertical
            )
            selected = is_vertical or not characteristics

            # Mode und Auswahlstatus in einer Spalte:
            # ausgewählte Moden erscheinen z. B. als "5 ✓".
            mode_item = QTableWidgetItem(
                f"{mode} ✓" if selected else str(mode)
            )
            mode_item.setData(Qt.UserRole, int(mode))
            mode_item.setData(Qt.UserRole + 1, bool(selected))
            mode_item.setTextAlignment(Qt.AlignCenter)
            self.modal_table.setItem(row, 0, mode_item)

            self.modal_table.setItem(
                row, 1, QTableWidgetItem(f"{frequency:.6f}")
            )

            classification = (
                characteristic.classification
                if characteristic else
                "Unbekannt"
            )
            classification_item = QTableWidgetItem(classification)
            self.modal_table.setItem(row, 2, classification_item)

            # Spalte 4 wird zentral über den M_eff-X/Y/Z-Selector aktualisiert.
            mass_item = QTableWidgetItem("—")
            mass_item.setTextAlignment(Qt.AlignCenter)
            self.modal_table.setItem(row, 3, mass_item)

            # Spalte 5 wird zentral über den UX/UY/UZ-Selector aktualisiert.
            displacement_item = QTableWidgetItem("—")
            displacement_item.setTextAlignment(Qt.AlignCenter)
            self.modal_table.setItem(row, 4, displacement_item)

        self.modal_table.horizontalHeader().setStretchLastSection(False)
        self.modal_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.modal_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._update_modal_mass_column()
        self._update_modal_displacement_column()

        mass_header = self.modal_table.horizontalHeaderItem(3)
        if mass_header is not None:
            mass_header.setToolTip(
                "Klicken, um X, Y oder Z aus einer Auswahlliste zu wählen."
            )

        displacement_header = self.modal_table.horizontalHeaderItem(4)
        if displacement_header is not None:
            displacement_header.setToolTip(
                "Klicken, um UX, UY oder UZ aus einer Auswahlliste zu wählen."
            )

        self.modal_status_label.setText(
            f"{len(rows)} Eigenfrequenzen geladen · {csv_file}"
        )
        if rows:
            self.mode_shape_spin.setMaximum(
                max(mode for mode, _frequency in rows)
            )
        self._update_resonance_candidates()
        self._modal_list_syncing = False
        self._refresh_modal_frequency_list()
        QTimer.singleShot(0, self._show_modal_preview_selection)

    def _update_modal_mass_column(self) -> None:
        """Aktualisiert die Effektivmassen-Spalte für X, Y oder Z."""
        if not hasattr(self, "modal_table"):
            return

        component = self._modal_mass_component

        self.modal_table.setHorizontalHeaderItem(
            3,
            QTableWidgetItem(f"M_eff {component} [%]"),
        )

        for row in range(self.modal_table.rowCount()):
            mode_item = self.modal_table.item(row, 0)
            value_item = self.modal_table.item(row, 3)
            if mode_item is None or value_item is None:
                continue

            mode = mode_item.data(Qt.UserRole)
            characteristic = (
                self._modal_characteristics_by_mode.get(int(mode))
                if mode is not None
                else None
            )

            if characteristic is None:
                value_item.setText("—")
                continue

            ratio = {
                "X": float(characteristic.mass_ratio_x),
                "Y": float(characteristic.mass_ratio_y),
                "Z": float(characteristic.mass_ratio_z),
            }[component]

            value_item.setText(f"{100.0 * ratio:.2f}")

    def _update_modal_displacement_column(self) -> None:
        """Aktualisiert die Verformungsspalte für UX, UY oder UZ."""
        if not hasattr(self, "modal_table"):
            return

        component = self._modal_displacement_component

        self.modal_table.setHorizontalHeaderItem(
            4,
            QTableWidgetItem(f"max |U{component}|"),
        )

        for row in range(self.modal_table.rowCount()):
            mode_item = self.modal_table.item(row, 0)
            value_item = self.modal_table.item(row, 4)
            if mode_item is None or value_item is None:
                continue

            mode = mode_item.data(Qt.UserRole)
            characteristic = (
                self._modal_characteristics_by_mode.get(int(mode))
                if mode is not None
                else None
            )

            if characteristic is None:
                value_item.setText("—")
                continue

            value = {
                "X": float(characteristic.ux),
                "Y": float(characteristic.uy),
                "Z": float(characteristic.uz),
            }[component]

            value_item.setText(f"{abs(value):.4e}")

    def _on_modal_header_clicked(self, section: int) -> None:
        """Öffnet für die beiden umschaltbaren Spalten ein Auswahlmenü."""
        if section not in (3, 4):
            return

        menu = QMenu(self.modal_table)

        if section == 3:
            options = (
                ("M_eff X [%]", "X"),
                ("M_eff Y [%]", "Y"),
                ("M_eff Z [%]", "Z"),
            )
            current = self._modal_mass_component
        else:
            options = (
                ("max |UX|", "X"),
                ("max |UY|", "Y"),
                ("max |UZ|", "Z"),
            )
            current = self._modal_displacement_component

        for label, component in options:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(component == current)
            action.setData(component)

        header = self.modal_table.horizontalHeader()
        section_x = header.sectionViewportPosition(section)
        section_width = header.sectionSize(section)
        popup_pos = header.mapToGlobal(
            QPoint(section_x, header.height())
        )

        selected_action = menu.exec(popup_pos)
        if selected_action is None:
            return

        component = selected_action.data()
        if component not in ("X", "Y", "Z"):
            return

        if section == 3:
            self._modal_mass_component = component
            self._update_modal_mass_column()
        else:
            self._modal_displacement_component = component
            self._update_modal_displacement_column()

    def _set_modal_mode_selected(
        self,
        row: int,
        selected: bool,
    ) -> None:
        item = self.modal_table.item(row, 0)
        if item is None:
            return

        mode = item.data(Qt.UserRole)
        if mode is None:
            try:
                mode = int(item.text().replace("✓", "").strip())
            except ValueError:
                return

        item.setData(Qt.UserRole + 1, bool(selected))
        item.setText(
            f"{int(mode)} ✓" if selected else str(int(mode))
        )

    def _toggle_modal_mode_selection(
        self,
        item: QTableWidgetItem,
    ) -> None:
        if item.column() != 0:
            return

        selected = bool(item.data(Qt.UserRole + 1))
        self._set_modal_mode_selected(
            item.row(),
            not selected,
        )
        self._update_resonance_candidates()

    def _open_selected_mode_shape(self) -> None:
        if getattr(self, "_queue_active", False):
            self.set_status("Bitte laufende Auftragsliste zuerst beenden.", None)
            return
        if not self._modal_result_directory:
            self._show_compact_message(QMessageBox.Information, "Eigenform", "Zuerst eine Modalanalyse ausführen.")
            return
        # Use the actual selected table item, not the hidden spin box or row index.
        table = self.modal_table if self.modal_modes_dialog.isVisible() else self.modal_frequency_list
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        mode = item.data(Qt.UserRole) if item is not None else None
        if mode is None:
            self._show_compact_message(QMessageBox.Information, "Eigenform", "Bitte eine Eigenform auswählen.")
            return
        self.mode_shape_requested.emit(int(mode), self._modal_result_directory)

    def _update_resonance_candidates(self) -> None:
        selected_modes: set[int] = set()
        for row in range(self.modal_table.rowCount()):
            mode_item = self.modal_table.item(row, 0)
            if (
                mode_item is not None
                and bool(mode_item.data(Qt.UserRole + 1))
            ):
                mode = mode_item.data(Qt.UserRole)
                if mode is not None:
                    selected_modes.add(int(mode))
        filtered_rows = [
            item for item in self._modal_rows if item[0] in selected_modes
        ]
        candidates = calculate_hslm_resonance_candidates(
            filtered_rows,
            self.resonance_min_speed.value(),
            self.resonance_max_speed.value(),
            self.resonance_harmonic_spin.value(),
        )
        self.resonance_table.setSortingEnabled(False)
        self.resonance_table.setRowCount(len(candidates))
        for row, (train, mode, harmonic, frequency, speed) in enumerate(candidates):
            values = (
                train, str(mode), str(harmonic),
                f"{frequency:.6f}", f"{speed:.2f}",
            )
            for column, value in enumerate(values):
                self.resonance_table.setItem(
                    row, column, QTableWidgetItem(value)
                )
        self.resonance_table.setSortingEnabled(True)
        self.resonance_status_label.setText(
            f"{len(selected_modes)} von {len(self._modal_rows)} Moden verwendet · "
            f"{len(candidates)} Kandidaten"
        )

    def _restore_last_paths(self) -> None:
        """Stellt das zuletzt verwendete Modell und den Ausgabeordner wieder her."""
        saved_output_dir = str(
            self.settings.value(
                "paths/last_output_directory",
                "",
            )
        ).strip()

        if saved_output_dir and Path(saved_output_dir).is_dir():
            self.output_dir_edit.setText(saved_output_dir)

        saved_model = str(
            self.settings.value(
                "paths/last_bridge_model",
                "",
            )
        ).strip()

        if saved_model and Path(saved_model).is_file():
            self.bridge_model_edit.setText(saved_model)

            if not self.output_dir_edit.text().strip():
                self.output_dir_edit.setText(
                    str(Path(saved_model).parent)
                )

    def _save_last_bridge_model(self) -> None:
        """Speichert den aktuell eingetragenen APDL-Pfad."""
        model_path = self.bridge_model_edit.text().strip()

        if model_path:
            self.settings.setValue(
                "paths/last_bridge_model",
                model_path,
            )
        else:
            self.settings.remove(
                "paths/last_bridge_model"
            )

    def set_shutdown_handler(self, handler: Callable[[], bool] | None) -> None:
        """Registriert die Controller-Abschaltlogik für einen sicheren Programmexit."""
        self._shutdown_handler = handler

    def confirm_shutdown(self, *, mapdl_active: bool) -> bool:
        """Fragt das Beenden mit einheitlich schwarzer Titelleiste ab."""
        title = "BridgeTool beenden"
        if mapdl_active:
            text = (
                "Eine BridgeTool-MAPDL-Berechnung läuft noch.\n\n"
                "Beim Beenden wird dieser MAPDL-Prozess beendet.\n"
                "Die ANSYS-Lizenz wird danach freigegeben.\n\n"
                "BridgeTool jetzt beenden?"
            )
        else:
            text = (
                "Ein BridgeTool-Vorgang läuft noch.\n\n"
                "Beim Beenden wird der laufende Vorgang abgebrochen.\n"
                "Bereits abgeschlossene Ergebnisse bleiben erhalten.\n\n"
                "BridgeTool jetzt beenden?"
            )

        answer = self._show_dark_question(title, text)
        return answer == QMessageBox.Yes

    def closeEvent(self, event) -> None:  # noqa: N802
        # A modal close confirmation must not launch another queued task.
        self._queue_closing = True
        self._mesh_preview_timer.stop()
        if self._shutdown_handler is not None:
            try:
                if not bool(self._shutdown_handler()):
                    self._queue_closing = False
                    event.ignore()
                    return
            except Exception as exc:
                answer = self._show_dark_question(
                    "BridgeTool beenden",
                    (
                        "Die automatische MAPDL-Abschaltung konnte nicht vollständig "
                        f"ausgeführt werden:\n{exc}\n\nBridgeTool trotzdem beenden?"
                    ),
                )
                if answer != QMessageBox.Yes:
                    self._queue_closing = False
                    event.ignore()
                    return

        process = getattr(self, "_live_rst_process", None)
        if process is not None:
            self._live_rst_process = None
            process.kill(); process.waitForFinished(2000)
        self._queue_timer.stop()
        self._queue_stop = True
        self._persist_analysis_queue()
        self._stop_catalog_animation()
        if hasattr(self, "modal_preview"):
            self.modal_preview.shutdown()
        self._save_last_bridge_model()
        output_directory = self.output_dir_edit.text().strip()
        if output_directory and Path(output_directory).is_dir():
            self.settings.setValue(
                "paths/last_output_directory",
                output_directory,
            )
        else:
            self.settings.remove(
                "paths/last_output_directory"
            )
        self.settings.setValue(
            "cleanup/enabled",
            self.auto_cleanup_checkbox.isChecked(),
        )
        self.settings.setValue(
            "cleanup/keep_db",
            self.keep_db_checkbox.isChecked(),
        )
        self.settings.setValue(
            "cleanup/keep_out",
            self.keep_out_checkbox.isChecked(),
        )
        if hasattr(self, "main_splitter"):
            self.settings.setValue(
                "layout/main_splitter_state_workflow4_two_columns_v1",
                self.main_splitter.saveState(),
            )
        if hasattr(self, "sidebar_splitter"):
            self.settings.setValue(
                "layout/protocol_splitter_state_workflow5_left",
                self.sidebar_splitter.saveState(),
            )
        self.settings.sync()
        super().closeEvent(event)

    def _browse_output_directory(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self,
            "Ausgabeordner auswählen",
            self.output_dir_edit.text().strip() or "",
        )

        if directory:
            self.output_dir_edit.setText(directory)
            self.settings.setValue(
                "paths/last_output_directory",
                directory,
            )
            self.settings.sync()
            self._persist_analysis_queue()

    def _on_analysis_run_command(self) -> None:
        """Startet alle konfigurierten Aufträge in Baumreihenfolge."""
        if self._queue_active:
            self._request_analysis_queue_stop()
            return
        if self._analysis_running:
            if self._analysis_stop_pending:
                return
            self._analysis_stop_pending = True
            if hasattr(self, "analysis_run_button"):
                self.analysis_run_button.setText("Stoppt …")
                self.analysis_run_button.setIcon(self._ribbon_command_icon("Stoppen"))
                self.analysis_run_button.setEnabled(False)
            if hasattr(self, "analysis_plan_start_button"):
                self.analysis_plan_start_button.setText("Stoppen …")
                self.analysis_plan_start_button.setEnabled(False)
            self.analysis_stop_requested.emit()
            return
        if not self._analysis_paused and getattr(self, "_analysis_tasks_initialized", False) and self._active_analysis_task_id is None and not self._analysis_tasks:
            self.set_status("Kein Auftrag ausgewählt. Bitte zuerst einen Auftrag hinzufügen.", None)
            return
        if self._analysis_paused:
            self.analysis_start_button.click()
        else:
            self._start_analysis_queue()

    def set_analysis_running(
        self,
        running: bool,
        *,
        paused: bool = False,
        stop_pending: bool = False,
    ) -> None:
        self._analysis_running = bool(running)
        self._analysis_paused = bool(paused)
        self._analysis_stop_pending = bool(stop_pending)
        if hasattr(self, "analysis_plan_start_button"):
            self.analysis_plan_start_button.setText("Stoppen …" if stop_pending else "Auftragsliste stoppen" if self._queue_active else "Analyse sicher stoppen" if running else "Analyse fortsetzen" if paused else "Offene Aufträge starten")
            self.analysis_plan_start_button.setEnabled(not stop_pending)
        button = getattr(self, "analysis_run_button", None)
        if button is None:
            return
        stopping = self._analysis_stop_pending or (self._queue_active and self._queue_stop)
        if self._queue_active or self._analysis_running:
            button.setText("Stoppt …" if stopping else "Stoppen")
            button.setIcon(self._ribbon_command_icon("Stoppen"))
            button.setEnabled(not stopping)
            button.setToolTip("Sicheren Stopp anfordern; keine weiteren Aufträge starten. Laufende Ergebnisauswertung wird abgeschlossen.")
        elif self._analysis_paused:
            button.setText("Fortsetzen")
            button.setIcon(self._ribbon_command_icon("Fortsetzen"))
            button.setEnabled(True)
            button.setToolTip("Pausierte Analyse fortsetzen")
        else:
            button.setText("Analyse starten")
            button.setIcon(self._ribbon_command_icon("Analyse starten"))
            button.setEnabled(True)
            button.setToolTip("Offene Aufträge in der Reihenfolge der Auftragsliste starten")
        if hasattr(self, "analysis_plan_start_button") and stopping:
            self.analysis_plan_start_button.setText("Stoppen …")
            self.analysis_plan_start_button.setEnabled(False)
        if hasattr(self, "analysis_add_task_button"):
            self.analysis_add_task_button.setEnabled(not stopping)

    def _on_analysis_start_clicked(self) -> None:
        """Starts the explicitly selected analysis workflow."""
        if not self._analysis_paused and getattr(self, "_analysis_tasks_initialized", False) and self._active_analysis_task_id is None:
            self.set_status("Kein Auftrag ausgewählt. Bitte zuerst einen Auftrag hinzufügen.", None)
            return
        if not self._apply_train_expression(show_error=True):
            return
        if not self._apply_speed_expression(show_error=True, normalize=True):
            return

        workflow = getattr(self, "_analysis_workflow_mode", "cases")
        scope = self.analysis_scope_combo.currentData()
        train_count = len(self._selected_trains)

        analysis_types = self._selected_analysis_types()

        if workflow == "search":
            if train_count < 1:
                self._show_compact_message(
                    QMessageBox.Warning,
                    "Zugmodellanalyse",
                    "Bitte mindestens ein Zugmodell auswählen.",
                )
                return
            if scope != "range":
                self._show_compact_message(
                    QMessageBox.Warning,
                    "Zugmodellanalyse",
                    "Für die Zugmodellanalyse einen Geschwindigkeitsbereich eingeben, "
                    "z. B. 144-360.",
                )
                return
            # Ein einzelnes Modell + eine Analyseart kann direkt über den
            # AutoSpeedScanWorker laufen. Mehrere Modelle und/oder beide
            # Analysearten werden strikt nacheinander über den Serien-Worker
            # ausgeführt. Jedes Modell verwendet dieselbe Suchstrategie, sucht
            # seine Peaks aber vollständig unabhängig.
            if train_count > 1 or "static" in analysis_types or len(analysis_types) > 1:
                self._on_batch_scan_clicked()
            else:
                self._on_auto_scan_clicked()
            return

        # Δt-Konvergenz ist technisch eine Serie desselben Lastfalls mit
        # mehreren manuellen Zeitschritten. Deshalb muss auch bei genau einem
        # Zugmodell, einer Geschwindigkeit und nur transienter Analyse der
        # Serien-Worker verwendet werden. Der normale Einzelfallpfad würde
        # lediglich einen einzigen MAPDL-Lauf starten.
        time_step_mode = str(self.time_step_mode_combo.currentData() or "auto")
        if workflow == "cases" and time_step_mode == "convergence":
            self._on_batch_scan_clicked()
            return

        # Einzelfälle: bei zwei Analysearten immer Serienpfad verwenden, auch
        # für genau ein Zugmodell und eine Geschwindigkeit.
        if scope == "single" and train_count == 1 and len(analysis_types) == 1:
            self._on_run_clicked()
        else:
            self._on_batch_scan_clicked()

    def _on_analysis_apply_clicked(self) -> None:
        """Übernimmt die Eingaben; Rechenaktionen werden anschließend im Ribbon gestartet."""
        if not self._apply_train_expression(show_error=True):
            return
        if not self._apply_speed_expression(show_error=True, normalize=True):
            return

        self._update_summary()
        self._update_model_overlay_info()
        self._update_analysis_workload()
        if not getattr(self, "_analysis_dialog_open", False):
            self._remember_active_analysis_task()
        self.set_status("Analyseparameter übernommen", None)
        if self._active_workflow_id == 2:
            self._refresh_analysis_plan()
            if self._analysis_sidebar_kind == "loads":
                self._show_analysis_workspace("loads")

    def _on_run_clicked(self) -> None:
        parameters = self.collect_parameters()
        if parameters is None:
            return
        if parameters.get("analysis_scope") != "single":
            self._show_compact_message(
                QMessageBox.Warning,
                "Berechnungsumfang",
                "Für einen Einzelfall bitte genau eine Geschwindigkeit eingeben.",
            )
            return

        self.append_log(
            "Einzelgeschwindigkeit wurde angefordert: "
            f"{parameters['train']} · {parameters['speed_kmh']:g} km/h."
        )
        self.mapdl_run_requested.emit(parameters)

    def _on_auto_scan_clicked(self) -> None:
        parameters = self.collect_parameters()
        if parameters is None:
            return

        if parameters.get("analysis_scope") != "range":
            self._show_compact_message(
                QMessageBox.Warning,
                "Berechnungsumfang",
                "Für einen Scan bitte einen Bereich wie 140-160 eingeben.",
            )
            return

        if parameters["speed_scan_mode"] == "adaptive":
            step_text = " → ".join(
                f"{step.get('name', f'Schritt {index + 1}')} "
                f"(Δv={float(step.get('speed_step_kmh', 0.0)):g} km/h)"
                for index, step in enumerate(parameters.get("search_steps", []))
            )
            scan_text = (
                f"{parameters['speed_start_kmh']:g}–{parameters['speed_end_kmh']:g} km/h"
                + (f" · {step_text}" if step_text else "")
            )
        else:
            scan_text = (
                f"{parameters['speed_start_kmh']:g}–{parameters['speed_end_kmh']:g} km/h / "
                f"{parameters['speed_step_kmh']:g} km/h"
            )
        self.append_log(
            "Zugmodellanalyse wurde angefordert: " + scan_text
        )
        self.auto_scan_requested.emit(parameters)

    def _on_batch_scan_clicked(self) -> None:
        parameters = self.collect_parameters()
        if parameters is None:
            return

        # Einzelfälle und Zugmodellanalyse unterstützen sowohl transiente
        # als auch statische Wanderlasten. Bei statischer Zugmodellanalyse
        # wird keine Beschleunigung als Zielgröße verwendet.
        if parameters.get("analysis_scope") == "single":
            speed_text = f"{parameters['speed_kmh']:g} km/h"
        elif parameters.get("analysis_scope") == "list":
            speed_text = ", ".join(
                f"{value:g}" for value in parameters.get("speed_values_kmh", [])
            ) + " km/h"
        else:
            speed_text = (
                f"{parameters['speed_start_kmh']:g}–"
                f"{parameters['speed_end_kmh']:g} km/h"
            )
        self.append_log(
            "Serienanalyse wurde angefordert: "
            + ", ".join(parameters.get("selected_trains", []))
            + f" | {speed_text}."
        )
        self.batch_scan_requested.emit(parameters)

    def apply_loaded_result_parameters(self, parameters: dict) -> None:
        """
        Übernimmt die aus dem Ergebnisordner erkannten Lastfallparameter
        in die GUI, ohne eine erneute Zuordnungssuche auszulösen.
        """
        train = str(parameters.get("train", "")).strip()
        if train:
            normalized = train.upper().replace("_", "-")
            if normalized.startswith("A") and normalized[1:].isdigit():
                normalized = f"HSLM-{normalized}"
            elif normalized == "B":
                normalized = "HSLM-B"
            elif not normalized.startswith("HSLM-") and (
                normalized.startswith("A") or normalized == "B"
            ):
                normalized = f"HSLM-{normalized}"

            index = self.train_combo.findText(normalized)
            if index >= 0:
                self._set_selected_trains([normalized])
                scope_index = self.analysis_scope_combo.findData("single")
                if scope_index >= 0:
                    self.analysis_scope_combo.setCurrentIndex(scope_index)

        speed = parameters.get("speed_kmh")
        if speed is not None:
            try:
                speed_value = float(speed)
                self.speed_expression_edit.setText(f"{speed_value:g}")
                self._apply_speed_expression(show_error=False, normalize=True)
            except (TypeError, ValueError):
                pass

        track = str(parameters.get("track", "")).strip().lower()
        if track:
            index = self.track_combo.findData(track)
            if index >= 0:
                self.track_combo.setCurrentIndex(index)

        analysis_type = str(parameters.get("analysis_type", "")).strip().lower()
        if analysis_type:
            index = self.analysis_combo.findData(analysis_type)
            if index >= 0:
                self.analysis_combo.setCurrentIndex(index)
            if hasattr(self, "analysis_transient_checkbox"):
                self.analysis_transient_checkbox.blockSignals(True)
                self.analysis_static_checkbox.blockSignals(True)
                self.analysis_transient_checkbox.setChecked(analysis_type == "transient")
                self.analysis_static_checkbox.setChecked(analysis_type == "static")
                self.analysis_transient_checkbox.blockSignals(False)
                self.analysis_static_checkbox.blockSignals(False)
                self._update_analysis_type_controls()

        calculation_mode = str(
            parameters.get("calculation_mode", "")
        ).strip().lower()
        if calculation_mode:
            index = self.calculation_mode_combo.findData(calculation_mode)
            if index >= 0:
                # Beim Öffnen eines bereits ausgewählten RST ist der Modus Teil
                # der geladenen Metadaten und keine Benutzeränderung. Deshalb
                # hier keine Cache-Invalidierung auslösen.
                self.calculation_mode_combo.blockSignals(True)
                try:
                    self.calculation_mode_combo.setCurrentIndex(index)
                finally:
                    self.calculation_mode_combo.blockSignals(False)

        # An opened result is a concrete Lastfall, not a search-step view.
        self._analysis_workflow_mode = "cases"
        self._update_analysis_interface()
        self._update_summary()
        self._update_model_overlay_info()

    def _on_excel_clicked(self) -> None:
        controller = getattr(self, "controller", None)
        loaded = getattr(controller, "_loaded_result_parameters", None)
        parameters = (dict(loaded) if self._active_workflow_id == 3 and loaded
                      else self.collect_parameters())
        if parameters is None:
            return

        self.append_log("Excel-Export wurde angefordert.")
        self.excel_export_requested.emit(parameters)

    def _on_animation_clicked(self) -> None:
        parameters = self.collect_parameters()
        if parameters is None:
            return

        self.append_log("Animationsexport wurde angefordert.")
        self.animation_export_requested.emit(parameters)

    def _load_visualization_parameters(self) -> dict:
        """Nur die für die Lastkinematik benötigten aktuellen GUI-Werte."""
        if not self._solver_ui_locked():
            self._capture_analysis_profile_controls()
        settings = self._settings_from_controls()
        return {
            "bridge_model": self.bridge_model_edit.text().strip(),
            "train": self.train_combo.currentText(),
            "speed_kmh": float(self.speed_spin.value()),
            "speed_scan_mode": self.speed_scan_mode_combo.currentData(),
            "speed_start_kmh": float(self.speed_start_spin.value()),
            "speed_end_kmh": float(self.speed_end_spin.value()),
            "speed_step_kmh": float(self.speed_step_spin.value()),
            "time_step_mode": settings["time_step_mode"],
            "spatial_substeps": int(settings["spatial_substeps"]),
            "max_dt_s": float(settings["max_dt_s"]),
            "manual_dt_s": float(settings["manual_dt_s"]),
            "selected_results": list(settings["selected_results"]),
            "track": self.track_combo.currentData(),
            "calculation_mode": "fine",  # compatibility token only
            "analysis_workflow": getattr(self, "_analysis_workflow_mode", "cases"),
            "hslm_b_axles": int(self.hslm_b_axles_spin.value()),
            "hslm_b_spacing_m": float(self.hslm_b_spacing_spin.value()),
            "hslm_b_load_kN": float(self.hslm_b_load_spin.value()),
        }

    def _prepare_load_visualization(self, *, quiet=False) -> None:
        """Erzeugt die solverunabhängige Lastkinematik und zeigt Schritt 0."""
        try:
            parameters = self._load_visualization_parameters()
            fe_nodes, node_source = self._mesh_nodes_for_preview(parameters["bridge_model"])
            load_case = build_load_case(parameters, fe_nodes=fe_nodes, node_source=node_source)
        except Exception as error:
            if quiet:
                self.load_step_label.setText("Lastvorschau nicht verfügbar")
                self.load_step_label.setToolTip(str(error))
                self.append_log(f"Lastvorschau nicht verfügbar: {error}")
            else:
                self._show_compact_message(
                    QMessageBox.Warning,
                    "Lastaufbringung",
                    f"Die Lastaufbringung konnte nicht vorbereitet werden:\n{error}",
                )
            return

        self.load_timer.stop()
        self.load_play_button.setText("▶")
        self._load_visualization_case = load_case
        self.load_step_label.setToolTip(load_case.node_source)

        self.load_slider.blockSignals(True)
        self.load_slider.setRange(0, load_case.max_step)
        self.load_slider.setValue(0)
        self.load_slider.blockSignals(False)

        self.load_slider.setEnabled(True)
        has_steps = load_case.max_step > 0
        self.load_play_button.setEnabled(has_steps)
        self.load_step_back_button.setEnabled(has_steps)
        self.load_step_forward_button.setEnabled(has_steps)

        # Lastdarstellung einschalten, ohne die HSLM-Informationen zu verlieren.
        # Nicht nur den Cache verwenden, sondern die aktuell sichtbaren GUI-Werte
        # neu einlesen.
        self._update_model_overlay_info()
        self.model_geometry_preview.set_train_info(
            self._current_model_overlay_info
        )
        self._update_load_snapshot(0)
        self.model_geometry_preview.set_load_visible(True)

        self.append_log(
            "Lastaufbringung vorbereitet: "
            f"{load_case.number_of_steps} Zeitschritte, "
            f"dt = {load_case.dt_s:.6f} s."
        )

    def _invalidate_load_visualization(self) -> None:
        """Verwirft die Vorschau, wenn Zug/Tempo/Modell geändert wurde."""
        self.load_timer.stop()
        self._load_visualization_case = None

        if hasattr(self, "load_play_button"):
            self.load_play_button.setText("▶")
            self.load_play_button.setEnabled(False)
            self.load_step_back_button.setEnabled(False)
            self.load_step_forward_button.setEnabled(False)
            self.load_slider.setRange(0, 0)
            self.load_slider.setEnabled(False)
            self.load_step_label.setText("Schritt — / —  |  t = — s")

        if hasattr(self, "model_geometry_preview"):
            self.model_geometry_preview.clear_load_state()

    def _on_load_slider_changed(self, value: int) -> None:
        self._update_load_snapshot(int(value))

    def _step_load_backward(self) -> None:
        """Springt exakt einen Solver-Schritt zurück."""
        if self._load_visualization_case is None:
            return
        if self.load_timer.isActive():
            self.load_timer.stop()
            self.load_play_button.setText("▶")
        current = self.load_slider.value()
        self.load_slider.setValue(max(self.load_slider.minimum(), current - 1))

    def _step_load_forward(self) -> None:
        """Springt exakt einen Solver-Schritt vor."""
        if self._load_visualization_case is None:
            return
        if self.load_timer.isActive():
            self.load_timer.stop()
            self.load_play_button.setText("▶")
        current = self.load_slider.value()
        self.load_slider.setValue(min(self.load_slider.maximum(), current + 1))

    def _update_load_snapshot(self, step: int) -> None:
        load_case = self._load_visualization_case
        if load_case is None:
            return

        snapshot = load_case.snapshot(step)

        # HSLM-Parameter bleiben auch während der Animation sichtbar.
        self._update_model_overlay_info()
        self.model_geometry_preview.set_train_info(
            self._current_model_overlay_info
        )

        self.model_geometry_preview.set_load_state(
            load_case,
            snapshot,
        )
        self.load_step_label.setText(
            f"Schritt {snapshot.step} / {load_case.max_step}  |  "
            f"t = {snapshot.time_s:.4f} s  |  n = {snapshot.active_axles}"
        )

    def _current_load_animation_speed(self) -> float:
        if hasattr(self, "load_speed_edit"):
            raw = (
                self.load_speed_edit.text()
                .strip()
                .replace(",", ".")
                .replace("×", "")
                .replace("x", "")
                .replace("X", "")
            )
            try:
                value = float(raw)
            except ValueError:
                value = 1.0

            value = max(0.1, min(2.0, value))
            self.load_speed_edit.setText(
                f"{value:.2f}".rstrip("0").rstrip(".") + "×"
            )
            return value

        return 1.0

    def _toggle_load_animation(self) -> None:
        if self._load_visualization_case is None:
            self._prepare_load_visualization()
            if self._load_visualization_case is None:
                return

        if self.load_timer.isActive():
            self.load_timer.stop()
            self.load_play_button.setText("▶")
        else:
            if self.load_slider.value() >= self.load_slider.maximum():
                self.load_slider.setValue(0)

            speed = self._current_load_animation_speed()
            interval_ms = max(12, int(35 / max(0.25, speed)))
            self.load_timer.setInterval(interval_ms)
            self.load_timer.start()
            self.load_play_button.setText("⏸")

    def _advance_load_animation(self) -> None:
        current = self.load_slider.value()
        maximum = self.load_slider.maximum()

        if current >= maximum:
            self.load_timer.stop()
            self.load_play_button.setText("▶")
            return

        # Schrittweise Wiedergabe: pro Timer-Takt genau ein Solver-Schritt.
        # Die Geschwindigkeit wird ausschließlich über das Timer-Intervall
        # geregelt, sodass bei der Animation kein Schritt mehr übersprungen wird.
        self.load_slider.setValue(
            min(maximum, current + 1)
        )

    @staticmethod
    def _parse_train_expression(expression: str) -> list[str]:
        """Parst A1, A1-A10, A1,A2,... und HSLM-Schreibweisen."""
        value = expression.strip().upper()
        value = value.replace("HSLM_", "HSLM-")
        value = value.replace("–", "-").replace("—", "-")
        value = value.replace("，", ",").replace("；", ",").replace(";", ",")
        if not value:
            raise ValueError("Bitte mindestens ein Zugmodell eingeben.")

        result: list[str] = []
        for raw_part in value.split(","):
            part = re.sub(r"\s+", "", raw_part)
            if not part:
                continue

            if part in {"B", "HSLM-B"}:
                trains = ["HSLM-B"]
            else:
                range_match = re.fullmatch(
                    r"(?:HSLM-)?A(10|[1-9])-(?:(?:HSLM-)?A)?(10|[1-9])",
                    part,
                )
                single_match = re.fullmatch(
                    r"(?:HSLM-)?A(10|[1-9])",
                    part,
                )

                if range_match:
                    first = int(range_match.group(1))
                    last = int(range_match.group(2))
                    step = 1 if last >= first else -1
                    trains = [
                        f"HSLM-A{i}"
                        for i in range(first, last + step, step)
                    ]
                elif single_match:
                    trains = [f"HSLM-A{int(single_match.group(1))}"]
                else:
                    raise ValueError(
                        f"„{raw_part.strip()}“ ist kein gültiges Zugmodell. "
                        "Beispiele: A1, A1-A10, A1,A2,A5, HSLM-A3."
                    )

            for train in trains:
                if train not in result:
                    result.append(train)

        if not result:
            raise ValueError("Bitte mindestens ein Zugmodell eingeben.")
        return result

    @staticmethod
    def _format_train_selection(trains: list[str]) -> str:
        if not trains:
            return ""

        # Zusammenhängende reine A-Serien kompakt als Bereich darstellen.
        numbers: list[int] = []
        only_a = True
        for train in trains:
            match = re.fullmatch(r"HSLM-A(10|[1-9])", train.upper())
            if match is None:
                only_a = False
                break
            numbers.append(int(match.group(1)))

        if (
            only_a
            and len(numbers) > 1
            and numbers == list(range(numbers[0], numbers[-1] + 1))
        ):
            return f"HSLM-A{numbers[0]}–A{numbers[-1]}"

        return ", ".join(trains)

    def _set_selected_trains(self, trains: list[str]) -> None:
        self._selected_trains = list(dict.fromkeys(trains))

        if self._selected_trains:
            primary = self._selected_trains[0]
            index = self.train_combo.findText(primary)
            if index >= 0:
                self.train_combo.blockSignals(True)
                self.train_combo.setCurrentIndex(index)
                self.train_combo.blockSignals(False)
                # Die durch blockSignals ausgelassenen sichtbaren Updates
                # gezielt nachholen.
                self._update_summary()
                self._update_model_overlay_info()

        self._update_train_batch_button()
        self._update_hslm_b_inputs(self.train_combo.currentText())
        self._invalidate_load_visualization()
        self._update_analysis_scope_controls()

    def _apply_train_expression(self, *, show_error: bool = False) -> bool:
        try:
            trains = self._parse_train_expression(
                self.train_selection_edit.text()
            )
        except ValueError as error:
            if show_error:
                self._show_compact_message(
                    QMessageBox.Warning,
                    "Zugmodell-Eingabe",
                    str(error),
                    max_text_width=430,
                )
            self._update_train_batch_button()
            return False

        self._set_selected_trains(trains)
        return True

    def _show_train_selection_dialog(self) -> None:
        dialog = QDialog(self)
        self._apply_analysis_dialog_theme(dialog)
        dialog.setWindowTitle("Zugmodelle auswählen")
        dialog.setModal(True)
        dialog.setMinimumWidth(460)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)

        title = QLabel("Zugmodelle auswählen")
        title.setObjectName("panelTitle")
        layout.addWidget(title)

        card = QFrame()
        card.setObjectName("panelCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 18)
        card_layout.setSpacing(12)

        info = QLabel(
            "Alternativ zur Texteingabe können die HSLM-Modelle hier markiert "
            "werden. Mehrere Modelle werden automatisch als Serienauswahl "
            "übernommen."
        )
        info.setWordWrap(True)
        info.setObjectName("settingsDialogInfo")
        card_layout.addWidget(info)

        checks: dict[str, PlainCheckBox] = {}
        selected = set(self._selected_trains)
        checks_grid = QGridLayout()
        checks_grid.setContentsMargins(0, 4, 0, 4)
        checks_grid.setHorizontalSpacing(26)
        checks_grid.setVerticalSpacing(8)
        trains = [f"HSLM-A{i}" for i in range(1, 11)] + ["HSLM-B"]
        for index, train in enumerate(trains):
            checkbox = PlainCheckBox(train)
            checkbox.setMinimumHeight(28)
            checkbox.setChecked(train in selected)
            checks[train] = checkbox
            checks_grid.addWidget(checkbox, index % 6, index // 6)
        card_layout.addLayout(checks_grid)

        quick = QHBoxLayout()
        quick.setSpacing(8)
        all_a = QPushButton("A1–A10")
        none = QPushButton("Auswahl löschen")
        all_a.clicked.connect(
            lambda: [
                checks[f"HSLM-A{i}"].setChecked(True)
                for i in range(1, 11)
            ]
        )
        none.clicked.connect(
            lambda: [checkbox.setChecked(False) for checkbox in checks.values()]
        )
        quick.addWidget(all_a)
        quick.addWidget(none)
        quick.addStretch(1)
        card_layout.addLayout(quick)
        layout.addWidget(card)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch(1)
        cancel_button = QPushButton("Abbrechen")
        ok_button = QPushButton("Übernehmen")
        ok_button.setObjectName("fineButton")
        cancel_button.setMinimumSize(100, 40)
        ok_button.setMinimumSize(110, 40)
        cancel_button.clicked.connect(dialog.reject)
        ok_button.clicked.connect(dialog.accept)
        buttons.addWidget(cancel_button)
        buttons.addWidget(ok_button)
        layout.addLayout(buttons)

        QTimer.singleShot(
            0,
            lambda current_dialog=dialog:
                self._apply_dark_title_bar(current_dialog),
        )

        if dialog.exec() != QDialog.Accepted:
            return

        new_selection = [
            train for train, checkbox in checks.items() if checkbox.isChecked()
        ]
        if not new_selection:
            self._show_compact_message(
                QMessageBox.Warning,
                "Keine Zugmodelle ausgewählt",
                "Bitte mindestens ein Zugmodell auswählen.",
            )
            return

        self._set_selected_trains(new_selection)

    def _update_train_batch_button(self) -> None:
        if not hasattr(self, "train_selection_edit"):
            return
        text = self._format_train_selection(self._selected_trains)
        self.train_selection_edit.setText(text)
        count = len(self._selected_trains)
        self.train_selection_edit.setToolTip(
            "Zugmodelle direkt eingeben: A1, A1-A10, A1,A2,A5 oder "
            f"HSLM-A1,HSLM-A3. Aktuell: {count} Modell(e)."
        )

    @staticmethod
    def _parse_speed_expression(expression: str) -> dict:
        """Parst Einzelwert, Bereich, Bereich:Δv oder explizite Liste."""
        raw = expression.strip()
        if not raw:
            raise ValueError("Bitte mindestens eine Geschwindigkeit eingeben.")

        value = raw.upper()
        value = re.sub(r"KM\s*/?\s*H", "", value)
        value = value.replace("–", "-").replace("—", "-")
        value = value.replace("，", ",").replace("；", ";")
        value = re.sub(r"\s+", "", value)

        def parse_number(token: str) -> float:
            try:
                number = float(token)
            except ValueError as error:
                raise ValueError(
                    f"„{token}“ ist keine gültige Geschwindigkeit."
                ) from error
            if not 1.0 <= number <= 600.0:
                raise ValueError(
                    f"Geschwindigkeit {number:g} km/h liegt außerhalb 1–600 km/h."
                )
            return number

        range_match = re.fullmatch(
            r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?",
            value,
        )
        if range_match:
            start = parse_number(range_match.group(1))
            end = parse_number(range_match.group(2))
            if end < start:
                raise ValueError(
                    "Beim Geschwindigkeitsbereich muss der zweite Wert größer "
                    "oder gleich dem ersten sein."
                )
            inline_step = None
            if range_match.group(3) is not None:
                try:
                    inline_step = float(range_match.group(3))
                except ValueError as error:
                    raise ValueError("Δv ist ungültig.") from error
                if not 0.01 <= inline_step <= 600.0:
                    raise ValueError("Δv muss zwischen 0.01 und 600 km/h liegen.")
            return {
                "scope": "range",
                "values": [],
                "start": start,
                "end": end,
                "inline_step": inline_step,
            }

        # Komma oder Semikolon bedeutet eine explizite Liste. Doppelte Werte
        # werden entfernt, die vom Nutzer vorgegebene Reihenfolge bleibt erhalten.
        if "," in value or ";" in value:
            tokens = [part for part in re.split(r"[,;]+", value) if part]
            values: list[float] = []
            for token in tokens:
                number = parse_number(token)
                if number not in values:
                    values.append(number)
            if not values:
                raise ValueError("Bitte mindestens eine Geschwindigkeit eingeben.")
            if len(values) == 1:
                return {
                    "scope": "single",
                    "values": values,
                    "start": values[0],
                    "end": values[0],
                    "inline_step": None,
                }
            return {
                "scope": "list",
                "values": values,
                "start": min(values),
                "end": max(values),
                "inline_step": None,
            }

        single = parse_number(value)
        return {
            "scope": "single",
            "values": [single],
            "start": single,
            "end": single,
            "inline_step": None,
        }

    @staticmethod
    def _format_speed_value(value: float) -> str:
        return f"{float(value):g}"

    def _format_speed_expression(self, state: dict) -> str:
        scope = state["scope"]
        if scope == "single":
            return self._format_speed_value(state["values"][0])
        if scope == "list":
            return ", ".join(
                self._format_speed_value(value)
                for value in state["values"]
            )
        text = (
            f"{self._format_speed_value(state['start'])}–"
            f"{self._format_speed_value(state['end'])}"
        )
        if state.get("inline_step") is not None:
            text += f":{self._format_speed_value(state['inline_step'])}"
        return text

    def _update_speed_expression_hint(self, state: dict) -> None:
        if not hasattr(self, "speed_expression_hint"):
            return
        scope = state["scope"]
        if scope == "single":
            self.speed_expression_hint.setText(
                "Erkannt: Einzelgeschwindigkeit · "
                f"{state['values'][0]:g} km/h"
            )
        elif scope == "list":
            values = ", ".join(f"{value:g}" for value in state["values"])
            self.speed_expression_hint.setText(
                f"Erkannt: {len(state['values'])} feste Geschwindigkeiten · "
                f"{values} km/h"
            )
        else:
            suffix = (
                f" · Δv={state['inline_step']:g} km/h"
                if state.get("inline_step") is not None
                else " · Scan-Einstellungen unten wählen"
            )
            self.speed_expression_hint.setText(
                f"Erkannt: Bereich · {state['start']:g}–{state['end']:g} km/h"
                + suffix
            )
            if hasattr(self, "speed_range_summary"):
                self.speed_range_summary.setText(
                    f"Erkannter Bereich: {state['start']:g}–{state['end']:g} km/h"
                )

    def _apply_speed_expression(
        self,
        *,
        show_error: bool = False,
        normalize: bool = False,
    ) -> bool:
        try:
            state = self._parse_speed_expression(
                self.speed_expression_edit.text()
            )
        except ValueError as error:
            if hasattr(self, "speed_expression_hint"):
                self.speed_expression_hint.setText(
                    "Eingabe noch nicht vollständig oder ungültig."
                )
            if show_error:
                self._show_compact_message(
                    QMessageBox.Warning,
                    "Geschwindigkeits-Eingabe",
                    str(error),
                    max_text_width=440,
                )
            return False

        self._speed_expression_state = state
        scope_index = self.analysis_scope_combo.findData(state["scope"])
        if scope_index >= 0:
            self.analysis_scope_combo.blockSignals(True)
            self.analysis_scope_combo.setCurrentIndex(scope_index)
            self.analysis_scope_combo.blockSignals(False)

        primary_speed = (
            state["values"][0]
            if state["scope"] in {"single", "list"}
            else state["start"]
        )
        self.speed_spin.blockSignals(True)
        self.speed_spin.setValue(float(primary_speed))
        self.speed_spin.blockSignals(False)

        self.speed_start_spin.blockSignals(True)
        self.speed_end_spin.blockSignals(True)
        self.speed_start_spin.setValue(float(state["start"]))
        self.speed_end_spin.setValue(float(state["end"]))
        self.speed_start_spin.blockSignals(False)
        self.speed_end_spin.blockSignals(False)

        inline_step = state.get("inline_step")
        if (
            state["scope"] == "range"
            and inline_step is not None
            and getattr(self, "_analysis_workflow_mode", "cases") == "cases"
        ):
            fixed_index = self.speed_scan_mode_combo.findData("fixed")
            if fixed_index >= 0:
                self.speed_scan_mode_combo.setCurrentIndex(fixed_index)
            self.speed_step_spin.setValue(float(inline_step))

        if normalize:
            normalized = self._format_speed_expression(state)
            if self.speed_expression_edit.text() != normalized:
                self.speed_expression_edit.blockSignals(True)
                self.speed_expression_edit.setText(normalized)
                self.speed_expression_edit.blockSignals(False)

        self._update_speed_expression_hint(state)
        self._update_analysis_scope_controls()
        self._update_summary()
        self._update_model_overlay_info()
        self._invalidate_load_visualization()
        return True

    def _update_analysis_scope_controls(self) -> None:
        if not hasattr(self, "analysis_scope_combo"):
            return

        scope = self.analysis_scope_combo.currentData()
        is_single = scope == "single"
        is_range = scope == "range"
        is_list = scope == "list"
        search = getattr(self, "_analysis_workflow_mode", "cases") == "search"

        if hasattr(self, "speed_range_card"):
            # In Zugmodellanalyse the global search range is conceptually part
            # of the interface; when the expression is not a range the card is
            # still shown so the user immediately sees what is missing.
            self.speed_range_card.setVisible(search or is_range)

        train_count = len(self._selected_trains)
        if hasattr(self, "analysis_start_button"):
            if search:
                action = (
                    f"Zugmodellanalyse · {len(self._search_steps)} Suchschritt(e) · "
                    "maßgebende Geschwindigkeiten aus Uz/Az bestimmen"
                )
                if train_count > 1:
                    action += f" · {train_count} Zugmodelle nacheinander"
                elif train_count < 1:
                    action += " · bitte mindestens ein Zugmodell wählen"
                if not is_range:
                    action += " · bitte einen Geschwindigkeitsbereich eingeben"
            elif is_single:
                action = (
                    f"{max(1, train_count)} Zugmodell(e) × 1 Geschwindigkeit → "
                    f"{max(1, train_count)} Lastfall/Lastfälle"
                )
            elif is_list:
                speed_count = len(
                    getattr(self, "_speed_expression_state", {}).get("values", [])
                )
                cases = max(1, train_count) * max(1, speed_count)
                action = (
                    f"{max(1, train_count)} Zugmodell(e) × {speed_count} feste "
                    f"Geschwindigkeiten → {cases} Lastfälle"
                )
            else:
                start_v = float(getattr(self, "_speed_expression_state", {}).get("start", 0.0))
                end_v = float(getattr(self, "_speed_expression_state", {}).get("end", 0.0))
                step = float(self.speed_step_spin.value())
                action = (
                    f"Vorgegebene Lastfälle · {max(1, train_count)} Zugmodell(e) · "
                    f"{start_v:g}–{end_v:g} km/h · Δv={step:g} km/h"
                )

            self.analysis_start_button.setText("Berechnung starten")
            if hasattr(self, "analysis_mode_summary"):
                self.analysis_mode_summary.setText(action)

        self._update_speed_scan_controls()
        self._update_analysis_workload()
        QTimer.singleShot(0, self._refresh_sidebar_geometry)

    def _rebuild_search_step_combo(self, selected_index: int | None = None) -> None:
        combo = getattr(self, "profile_editor_combo", None)
        if combo is None:
            return
        if selected_index is None:
            selected_index = max(0, int(getattr(self, "_profile_editor_current", 0)))
        combo.blockSignals(True)
        try:
            combo.clear()
            for index, step in enumerate(getattr(self, "_search_steps", [])):
                combo.addItem(str(step.get("name", f"Schritt {index + 1}")), index)
            if combo.count():
                combo.setCurrentIndex(max(0, min(selected_index, combo.count() - 1)))
        finally:
            combo.blockSignals(False)

    def _settings_from_controls(self) -> dict:
        return {
            "time_step_mode": str(self.time_step_mode_combo.currentData() or "auto"),
            "spatial_substeps": int(self.spatial_substeps_spin.value()),
            "max_dt_s": float(self.max_dt_spin.value()),
            "manual_dt_s": float(self.manual_dt_spin.value()),
            "dt_convergence_from_s": float(self.dt_convergence_from_spin.value()),
            "dt_convergence_to_s": float(self.dt_convergence_to_spin.value()),
            "dt_convergence_step_s": float(self.dt_convergence_step_spin.value()),
            "dt_convergence_keep_metric": str(self.dt_convergence_keep_metric_combo.currentData() or "az"),
            "dt_convergence_uz_control_node_id": int(self.dt_convergence_uz_control_node_spin.value()),
            "dt_convergence_uz_tolerance_percent": float(self.dt_convergence_uz_tolerance_spin.value()),
            "dt_convergence_control_node_id": int(self.dt_convergence_control_node_spin.value()),
            "dt_convergence_tolerance_percent": float(self.dt_convergence_tolerance_spin.value()),
            "selected_results": self._selected_result_keys(),
        }

    def _load_settings_into_controls(self, settings: dict) -> None:
        self._profile_editor_loading = True
        try:
            index = self.time_step_mode_combo.findData(settings.get("time_step_mode", "auto"))
            if index >= 0:
                self.time_step_mode_combo.setCurrentIndex(index)
            self.spatial_substeps_spin.setValue(int(settings.get("spatial_substeps", 4)))
            self.max_dt_spin.setValue(float(settings.get("max_dt_s", 0.002)))
            self.manual_dt_spin.setValue(float(settings.get("manual_dt_s", 0.001)))
            self.dt_convergence_from_spin.setValue(float(settings.get("dt_convergence_from_s", 0.001)))
            self.dt_convergence_to_spin.setValue(float(settings.get("dt_convergence_to_s", 0.0004)))
            self.dt_convergence_step_spin.setValue(float(settings.get("dt_convergence_step_s", 0.0001)))
            criterion_index = self.dt_convergence_keep_metric_combo.findData(
                str(settings.get("dt_convergence_keep_metric", "az")).lower()
            )
            if criterion_index >= 0:
                self.dt_convergence_keep_metric_combo.setCurrentIndex(criterion_index)
            self.dt_convergence_uz_control_node_spin.setValue(
                int(settings.get("dt_convergence_uz_control_node_id", 0) or 0)
            )
            self.dt_convergence_uz_tolerance_spin.setValue(
                float(settings.get("dt_convergence_uz_tolerance_percent", 1.0) or 1.0)
            )
            self.dt_convergence_control_node_spin.setValue(
                int(settings.get("dt_convergence_control_node_id", 0) or 0)
            )
            self.dt_convergence_tolerance_spin.setValue(
                float(settings.get("dt_convergence_tolerance_percent", 2.0) or 2.0)
            )
            selected = {str(v).lower() for v in settings.get("selected_results", [])}
            for key, checkbox in self._result_checkboxes.items():
                checkbox.setChecked(key in selected)
        finally:
            self._profile_editor_loading = False
        self._update_time_step_controls()
        self._update_analysis_workload()

    def _capture_analysis_profile_controls(self) -> None:
        if getattr(self, "_profile_editor_loading", False):
            return
        settings = self._settings_from_controls()
        if getattr(self, "_analysis_workflow_mode", "cases") == "search":
            steps = getattr(self, "_search_steps", [])
            if not steps:
                return
            index = max(0, min(int(getattr(self, "_profile_editor_current", 0)), len(steps) - 1))
            settings.update({
                "name": f"Schritt {index + 1}",
                "speed_step_kmh": float(self.search_step_speed_spin.value()),
                "half_width_kmh": (
                    None if index == 0 else float(self.search_window_spin.value())
                ),
            })
            steps[index] = settings
        else:
            self._case_settings = settings

    def _load_case_settings(self) -> None:
        self._load_settings_into_controls(dict(self._case_settings))
        if hasattr(self, "result_options_title"):
            self.result_options_title.setText("ERGEBNISSE")

    def _load_search_step(self, index: int) -> None:
        steps = getattr(self, "_search_steps", [])
        if not steps:
            return
        index = max(0, min(int(index), len(steps) - 1))
        self._profile_editor_current = index
        step = dict(steps[index])
        self._profile_editor_loading = True
        try:
            self.search_step_speed_spin.setValue(float(step.get("speed_step_kmh", 1.0)))
            window = step.get("half_width_kmh")
            self.search_window_spin.setValue(float(window if window is not None else 1.0))
            if index == 0:
                self.search_window_label.setText("Suchbereich")
                self.search_window_label.setEnabled(True)
                self.search_window_stack.setCurrentWidget(self.search_window_full_range)
            else:
                self.search_window_label.setText("Suchfenster ±")
                self.search_window_label.setEnabled(True)
                self.search_window_stack.setCurrentWidget(self.search_window_spin)
                self.search_window_spin.setEnabled(True)
        finally:
            self._profile_editor_loading = False
        self._load_settings_into_controls(step)
        if hasattr(self, "result_options_title"):
            self.result_options_title.setText(f"ERGEBNISSE · SCHRITT {index + 1}")

    def _on_profile_editor_changed(self, _index: int) -> None:
        if getattr(self, "_analysis_workflow_mode", "cases") != "search":
            return
        self._capture_analysis_profile_controls()
        index = self.profile_editor_combo.currentData()
        try:
            index = int(index)
        except (TypeError, ValueError):
            index = self.profile_editor_combo.currentIndex()
        self._load_search_step(index)
        self._update_effective_dt_display()
        self._update_analysis_workload()

    def _add_search_step(self) -> None:
        self._capture_analysis_profile_controls()
        steps = self._search_steps
        if len(steps) >= 8:
            self._show_compact_message(
                QMessageBox.Information,
                "Analyseablauf",
                "Maximal acht Suchschritte sind vorgesehen.",
            )
            return
        previous = dict(steps[-1]) if steps else dict(self._case_settings)
        previous_step = float(previous.get("speed_step_kmh", 2.0))
        new_step = dict(previous)
        new_step.update({
            "name": f"Schritt {len(steps) + 1}",
            "speed_step_kmh": max(0.1, previous_step / 2.0),
            "half_width_kmh": max(previous_step, 0.5),
        })
        steps.append(new_step)
        self._rebuild_search_step_combo(len(steps) - 1)
        self._load_search_step(len(steps) - 1)
        self._update_analysis_workload()

    def _remove_search_step(self) -> None:
        self._capture_analysis_profile_controls()
        if len(self._search_steps) <= 1:
            self._show_compact_message(
                QMessageBox.Information,
                "Analyseablauf",
                "Mindestens ein Suchschritt muss erhalten bleiben.",
            )
            return
        index = max(0, self.profile_editor_combo.currentIndex())
        self._search_steps.pop(index)
        for i, step in enumerate(self._search_steps):
            step["name"] = f"Schritt {i + 1}"
            if i == 0:
                step["half_width_kmh"] = None
        new_index = min(index, len(self._search_steps) - 1)
        self._rebuild_search_step_combo(new_index)
        self._load_search_step(new_index)
        self._update_analysis_workload()

    def _on_profile_control_changed(self) -> None:
        self._capture_analysis_profile_controls()
        self._update_time_step_controls()
        self._invalidate_load_visualization()

    def _on_profile_result_changed(self, _checked: bool) -> None:
        self._capture_analysis_profile_controls()
        self._update_analysis_workload()

    def _search_steps_payload(self) -> list[dict]:
        self._capture_analysis_profile_controls()
        payload = []
        for index, step in enumerate(self._search_steps):
            payload.append({
                "name": f"Schritt {index + 1}",
                "speed_step_kmh": float(step.get("speed_step_kmh", 1.0)),
                "half_width_kmh": (
                    None if index == 0 else float(step.get("half_width_kmh", 1.0))
                ),
                "time_step_mode": str(step.get("time_step_mode", "auto")),
                "spatial_substeps": int(step.get("spatial_substeps", 1)),
                "max_dt_s": float(step.get("max_dt_s", 0.002)),
                "manual_dt_s": float(step.get("manual_dt_s", 0.001)),
                "dt_convergence_from_s": float(step.get("dt_convergence_from_s", 0.001)),
                "dt_convergence_to_s": float(step.get("dt_convergence_to_s", 0.0004)),
                "dt_convergence_step_s": float(step.get("dt_convergence_step_s", 0.0001)),
                "dt_convergence_keep_metric": str(step.get("dt_convergence_keep_metric", "az")),
                "dt_convergence_uz_control_node_id": int(step.get("dt_convergence_uz_control_node_id", 0) or 0),
                "dt_convergence_uz_tolerance_percent": float(step.get("dt_convergence_uz_tolerance_percent", 1.0) or 1.0),
                "dt_convergence_control_node_id": int(step.get("dt_convergence_control_node_id", 0) or 0),
                "dt_convergence_tolerance_percent": float(step.get("dt_convergence_tolerance_percent", 2.0) or 2.0),
                "selected_results": list(step.get("selected_results", [])),
            })
        return payload

    def _show_analysis_interface(self, mode: str) -> None:
        # Ribbon commands are always creation commands, never implicit edits.
        # The combined dialog uses an independent draft during a running queue.
        self._open_combined_analysis_dialog(mode if mode in self._ANALYSIS_KIND_NAMES else "cases", create=True)

    def _update_analysis_interface(self) -> None:
        search = getattr(self, "_analysis_workflow_mode", "cases") == "search"
        if (
            hasattr(self, "workflow_panel")
            and self.page_stack.currentIndex() == 2
        ):
            self.workflow_panel_title.setText("Lastmodelle" if getattr(self, "_analysis_sidebar_kind", "loads") == "loads" else "Auftragsliste")
        if hasattr(self, "analysis_parameters_title"):
            self.analysis_parameters_title.setText(
                "ZUGMODELLANALYSE" if search else "EINZELFÄLLE"
            )
        if hasattr(self, "profile_editor_label"):
            self.profile_editor_label.setVisible(search)
            self.step_editor_row.setVisible(search)
        for widget in (
            getattr(self, "search_step_speed_label", None),
            getattr(self, "search_step_speed_spin", None),
            getattr(self, "search_window_label", None),
            getattr(self, "search_window_stack", None),
            getattr(self, "search_step_add_button", None),
            getattr(self, "search_step_remove_button", None),
        ):
            if widget is not None:
                widget.setVisible(search)
        self.train_selection_label.setText("Zugmodell(e)")
        self.speed_expression_label.setText("Suchbereich" if search else "Geschwindigkeit(en)")
        if hasattr(self, "analysis_static_checkbox"):
            self.analysis_static_checkbox.setText(
                "Statisch (nur maßgebend)" if search else "Statisch (Wanderlast)"
            )
            self.analysis_static_checkbox.setToolTip(
                "Nach der transienten Geschwindigkeitssuche werden nur die "
                "maßgebenden Uz-/Az-/R-Geschwindigkeiten statisch nachgerechnet."
                if search
                else "Statische Wanderlast: jede Zugposition wird unabhängig gelöst."
            )
        if search and self.analysis_static_checkbox.isChecked() and not self.analysis_transient_checkbox.isChecked():
            self.analysis_transient_checkbox.setChecked(True)
        self.speed_expression_edit.setPlaceholderText(
            "z. B. 144-360" if search else "z. B. 300, 140-160:5 oder 180,240,300"
        )
        self._refresh_analysis_summary_cards()

        if search:
            # Zugmodellanalyse verwendet einen Suchbereich; ein oder mehrere
            # Zugmodelle können mit identischer Suchstrategie nacheinander
            # analysiert werden.
            self.speed_scan_mode_combo.setCurrentIndex(
                max(0, self.speed_scan_mode_combo.findData("adaptive"))
            )
            self._rebuild_search_step_combo(int(getattr(self, "_profile_editor_current", 0)))
            self._load_search_step(int(getattr(self, "_profile_editor_current", 0)))
            self.result_options_title.setText(
                f"ERGEBNISSE · SCHRITT {int(getattr(self, '_profile_editor_current', 0)) + 1}"
            )
            self.train_batch_button.setVisible(True)
            self.train_batch_button.setToolTip(
                "Ein oder mehrere Zugmodelle auswählen; die Zugmodellanalyse "
                "bearbeitet sie anschließend nacheinander."
            )
        else:
            self.speed_scan_mode_combo.setCurrentIndex(
                max(0, self.speed_scan_mode_combo.findData("fixed"))
            )
            self._load_case_settings()
            self.result_options_title.setText("ERGEBNISSE")
            self.train_batch_button.setVisible(True)
            # Explicit cases internally use one neutral settings set; the old
            # mode token remains only for compatibility with generator APIs.
            mode_index = self.calculation_mode_combo.findData("fine")
            if mode_index >= 0:
                self.calculation_mode_combo.setCurrentIndex(mode_index)
        self._update_analysis_scope_controls()
        self._update_speed_scan_controls()
        self._update_analysis_workload()
        QTimer.singleShot(0, self._refresh_sidebar_geometry)

    def _update_speed_scan_controls(self) -> None:
        search = getattr(self, "_analysis_workflow_mode", "cases") == "search"
        # The mode is determined by the selected interface; no extra selector is
        # necessary in the dialog.
        self.speed_scan_mode_label.setVisible(False)
        self.speed_scan_mode_combo.setVisible(False)
        scope = self.analysis_scope_combo.currentData()
        fixed_range = (not search and scope == "range")
        self.speed_step_label.setVisible(fixed_range)
        self.speed_step_spin.setVisible(fixed_range)
        # Legacy per-profile Δv controls are kept as hidden state holders only.
        for widget in (
            self.speed_coarse_label,
            self.speed_coarse_step_spin,
            self.speed_standard_label,
            self.speed_standard_step_spin,
            self.speed_fine_label,
            self.speed_fine_step_spin,
        ):
            widget.setVisible(False)
        self._update_analysis_workload()
        QTimer.singleShot(0, self._refresh_sidebar_geometry)

    def _minimum_rail_segment_for_effective_dt(self) -> tuple[float | None, str]:
        """Bestimmt L_e,min bevorzugt aus dem realen FE-Schienenknoten-Cache."""
        model_text = self.bridge_model_edit.text().strip()
        model_path = Path(model_text) if model_text else None
        if model_path is None or not model_path.is_file():
            return None, "Kein gültiges Brückenmodell"

        track = str(self.track_combo.currentData() or "track1")
        try:
            rail_coordinates = resolve_rail_coordinates(model_path, track)
        except APDLGeneratorError:
            return None, "Gleise prüfen"

        nodes, node_source = self._mesh_nodes_for_preview(model_path)
        if nodes:
            try:
                stations = rails_from_fe_nodes(nodes, rail_coordinates)[0].stations
                return min(b-a for a,b in zip(stations, stations[1:])), f"reale FE-Schienenknoten ({node_source})"
            except APDLGeneratorError:
                return None, "FE-Schienenknoten prüfen"

        tolerance = 1e-4
        output_dir_edit = getattr(self, "output_dir_edit", None)
        output_text = (
            output_dir_edit.text().strip()
            if output_dir_edit is not None
            else ""
        )
        output_base = Path(self._effective_damping_output(output_text)) if output_text else model_path.parent

        try:
            identity = hashlib.sha256()
            identity.update(str(model_path.resolve()).encode("utf-8"))
            identity.update(model_path.read_bytes())
            identity.update(repr((rail_coordinates, tolerance)).encode("utf-8"))
            cache_file = (
                project_result_root(output_base)
                / "_cache"
                / "rail_nodes"
                / identity.hexdigest()[:24]
                / f"{model_path.stem}_{track}_rail_nodes.csv"
            )
            if cache_file.is_file():
                rails = read_rail_nodes(
                    cache_file,
                    rail_coordinates,
                    tolerance,
                )
                stations = rails[0].stations
                minimum = min(
                    right - left
                    for left, right in zip(stations, stations[1:])
                )
                return float(minimum), "reale FE-Schienenknoten"
        except (OSError, ValueError, APDLGeneratorError):
            pass

        # Vor der ersten MAPDL-Knotenausgabe ist nur die APDL-Geometrie
        # verfügbar. Dieser Wert ist eine Vorschau; sobald der Cache existiert,
        # wird automatisch der reale FE-Abstand verwendet.
        try:
            model = parse_apdl_keypoints(model_path)
            rails = build_rails(model, rail_coordinates)
            stations = rails[0].stations
            minimum = min(
                right - left
                for left, right in zip(stations, stations[1:])
            )
            return float(minimum), "APDL-Geometrie (Vorschau)"
        except (OSError, ValueError, APDLGeneratorError):
            return None, "Schienenabstand nicht bestimmbar"

    def _speed_values_for_effective_dt(self) -> list[float]:
        state = getattr(self, "_speed_expression_state", {})
        scope = (
            self.analysis_scope_combo.currentData()
            if hasattr(self, "analysis_scope_combo")
            else "single"
        )
        if scope in {"single", "list"}:
            values = [
                float(value)
                for value in state.get("values", [])
                if float(value) > 0
            ]
            if values:
                return values

        if scope == "range":
            start = float(state.get("start", self.speed_start_spin.value()))
            end = float(state.get("end", self.speed_end_spin.value()))
            return [value for value in (start, end) if value > 0]

        speed = float(self.speed_spin.value())
        return [speed] if speed > 0 else []

    def _update_effective_dt_display(self) -> None:
        edit = getattr(self, "effective_dt_edit", None)
        if edit is None:
            return

        time_mode = self.time_step_mode_combo.currentData()
        if time_mode == "manual":
            dt = float(self.manual_dt_spin.value())
            edit.setText(f"{dt:.6f} s")
            edit.setToolTip(
                "Manueller Zeitschritt: dieser Wert wird direkt für die Berechnung verwendet."
            )
            return
        if time_mode == "convergence":
            values = self._dt_convergence_values()
            if values:
                edit.setText(f"{len(values)} Δt-Punkte")
                edit.setToolTip(
                    "Δt-Konvergenzreihe: "
                    + ", ".join(f"{value:.6f} s" for value in values)
                )
            else:
                edit.setText("—")
                edit.setToolTip("Ungültiger Δt-Konvergenzbereich.")
            return

        minimum_segment, source = self._minimum_rail_segment_for_effective_dt()
        speeds = self._speed_values_for_effective_dt()
        if minimum_segment is None or not speeds:
            edit.setText("—")
            edit.setToolTip(source)
            return

        n_s = max(1, int(self.spatial_substeps_spin.value()))
        max_dt = float(self.max_dt_spin.value())
        dt_values = [
            min(
                minimum_segment / (n_s * (speed / 3.6)),
                max_dt,
            )
            for speed in speeds
            if speed > 0
        ]
        if not dt_values:
            edit.setText("—")
            return

        dt_min = min(dt_values)
        dt_max = max(dt_values)
        approximate = source.startswith("APDL-Geometrie")
        prefix = "≈ " if approximate else ""
        if abs(dt_max - dt_min) <= max(1e-12, dt_max * 1e-9):
            edit.setText(f"{prefix}{dt_min:.6f} s")
        else:
            edit.setText(f"{prefix}{dt_min:.6f}–{dt_max:.6f} s")

        speed_text = (
            f"v = {speeds[0]:g} km/h"
            if len(speeds) == 1
            else f"v = {min(speeds):g}–{max(speeds):g} km/h"
        )
        edit.setToolTip(
            f"Quelle: {source}\n"
            f"Lₑ,min = {minimum_segment:.6f} m\n"
            f"nₛ = {n_s} · {speed_text} · Δt max = {max_dt:.6f} s\n"
            "Δt_eff = min(Lₑ,min / (nₛ · v), Δt max)"
        )

    def _set_dt_convergence_count_silent(self, count: int) -> None:
        spin = getattr(self, "dt_convergence_count_edit", None)
        if spin is None:
            return
        previous = spin.blockSignals(True)
        try:
            spin.setValue(max(2, min(200, int(count))))
        finally:
            spin.blockSignals(previous)

    def _set_dt_convergence_step_silent(self, value: float) -> None:
        spin = getattr(self, "dt_convergence_step_spin", None)
        if spin is None:
            return
        previous = spin.blockSignals(True)
        try:
            spin.setValue(max(spin.minimum(), min(spin.maximum(), float(value))))
        finally:
            spin.blockSignals(previous)

    def _sync_dt_convergence_step_from_count(self) -> None:
        start = float(self.dt_convergence_from_spin.value())
        end = float(self.dt_convergence_to_spin.value())
        count = max(2, int(self.dt_convergence_count_edit.value()))
        span = abs(start - end)
        if span <= 0:
            return
        self._set_dt_convergence_step_silent(span / float(count - 1))

    def _sync_dt_convergence_count_from_step(self) -> None:
        values = self._dt_convergence_values(force_step_mode=True)
        if values:
            self._set_dt_convergence_count_silent(len(values))

    def _on_dt_convergence_count_changed(self) -> None:
        if getattr(self, "_dt_convergence_sync_guard", False):
            return
        self._dt_convergence_sync_guard = True
        try:
            self._dt_convergence_sync_source = "count"
            self._sync_dt_convergence_step_from_count()
        finally:
            self._dt_convergence_sync_guard = False
        self._on_profile_control_changed()

    def _on_dt_convergence_step_changed(self) -> None:
        if getattr(self, "_dt_convergence_sync_guard", False):
            return
        self._dt_convergence_sync_guard = True
        try:
            self._dt_convergence_sync_source = "step"
            self._sync_dt_convergence_count_from_step()
        finally:
            self._dt_convergence_sync_guard = False
        self._on_profile_control_changed()

    def _on_dt_convergence_range_changed(self) -> None:
        if getattr(self, "_dt_convergence_sync_guard", False):
            return
        self._dt_convergence_sync_guard = True
        try:
            if getattr(self, "_dt_convergence_sync_source", "count") == "step":
                self._sync_dt_convergence_count_from_step()
            else:
                self._sync_dt_convergence_step_from_count()
        finally:
            self._dt_convergence_sync_guard = False
        self._on_profile_control_changed()

    def _dt_convergence_values(self, force_step_mode: bool = False) -> list[float]:
        start = float(self.dt_convergence_from_spin.value())
        end = float(self.dt_convergence_to_spin.value())
        difference = float(self.dt_convergence_step_spin.value())
        if start <= 0 or end <= 0 or difference <= 0:
            return []

        coarse = max(start, end)
        fine = min(start, end)
        span = coarse - fine
        if span <= 1e-15:
            return [round(coarse, 12)]

        # Wenn die Punktzahl zuletzt geändert wurde, sind Start, Ende und
        # Punktzahl die exakten Vorgaben. Dadurch entstehen wirklich genau N
        # äquidistante Punkte einschließlich beider Grenzen.
        if (
            not force_step_mode
            and getattr(self, "_dt_convergence_sync_source", "count") == "count"
        ):
            count = max(2, int(self.dt_convergence_count_edit.value()))
            return [
                round(coarse - span * index / float(count - 1), 12)
                for index in range(count)
            ]

        # Wenn die Differenz zuletzt geändert wurde, bleibt sie exakt bestehen;
        # der Endwert wird nötigenfalls als zusätzlicher letzter Punkt ergänzt.
        values: list[float] = []
        current = coarse
        tolerance = max(1e-12, difference * 1e-9)
        while current >= fine - tolerance and len(values) < 1000:
            values.append(round(current, 12))
            current -= difference
        if not values or abs(values[-1] - fine) > tolerance:
            values.append(round(fine, 12))

        unique: list[float] = []
        for value in values:
            if not unique or not math.isclose(value, unique[-1], rel_tol=1e-10, abs_tol=1e-12):
                unique.append(value)
        return unique

    def _update_time_step_controls(self) -> None:
        mode = self.time_step_mode_combo.currentData()
        manual = mode == "manual"
        convergence = mode == "convergence"
        automatic = not manual and not convergence

        # Hide both label and input of inactive modes; values remain intact.
        for widget in (
            self.spatial_substeps_label, self.spatial_substeps_spin,
            self.max_dt_label, self.max_dt_spin,
            self.effective_dt_label, self.effective_dt_edit,
        ):
            widget.setVisible(automatic)
            widget.setEnabled(automatic)
        for widget in (self.manual_dt_label, self.manual_dt_spin):
            widget.setVisible(manual)
            widget.setEnabled(manual)

        for widget in (
            self.dt_convergence_from_label,
            self.dt_convergence_from_spin,
            self.dt_convergence_to_label,
            self.dt_convergence_to_spin,
            self.dt_convergence_step_label,
            self.dt_convergence_step_spin,
            self.dt_convergence_count_label,
            self.dt_convergence_count_edit,
            self.dt_convergence_keep_metric_label,
            self.dt_convergence_keep_metric_combo,
            self.dt_convergence_uz_control_node_label,
            self.dt_convergence_uz_control_node_spin,
            self.dt_convergence_uz_tolerance_label,
            self.dt_convergence_uz_tolerance_spin,
            self.dt_convergence_control_node_label,
            self.dt_convergence_control_node_spin,
            self.dt_convergence_tolerance_label,
            self.dt_convergence_tolerance_spin,
        ):
            widget.setVisible(convergence)
            widget.setEnabled(convergence)

        values = self._dt_convergence_values() if convergence else []
        if convergence and values:
            self._set_dt_convergence_count_silent(len(values))
        self._update_effective_dt_display()
        self._update_analysis_workload()

    def _selected_analysis_types(self) -> list[str]:
        values: list[str] = []
        if getattr(self, "analysis_transient_checkbox", None) is not None and self.analysis_transient_checkbox.isChecked():
            values.append("transient")
        if getattr(self, "analysis_static_checkbox", None) is not None and self.analysis_static_checkbox.isChecked():
            values.append("static")
        return values

    def _update_analysis_type_controls(self, _checked: bool | None = None) -> None:
        """Synchronisiert die Mehrfachauswahl Transient/Statisch mit den Ergebnisoptionen."""
        selected_types = self._selected_analysis_types()

        # In der Zugmodellanalyse werden maßgebende Geschwindigkeiten aus der
        # transienten Antwort bestimmt. Wird zusätzlich Statisch gewählt,
        # bedeutet dies daher: transient suchen und nur die maßgebenden
        # Geschwindigkeiten anschließend statisch nachrechnen.
        if (
            getattr(self, "_analysis_workflow_mode", "cases") == "search"
            and "static" in selected_types
            and "transient" not in selected_types
        ):
            self.analysis_transient_checkbox.blockSignals(True)
            self.analysis_transient_checkbox.setChecked(True)
            self.analysis_transient_checkbox.blockSignals(False)
            selected_types = ["transient", "static"]

        # Mindestens eine Analyseart muss aktiv bleiben. Wird die letzte
        # Checkbox ausgeschaltet, aktivieren wir transient wieder.
        if not selected_types:
            self.analysis_transient_checkbox.blockSignals(True)
            self.analysis_transient_checkbox.setChecked(True)
            self.analysis_transient_checkbox.blockSignals(False)
            selected_types = ["transient"]

        primary_type = "transient" if "transient" in selected_types else "static"
        combo_index = self.analysis_combo.findData(primary_type)
        if combo_index >= 0:
            self.analysis_combo.setCurrentIndex(combo_index)

        static_only = selected_types == ["static"]

        # Nur bei ausschließlich statischer Berechnung ist Beschleunigung
        # physikalisch nicht definiert. Bei kombinierter Berechnung bleibt Az
        # für den transienten Teil auswählbar; der statische Teil ignoriert sie.
        if static_only:
            if hasattr(self, "_case_settings"):
                selected = list(self._case_settings.get("selected_results", []))
                self._case_settings["selected_results"] = [
                    value for value in selected
                    if str(value).strip().lower() != "acceleration"
                ]
            for step in getattr(self, "_search_steps", []):
                selected = list(step.get("selected_results", []))
                step["selected_results"] = [
                    value for value in selected
                    if str(value).strip().lower() != "acceleration"
                ]

        checkbox = getattr(self, "_result_checkboxes", {}).get("acceleration")
        if checkbox is not None:
            if static_only and checkbox.isChecked():
                checkbox.setChecked(False)
            checkbox.setEnabled(not static_only)
            checkbox.setToolTip(
                "Bei ausschließlich statischer Wanderlastanalyse ist keine physikalische "
                "Beschleunigung definiert. Bei kombinierter transienter + statischer "
                "Berechnung wird Az nur für den transienten Teil ausgewertet."
                if static_only
                else ("Direkte ANSYS-Knotenbeschleunigung Az aus der RST (OUTRES,A). "
                      "Keine numerische Ableitung. Bei Geschwindigkeitssuche und Δt-Konvergenz "
                      "wird Az für die interne Peak-Auswertung automatisch gespeichert.")
            )

        # Nach dem Bereinigen die aktuell sichtbaren Schritt-/Fallwerte erneut
        # laden, damit die Oberfläche exakt dem gespeicherten Zustand entspricht.
        if hasattr(self, "profile_editor_combo"):
            if getattr(self, "_analysis_workflow_mode", "cases") == "search":
                self._load_search_step(
                    int(getattr(self, "_profile_editor_current", 0))
                )
            else:
                self._load_case_settings()
        if hasattr(self, "analysis_workload_label"):
            self._update_analysis_workload()

    def _set_result_selection(self, checked: bool) -> None:
        for checkbox in self._result_checkboxes.values():
            checkbox.setChecked(checked)
        self._update_analysis_workload()

    def _select_basic_results(self) -> None:
        basic = {"displacement", "acceleration", "reaction"}
        for key, checkbox in self._result_checkboxes.items():
            checkbox.setChecked(key in basic)
        self._update_analysis_workload()

    def _selected_result_keys(self) -> list[str]:
        return [
            key
            for key, checkbox in self._result_checkboxes.items()
            if checkbox.isChecked()
        ]

    def _update_analysis_workload(self) -> None:
        self._update_effective_dt_display()
        label = getattr(self, "analysis_workload_label", None)
        if label is None:
            return

        workflow = getattr(self, "_analysis_workflow_mode", "cases")
        train_count = max(1, len(self._selected_trains))
        analysis_types = self._selected_analysis_types() if hasattr(self, "_selected_analysis_types") else ["transient"]
        analysis_count = max(1, len(analysis_types))
        scope = self.analysis_scope_combo.currentData()
        state = getattr(self, "_speed_expression_state", {})

        if workflow == "search":
            start = float(state.get("start", self.speed_start_spin.value()))
            end = float(state.get("end", self.speed_end_spin.value()))
            steps = self._search_steps_payload() if hasattr(self, "_search_steps") else []
            step_text = " → ".join(
                f"S{i + 1}: Δv {float(step.get('speed_step_kmh', 0)):g}"
                for i, step in enumerate(steps)
            )
            static_note = (
                " · statisch nur an maßgebenden Geschwindigkeiten"
                if "static" in analysis_types
                else ""
            )
            label.setText(
                f"Adaptive Geschwindigkeitsanalyse · {start:g}–{end:g} km/h · "
                f"{step_text} km/h · transient suchen{static_note} · "
                "vorhandene geeignete Lastfälle werden wiederverwendet"
            )
            self._refresh_analysis_plan()
            return

        result_count = len(self._selected_result_keys())
        if scope == "single":
            speed = float(state.get("values", [self.speed_spin.value()])[0])
            cases = train_count * analysis_count
            speed_text = f"1 Geschwindigkeit · {speed:g} km/h · {cases} Lastfall/Lastfälle"
        elif scope == "list":
            values = list(state.get("values", []))
            count = len(values)
            cases = train_count * count * analysis_count
            speed_text = f"{count} feste Geschwindigkeiten · {cases} Lastfälle"
        else:
            start = float(state.get("start", self.speed_start_spin.value()))
            end = float(state.get("end", self.speed_end_spin.value()))
            step = max(float(self.speed_step_spin.value()), 1e-9)
            count = int((end - start) // step) + 1 if end >= start else 0
            if count and start + (count - 1) * step < end - 1e-9:
                count += 1
            cases = train_count * count * analysis_count
            speed_text = (
                f"{count} Geschwindigkeiten · {start:g}–{end:g} km/h · "
                f"{cases} Lastfälle"
            )

        time_mode = self.time_step_mode_combo.currentData()
        if time_mode == "manual":
            time_text = f"Δt = {self.manual_dt_spin.value():.6f} s"
        elif time_mode == "convergence":
            values = self._dt_convergence_values()
            static_followup = (
                " · danach 1× statisch mit Δt der behaltenen transienten RST"
                if "static" in analysis_types and "transient" in analysis_types
                else ""
            )
            time_text = (
                f"Δt-Konvergenz · {len(values)} Punkte · "
                f"{self.dt_convergence_from_spin.value():.6f}–"
                f"{self.dt_convergence_to_spin.value():.6f} s · "
                f"Differenz={self.dt_convergence_step_spin.value():.6f} s"
                + static_followup
            )
        else:
            time_text = (
                f"Δt automatisch · nₛ={self.spatial_substeps_spin.value()} · "
                f"Δt,max={self.max_dt_spin.value():.6f} s"
            )
        label.setText(
            f"{train_count} Zugmodell(e) · {speed_text} · "
            f"{analysis_count} Analyseart(en) · {result_count} Ergebnisgröße(n) · {time_text}"
        )
        self._refresh_analysis_plan()

    def _show_damping_dialog(self) -> None:
        if getattr(self, "_analysis_running", False):
            return
        from damping_dialog import DampingDialog
        try:
            digest = model_digest(self.bridge_model_edit.text().strip())
        except OSError:
            QMessageBox.warning(self, "Dämpfung", "Bitte zuerst ein gültiges Brückenmodell auswählen.")
            return
        modes = self._modal_rows if digest == self._modal_model_hash else []
        characteristics = self._modal_characteristics_by_mode if modes else {}
        if not modes:
            base = self.output_dir_edit.text().strip()
            if base:
                modal_dir = project_result_root(base) / "modal_analysis"
                try:
                    if (modal_dir / "modal_model_hash.txt").read_text(encoding="ascii").strip() == digest:
                        modes = read_modal_frequencies(modal_dir / "modal_frequencies.csv")
                        characteristics = read_modal_characteristics(modal_dir / "modal_characteristics.csv")
                except OSError:
                    pass
        current = self._damping_calibration if digest == self._damping_model_hash else None
        initial_enabled = current is not None
        if current is None:
            try:
                values = json.loads(str(self.settings.value(f"damping/{digest}", "{}")))
                current = RayleighDamping(values["f1_hz"], values["f2_hz"], values["zeta_percent"])
            except (TypeError, ValueError, KeyError):
                current = None
        dialog = DampingDialog(self, modes, characteristics, current, initial_enabled=initial_enabled)
        self._apply_analysis_dialog_theme(dialog)
        if dialog.exec() != QDialog.Accepted:
            return
        self._damping_calibration = dialog.calibration
        self._damping_model_hash = digest if dialog.calibration else ""
        d = self._damping_calibration
        self.damping_button.setText(f"Rayleigh · ζ = {d.zeta_percent:g} % · Einstellen …" if d else "Ohne Rayleigh-Dämpfung · Einstellen …")
        if d:
            self.settings.setValue(f"damping/{digest}", json.dumps(dict(f1_hz=d.f1_hz, f2_hz=d.f2_hz, zeta_percent=d.zeta_percent)))
            self.settings.sync()
            self.append_log(f"Rayleigh: f1={d.f1_hz:.9g} Hz, f2={d.f2_hz:.9g} Hz, ζ={d.zeta_percent:g} %, ALPHAD={d.alpha:.12g}, BETAD={d.beta:.12g}")
            self.append_log(f"Ergebnisserie: {self._effective_damping_output(self.output_dir_edit.text().strip())}")
        else:
            self.append_log("Rayleigh-Dämpfung deaktiviert.")
        self.damping_changed.emit()
        self._refresh_result_browser(reset=True)
        self._update_effective_dt_display()

    def collect_parameters(self, *, ignore_damping=False) -> Optional[dict]:
        model_path = self.bridge_model_edit.text().strip()
        output_dir = self.output_dir_edit.text().strip()
        workflow = getattr(self, "_analysis_workflow_mode", "cases")

        errors: list[str] = []
        analysis_types = self._selected_analysis_types()
        if not analysis_types:
            errors.append("Bitte mindestens eine Analyseart auswählen.")

        if not self._apply_train_expression(show_error=False):
            errors.append(
                "Zugmodell-Eingabe ungültig. Beispiele: A1, A1-A10 oder A1,A2,A5."
            )
        if not self._apply_speed_expression(show_error=False, normalize=False):
            errors.append(
                "Geschwindigkeits-Eingabe ungültig. Beispiele: 300, 140-160, "
                "140-160:5 oder 140,150,180."
            )

        if not model_path:
            errors.append("Bitte ein Brückenmodell auswählen.")
        elif not Path(model_path).is_file():
            errors.append("Die ausgewählte Modelldatei existiert nicht.")
        elif not ignore_damping:
            try:
                resolve_rail_coordinates(Path(model_path), self.track_combo.currentData(), require_confirmed=True)
            except APDLGeneratorError as error:
                errors.append(str(error))

        if not output_dir:
            errors.append("Bitte einen Ausgabeordner auswählen.")
        elif not Path(output_dir).is_dir():
            errors.append("Der Ausgabeordner existiert nicht.")
        elif any(re.fullmatch(r"Rayleigh_[0-9a-f]{16}", part) for part in Path(output_dir).parts):
            errors.append("Bitte den übergeordneten Projektordner auswählen, nicht den automatisch erzeugten Rayleigh-Ordner.")

        if model_path and output_dir and Path(model_path).is_file() and Path(output_dir).is_dir():
            from models.mesh_variant import validate_variant_context
            try:
                validate_variant_context(Path(model_path), Path(output_dir))
            except (OSError, ValueError, TypeError) as error:
                errors.append(str(error))

        scope = self.analysis_scope_combo.currentData()
        speed_state = getattr(self, "_speed_expression_state", {})
        if (
            scope == "range"
            and float(speed_state.get("end", 0.0))
            < float(speed_state.get("start", 0.0))
        ):
            errors.append(
                "Geschwindigkeitsbereich: 'bis' muss größer oder gleich 'von' sein."
            )

        if not self._selected_trains:
            errors.append("Bitte mindestens ein Zugmodell auswählen.")

        self._capture_analysis_profile_controls()
        search_steps = self._search_steps_payload()
        if workflow == "search":
            if not self._selected_trains:
                errors.append("Für die Zugmodellanalyse mindestens ein Zugmodell auswählen.")
            if scope != "range":
                errors.append(
                    "Für die Zugmodellanalyse einen Geschwindigkeitsbereich eingeben."
                )
            if not search_steps:
                errors.append("Bitte mindestens einen Suchschritt definieren.")
            for index, step in enumerate(search_steps, start=1):
                if float(step.get("speed_step_kmh", 0.0)) <= 0:
                    errors.append(f"Schritt {index}: Δv muss positiv sein.")
                if index > 1 and float(step.get("half_width_kmh") or 0.0) <= 0:
                    errors.append(f"Schritt {index}: Suchfenster muss positiv sein.")
                if not step.get("selected_results"):
                    errors.append(
                        f"Schritt {index}: mindestens eine Ergebnisgröße auswählen."
                    )
        else:
            if not self._case_settings.get("selected_results"):
                errors.append("Bitte mindestens eine Ergebnisgröße auswählen.")

        current_time_mode = str(self.time_step_mode_combo.currentData() or "auto")
        if current_time_mode == "convergence":
            dt_values = self._dt_convergence_values()
            if workflow != "cases":
                errors.append("Δt-Konvergenz ist nur für Einzelfälle verfügbar.")
            if len(self._selected_trains) != 1:
                errors.append("Für Δt-Konvergenz bitte genau ein Zugmodell auswählen.")
            if scope != "single" or len(speed_state.get("values", [])) != 1:
                errors.append("Für Δt-Konvergenz bitte genau eine Geschwindigkeit auswählen.")
            if "transient" not in analysis_types:
                errors.append(
                    "Δt-Konvergenz benötigt eine transiente Analyse. "
                    "Statische Hauptresultate werden nicht geändert."
                )
            if len(dt_values) < 2:
                errors.append("Für Δt-Konvergenz bitte einen Bereich mit mindestens zwei Δt-Punkten definieren.")
            if len(dt_values) > 200:
                errors.append("Die Δt-Konvergenzreihe enthält mehr als 200 Punkte. Bitte die Differenz vergrößern.")
            if str(self.dt_convergence_keep_metric_combo.currentData() or "az").lower() not in {"az", "uz"}:
                errors.append("Ungültiges RST-Kriterium für die Δt-Konvergenz.")
            if float(self.dt_convergence_uz_tolerance_spin.value()) <= 0:
                errors.append("Die Uz-Konvergenztoleranz muss größer als 0 % sein.")
            if float(self.dt_convergence_tolerance_spin.value()) <= 0:
                errors.append("Die Az-Konvergenztoleranz muss größer als 0 % sein.")

        damping = None if ignore_damping else self._damping_calibration
        if damping is not None and model_path and Path(model_path).is_file():
            try:
                if model_digest(model_path) != self._damping_model_hash:
                    errors.append("Brückenmodell geändert: Rayleigh-Dämpfung erneut einstellen oder deaktivieren.")
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            self._show_compact_message(
                QMessageBox.Warning,
                "Unvollständige Eingaben",
                "\n".join(f"• {error}" for error in errors),
                max_text_width=460,
            )
            return None

        speed_values = list(speed_state.get("values", []))
        if scope == "single":
            speed_kmh = float(speed_values[0])
            speed_start = speed_kmh
            speed_end = speed_kmh
        elif scope == "list":
            speed_kmh = float(speed_values[0])
            speed_start = min(speed_values)
            speed_end = max(speed_values)
        else:
            speed_start = float(speed_state["start"])
            speed_end = float(speed_state["end"])
            speed_kmh = speed_start

        if workflow == "search":
            active_settings = dict(search_steps[-1])
            speed_scan_mode = "adaptive"
        else:
            active_settings = dict(self._case_settings)
            speed_scan_mode = "fixed"

        # Internal compatibility token only. It no longer participates in the
        # case directory or case identity; explicit settings below are decisive.
        internal_mode = "fine"
        profile_settings = {
            key: {
                "time_step_mode": active_settings["time_step_mode"],
                "spatial_substeps": int(active_settings["spatial_substeps"]),
                "max_dt_s": float(active_settings["max_dt_s"]),
                "manual_dt_s": float(active_settings["manual_dt_s"]),
                "dt_convergence_from_s": float(active_settings.get("dt_convergence_from_s", 0.001)),
                "dt_convergence_to_s": float(active_settings.get("dt_convergence_to_s", 0.0004)),
                "dt_convergence_step_s": float(active_settings.get("dt_convergence_step_s", 0.0001)),
                "dt_convergence_keep_metric": str(active_settings.get("dt_convergence_keep_metric", "az")),
                "dt_convergence_uz_control_node_id": int(active_settings.get("dt_convergence_uz_control_node_id", 0) or 0),
                "dt_convergence_uz_tolerance_percent": float(active_settings.get("dt_convergence_uz_tolerance_percent", 1.0) or 1.0),
                "dt_convergence_control_node_id": int(active_settings.get("dt_convergence_control_node_id", 0) or 0),
                "dt_convergence_tolerance_percent": float(active_settings.get("dt_convergence_tolerance_percent", 2.0) or 2.0),
                "selected_results": list(active_settings["selected_results"]),
            }
            for key in ("fast", "standard", "fine")
        }

        parameters = {
            "bridge_model": model_path,
            "train": self._selected_trains[0],
            "selected_trains": list(self._selected_trains),
            "analysis_workflow": workflow,
            "analysis_scope": scope,
            "analysis_types": list(analysis_types),
            "analysis_type": ("transient" if "transient" in analysis_types else "static"),
            "analysis_name": (
                "Transient + Statisch"
                if len(analysis_types) > 1
                else ("Transient (dynamisch)" if analysis_types[0] == "transient" else "Statisch (Wanderlast)")
            ),
            "calculation_mode": internal_mode,
            "calculation_mode_name": (
                "Zugmodellanalyse" if workflow == "search" else "Einzelfälle"
            ),
            "speed_kmh": speed_kmh,
            "speed_expression": self.speed_expression_edit.text().strip(),
            "speed_values_kmh": speed_values,
            "speed_scan_mode": speed_scan_mode,
            "speed_start_kmh": speed_start,
            "speed_end_kmh": speed_end,
            "speed_step_kmh": float(self.speed_step_spin.value()),
            "time_step_mode": active_settings["time_step_mode"],
            "spatial_substeps": int(active_settings["spatial_substeps"]),
            "max_dt_s": float(active_settings["max_dt_s"]),
            "manual_dt_s": float(active_settings["manual_dt_s"]),
            "dt_convergence_from_s": float(active_settings.get("dt_convergence_from_s", 0.001)),
            "dt_convergence_to_s": float(active_settings.get("dt_convergence_to_s", 0.0004)),
            "dt_convergence_step_s": float(active_settings.get("dt_convergence_step_s", 0.0001)),
            "dt_convergence_keep_metric": str(active_settings.get("dt_convergence_keep_metric", "az")),
            "dt_convergence_uz_control_node_id": int(active_settings.get("dt_convergence_uz_control_node_id", 0) or 0),
            "dt_convergence_uz_tolerance_percent": float(active_settings.get("dt_convergence_uz_tolerance_percent", 1.0) or 1.0),
            "dt_convergence_control_node_id": int(active_settings.get("dt_convergence_control_node_id", 0) or 0),
            "dt_convergence_tolerance_percent": float(active_settings.get("dt_convergence_tolerance_percent", 2.0) or 2.0),
            "selected_results": list(active_settings["selected_results"]),
            "profile_settings": profile_settings,
            "search_steps": search_steps,
            "track": self.track_combo.currentData(),
            "track_name": self.track_combo.currentText(),
            "displacement_mode": self.displacement_combo.currentData(),
            "displacement_name": self.displacement_combo.currentText(),
            "output_dir": output_dir,
            "auto_cleanup": self.auto_cleanup_checkbox.isChecked(),
            "keep_db": self.keep_db_checkbox.isChecked(),
            "keep_out": self.keep_out_checkbox.isChecked(),
            "hslm_b_axles": int(self.hslm_b_axles_spin.value()),
            "hslm_b_spacing_m": float(self.hslm_b_spacing_spin.value()),
            "hslm_b_load_kN": float(self.hslm_b_load_spin.value()),
        }

        if damping is None and not ignore_damping:
            effective = undamped_output_base(output_dir)
            try:
                effective.mkdir(parents=True, exist_ok=True)
                parameters["output_dir"] = str(effective)
            except OSError as exc:
                QMessageBox.warning(self, "Ergebnisordner", str(exc))
                return None
        if damping is not None:
            parameters.update(damping.parameters())
            parameters["damping_model_hash"] = self._damping_model_hash
            effective = Path(self._effective_damping_output(output_dir))
            try:
                effective.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(self, "Dämpfung", str(exc))
                return None
            parameters["output_dir"] = str(effective)
            try:
                settings_path = effective / "rayleigh_settings.json"
                if parameters["time_step_mode"] != "convergence" or not settings_path.exists():
                    settings_path.write_text(json.dumps({**damping.parameters(), "model_hash": self._damping_model_hash, "model": model_path}, indent=2), encoding="utf-8")
            except OSError as exc:
                QMessageBox.warning(self, "Dämpfung", str(exc))
                return None
        if parameters.get("analysis_type") == "static" and not ignore_damping:
            parameters["output_dir"] = str(undamped_output_base(output_dir))
        if parameters["time_step_mode"] == "manual":
            parameters["max_dt_s"] = parameters["manual_dt_s"]
        elif parameters["time_step_mode"] == "convergence":
            parameters["dt_convergence_values_s"] = self._dt_convergence_values()
            parameters["dt_convergence_mode"] = True

        return parameters

    def _update_hslm_b_inputs(self, train_name: str) -> None:
        is_hslm_b = (
            train_name.strip().upper() == "HSLM-B"
            or "HSLM-B" in getattr(self, "_selected_trains", [])
        )
        for widget in (
            self.hslm_b_axles_label,
            self.hslm_b_axles_spin,
            self.hslm_b_spacing_label,
            self.hslm_b_spacing_spin,
            self.hslm_b_load_label,
            self.hslm_b_load_spin,
        ):
            widget.setVisible(is_hslm_b)

        # Qt aktualisiert sizeHint() erst nach der Sichtbarkeitsänderung.
        # Deshalb wird die Höhe im nächsten Event-Loop-Durchlauf berechnet.
        QTimer.singleShot(0, self._refresh_sidebar_geometry)

    def _refresh_sidebar_geometry(self) -> None:
        """Aktualisiert Größen ohne Rahmen durch exakte Fixhöhen abzuschneiden."""
        sidebar_panel = getattr(self, "sidebar_panel", None)
        for input_card in (getattr(self, "input_card", None), getattr(self, "load_input_card", None)):
            if input_card is not None:
                input_card.setMaximumHeight(16777215)
                # During the combined dialog, its scroll-area layout owns the
                # natural minimum size. Do not retain a stale height from the
                # hidden sidebar (especially after switching HSLM-A/B).
                input_card.setMinimumHeight(0)
                input_card.layout().invalidate()
                input_card.updateGeometry()
        if sidebar_panel is not None:
            sidebar_layout = sidebar_panel.layout()
            required_height = sidebar_layout.minimumSize().height()
            sidebar_panel.setMinimumHeight(required_height + 8)
            sidebar_panel.updateGeometry()

    def _select_result_card(self, result_key: str) -> None:
        """Wählt eine Ergebniskarte aus, ohne den Result-Set zu verändern."""
        cards = getattr(self, "_result_cards_by_key", {})
        if result_key not in cards:
            return

        self._selected_result_key = result_key
        for key, card in cards.items():
            card.set_selected(key == result_key)

        if result_key == "displacement" and not getattr(self, "_result_browser_convergence_view", False):
            self._show_displacement_selection_menu()

        titles = {
            "displacement": self.displacement_card.title_label.text(),
            "acceleration": "Max. Beschleunigung",
            "stress": "Max. Balkenspannung",
            "reaction": "Max. Reaktionskraft",
            "axial": "Max. Axialkraft",
            "shear_y": "Max. Querkraft Y",
            "shear_z": "Max. Querkraft Z",
            "moment_y": "Max. Biegemoment Y",
            "moment_z": "Max. Biegemoment Z",
            "torsion": "Max. Torsionsmoment",
        }
        self.set_status(f"{titles.get(result_key, 'Ergebnis')} ausgewählt", 100)

    def _jump_to_result_card(self, result_key: str) -> None:
        """Springt erst bei Doppelklick zum Peak-Set der gewählten Größe."""
        cards = getattr(self, "_result_cards_by_key", {})
        if result_key in cards:
            self._selected_result_key = result_key
            for key, card in cards.items():
                card.set_selected(key == result_key)
        if getattr(self, "_result_browser_convergence_view", False) and not getattr(self, "_convergence_retained_open", False):
            if result_key in ("displacement", "acceleration"):
                self.dt_convergence_chart_requested.emit("uz" if result_key == "displacement" else "az")
        else:
            self.result_card_selected.emit(result_key)

    def _show_displacement_selection_menu(self) -> None:
        """Öffnet die Verschiebungsauswahl über die gesamte Ergebnis-Karte."""
        menu = QMenu(self)
        menu.setObjectName("resultSelectionMenu")
        options = (
            ("Gesamtverschiebung", "TOTAL"),
            ("Verschiebung Ux", "X"),
            ("Verschiebung Uy", "Y"),
            ("Verschiebung Uz", "Z"),
        )
        current = str(self.displacement_combo.currentData() or "TOTAL")
        for label, data in options:
            action = menu.addAction(("✓  " if data == current else "    ") + label)
            action.setData(data)

        chosen = menu.exec(
            self.displacement_card.mapToGlobal(
                self.displacement_card.rect().bottomLeft()
            )
        )
        if chosen is None:
            return

        target = str(chosen.data())
        index = self.displacement_combo.findData(target)
        if index >= 0:
            self.displacement_combo.setCurrentIndex(index)

    def _update_displacement_card_title(self) -> None:
        if not hasattr(self, "displacement_card"):
            return

        mode = self.displacement_combo.currentData()
        titles = {
            "TOTAL": "Max. Gesamtverschiebung",
            "X": "Max. Verschiebung Ux",
            "Y": "Max. Verschiebung Uy",
            "Z": "Max. Verschiebung Uz",
        }
        self.displacement_card.set_title(
            titles.get(mode, "Max. Verschiebung")
        )

    def _set_chart_export_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        for name in (
            "report_graphic_export_button",
            "report_curve_export_button",
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(enabled)

    @staticmethod
    def _sanitize_export_stem(value: str) -> str:
        value = re.sub(r"[^0-9A-Za-zÄÖÜäöüß_.-]+", "_", str(value).strip())
        value = value.strip("._-")
        return value[:140] or "BridgeTool_Grafik"

    def _chart_export_default_file(self, suffix: str) -> Path:
        payload = (
            self.time_history_plot.current_chart_payload()
            if hasattr(self, "time_history_plot")
            else None
        ) or {}
        metadata = dict(payload.get("metadata") or {})
        source_candidates: list[Path] = []
        for source in [metadata.get("source_file")]:
            if source:
                source_candidates.append(Path(str(source)))
        for entry in payload.get("series", []):
            source = (entry.get("metadata") or {}).get("source_file")
            if source:
                source_candidates.append(Path(str(source)))

        base_dir = None
        for source in source_candidates:
            try:
                if source.parent:
                    base_dir = source.parent
                    break
            except Exception:
                continue
        if base_dir is None:
            output_edit = getattr(self, "output_dir_edit", None)
            raw_output = str(output_edit.text()).strip() if output_edit is not None else ""
            base_dir = Path(raw_output) if raw_output else Path.cwd()

        export_dir = base_dir / "Export"
        try:
            export_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            export_dir = base_dir

        stem = metadata.get("export_basename")
        if not stem:
            train = metadata.get("train_model", "")
            speed = metadata.get("speed_kmh", "")
            track = metadata.get("track", "")
            chart_type = metadata.get("chart_type", "Grafik")
            parts = [str(v) for v in (train, speed, track, chart_type) if str(v).strip()]
            stem = "_".join(parts) or payload.get("title", "BridgeTool_Grafik")
        return export_dir / f"{self._sanitize_export_stem(stem)}{suffix}"

    def _chart_source_paths(self) -> set[Path]:
        if not hasattr(self, "time_history_plot"):
            return set()
        payload = self.time_history_plot.current_chart_payload() or {}
        values = []
        meta = payload.get("metadata") or {}
        if meta.get("source_file"):
            values.append(meta.get("source_file"))
        for entry in payload.get("series", []):
            source = (entry.get("metadata") or {}).get("source_file")
            if source:
                values.append(source)
        result: set[Path] = set()
        for value in values:
            try:
                result.add(Path(str(value)).resolve())
            except OSError:
                pass
        return result

    def _validate_chart_export_target(self, target: Path) -> bool:
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target.absolute()

        if self._solver_ui_locked():
            root = self._result_project_base()
            if resolved.exists() or (root and resolved.is_relative_to(Path(root).resolve())):
                self._show_compact_message(QMessageBox.Warning, "Datei geschützt", "Während der Berechnung einen neuen Exportpfad außerhalb des Ergebnisordners wählen.")
                return False
        protected = set(self._chart_source_paths())
        # Neben der unmittelbar verwendeten RST/XLSX-Quelle werden im selben
        # Lastfallordner auch alle originalen Ergebnis-CSV/JSON/RST sowie die
        # Δt-Historie geschützt. Ein Export darf diese niemals überschreiben.
        source_parents = {path.parent for path in protected}
        for parent in source_parents:
            if not parent.is_dir():
                continue
            for pattern in ("*.rst", "*.json", "*.csv", "*_dt_Konvergenz.xlsx"):
                try:
                    for candidate in parent.glob(pattern):
                        protected.add(candidate.resolve())
                except OSError:
                    continue

        if resolved in protected:
            self._show_compact_message(
                QMessageBox.Warning,
                "Quelldatei geschützt",
                "Die Exportdatei darf keine vorhandene RST-, JSON-, CSV- oder "
                "Konvergenzdatei des Lastfalls überschreiben. Bitte wähle einen "
                "anderen Dateinamen, vorzugsweise im Ordner 'Export'.",
            )
            return False
        return True

    def _export_current_chart_png(self) -> None:
        plot = getattr(self, "time_history_plot", None)
        if plot is None or self.preview_stack.currentWidget() is not plot or not plot.has_valid_plot():
            self._set_chart_export_enabled(False)
            return
        default_file = self._chart_export_default_file(".png")
        file_name, _ = QFileDialog.getSaveFileName(
            self,
            "Aktuelle Grafik exportieren",
            str(default_file),
            "PNG-Bild (*.png)",
        )
        if not file_name:
            return
        target = Path(file_name)
        if target.suffix.lower() != ".png":
            target = target.with_suffix(".png")
        if not self._validate_chart_export_target(target):
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            output = plot.export_png(target, scale=3.0)
        except Exception as exc:
            self._show_compact_message(
                QMessageBox.Critical,
                "Grafikexport fehlgeschlagen",
                str(exc),
            )
            self.append_log(f"Grafikexport fehlgeschlagen: {exc}")
            return
        self.append_log(f"Aktuelle Grafik exportiert: {output}")
        self.set_status("Grafikexport abgeschlossen", 100)

    def _export_current_chart_csv(self) -> None:
        plot = getattr(self, "time_history_plot", None)
        if plot is None or self.preview_stack.currentWidget() is not plot or not plot.has_valid_plot():
            self._set_chart_export_enabled(False)
            return
        default_file = self._chart_export_default_file(".csv")
        file_name, _ = QFileDialog.getSaveFileName(
            self,
            "Kurvendaten exportieren",
            str(default_file),
            "CSV-Datei (*.csv)",
        )
        if not file_name:
            return
        target = Path(file_name)
        if target.suffix.lower() != ".csv":
            target = target.with_suffix(".csv")
        if not self._validate_chart_export_target(target):
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            output = plot.export_csv(target)
        except Exception as exc:
            self._show_compact_message(
                QMessageBox.Critical,
                "Kurvendatenexport fehlgeschlagen",
                str(exc),
            )
            self.append_log(f"Kurvendatenexport fehlgeschlagen: {exc}")
            return
        self.append_log(f"Kurvendaten der aktuellen Grafik exportiert: {output}")
        self.set_status("Kurvendatenexport abgeschlossen", 100)

    def show_model_preview(self, *, preserve_report: bool = False) -> None:
        if (getattr(self, "_active_workflow_id", 0) == 2
                and getattr(self, "_analysis_sidebar_kind", "loads") == "loads"
                and hasattr(self, "load_catalog_page")):
            return
        if not preserve_report:
            self._report_chart_active = False
            if getattr(self, "_active_workflow_id", 0) == 3:
                self._report_overview_active = False
                if hasattr(self, "report_view_combo"):
                    self.report_view_combo.setCurrentIndex(self.report_view_combo.findData("model"))
        self._set_chart_export_enabled(False)
        if hasattr(self, "preview_stack"):
            self.preview_stack.setCurrentWidget(self.model_geometry_preview)
        if hasattr(self, "load_control_frame"):
            self.load_control_frame.setVisible(getattr(self, "_active_workflow_id", 0) == 2)
        self._refresh_report_curve_stats()

    def show_time_history_plot(
        self,
        *,
        title: str,
        y_label: str,
        times: list[float],
        values: list[float],
        info_lines: list[str] | None = None,
        label: str = "Ergebnis",
        x_label: str = "Zeit [s]",
        metadata: dict | None = None,
        series_metadata: dict | None = None,
    ) -> None:
        if not hasattr(self, "time_history_plot"):
            return
        self.time_history_plot.set_series(
            title=title,
            y_label=y_label,
            times=times,
            values=values,
            info_lines=info_lines,
            label=label,
            x_label=x_label,
            metadata=metadata,
            series_metadata=series_metadata,
        )
        self._report_chart_active = True
        self._report_overview_active = False
        self._set_chart_export_enabled(self.time_history_plot.has_valid_plot())
        self.preview_stack.setCurrentWidget(self.time_history_plot)
        self._sync_report_chart_selector()
        self._refresh_report_curve_stats()
        self._refresh_report_heading()
        if hasattr(self, "load_control_frame"):
            self.load_control_frame.setVisible(False)

    def show_time_history_comparison(
        self,
        *,
        title: str,
        y_label: str,
        series: list[dict],
        info_lines: list[str] | None = None,
        x_label: str = "Zeit [s]",
        metadata: dict | None = None,
    ) -> None:
        if not hasattr(self, "time_history_plot"):
            return
        self.time_history_plot.set_series_collection(
            title=title,
            y_label=y_label,
            x_label=x_label,
            series=series,
            info_lines=info_lines,
            metadata=metadata,
        )
        self._report_chart_active = True
        self._report_overview_active = False
        self._set_chart_export_enabled(self.time_history_plot.has_valid_plot())
        self.preview_stack.setCurrentWidget(self.time_history_plot)
        self._sync_report_chart_selector()
        self._refresh_report_curve_stats()
        self._refresh_report_heading()
        if hasattr(self, "load_control_frame"):
            self.load_control_frame.setVisible(False)

    def show_dt_convergence_plot(
        self,
        *,
        quantity: str,
        dt_values: list[float],
        values: list[float],
        source_file: str = "",
        control_node_id: int | None = None,
        convergence_status: bool | None = None,
        metadata: dict | None = None,
    ) -> None:
        """Zeigt genau eine Δt-Konvergenzkurve im großen Hauptfenster."""
        quantity = str(quantity).strip().lower()
        if quantity == "az":
            if control_node_id is not None:
                title = f"Δt-Konvergenz · Az am festen Kontrollknoten Node {int(control_node_id)}"
                y_label = "max. |Az| am Kontrollknoten [m/s²]"
                label = "Az Kontroll"
            else:
                title = "Δt-Konvergenz · Vertikalbeschleunigung Az (global)"
                y_label = "global max. |Az| [m/s²]"
                label = "Az global"
        else:
            if control_node_id is not None:
                title = f"Δt-Konvergenz · Uz am festen Kontrollknoten Node {int(control_node_id)}"
                y_label = "max. |Uz| am Kontrollknoten [mm]"
                label = "Uz Kontroll"
            else:
                title = "Δt-Konvergenz · Vertikalverschiebung Uz (global)"
                y_label = "global max. |Uz| [mm]"
                label = "Uz global"

        info_lines = [f"{len(values)} gespeicherte Δt-Punkte"]
        if control_node_id is not None:
            info_lines.append(f"Fester Kontrollknoten: Node {int(control_node_id)}")
            if convergence_status is not None:
                info_lines.append(
                    ("Az-Konvergenz: " if quantity == "az" else "Uz-Konvergenz: ")
                    + ("erreicht" if convergence_status else "noch nicht erreicht")
                )
        if source_file:
            info_lines.append(f"Quelle: {Path(source_file).name}")

        self.show_time_history_plot(
            title=title,
            y_label=y_label,
            x_label="Δt [s]",
            times=list(dt_values),
            values=list(values),
            info_lines=info_lines,
            label=label,
            metadata=metadata,
            series_metadata={
                "analysis_type": "dt_convergence",
                "node_id": control_node_id,
                "source_file": source_file,
                "quantity": "Az" if quantity == "az" else "Uz",
                "unit": "m/s²" if quantity == "az" else "mm",
            },
        )

    def configure_result_navigation(
        self,
        number_of_sets: int,
    ) -> None:
        number_of_sets = max(1, int(number_of_sets))
        self.result_slider.setRange(1, number_of_sets)
        self.result_slider.setEnabled(number_of_sets > 1)
        self.step_back_button.setEnabled(number_of_sets > 1)
        self.step_forward_button.setEnabled(number_of_sets > 1)
        self.play_button.setEnabled(number_of_sets > 1)
        self.preview.number_of_result_sets = number_of_sets

    def set_result_step(
        self,
        result_set: int,
    ) -> None:
        minimum = self.result_slider.minimum()
        maximum = self.result_slider.maximum()
        self.result_slider.setValue(
            max(minimum, min(maximum, int(result_set)))
        )

    def update_result_step_display(
        self,
        *,
        result_set: int,
        time_s: float,
        displacement_mm: float | None,
        number_of_sets: int,
    ) -> None:
        self.result_step_label.setText(
            f"Set {result_set} / {number_of_sets}  ·  "
            f"t = {time_s:.4f} s"
        )
        self.preview.set_current_step(
            result_set=result_set,
            time_s=time_s,
            number_of_sets=number_of_sets,
            displacement_mm=displacement_mm,
        )

    def _on_result_slider_changed(
        self,
        value: int,
    ) -> None:
        self.result_step_changed.emit(int(value))

    def _toggle_result_animation(self) -> None:
        if self.result_timer.isActive():
            self.result_timer.stop()
            self.play_button.setText("▶")
        else:
            if self.result_slider.maximum() <= 1:
                return
            self.result_timer.start()
            self.play_button.setText("⏸")

    def _advance_result_animation(self) -> None:
        current = self.result_slider.value()
        maximum = self.result_slider.maximum()

        if current >= maximum:
            self.result_slider.setValue(1)
        else:
            self.result_slider.setValue(current + 1)

    def append_log(self, message: str) -> None:
        self.log_edit.appendPlainText(message)

    def clear_log(self) -> None:
        self.log_edit.clear()

    def set_status(
        self,
        message: str,
        progress: Optional[int] = None,
    ) -> None:
        self._main_status = message

        # Mirror the solver status on the modal page as before.
        if (
            hasattr(self, "modal_status_label")
            and hasattr(self, "page_stack")
            and self.page_stack.currentIndex() == 1
        ):
            self.modal_status_label.setText(message)

        if progress is not None:
            self._main_progress = max(0, min(100, int(progress)))
        self._refresh_background_status(prefer_main=True)

    def set_busy(self, busy: bool) -> None:
        buttons = [
            self.damping_button,
            self.modal_run_button,
            self.analysis_start_button,
            self.run_button,
            self.auto_scan_button,
            self.batch_scan_button,
            self.excel_button,
            self.animation_button,
        ]
        if hasattr(self, "analysis_apply_button"):
            buttons.append(self.analysis_apply_button)
        for name in ("result_tree_retained", "report_mapdl_button", "series_compare_button"):
            widget = getattr(self, name, None)
            if widget is not None: buttons.append(widget)

        for button in buttons:
            button.setEnabled(not busy and not getattr(self, "_queue_active", False))
        # Internal solver dispatch still uses these hidden controls. The
        # visible ribbon is locked separately by _lock_queue_commands.
        if not busy and getattr(self, "_queue_active", False):
            self.analysis_start_button.setEnabled(True)

        if hasattr(self, "analysis_plan_start_button"):
            self.analysis_plan_start_button.setEnabled((not busy or self._analysis_running or self._queue_active) and not self._analysis_stop_pending)
        self._main_busy = busy
        if busy:
            self._main_progress = None
        else:
            self._main_progress = 0
            self.modal_run_button.setText("Modalanalyse starten")
            QTimer.singleShot(0, self._show_modal_preview_selection)
        self._refresh_background_status(prefer_main=True)

    def update_results(
        self,
        *,
        max_displacement_mm: Optional[float] = None,
        max_acceleration_m_s2: Optional[float] = None,
        max_stress_mpa: Optional[float] = None,
        max_reaction_force_kN: Optional[float] = None,
        max_axial_force_kN: Optional[float] = None,
        max_shear_force_y_kN: Optional[float] = None,
        max_shear_force_z_kN: Optional[float] = None,
        max_bending_moment_y_kNm: Optional[float] = None,
        max_bending_moment_z_kNm: Optional[float] = None,
        max_torsional_moment_kNm: Optional[float] = None,
        displacement_title: Optional[str] = None,
        beam_peak_sections: dict[str, str] | None = None,

        displacement_result_set: Optional[int] = None,
        displacement_time_s: Optional[float] = None,
        acceleration_result_set: Optional[int] = None,
        acceleration_time_s: Optional[float] = None,
        stress_result_set: Optional[int] = None,
        stress_time_s: Optional[float] = None,
        reaction_result_set: Optional[int] = None,
        reaction_time_s: Optional[float] = None,
        axial_force_result_set: Optional[int] = None,
        axial_force_time_s: Optional[float] = None,
        shear_force_y_result_set: Optional[int] = None,
        shear_force_y_time_s: Optional[float] = None,
        shear_force_z_result_set: Optional[int] = None,
        shear_force_z_time_s: Optional[float] = None,
        bending_moment_y_result_set: Optional[int] = None,
        bending_moment_y_time_s: Optional[float] = None,
        bending_moment_z_result_set: Optional[int] = None,
        bending_moment_z_time_s: Optional[float] = None,
        torsional_moment_result_set: Optional[int] = None,
        torsional_moment_time_s: Optional[float] = None,
    ) -> None:
        if displacement_title:
            self.displacement_card.set_title(displacement_title)

        values = (
            (
                self.displacement_card,
                max_displacement_mm,
                4,
            ),
            (
                self.acceleration_card,
                max_acceleration_m_s2,
                4,
            ),
            (
                self.stress_card,
                max_stress_mpa,
                3,
            ),
            (
                self.reaction_card,
                max_reaction_force_kN,
                3,
            ),
            (
                self.axial_force_card,
                max_axial_force_kN,
                3,
            ),
            (
                self.shear_y_card,
                max_shear_force_y_kN,
                3,
            ),
            (
                self.shear_z_card,
                max_shear_force_z_kN,
                3,
            ),
            (
                self.moment_y_card,
                max_bending_moment_y_kNm,
                3,
            ),
            (
                self.moment_z_card,
                max_bending_moment_z_kNm,
                3,
            ),
            (
                self.torsion_card,
                max_torsional_moment_kNm,
                3,
            ),
        )

        for card, value, decimals in values:
            if value is None:
                card.set_value("—")
            else:
                card.set_value(
                    f"{value:.{decimals}f}"
                )

        peak_locations = (
            (self.displacement_card, displacement_result_set, displacement_time_s),
            (self.acceleration_card, acceleration_result_set, acceleration_time_s),
            (self.stress_card, stress_result_set, stress_time_s),
            (self.reaction_card, reaction_result_set, reaction_time_s),
            (self.axial_force_card, axial_force_result_set, axial_force_time_s),
            (self.shear_y_card, shear_force_y_result_set, shear_force_y_time_s),
            (self.shear_z_card, shear_force_z_result_set, shear_force_z_time_s),
            (
                self.moment_y_card,
                bending_moment_y_result_set,
                bending_moment_y_time_s,
            ),
            (
                self.moment_z_card,
                bending_moment_z_result_set,
                bending_moment_z_time_s,
            ),
            (
                self.torsion_card,
                torsional_moment_result_set,
                torsional_moment_time_s,
            ),
        )

        for card, result_set, time_s in peak_locations:
            card.set_peak_location(result_set, time_s)

        for key, card, value in (
            ("axial", self.axial_force_card, max_axial_force_kN),
            ("shear_y", self.shear_y_card, max_shear_force_y_kN),
            ("shear_z", self.shear_z_card, max_shear_force_z_kN),
            ("moment_y", self.moment_y_card, max_bending_moment_y_kNm),
            ("moment_z", self.moment_z_card, max_bending_moment_z_kNm),
            ("torsion", self.torsion_card, max_torsional_moment_kNm),
        ):
            card.set_beam_section((beam_peak_sections or {}).get(key) if value is not None else None)

        self.preview.set_results(
            max_displacement_mm=max_displacement_mm,
            max_stress_mpa=max_stress_mpa,
            max_reaction_kN=max_reaction_force_kN,
        )

    def update_displacement_result(
        self,
        *,
        title: str,
        maximum_mm: float,
        result_set: int,
        time_s: float,
        node_id: Optional[int] = None,
    ) -> None:
        """Aktualisiert nur die Verschiebungskarte aus dem Ergebniscache."""
        self.displacement_card.set_title(title)
        self.displacement_card.set_value(f"{maximum_mm:.4f}")
        self.displacement_card.set_peak_location(
            result_set,
            time_s,
        )

        node_text = f"Node {node_id}" if node_id is not None else "Node —"
        self.displacement_card.setToolTip(
            f"{title}\n"
            f"{maximum_mm:.6f} mm\n"
            f"Set {result_set}, t = {time_s:.6f} s\n"
            f"{node_text}"
        )

        # Nur die Verschiebungsanzeige in der Vorschau aktualisieren.
        self.preview.max_displacement_mm = maximum_mm
        self.preview.update()

    def show_environment_status(
        self,
        *,
        mapdl_available: bool,
        dpf_available: bool,
        mapdl_path: str,
    ) -> None:
        self.append_log(
            f"MAPDL: {'verfügbar' if mapdl_available else 'nicht gefunden'}"
        )
        self.append_log(f"MAPDL-Pfad: {mapdl_path}")
        self.append_log(
            f"DPF: {'verfügbar' if dpf_available else 'nicht installiert'}"
        )

    def _update_summary(self) -> None:
        train_name = self.train_combo.currentText()
        speed_kmh = self.speed_spin.value()
        track_name = self.track_combo.currentText()

        self.summary_train.setText(train_name)
        self.summary_speed.setText(
            f"{speed_kmh:.1f} km/h"
        )
        self.summary_track.setText(track_name)

        model_text = self.bridge_model_edit.text().strip()
        model_name = Path(model_text).name if model_text else "—"
        self.summary_model.setText(model_name)

        self.preview.set_case_info(
            train_name=train_name,
            speed_kmh=speed_kmh,
            track_name=track_name,
            model_name=model_name,
        )

    def _apply_style(self) -> None:
        self.setFont(QFont("Segoe UI", 11))

        self.setStyleSheet(
            """
            QMainWindow {
                background: #EDEDED;
            }

            QFrame#header {
                background: #111111;
                border-bottom: 3px solid #C8102E;
            }

            QLabel {
                color: #000000;
            }

            QLabel#headerTitle {
                color: #FFFFFF;
                font-size: 26px;
                font-weight: 700;
            }

            QLabel#headerSubtitle {
                color: #C9C9C9;
                font-size: 11px;
            }

            QTreeWidget#workflowTree {
                background: #FFFFFF; color: #242424; border: 1px solid #D6D6D6;
                border-radius: 4px; outline: 0; font-size: 13px;
            }
            QTreeWidget#workflowTree::item { min-height: 25px; padding: 2px 3px; }
            QTreeWidget#workflowTree::item:selected { background: #E4E4E4; color: #202020; }
            QTreeWidget#workflowTree::item:hover:!selected { background: #EEEEEE; }
            QLabel#navigatorFileName { color: #555555; padding: 4px; }
            QFrame#workbenchControls { background: #F5F6F7; border: 1px solid #D9DDE0; border-radius: 4px; }
            QPushButton#workbenchQuantity { background: #FFFFFF; color: #303030; border: 1px solid #CED4D9; border-radius: 3px; padding: 6px 9px; }
            QPushButton#workbenchQuantity:checked { background: #D9E7F3; border-color: #7894B1; }
            QSpinBox#workbenchNodeSelector { background: #FFFFFF; color: #303030; border: 1px solid #CED4D9; border-radius: 3px; min-height: 28px; max-height: 28px; padding: 0px 5px; font-size: 13px; }
            QToolButton#workbenchAction { background: #FFFFFF; color: #303030; border: 1px solid #CED4D9; border-radius: 3px; padding: 5px 8px; }
            QToolButton#workbenchAction:hover { background: #E8EEF4; }
            QToolButton#workbenchAction:disabled { color: #9B9B9B; background: #F0F0F0; }

            QFrame#workflowNavigation {
                background: #F1F1F1;
                border: none;
                border-bottom: 1px solid #BDBDBD;
            }

            QFrame#ribbonTabBar {
                background: #171717;
                border: none;
            }

            QDialog#workflowDialog {
                background: #F4F4F4;
            }

            QPushButton#workflowButton {
                color: #E5E5E5;
                background: transparent;
                border: none;
                border-bottom: 2px solid transparent;
                border-radius: 0px;
                padding: 8px 12px;
                text-align: center;
                font-size: 13px;
                font-weight: 500;
            }

            QPushButton#workflowButton:hover {
                color: #FFFFFF;
                background: #2B2B2B;
                border-bottom: 2px solid #777777;
            }

            QPushButton#workflowButton:checked {
                color: #FFFFFF;
                background: #2A2A2A;
                border-bottom: 4px solid #A43D59;
            }

            QFrame#workflowPanel {
                background: #F7F7F7;
                border: 1px solid #D0D0D0;
                border-radius: 8px;
            }
            QScrollArea#workflowRibbonScroll,
            QScrollArea#workflowRibbonScroll > QWidget > QWidget {
                background: #202020;
                border: none;
            }
            QScrollArea#workflowRibbonScroll QScrollBar:horizontal {
                background: #262626;
                height: 8px;
            }
            QScrollArea#workflowRibbonScroll QScrollBar::handle:horizontal {
                background: #777777;
                min-width: 24px;
                border-radius: 3px;
            }
            QStackedWidget#ribbonStack,
            QWidget#ribbonPage {
                background: #202020;
                border: none;
            }

            QFrame#ribbonGroup {
                background: #202020;
                border: none;
                border-right: 1px solid #505050;
            }

            QFrame#ribbonGroup[lastRibbonGroup="true"] { border-right: none; }

            QLabel#ribbonGroupLabel {
                color: #BDBDBD;
                font-size: 13px;
                padding: 0px 4px;
            }

            QFrame#ribbonInlineControl,
            QScrollArea#ribbonLastfallScroll,
            QScrollArea#ribbonLastfallScroll > QWidget > QWidget {
                background: #202020;
                border: none;
            }

            QLabel#ribbonInlineLabel {
                color: #D8D8D8;
                font-size: 12px;
                background: transparent;
            }
            QLabel#ribbonLastfallPlaceholder {
                color: #BDBDBD;
                font-size: 8px;
                background: transparent;
            }

            QSpinBox#ribbonModalSpin {
                color: #F2F2F2;
                background: #343434;
                border: 1px solid #5B5B5B;
                border-radius: 5px;
                min-height: 34px;
                max-height: 34px;
                padding: 0px 8px;
                font-size: 14px;
                font-weight: 500;
            }

            QSpinBox#ribbonModalSpin:hover,
            QSpinBox#ribbonModalSpin:focus {
                border-color: #777777;
                background: #3B3B3B;
            }

            QFrame#ribbonLastfallGroup {
                background: #202020;
                border: none;
            }

            QPushButton#ribbonLastfallButton {
                color: #EDEDED;
                background: #353535;
                border: 1px solid #555555;
                border-radius: 4px;
                padding: 2px 7px;
                font-size: 8px;
                font-weight: 550;
                text-align: center;
            }

            QPushButton#ribbonLastfallButton:hover {
                background: #454545;
                border-color: #777777;
            }

            QScrollBar:horizontal#ribbonLastfallScroll {
                height: 5px;
            }

            QComboBox#ribbonSelector {
                background: #333333;
                color: #F2F2F2;
                border: 1px solid #565656;
                border-radius: 4px;
                padding: 5px 24px 5px 8px;
                font-size: 9px;
            }
            QComboBox#ribbonSelector:hover,
            QComboBox#ribbonSelector:focus {
                background: #3A3A3A;
                border-color: #777777;
            }
            QComboBox#ribbonSelector QAbstractItemView {
                background: #2F2F2F;
                color: #F2F2F2;
                border: 1px solid #555555;
                selection-background-color: #505050;
                selection-color: #FFFFFF;
            }

            QSpinBox#ribbonNodeSelector {
                background: transparent;
                color: #F2F2F2;
                border: 1px solid #444444;
                border-radius: 4px;
                padding: 5px 8px;
                font-size: 9px;
            }
            QSpinBox#ribbonNodeSelector:hover,
            QSpinBox#ribbonNodeSelector:focus {
                background: #303030;
                border-color: #666666;
            }
            QSpinBox#ribbonNodeSelector::up-button,
            QSpinBox#ribbonNodeSelector::down-button {
                width: 0px;
                height: 0px;
                border: none;
                background: transparent;
            }

            QToolButton#ribbonCommand,
            QToolButton#ribbonCommandAccent {
                color: #F2F2F2;
                background: transparent;
                border: 1px solid transparent;
                border-radius: 3px;
                padding: 4px 6px;
                font-size: 13px;
                font-weight: 400;
                text-align: center;
            }

            QToolButton#ribbonCommand:hover,
            QToolButton#ribbonCommandAccent:hover {
                background: #3B3B3B;
                border-color: #626262;
            }

            QToolButton#ribbonCommand:pressed,
            QToolButton#ribbonCommandAccent:pressed {
                background: #4A4A4A;
            }

            QToolButton#ribbonCommand:checked {
                background: #464646;
                border-color: #6A6A6A;
            }

            /* All ribbon commands share the same quiet default appearance. */
            QToolButton#ribbonCommandAccent {
                border-color: transparent;
                background: transparent;
            }

            QToolButton#ribbonCommandAccent:hover {
                border-color: #626262;
                background: #3B3B3B;
            }

            QPushButton#ribbonCollapseButton {
                color: #E4E4E4;
                background: transparent;
                border: 1px solid transparent;
                border-radius: 3px;
                font-size: 14px;
                padding: 0px;
            }

            QPushButton#ribbonCollapseButton:hover {
                background: #333333;
                border-color: #555555;
            }

            QPushButton#settingsButton {
                background: transparent;
                color: #FFFFFF;
                border: 1px solid #4A4A4A;
                border-radius: 4px;
                font-size: 16px;
                font-weight: 600;
                padding: 0px;
            }

            QPushButton#settingsButton:hover {
                background: #303030;
                border-color: #777777;
            }

            QPushButton#settingsButton:pressed {
                background: #444444;
            }

            QFrame#viewOverlayBar {
                background: rgba(255, 255, 255, 238);
                border: 1px solid #D0D0D0;
                border-radius: 9px;
            }

            QPushButton#viewToolButton {
                color: #222222;
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 0px;
                font-size: 10px;
                font-weight: 600;
            }

            QPushButton#viewToolButton:hover {
                background: #F0F0F0;
                border-color: #C8C8C8;
            }

            QPushButton#viewToolButton:pressed, QPushButton#viewToolButton:checked {
                background: #E8E8E8;
                border-color: #8C8C8C;
            }

            QFrame#sidebarResultsPanel {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 16px;
            }

            QFrame#sidebarResultsPanel QScrollArea {
                background: transparent;
                border: none;
            }

            QFrame#sidebarResultsPanel QLabel#panelTitle {
                font-size: 11px;
                font-weight: 700;
            }

            QLabel#resultBrowserSectionTitle {
                color: #222222;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 1px;
            }

            QLabel#resultBrowserCaseTitle {
                color: #222222;
                font-size: 9px;
                font-weight: 650;
                padding: 1px 0px;
            }

            QLabel#resultBrowserPlaceholder {
                color: #777777;
                font-size: 9px;
                padding: 18px 6px;
            }

            QWidget#resultBrowserPage,
            QWidget#resultBrowserScrollContent,
            QStackedWidget#resultBrowserStack {
                background: #FFFFFF;
            }

            QScrollArea#resultBrowserScroll,
            QScrollArea#resultBrowserScroll > QWidget > QWidget {
                background: #FFFFFF;
                border: none;
            }

            QLabel#resultBrowserButtonTitle {
                color: #222222;
                background: transparent;
                font-size: 9px;
                font-weight: 650;
            }

            QLabel#resultBrowserButtonCount {
                color: #666666;
                background: transparent;
                font-size: 8px;
                font-weight: 500;
            }

            QLabel#resultBrowserPeakSummary {
                color: #555555;
                background: #F7F7F7;
                border: 1px solid #E0E0E0;
                border-radius: 7px;
                padding: 6px 8px;
                font-size: 8px;
            }

            QLabel#resultBrowserSpeedText {
                color: #222222;
                background: transparent;
                font-size: 9px;
                font-weight: 600;
            }

            QLabel#resultBrowserDotUz,
            QLabel#resultBrowserDotAz,
            QLabel#resultBrowserDotReaction,
            QLabel#resultBrowserDotUzHollow,
            QLabel#resultBrowserDotAzHollow,
            QLabel#resultBrowserDotReactionHollow {
                border: none;
                border-radius: 4px;
                min-width: 9px;
                max-width: 9px;
                min-height: 9px;
                max-height: 9px;
                padding: 0px;
            }

            QLabel#resultBrowserDotUz {
                background: #D92D20;
            }

            QLabel#resultBrowserDotAz {
                background: #F5B700;
            }

            QLabel#resultBrowserDotReaction {
                background: #2E6BE6;
            }

            QLabel#resultBrowserDotUzHollow {
                background: transparent;
                border: 2px solid #D92D20;
            }

            QLabel#resultBrowserDotAzHollow {
                background: transparent;
                border: 2px solid #F5B700;
            }

            QLabel#resultBrowserDotReactionHollow {
                background: transparent;
                border: 2px solid #2E6BE6;
            }

            QPushButton#resultBrowserButton {
                color: #222222;
                background: #F5F5F5;
                border: 1px solid #D2D2D2;
                border-radius: 8px;
                padding: 0px;
                font-size: 9px;
                font-weight: 600;
                text-align: left;
            }

            QPushButton#resultBrowserButton:hover {
                background: #EAEAEA;
                border-color: #AAAAAA;
            }

            QPushButton#resultBrowserButton:pressed {
                background: #DEDEDE;
            }

            QPushButton#resultBrowserBackButton {
                color: #222222;
                background: #F2F2F2;
                border: 1px solid #D0D0D0;
                border-radius: 7px;
                min-height: 28px;
                padding: 2px 9px;
                font-size: 8px;
                font-weight: 600;
            }

            QPushButton#resultBrowserBackButton:hover {
                background: #E6E6E6;
                border-color: #AAAAAA;
            }

            QFrame#mainProtocolPanel {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 5px;
            }

            QLabel#mainProtocolTitle {
                color: #444444;
                font-size: 9px;
                font-weight: 700;
                letter-spacing: 1px;
            }

            QPlainTextEdit#mainProtocolLog {
                color: #202020;
                background: #FAFAFA;
                border: 1px solid #E0E0E0;
                border-radius: 8px;
                padding: 5px 7px;
                font-family: Consolas;
                font-size: 10px;
            }

            QPushButton#protocolClearButton {
                color: #333333;
                background: #F3F3F3;
                border: 1px solid #D0D0D0;
                border-radius: 5px;
                padding: 0px;
                font-size: 9px;
            }

            QPushButton#protocolClearButton:hover {
                background: #E8E8E8;
                border-color: #B8B8B8;
            }

            QFrame#loadControlFrame {
                background: transparent;
                border: none;
            }

            QFrame#loadControlFrame QPushButton {
                min-height: 0px;
                padding: 2px 7px;
                font-size: 10px;
                font-weight: 600;
                border-radius: 7px;
            }

            QFrame#loadControlFrame QLabel {
                color: #303030;
                font-size: 9px;
            }

            QFrame#loadControlFrame QLineEdit#loadSpeedEdit {
                background: #FFFFFF;
                color: #202020;
                border: 1px solid #C9C9C9;
                border-radius: 7px;
                padding: 0px 4px;
                font-size: 10px;
                font-weight: 600;
                min-height: 34px;
                max-height: 34px;
            }

            QFrame#loadControlFrame QLineEdit#loadSpeedEdit:focus {
                border: 1px solid #A8A8A8;
            }

            QFrame#loadControlFrame QSlider::groove:horizontal {
                height: 4px;
                background: #D4D4D4;
                border-radius: 2px;
            }

            QFrame#loadControlFrame QSlider::handle:horizontal {
                width: 12px;
                margin: -4px 0;
                border-radius: 6px;
            }

            QDialog#settingsDialog {
                background: #FFFFFF;
                color: #111111;
            }

            QDialog#settingsDialog QScrollArea,
            QDialog#settingsDialog QWidget#analysisDialogForm {
                background: #FFFFFF;
                border: none;
            }

            QDialog#settingsDialog QLabel {
                color: #111111;
                background: transparent;
            }

            QDialog#settingsDialog QFrame#panelCard {
                background: #FFFFFF;
                border: 1px solid #D2D2D2;
                border-radius: 14px;
            }

            QDialog#settingsDialog QLineEdit {
                background: #FFFFFF;
                color: #111111;
                border: 1px solid #C9C9C9;
                border-radius: 10px;
                padding: 8px 12px;
                selection-background-color: #E4E4E4;
                selection-color: #202020;
            }

            QDialog#settingsDialog QCheckBox {
                color: #111111;
                background: transparent;
                spacing: 10px;
            }

            QDialog#settingsDialog QPushButton {
                background: #F4F4F4;
                color: #111111;
                border: 1px solid #C8C8C8;
                border-radius: 10px;
                padding: 8px 14px;
                font-weight: 600;
            }

            QDialog#settingsDialog QPushButton:hover {
                background: #EAEAEA;
                border-color: #AFAFAF;
            }

            QDialog#settingsDialog QPushButton:pressed {
                background: #DDDDDD;
            }

            QDialog#settingsDialog QPushButton#settingsCloseButton {
                background: #FFFFFF;
                color: #111111;
                border: 1px solid #BFBFBF;
                border-radius: 10px;
                font-weight: 650;
            }

            QDialog#settingsDialog QPushButton#settingsCloseButton:hover {
                background: #F2F2F2;
            }


            QWidget#modelPage,
            QWidget#modalPage,
            QWidget#analysisPage {
                background: #EDEDED;
            }

            QLabel#pageTitle {
                color: #111111;
                font-size: 25px;
                font-weight: 700;
            }

            QFrame#sidebar {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 18px;
            }

            QScrollArea#sidebarScroll {
                background: #FFFFFF;
                border: none;
            }

            QScrollArea#sidebarScroll > QWidget > QWidget {
                background: transparent;
            }

            QScrollArea#sidebarScroll QScrollBar:vertical {
                width: 9px;
                background: #F0F0F0;
            }
            QScrollArea#sidebarScroll QScrollBar::handle:vertical {
                background: #B5B5B5;
                min-height: 24px;
                border-radius: 4px;
            }
            QScrollArea#sidebarScroll QScrollBar:horizontal {
                height: 9px;
                background: #F0F0F0;
            }
            QScrollArea#sidebarScroll QScrollBar::handle:horizontal {
                background: #B5B5B5;
                min-width: 24px;
                border-radius: 4px;
            }

            QWidget#workspace {
                background: #EDEDED;
            }

            QWidget#setupPage {
                background: #EDEDED;
            }

            QFrame#workflowStrip {
                background: #171717;
                border-bottom: 1px solid #333333;
            }

            QFrame#workflowStep {
                background: #292929;
                border: 1px solid #444444;
                border-radius: 10px;
            }

            QLabel#workflowNumber {
                color: #FFFFFF;
                background: #C8102E;
                border-radius: 14px;
                font-size: 12px;
                font-weight: 700;
            }

            QLabel#workflowTitle {
                color: #FFFFFF;
                font-size: 10px;
                font-weight: 700;
            }

            QLabel#workflowSubtitle {
                color: #C9C9C9;
                font-size: 9px;
            }

            QTabWidget#analysisTabs::pane {
                border: none;
                background: transparent;
            }

            QTabWidget#analysisTabs QTabBar::tab {
                background: #D8D8D8;
                color: #202020;
                border: none;
                border-bottom: 3px solid transparent;
                min-width: 150px;
                padding: 10px 18px;
                font-weight: 650;
            }

            QTabWidget#analysisTabs QTabBar::tab:selected {
                background: #FFFFFF;
                color: #000000;
                border-bottom: 3px solid #C8102E;
            }

            QTabWidget#mainTabs::pane {
                border: none;
                background: #EDEDED;
            }

            QTabWidget#mainTabs QTabBar::tab {
                background: #D8D8D8;
                color: #202020;
                border: none;
                border-bottom: 3px solid transparent;
                min-width: 250px;
                padding: 12px 24px;
                font-weight: 650;
            }

            QTabWidget#mainTabs QTabBar::tab:selected {
                background: #FFFFFF;
                color: #000000;
                border-bottom: 3px solid #C8102E;
            }

            QTabWidget#mainTabs QTabBar::tab:hover:!selected {
                background: #C8C8C8;
                color: #000000;
                border-bottom: 3px solid #777777;
            }

            QTableWidget {
                background: #FFFFFF;
                alternate-background-color: #F3F3F3;
                color: #111111;
                gridline-color: #D8D8D8;
                border: 1px solid #D0D0D0;
                border-radius: 8px;
                selection-background-color: #E4E4E4;
                selection-color: #202020;
            }

            QTableWidget::item:hover:!selected { background: #EEEEEE; color: #202020; }
            QTableWidget::item:selected { background: #E4E4E4; color: #202020; }
            QHeaderView::section {
                background: #363636;
                color: #FFFFFF;
                border: none;
                border-right: 1px solid #555555;
                padding: 8px;
                font-weight: 700;
            }

            QFrame#methodPanel {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 18px;
            }

            QFrame#fixedPreviewCard {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 5px;
            }

            QSplitter#mainSplitter::handle {
                background: #D8D8D8;
                margin: 8px 2px;
                border-radius: 2px;
            }

            QSplitter#mainSplitter::handle:hover {
                background: #B8B8B8;
            }

            QSplitter#sidebarSplitter::handle {
                background: #D8D8D8;
                margin: 2px 8px;
                border-radius: 2px;
            }

            QSplitter#sidebarSplitter::handle:hover {
                background: #B8B8B8;
            }


            QTabWidget#reportTabs::pane {
                border: 1px solid #D6D6D6;
                background: #FFFFFF;
                border-radius: 12px;
            }

            QTabWidget#reportTabs QTabBar::tab {
                background: #D8D8D8;
                color: #202020;
                border: none;
                border-bottom: 3px solid transparent;
                min-width: 120px;
                padding: 9px 16px;
                font-weight: 650;
            }

            QTabWidget#reportTabs QTabBar::tab:selected {
                background: #FFFFFF;
                color: #000000;
                border-bottom: 3px solid #C8102E;
            }

            QFrame#trainInfoPanel {
                background: #FFFFFF;
                border: 1px solid #D0D0D0;
                border-radius: 18px;
            }

            QPushButton#helpIconButton {
                background: #FFFFFF;
                color: #111111;
                border: 1px solid #C8C8C8;
                border-radius: 17px;
                font-size: 16px;
                font-weight: 700;
                padding: 0px;
            }

            QPushButton#helpIconButton:hover {
                background: #F2F2F2;
                border-color: #AFAFAF;
            }

            QPushButton#helpIconButton:pressed {
                background: #E5E5E5;
            }

            QLabel#trainInfoKey {
                color: #555555;
                font-size: 11px;
                font-weight: 600;
            }

            QLabel#trainInfoValue {
                color: #111111;
                font-size: 12px;
                font-weight: 700;
            }

            QLabel#methodTitle {
                color: #111111;
                font-size: 24px;
                font-weight: 700;
            }

            QLabel#methodText {
                color: #555555;
                font-size: 12px;
                line-height: 1.5;
            }

            QFrame#methodStage {
                background: #F3F3F3;
                border: 1px solid #D8D8D8;
                border-radius: 12px;
            }

            QFrame#analysisModeCard {
                background: #F3F3F3;
                border: 1px solid #D0D0D0;
                border-radius: 12px;
            }

            QLabel#analysisModeTitle {
                color: #C8102E;
                font-size: 12px;
                font-weight: 750;
            }

            QLabel#analysisModeText {
                color: #444444;
                font-size: 10px;
            }

            QPushButton#fineButton {
                color: #FFFFFF;
                background: #222222;
                border: 1px solid #222222;
                font-weight: 700;
            }

            QPushButton#fineButton:hover {
                background: #3A3A3A;
                border-color: #555555;
            }

            QLabel#methodBadge {
                color: #FFFFFF;
                background: #C8102E;
                border-radius: 15px;
                font-weight: 700;
            }

            QLabel#methodStageTitle {
                color: #171717;
                font-size: 14px;
                font-weight: 700;
            }

            QLabel#methodStageRange {
                color: #C8102E;
                font-size: 11px;
                font-weight: 600;
            }

            QLabel#methodStageText {
                color: #666666;
                font-size: 10px;
            }

            QLabel#methodNote {
                color: #6F0A1B;
                background: #FCE8EC;
                border: 1px solid #E7A3AF;
                border-radius: 10px;
                padding: 11px;
                font-size: 10px;
            }

            QLabel#sectionLabel {
                color: #000000;
                font-size: 11px;
                font-weight: 700;
                letter-spacing: 1px;
            }

            QFrame#inputCard,
            QFrame#panelCard,
            QFrame#resultCard {
                background: #FFFFFF;
                border: 1px solid #D6D6D6;
                border-radius: 16px;
            }

            QLabel#panelTitle,
            QLabel#summaryTitle,
            QLabel#summaryValue,
            QLabel#resultTitle,
            QLabel#resultValue,
            QLabel#resultUnit,
            QLabel#statusLabel {
                color: #000000;
            }

            QLabel#panelTitle {
                font-size: 15px;
                font-weight: 700;
            }

            QLabel#modalStatusLabel {
                color: #444444;
                background: #F2F2F2;
                border: 1px solid #D4D4D4;
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 10px;
            }

            QDialog#workflowDialog {
                background: #ECECEC;
            }

            QFrame#dialogHeaderCard {
                background: #FFFFFF;
                border: 1px solid #D2D2D2;
                border-radius: 10px;
            }

            QLabel#dialogSectionTitle {
                color: #111111;
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }

            QDialog#workflowDialog QTableWidget {
                background: #FFFFFF;
                alternate-background-color: #F7F7F7;
                color: #111111;
                border: 1px solid #D4D4D4;
                border-radius: 8px;
                gridline-color: #E2E2E2;
                selection-background-color: #E7E7E7;
                selection-color: #111111;
            }

            QDialog#workflowDialog QHeaderView::section {
                background: #363636;
                color: #FFFFFF;
                border: none;
                border-right: 1px solid #D7D7D7;
                border-bottom: 1px solid #D0D0D0;
                padding: 7px 8px;
                font-weight: 650;
            }

            QLabel#summaryValue {
                font-weight: 600;
            }

            QFrame#resultCard:hover {
                background: #FAFAFA;
                border-color: #B8B8B8;
            }

            QFrame#resultCard[selected="true"] {
                background: #F8F8F8;
                border: 1px solid #9A9A9A;
            }

            QLabel#resultStepLabel {
                color: #4F4F4F;
                font-size: 11px;
                font-weight: 600;
            }

            QLabel#resultTitle {
                font-size: 10px;
                font-weight: 650;
            }

            QLabel#resultValue {
                font-size: 20px;
                font-weight: 700;
            }

            QLabel#resultUnit {
                font-size: 9px;
            }

            QLabel#resultDetail {
                color: #777777;
                font-size: 9px;
                font-weight: 500;
            }

            QScrollArea#resultsScroll {
                background: transparent;
                border: none;
            }

            QScrollArea#resultsScroll > QWidget > QWidget {
                background: transparent;
            }

            QLineEdit,
            QComboBox,
            QDoubleSpinBox,
            QSpinBox,
            QPlainTextEdit {
                background: #F7F7F7;
                color: #000000;
                border: 1px solid #D4D4D4;
                border-radius: 10px;
                selection-background-color: #E4E4E4;
                selection-color: #202020;
            }

            QLineEdit,
            QComboBox,
            QDoubleSpinBox,
            QSpinBox {
                /* 40 px content + 1 px border oben/unten = 42 px Gesamt.
                   Verhindert das Abschneiden der unteren Rahmenlinie. */
                min-height: 40px;
                max-height: 40px;
                padding-top: 0px;
                padding-bottom: 0px;
                padding-left: 14px;
                font-size: 14px;
            }

            QComboBox {
                padding-right: 38px;
            }

            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 36px;
                border: none;
            }

            QDoubleSpinBox,
            QSpinBox {
                padding-right: 42px;
            }

            QAbstractSpinBox QLineEdit {
                border: none; background: transparent; padding: 0px;
                min-height: 0px; max-height: 16777215px;
            }
            QAbstractSpinBox QLineEdit:focus {
                border: none; background: transparent;
            }

            QPlainTextEdit {
                padding: 9px;
            }

            QLineEdit:focus,
            QComboBox:focus,
            QDoubleSpinBox:focus,
            QSpinBox:focus,
            QPlainTextEdit:focus {
                border: 1px solid #8F8F8F;
                background: #FFFFFF;
            }

            QComboBox#resultDisplacementCombo {
                min-height: 30px;
                max-height: 30px;
                padding-left: 10px;
                padding-right: 30px;
                font-size: 11px;
                border-radius: 8px;
                background: #F7F7F7;
            }

            QComboBox#resultDisplacementCombo::drop-down {
                width: 28px;
            }

            QComboBox QAbstractItemView {
                background: #FFFFFF;
                color: #000000;
                selection-background-color: #E4E4E4;
                selection-color: #202020;
                border: 1px solid #D4D4D4;
            }

            QCheckBox {
                background: transparent;
                color: #202020;
                spacing: 9px;
                font-size: 12px;
                font-weight: 500;
                padding: 3px 0px;
            }

            QCheckBox:hover {
                color: #000000;
            }

            QCheckBox:disabled {
                color: #888888;
            }

            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border: 1px solid #8E8E8E;
                border-radius: 3px;
                background: #FFFFFF;
            }

            QCheckBox::indicator:hover {
                border-color: #555555;
                background: #FAFAFA;
            }

            QCheckBox::indicator:checked {
                background: #FFFFFF;
                border: 1px solid #5F5F5F;
            }

            /* Ergebnisoptionen: deutlich sichtbares Kontrollfeld. */
            QCheckBox#resultOptionCheckBox {
                min-height: 24px;
                padding: 1px 0px;
            }

            QLabel#inputHintLabel {
                color: #666666;
                font-size: 10px;
                padding: 0px 2px 2px 2px;
            }

            QPushButton#trainSelectButton {
                min-width: 118px;
                max-width: 118px;
                min-height: 40px;
                max-height: 40px;
                padding: 0px 14px;
                background: #F7F7F7;
                color: #000000;
                border: 1px solid #D4D4D4;
                border-radius: 10px;
                font-size: 14px;
                font-weight: 500;
            }

            QPushButton#trainSelectButton:hover {
                background: #FFFFFF;
                border-color: #B8B8B8;
            }

            QMenu#reportModeMenu {
                background: #F7F7F7;
                color: #111111;
                border: 1px solid #C8C8C8;
                border-radius: 7px;
                padding: 5px;
            }

            QMenu#reportModeMenu::item {
                min-width: 190px;
                padding: 8px 14px;
                border-radius: 5px;
            }

            QMenu#reportModeMenu::item:selected {
                background: #E8E8E8;
            }

            QMenu#reportModeMenu::item:disabled {
                color: #9A9A9A;
            }

            QMenu#resultSelectionMenu {
                background: #FFFFFF;
                color: #111111;
                border: 1px solid #CFCFCF;
                border-radius: 8px;
                padding: 5px;
                font-size: 11px;
            }

            QMenu#resultSelectionMenu::item {
                padding: 7px 22px 7px 10px;
                border-radius: 6px;
            }

            QMenu#resultSelectionMenu::item:selected {
                background: #F0F0F0;
                color: #111111;
            }

            QLabel#settingsDialogInfo {
                color: #555555;
                font-size: 11px;
                line-height: 1.3;
            }

            QPushButton#resultMiniButton {
                min-width: 0px;
                min-height: 0px;
                max-height: 28px;
                padding: 2px 7px;
                border-radius: 7px;
                font-size: 10px;
                font-weight: 600;
            }

            QPushButton {
                background: #EFEFEF;
                color: #000000;
                border: 1px solid #D0D0D0;
                border-radius: 10px;
                padding: 10px 13px;
                font-weight: 600;
            }

            QPushButton:hover {
                background: #E2E2E2;
                border-color: #B8B8B8;
            }

            QPushButton:pressed {
                background: #D3D3D3;
            }

            QPushButton:disabled {
                color: #000000;
                color: #8A8A8A;
                background: #F3F3F3;
                border-color: #E5E5E5;
            }

            QPushButton#accentButton {
                color: #FFFFFF;
                background: #C8102E;
                border: 1px solid #A50E27;
                font-size: 13px;
                font-weight: 700;
            }

            QPushButton#accentButton:hover {
                background: #A50E27;
                border-color: #820B1F;
            }

            QPushButton#primaryButton {
                background: #FFFFFF;
                color: #000000;
                border: 1px solid #C8C8C8;
            }

            QPushButton#primaryButton:hover {
                background: #F2F2F2;
                border-color: #AFAFAF;
            }

            QPushButton#primaryButton:pressed {
                background: #E5E5E5;
            }

            QPlainTextEdit {
                font-family: Consolas;
                font-size: 11px;
            }

            QFrame#statusBarFrame {
                background: #F7F7F7;
                border-top: 1px solid #D8D8D8;
            }

            QFrame#statusBarFrame QPushButton#statusTasksButton {
                padding: 3px 9px;
                border-radius: 5px;
                font-weight: normal;
            }

            QProgressBar {
                background: #EAEAEA;
                color: #000000;
                border: 1px solid #D2D2D2;
                border-radius: 7px;
                text-align: center;
                min-height: 20px;
            }
            QProgressBar::chunk {
                background: #D6D6D6;
                border-radius: 6px;
            }
            """
        )


def create_application() -> QApplication:
    app = QApplication.instance()

    if app is None:
        app = QApplication(sys.argv)

    app.setApplicationName("BridgeTool")
    app.setOrganizationName("BridgeTool Project")

    return app


def run_gui() -> int:
    app = create_application()
    window = BridgeToolWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run_gui())
