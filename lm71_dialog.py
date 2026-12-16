"""Separate LM71 workflow: no speed field or HSLM case state is reused."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea,
    QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QAbstractItemView, QWidget,
)
from message_dialogs import MessageBox as QMessageBox

from workflow_widgets import WorkflowComboBox, themed_spin_box
from models.lm71 import LM71Request, dynamic_factor, run_lm71, validate
from models.lm71_sections import parse_sections
from models.lm71_lastfalls import list_lastfalls, selection_values
from models.mapdl_runner import (
    bridge_tool_analysis_stop_requested, clear_bridge_tool_analysis_stop,
    request_bridge_tool_mapdl_stop,
)


class LM71Worker(QObject):
    progress = Signal(str, int)
    succeeded = Signal(dict)
    failed = Signal(str)
    done = Signal()

    def __init__(self, request: LM71Request, *, prepare=None) -> None:
        super().__init__()
        self.request = request
        self.prepare = prepare

    @Slot()
    def run(self) -> None:
        try:
            if self.prepare is not None:
                self.request = self.prepare(lambda msg,p: self.progress.emit("RST-Auswertung: " + msg, int(p)), bridge_tool_analysis_stop_requested)
                if bridge_tool_analysis_stop_requested():
                    raise InterruptedError('LM71-Lauf abgebrochen.')
                self.succeeded.emit(run_lm71(self.request, lambda msg,p: self.progress.emit("LM71-Berechnung: " + msg, int(p))))
            else:
                self.succeeded.emit(run_lm71(self.request, self.progress.emit))
        except Exception as exc:
            message = "LM71-Lauf abgebrochen. Kein vollständiges Ergebnis." if (
                bridge_tool_analysis_stop_requested()) else str(exc)
            self.failed.emit(message)
        finally:
            self.done.emit()


class LM71Dialog(QDialog):
    def __init__(self, parent, *, model: str, output: str, track: str,
                 executable: Path, processors: int, model_nodes: tuple[int, ...] = ()) -> None:
        super().__init__(parent)
        # The shared GUI stylesheet scopes its dialog surface and table
        # palette to this name (also used by the modal-analysis dialogs).
        self.setObjectName("workflowDialog")
        self.setWindowTitle("LM71 – statische Wanderlast")
        from window_controls import native_window_controls
        native_window_controls(self)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumWidth(720)
        self.resize(860, min(920, self.screen().availableGeometry().height() - 48))
        self.model, self.output = model, output
        self.executable, self.processors = executable, processors
        self.thread: QThread | None = None
        self.worker: LM71Worker | None = None
        self.result_directory: str | None = None
        self.excel_file: Path | None = None
        self.hslm_rsts: tuple[Path, ...] = ()
        self.hslm_cases = ()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        header = QFrame()
        header.setObjectName("dialogHeaderCard")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(4)
        title = QLabel("LM71 – statische Wanderlast")
        title.setObjectName("dialogSectionTitle")
        header_layout.addWidget(title)
        info = QLabel("4 × 250 kN · Abstand 1,6 m · außen 80 kN/m je Gleis · ohne Fahrgeschwindigkeit")
        info.setWordWrap(True)
        header_layout.addWidget(info)
        model_label = QLabel("Modell: " + (Path(model).name if model else "nicht ausgewählt"))
        model_label.setTextFormat(Qt.TextFormat.PlainText)
        model_label.setWordWrap(True)
        header_layout.addWidget(model_label)
        layout.addWidget(header)

        settings = QFrame()
        settings.setObjectName("panelCard")
        form = QFormLayout(settings)
        form.setContentsMargins(14, 12, 14, 12)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        settings_scroll = QScrollArea()
        settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        settings_scroll.setMinimumHeight(155)
        settings_scroll.verticalScrollBar().setStyleSheet("""
            QScrollBar:vertical { background: #eeeeee; width: 11px; margin: 0; }
            QScrollBar::handle:vertical { background: #9ca4ad; min-height: 28px; border-radius: 5px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
        """)
        settings_scroll.setWidget(settings)
        layout.addWidget(settings_scroll, 1)
        self.track = WorkflowComboBox()
        from models.track_detection import track_items
        for label, key, tooltip in track_items(model):
            self.track.addItem(label, key)
            self.track.setItemData(self.track.count()-1, tooltip, Qt.ToolTipRole)
        self.track.setCurrentIndex(max(0, self.track.findData(track)))
        form.addRow("Gleis:", self.track)
        self.nodes = QLineEdit(", ".join(str(n) for n in model_nodes))
        self.nodes.setPlaceholderText("z. B. 662, 2134")
        form.addRow("Kontrollknoten (UZ):", self.nodes)
        self.dx = themed_spin_box()
        self.dx.setRange(0.001, 20.0)
        self.dx.setDecimals(3)
        self.dx.setValue(0.25)
        self.dx.setSingleStep(0.05)
        self.dx.setSuffix(" m")
        form.addRow("Ortsinkrement Δs:", self.dx)
        self.mode = WorkflowComboBox()
        self.mode.addItem("Direkt: äußere Bereiche voll belastet", "direct")
        self.mode.addItem("Einflusslinie: ungünstige Streckenlastabschnitte (linear)", "influence")
        form.addRow("Auswertung:", self.mode)
        self.alpha = themed_spin_box()
        self.alpha.setRange(0.01, 10)
        self.alpha.setDecimals(3)
        self.alpha.setValue(1.0)
        form.addRow("Klassifizierungsfaktor α:", self.alpha)
        self.phi = WorkflowComboBox()
        self.phi.addItem("Kein Schwingbeiwert (Φ = 1)", 0)
        self.phi.addItem("Φ₂ aus LΦ", 2)
        self.phi.addItem("Φ₃ aus LΦ", 3)
        form.addRow("Schwingbeiwert:", self.phi)
        self.length = themed_spin_box()
        self.length.setRange(0, 9999)
        self.length.setDecimals(3)
        self.length.setSpecialValueText("Nicht festgelegt")
        self.length.setSuffix(" m")
        self.length.setEnabled(False)
        self.phi.currentIndexChanged.connect(self._update_factor)
        form.addRow("Maßgebende Länge LΦ:", self.length)
        self.hslm = QLineEdit()
        self.hslm.setPlaceholderText("Optional, Reihenfolge der Knoten; z. B. 23,909; 26,777")
        form.addRow("HSLM-Absenkung [mm]:", self.hslm)

        vm_settings = QFrame()
        vm_settings.setObjectName("panelCard")
        vm_form = QFormLayout(vm_settings)
        vm_form.setContentsMargins(14, 9, 14, 9)
        vm_form.setHorizontalSpacing(16)
        vm_form.setVerticalSpacing(6)
        vm_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.addWidget(vm_settings)
        vm_title = QLabel("Schnittgrößen V/M")
        vm_title.setObjectName("dialogSectionTitle")
        vm_form.addRow(vm_title)
        self.sections = QLineEdit()
        self.sections.setPlaceholderText("Element-ID:I; Element-ID:J (leer = ohne V/M)")
        self.sections.setToolTip("Elementnummer statt Knotennummer. I und J sind die Elementenden. Für V/M Direkt wählen.")
        vm_form.addRow("Balkenschnitte:", self.sections)
        rst_buttons = QWidget()
        rst_layout = QHBoxLayout(rst_buttons)
        rst_layout.setContentsMargins(0, 0, 0, 0)
        self.case_button = QPushButton("Lastfälle wählen …")
        self.case_button.clicked.connect(self._pick_cases)
        self.rst_button = QPushButton("RST wählen …")
        self.rst_button.clicked.connect(self._pick_rsts)
        self.rst_clear = QPushButton("Auswahl löschen")
        self.rst_clear.clicked.connect(self._clear_rsts)
        self.rst_clear.setEnabled(False)
        self.rst_label = QLabel("Optional · für HSLM-Vergleich")
        rst_layout.addWidget(self.case_button)
        rst_layout.addWidget(self.rst_button)
        rst_layout.addWidget(self.rst_clear)
        rst_layout.addWidget(self.rst_label, 1)
        vm_form.addRow("HSLM transient:", rst_buttons)
        self.inputs = (self.track, self.nodes, self.dx, self.mode, self.alpha, self.phi, self.hslm,
                       self.sections, self.case_button, self.rst_button, self.rst_clear)
        scope = QLabel("Ein Gleis. V/M: direkte Auswertung in lokalen Balkenachsen. Nur HSLM-RST "
                       "vom selben Modell und Gleis wählen. α und Φ gelten für den gesamten Lauf. "
                       "Kein vollständiger Normnachweis.")
        scope.setWordWrap(True)
        layout.addWidget(scope)

        self.status = QLabel("Bereit. Ergebnisdateien werden in einem eigenen LM71-Ordner gespeichert.")
        self.status.setWordWrap(True)
        self.status.setObjectName("modalStatusLabel")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.bar = QProgressBar()
        layout.addWidget(self.status)
        layout.addWidget(self.bar)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ("Knoten", "1. Achse x [m]", "LM71 stat. [mm]", "α · Φ · LM71 [mm]", "HSLM / LM71 skaliert"))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(92)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("lm71ResultTabs")
        self.tabs.setStyleSheet("""
            QTabWidget#lm71ResultTabs::pane { border: 1px solid #b7bec6; background: #ffffff; }
            QTabWidget#lm71ResultTabs QTabBar::tab {
                background: #e1e6eb; color: #263644; padding: 5px 12px;
                border: 1px solid #b7bec6; margin-right: 3px;
                border-top-left-radius: 5px; border-top-right-radius: 5px;
            }
            QTabWidget#lm71ResultTabs QTabBar::tab:selected {
                background: #ffffff; color: #152c42; font-weight: bold;
                border-bottom-color: #ffffff;
            }
            QTabWidget#lm71ResultTabs QTabBar::tab:hover:!selected { background: #d1dbe5; }
        """)
        self.tabs.setMaximumHeight(230)
        self.tabs.addTab(self.table, "Absenkung UZ")
        self.comparison_table = QTableWidget(0, 7)
        self.comparison_table.setHorizontalHeaderLabels(("Lastfall", "Knoten", "1. Achse x [m]",
            "LM71 stat. [mm]", "α · Φ · LM71 [mm]", "HSLM [mm]", "HSLM / LM71 skaliert"))
        self.comparison_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.comparison_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.comparison_table.setAlternatingRowColors(True)
        self.comparison_table.verticalHeader().setVisible(False)
        self.tabs.addTab(self.comparison_table, "HSLM / LM71 UZ")
        self.vm_table = QTableWidget(0, 8)
        self.vm_table.setHorizontalHeaderLabels(("Element:Ende", "Lokal", "Extremum", "1. Achse x [m]",
            "LM71 stat.", "α · Φ · LM71", "HSLM (RST)", "HSLM / LM71 skaliert"))
        self.vm_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.vm_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.vm_table.setAlternatingRowColors(True)
        self.vm_table.verticalHeader().setVisible(False)
        self.tabs.addTab(self.vm_table, "Schnittgrößen V/M")
        layout.addWidget(self.tabs)

        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.run_button = QPushButton("LM71 berechnen")
        self.run_button.setObjectName("primaryButton")
        self.run_button.clicked.connect(self._run)
        buttons.addWidget(self.run_button)
        self.stop_button = QPushButton("Stoppen")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop)
        buttons.addWidget(self.stop_button)
        self.folder_button = QPushButton("Ergebnisordner öffnen")
        self.folder_button.setEnabled(False)
        self.folder_button.clicked.connect(self._open_folder)
        buttons.addWidget(self.folder_button)
        self.excel_button = QPushButton("Excel öffnen")
        self.excel_button.setEnabled(False)
        self.excel_button.clicked.connect(self._open_excel)
        buttons.addWidget(self.excel_button)
        buttons.addStretch()
        self.close_button = QPushButton("Schließen")
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.close_button)

    def _update_factor(self) -> None:
        self.length.setEnabled(self.thread is None and bool(self.phi.currentData()))

    def _pick_cases(self) -> None:
        try:
            cases = list_lastfalls(self.output, self.model)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "HSLM-Lastfälle", str(exc))
            return
        if not cases:
            QMessageBox.information(self, "HSLM-Lastfälle", "Keine formalen transienten HSLM-Ergebnisse im Ausgabeordner gefunden.")
            return
        dlg = QDialog(self)
        dlg.setObjectName("workflowDialog")
        dlg.setWindowTitle("HSLM-Lastfälle auswählen")
        dlg.resize(1000, 540)
        layout = QVBoxLayout(dlg)
        hint = QLabel("Mehrfachauswahl · ein Modell und ein Gleis · nur formale Ergebnisse, keine Δt-Konvergenz. "
                      "Fehlende V/M-Peaks können später manuell ergänzt werden.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        search = QLineEdit()
        search.setPlaceholderText("Lastfall filtern (z. B. A1, 169, Rayleigh, Gleis 1)")
        layout.addWidget(search)
        table = QTableWidget(len(cases), 4)
        table.setHorizontalHeaderLabels(("Lastfall", "UZ-Knoten", "V/M-Schnitte", "Hinweis"))
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2):
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        table.setColumnWidth(3, 220)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(table)
        previously = {c.rst for c in self.hslm_cases}
        for i, c in enumerate(cases):
            item = QTableWidgetItem(c.label)
            item.setToolTip(str(c.rst))
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable if not c.blocked else Qt.ItemFlag.NoItemFlags)
            item.setCheckState(Qt.CheckState.Checked if c.rst in previously and not c.blocked else Qt.CheckState.Unchecked)
            table.setItem(i, 0, item)
            table.setItem(i, 1, QTableWidgetItem(str(c.node) if c.node else "–"))
            table.setItem(i, 2, QTableWidgetItem("; ".join(f"{v.element}:{v.end}" for v in c.sections) or "–"))
            note = c.blocked or "; ".join(filter(None, ("V/M teilweise nicht verfügbar" if c.missing else "", c.model_warning)))
            note_item = QTableWidgetItem(note)
            note_item.setToolTip(note)
            table.setItem(i, 3, note_item)
        def filter_rows(text):
            terms = text.casefold().split()
            for i, c in enumerate(cases):
                table.setRowHidden(i, not all(t in c.label.casefold() for t in terms))
        search.textChanged.connect(filter_rows)
        controls = QHBoxLayout()
        select_all = QPushButton("Sichtbare auswählen")
        deselect_all = QPushButton("Auswahl löschen")
        count = QLabel()
        controls.addWidget(select_all)
        controls.addWidget(deselect_all)
        controls.addWidget(count, 1)
        layout.addLayout(controls)
        def selected():
            return tuple(c for i, c in enumerate(cases) if not c.blocked and table.item(i, 0).checkState() == Qt.CheckState.Checked)
        def update_count(*_):
            count.setText(f"{len(selected())} Lastfälle ausgewählt")
        def select_visible():
            for i, c in enumerate(cases):
                if not c.blocked and not table.isRowHidden(i):
                    table.item(i, 0).setCheckState(Qt.CheckState.Checked)
        def clear():
            for i, c in enumerate(cases):
                if not c.blocked:
                    table.item(i, 0).setCheckState(Qt.CheckState.Unchecked)
        select_all.clicked.connect(select_visible)
        deselect_all.clicked.connect(clear)
        table.itemChanged.connect(update_count)
        update_count()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Übernehmen")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Abbrechen")
        layout.addWidget(buttons)
        def accept_selection():
            try:
                selection_values(selected())
            except ValueError as exc:
                QMessageBox.warning(dlg, "HSLM-Lastfälle", str(exc))
                return
            if any(c.model_warning for c in selected()):
                answer = QMessageBox.question(dlg, "Modell prüfen", "Für mindestens einen Lastfall fehlt eine eindeutige historische Modellprüfsumme. "
                    "Bestätigen Sie, dass alle ausgewählten RSTs mit demselben unveränderten Brückenmodell berechnet wurden?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
            dlg.accept()
        buttons.accepted.connect(accept_selection)
        buttons.rejected.connect(dlg.reject)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.hslm_cases = selected()
        track, nodes, sections = selection_values(self.hslm_cases)
        self.track.setCurrentIndex(self.track.findData(track))
        self.nodes.setText(", ".join(map(str, nodes)))
        self.sections.setText("; ".join(f"{s.element}:{s.end}" for s in sections))
        if sections:
            self.mode.setCurrentIndex(self.mode.findData("direct"))
        self.hslm.clear()
        self.hslm.setPlaceholderText("Automatisch je Lastfall aus UZ-Zeitverlauf")
        self.hslm.setEnabled(False)
        self.track.setEnabled(False)
        self.hslm_rsts = tuple(c.rst for c in self.hslm_cases)
        self.rst_label.setText(f"{len(self.hslm_cases)} Lastfälle")
        self.rst_label.setToolTip("\n".join(c.label + "\n" + str(c.rst) for c in self.hslm_cases))
        self.rst_clear.setEnabled(True)
        missing = [c.label for c in self.hslm_cases if c.missing]
        self.status.setText(f"{len(self.hslm_cases)} Lastfälle · {len(nodes)} Knoten · {len(sections)} Balkenschnitte."
                            + (" V/M teilweise nicht verfügbar; ggf. Ergebnisse ergänzen." if missing else ""))
        self.status.setToolTip("\n".join(missing))

    def _reset_automatic(self) -> None:
        self.hslm_cases = ()
        self.hslm.setEnabled(True)
        self.track.setEnabled(True)
        self.hslm.setPlaceholderText("Optional, Reihenfolge der Knoten; z. B. 23,909; 26,777")

    def _pick_rsts(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(self, "Transiente HSLM-Ergebnisse wählen",
                                               self.output, "MAPDL-Ergebnisse (*.rst *.RST)")
        if names:
            self._reset_automatic()
            self.hslm_rsts = tuple(Path(name).resolve() for name in names)
            self.rst_label.setText(f"{len(names)} Datei(en)")
            self.rst_label.setToolTip("\n".join(names))
            self.rst_clear.setEnabled(True)

    def _clear_rsts(self) -> None:
        self._reset_automatic()
        self.hslm_rsts = ()
        self.rst_label.setText("Optional · für HSLM-Vergleich")
        self.rst_label.setToolTip("")
        self.rst_clear.setEnabled(False)

    def _read_request(self) -> LM71Request:
        import re

        nodes = tuple(int(x) for x in re.split(r"[,\s;]+", self.nodes.text().strip()) if x)
        hslm_text = self.hslm.text().strip()
        hslm = tuple(float(x.strip().replace(",", ".")) if x.strip() else None
                     for x in hslm_text.split(";")) if hslm_text else ()
        variant = self.phi.currentData()
        length = self.length.value() if variant else None
        phi = dynamic_factor(length, variant) if length is not None else 1.0
        request = LM71Request(
            Path(self.model).expanduser().resolve(), Path(self.output).expanduser().resolve(),
            track=self.track.currentData(), nodes=nodes, dx_m=self.dx.value(),
            mode=self.mode.currentData(), alpha=self.alpha.value(), phi=phi,
            phi_basis=f"Phi{variant}" if variant else "no_phi",
            determinant_length_m=length, hslm_uz_mm=hslm, executable=self.executable,
            processors=self.processors, sections=parse_sections(self.sections.text()),
            hslm_rsts=self.hslm_rsts, hslm_cases=self.hslm_cases,
        )
        validate(request)
        if not self.output or not request.output_dir.is_dir():
            raise ValueError("Im Hauptfenster zuerst einen vorhandenen Ausgabeordner auswählen.")
        if not request.executable.is_file():
            raise ValueError("MAPDL nicht gefunden. Im Hauptfenster zuerst den MAPDL-Pfad prüfen.")
        return request

    @Slot()
    def _run(self) -> None:
        if self.thread is not None:
            return
        try:
            request = self._read_request()
        except (TypeError, ValueError, OSError) as exc:
            self.status.setText(str(exc))
            return
        clear_bridge_tool_analysis_stop()
        self.result_directory = None
        self.excel_file = None
        self.table.setRowCount(0)
        self.vm_table.setRowCount(0)
        self.comparison_table.setRowCount(0)
        self.status.setToolTip("")
        self.folder_button.setEnabled(False)
        self.excel_button.setEnabled(False)
        self.run_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        for widget in self.inputs:
            widget.setEnabled(False)
        self.length.setEnabled(False)
        self._progress("LM71 wird vorbereitet …", 0)
        self.thread = QThread(self)
        self.worker = LM71Worker(request)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self._progress)
        self.worker.succeeded.connect(self._success)
        self.worker.failed.connect(self._failed)
        self.worker.done.connect(self.thread.quit)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self._finished)
        self.thread.start()

    @Slot(str, int)
    def _progress(self, message: str, percent: int) -> None:
        if not bridge_tool_analysis_stop_requested():
            self.status.setText(message)
            self.bar.setValue(percent)

    @Slot(dict)
    def _success(self, summary: dict) -> None:
        self.result_directory = summary["directory"]
        self.folder_button.setEnabled(True)
        if summary.get("excel_file"):
            self.excel_file = Path(self.result_directory) / summary["excel_file"]
            self.excel_button.setEnabled(True)
        self.table.setRowCount(len(summary["results"]))
        for i, row in enumerate(summary["results"]):
            x = row["placement"]["first_axle_m"]
            ratio = row["hslm_to_scaled_lm71"]
            values = (str(row["node"]), f"{x:.3f}" if x is not None else "nur Streckenlast",
                      f"{row['peak_down_characteristic_mm']:.3f}", f"{row['peak_down_scaled_mm']:.3f}",
                      f"{ratio:.3f}" if ratio is not None else "–")
            for j, value in enumerate(values):
                self.table.setItem(i, j, QTableWidgetItem(value))
        vm = summary.get("section_results", [])
        self.vm_table.setRowCount(len(vm))
        for i, row in enumerate(vm):
            x, y, ratio = row["first_axle_m"], row["hslm"], row["hslm_to_scaled_lm71"]
            rst = row["hslm_rst"]
            values = (f"{row['element_id']}:{row['end']}", f"{row['component_local']} [{row['unit']}]",
                      row["limit"], f"{x:.3f}" if x is not None else "nur Streckenlast",
                      f"{row['lm71_characteristic']:.4g}", f"{row['lm71_scaled']:.4g}",
                      f"{y:.4g} · {row.get('hslm_lastfall') or Path(rst).stem}" if y is not None else "–",
                      f"{ratio:.3f}" if ratio is not None else "–")
            for j, value in enumerate(values):
                item = QTableWidgetItem(value)
                if j == 6 and rst:
                    item.setToolTip(f"{rst}\nSatz {row['hslm_result_set']} · RST-Zeit {row['hslm_rst_time_s']:.8g} s")
                self.vm_table.setItem(i, j, item)
        comparisons = summary.get("uz_comparisons", [])
        self.comparison_table.setRowCount(len(comparisons))
        for i, row in enumerate(comparisons):
            def fmt(x):
                return "–" if x is None else f"{x:.3f}"
            values = (row["lastfall"], str(row["node"]), fmt(row["first_axle_m"]),
                      fmt(row["lm71_characteristic_mm"]), fmt(row["lm71_scaled_mm"]),
                      fmt(row["hslm_peak_down_mm"]), fmt(row["hslm_to_scaled_lm71"]))
            for j, value in enumerate(values):
                item = QTableWidgetItem(value)
                if j == 0:
                    item.setToolTip(row["hslm_rst"])
                self.comparison_table.setItem(i, j, item)
        self.tabs.setCurrentIndex(1 if comparisons else 2 if vm else 0)
        warnings = list(summary.get("section_warnings", [])) + list(summary.get("uz_warnings", []))
        status = (f"{summary['positions']} Laststellungen · α = {summary['alpha']:g}, "
                  f"Φ = {summary['phi']:.5f} · Ergebnisse gespeichert.")
        if warnings:
            status += f" {len(warnings)} HSLM-Lesehinweis(e). Details im Tooltip und in lm71_summary.json."
        if summary.get("excel_warning"):
            warnings.append(summary["excel_warning"])
            status += " Excel-Bericht fehlt; CSV-Dateien gespeichert. Details im Tooltip."
        if warnings:
            self.status.setToolTip("\n".join(warnings))
        self.status.setText(status)
        self.bar.setValue(100)

    @Slot(str)
    def _failed(self, message: str) -> None:
        self.status.setText(message)
        self.bar.setValue(0)

    @Slot()
    def _finished(self) -> None:
        thread = self.thread
        self.thread, self.worker = None, None
        if thread is not None:
            thread.deleteLater()
        clear_bridge_tool_analysis_stop()
        for widget in self.inputs:
            widget.setEnabled(True)
        self.rst_clear.setEnabled(bool(self.hslm_rsts))
        self.hslm.setEnabled(not self.hslm_cases)
        self.track.setEnabled(not self.hslm_cases)
        self._update_factor()
        self.run_button.setEnabled(True)
        self.close_button.setEnabled(True)
        self.stop_button.setEnabled(False)

    @Slot()
    def _stop(self) -> None:
        if self.thread is None:
            return
        request_bridge_tool_mapdl_stop()
        self.status.setText("Stopp angefordert. Der aktuelle Solver-Schritt wird beendet …")
        self.stop_button.setEnabled(False)

    @Slot()
    def _open_folder(self) -> None:
        if self.result_directory:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.result_directory))

    @Slot()
    def _open_excel(self) -> None:
        if self.excel_file is not None and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.excel_file))):
            self.status.setText(f"Excel-Datei im Ergebnisordner: {self.excel_file.name}")

    def reject(self) -> None:
        if self.thread is None:
            super().reject()

    def closeEvent(self, event) -> None:
        if self.thread is not None:
            event.ignore()
        else:
            super().closeEvent(event)
