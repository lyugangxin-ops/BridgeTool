"""Selection and MAPDL audit dialogs for the verified FE mesh variants.

The selection view intentionally contains only the requested controls and
preview numbers. The audit/progress dialog keeps its operational explanation
because it is shown *after* the user starts a solver audit.
"""
from pathlib import Path
from PySide6.QtCore import QThread, QTimer, Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QProgressBar, QPushButton, QVBoxLayout,
)
from PySide6.QtCore import QLocale
from input_controls import NoWheelSpinBox
from models.mesh_variant import create_verified_variant


# BridgeTool uses light content dialogs even when Windows is in dark mode.
# Give these two dialogs a full, self-contained palette and style so a dark
# native QDialog background never clashes with white labels and tables.
def _apply_mesh_light_theme(dialog: QDialog, object_name: str) -> None:
    dialog.setObjectName(object_name)
    dialog.setFont(QFont('Segoe UI', 10))
    palette = dialog.palette()
    for role, colour in (
        (QPalette.Window, '#FFFFFF'),
        (QPalette.WindowText, '#202020'),
        (QPalette.Base, '#FFFFFF'),
        (QPalette.AlternateBase, '#F7F7F7'),
        (QPalette.Text, '#202020'),
        (QPalette.Button, '#F4F4F4'),
        (QPalette.ButtonText, '#202020'),
        (QPalette.Highlight, '#E4E4E4'),
        (QPalette.HighlightedText, '#202020'),
    ):
        palette.setColor(role, QColor(colour))
    dialog.setPalette(palette)
    dialog.setStyleSheet('''
        QDialog#meshVariantSelection, QDialog#meshVariantProgress {
            background-color: #FFFFFF;
            color: #202020;
        }
        QDialog#meshVariantSelection QLabel,
        QDialog#meshVariantProgress QLabel {
            background-color: transparent;
            color: #202020;
            border: none;
            font-family: "Segoe UI";
            font-size: 13px;
        }
        QDialog#meshVariantSelection QFrame#meshComparison {
            background-color: #F7F7F7;
            border: 1px solid #DADADA;
            border-radius: 7px;
        }
        QDialog#meshVariantSelection QFrame#meshComparison QLabel {
            background-color: transparent;
            color: #202020;
            border: none;
        }
        QDialog#meshVariantSelection QSpinBox#meshDivisions {
            background-color: #FFFFFF;
            color: #202020;
            border: 1px solid #C9C9C9;
            border-radius: 8px;
            min-height: 36px;
            max-height: 36px;
            padding-left: 10px;
            padding-right: 28px;
            font-family: "Segoe UI";
            font-size: 13px;
        }
        QDialog#meshVariantSelection QSpinBox#meshDivisions:focus {
            border-color: #888888;
        }
        QDialog#meshVariantSelection QSpinBox#meshDivisions QLineEdit {
            background: transparent;
            color: #202020;
            border: none;
            padding: 0px;
            min-height: 0px;
            max-height: 16777215px;
        }
        QDialog#meshVariantSelection QPushButton {
            background-color: #F4F4F4;
            color: #202020;
            border: 1px solid #C9C9C9;
            border-radius: 7px;
            min-height: 27px;
            padding: 7px 14px;
            font-family: "Segoe UI";
            font-size: 13px;
            font-weight: 500;
        }
        QDialog#meshVariantSelection QPushButton:hover {
            background-color: #EAEAEA;
            border-color: #B5B5B5;
        }
        QDialog#meshVariantSelection QPushButton:pressed {
            background-color: #DCDCDC;
        }
        QDialog#meshVariantProgress QProgressBar {
            background-color: #F2F2F2;
            color: #202020;
            border: 1px solid #D4D4D4;
            border-radius: 5px;
            min-height: 13px;
        }
        QDialog#meshVariantProgress QProgressBar::chunk {
            background-color: #888888;
            border-radius: 4px;
        }
    ''')


class MeshVariantSelection(QDialog):
    """Compact mesh refinement dialog; no development notes in the UI."""

    ORIGINAL_BEAMS = 1401
    ORIGINAL_NODES_ESTIMATE = 2421

    def __init__(self, parent=None, *, original_beams=1401, original_nodes=2421):
        super().__init__(parent)
        self.original_beams = original_beams
        self.original_nodes = original_nodes
        self.setWindowTitle('FE-Netz / Vernetzung')
        _apply_mesh_light_theme(self, 'meshVariantSelection')
        self.setMinimumWidth(440)
        self.setModal(True)
        self._number_locale = QLocale(QLocale.German, QLocale.Germany)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 17, 15, 13)
        layout.setSpacing(17)

        heading = QLabel('FE-Netz verfeinern', self)
        heading.setStyleSheet('font-size: 15px; font-weight: 600; color: #202020;')
        layout.addWidget(heading)

        control_row = QHBoxLayout()
        control_row.setSpacing(12)
        control_row.addWidget(QLabel('Elemente je geometrischer Linie', self))
        control_row.addStretch(1)
        self.division_spin = NoWheelSpinBox(self)
        self.division_spin.setObjectName('meshDivisions')
        self.division_spin.setRange(2, 4)
        self.division_spin.setValue(4)
        self.division_spin.setSuffix('')  # No technical notation such as (h/4).
        self.division_spin.setMinimumWidth(115)
        self.division_spin.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        control_row.addWidget(self.division_spin)
        layout.addLayout(control_row)

        comparison = QFrame(self)
        comparison.setObjectName('meshComparison')
        grid = QGridLayout(comparison)
        grid.setContentsMargins(13, 11, 13, 11)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(9)
        grid.addWidget(QLabel('Original', self), 0, 1, Qt.AlignRight)
        grid.addWidget(QLabel('Variante (Soll)', self), 0, 2, Qt.AlignRight)
        grid.addWidget(QLabel('Balkenelemente', self), 1, 0)
        grid.addWidget(QLabel('Knoten', self), 2, 0)
        self.original_beams_label = QLabel(self._format(self.original_beams), self)
        self.original_nodes_label = QLabel('ca. ' + self._format(self.original_nodes) if self.original_nodes is not None else 'nach Prüfung', self)
        self.variant_beams_label = QLabel(self)
        self.variant_nodes_label = QLabel(self)
        for row, col, widget in (
            (1, 1, self.original_beams_label),
            (2, 1, self.original_nodes_label),
            (1, 2, self.variant_beams_label),
            (2, 2, self.variant_nodes_label),
        ):
            widget.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(widget, row, col)
        grid.setColumnStretch(0, 1)
        layout.addWidget(comparison)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.cancel_button = QPushButton('Abbrechen', self)
        self.cancel_button.clicked.connect(self.reject)
        self.create_button = QPushButton('Netz erstellen', self)
        self.create_button.setObjectName('meshCreateButton')
        self.create_button.setDefault(False)
        self.create_button.setAutoDefault(False)
        # Both footer buttons use the same neutral, light theme.
        self.create_button.clicked.connect(self.accept)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.create_button)
        layout.addLayout(footer)
        self.division_spin.valueChanged.connect(self._update_preview)
        self._update_preview(4)

    def _format(self, value: int) -> str:
        return self._number_locale.toString(int(value))

    def _update_preview(self, divisions: int) -> None:
        self.variant_beams_label.setText(self._format(self.original_beams * divisions))
        # Approximate node count shown in the original UI. Actual counts are
        # verified against the MAPDL audit after creating the candidate mesh.
        if self.original_nodes is None:
            self.variant_nodes_label.setText('nach Prüfung')
        else:
            estimated_nodes = self.original_nodes + (divisions - 1) * (2 * self.original_beams)
            self.variant_nodes_label.setText('ca. ' + self._format(estimated_nodes))

    def divisions(self) -> int:
        return self.division_spin.value()


class MeshVariantWorker(QThread):
    def __init__(self, source, divisions, parent_dir, parent=None):
        super().__init__(parent)
        self.source = Path(source)
        self.divisions = divisions
        self.parent_dir = Path(parent_dir)
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = create_verified_variant(self.source, self.divisions, self.parent_dir)
        except Exception as exc:
            self.error = str(exc)


class MeshVariantProgress(QDialog):
    def __init__(self, source, divisions, parent_dir, parent=None):
        super().__init__(parent)
        self.setWindowTitle('FE-Netz prüfen')
        _apply_mesh_light_theme(self, 'meshVariantProgress')
        self.setWindowFlag(Qt.WindowCloseButtonHint, False)
        self.setModal(True)
        layout = QVBoxLayout(self)
        label = QLabel('MAPDL vernetzt das Original und die Netzvariante.\nElementzahlen sowie Lager und MASS21-Anbindungen werden modellabhängig geprüft.\nEs werden keine Lastfälle berechnet.')
        label.setWordWrap(True)
        self.setMinimumWidth(420)
        layout.addWidget(label)
        progress = QProgressBar(self)
        progress.setRange(0, 0)
        layout.addWidget(progress)
        self.worker = MeshVariantWorker(source, divisions, parent_dir, self)
        self.worker.finished.connect(self.accept)
        QTimer.singleShot(0, self.worker.start)

    def reject(self):
        # Do not destroy a running solver thread by closing the dialog.
        if self.worker.isFinished():
            super().reject()

    def closeEvent(self, event):
        if not self.worker.isFinished():
            event.ignore()
        else:
            super().closeEvent(event)
