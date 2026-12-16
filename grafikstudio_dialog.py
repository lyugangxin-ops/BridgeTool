"""Grafikstudio for BridgeTool, without changing analysis or result caches."""
from __future__ import annotations
from dataclasses import asdict, fields, replace
from pathlib import Path
import json
import shutil
import re
from collections import Counter
from threading import Thread
from PySide6.QtCore import Qt, QThread, Signal, QTimer, QSize
from PySide6.QtGui import QPixmap, QPainter, QColor, QPalette, QIntValidator
from PySide6.QtWidgets import (QDialog,QWidget,QVBoxLayout,QHBoxLayout,QFormLayout,QGridLayout,QTabWidget,
    QComboBox,QSpinBox,QDoubleSpinBox,QCheckBox,QLineEdit,QPlainTextEdit,QPushButton,QLabel,QFileDialog,
    QScrollArea,QSlider,QSplitter,QProgressBar,QGroupBox,QSizePolicy,
    QGraphicsView,QGraphicsScene,QMenu,QListWidget,QListWidgetItem,QDialogButtonBox)
from input_controls import NoWheelComboBox, NoWheelSpinBox, NoWheelDoubleSpinBox
from models.grafikstudio import PlotSettings, Rendered, QUANTITIES, VIEWS, render, reprepare, can_reprepare, export_rendered, paired_db, parse_vec, NativePlotSession


class Task(QThread):
    info=Signal(str); success=Signal(object); failure=Signal(str)
    def __init__(self, func, parent):
        super().__init__(parent);self.func=func
    def run(self):
        try: self.success.emit(self.func(self.info.emit,self.isInterruptionRequested))
        except InterruptedError: self.failure.emit("Vorgang abgebrochen.")
        except Exception as e: self.failure.emit(str(e))


class PreviewView(QGraphicsView):
    """Native pixmap preview. Zoom/pan never modify the exported image."""
    zoom_changed=Signal(str)
    def __init__(self,parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self));self._item=self.scene().addPixmap(QPixmap())
        self._item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._empty=self.scene().addText("Vorhandenen Lastfall wählen und Vorschau erstellen.")
        self._empty.setDefaultTextColor(QColor("#555555"))
        self.setBackgroundBrush(QColor("#ffffff"))
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform,True)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        # Avoid fitInView/resize recursion from changing scrollbar visibility.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff);self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self._fit=True;self._factor=1.0;self._fitting=False
        self.setMinimumSize(360,250);self.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Expanding)
        self.setSceneRect(self._empty.boundingRect())
    def show_image(self,pix):
        old=self._item.pixmap().size(); first=self._item.pixmap().isNull()
        self._empty.setVisible(False);self._item.setPixmap(pix);self.setSceneRect(self._item.boundingRect())
        if first or self._fit or old!=pix.size():self.fit_image()
    def fit_image(self):
        if self._item.pixmap().isNull() or self._fitting:return
        self._fitting=True
        try:
            self.resetTransform();self.fitInView(self._item,Qt.KeepAspectRatio);self._fit=True;self._factor=1.0
            self.zoom_changed.emit("100 % (Fit)")
        finally:self._fitting=False
    def zoom_by(self,factor):
        if self._item.pixmap().isNull():return
        target=max(.25,min(12,self._factor*factor));actual=target/self._factor
        self.scale(actual,actual);self._factor=target;self._fit=False
        self.zoom_changed.emit(f"{100*target:.0f} % (Fit)")
    def wheelEvent(self,event):
        if self._item.pixmap().isNull():return super().wheelEvent(event)
        self.zoom_by(1.2**(event.angleDelta().y()/120));event.accept()
    def resizeEvent(self,event):
        super().resizeEvent(event)
        if getattr(self,"_fit",False):self.fit_image()
    def mouseDoubleClickEvent(self,event):
        self.fit_image();event.accept()


# Match the light settings dialog and white result browser in gui.py.
# Scope all rules to Grafikstudio; do not change the main application's theme.
STUDIO_STYLE="""
QDialog#grafikstudio { background:#FFFFFF; color:#111111; }
QDialog#grafikstudio QWidget { color:#111111; }
QDialog#grafikstudio QLabel { color:#111111; background:transparent; font-size:12px; }
QDialog#grafikstudio QGroupBox { background:#FFFFFF; color:#111111; border:1px solid #D2D2D2; border-radius:6px; margin-top:12px; padding:8px; }
QDialog#grafikstudio QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; background:#FFFFFF; }
QDialog#grafikstudio QLineEdit, QDialog#grafikstudio QComboBox,
QDialog#grafikstudio QSpinBox, QDialog#grafikstudio QDoubleSpinBox, QDialog#grafikstudio QPlainTextEdit {
 background:#FFFFFF; color:#111111; border:1px solid #C9C9C9; border-radius:5px; padding:4px 6px; min-height:20px; selection-background-color:#E4EDF5; selection-color:#172B3E; }
QDialog#grafikstudio QLineEdit:disabled, QDialog#grafikstudio QComboBox:disabled,
QDialog#grafikstudio QSpinBox:disabled, QDialog#grafikstudio QDoubleSpinBox:disabled,
QDialog#grafikstudio QPlainTextEdit:disabled { background:#F4F4F4; color:#777777; border-color:#DADADA; }
QDialog#grafikstudio QAbstractSpinBox QLineEdit { border:0; background:transparent; padding:0; min-height:0; max-height:16777215px; }
QDialog#grafikstudio QComboBox { padding-right:28px; }
QDialog#grafikstudio QComboBox::drop-down { subcontrol-origin:border; subcontrol-position:top right; width:24px; border:0; }
QDialog#grafikstudio QComboBox::down-arrow { image:url("STUDIO_DOWN_ICON"); width:12px; height:12px; }
QDialog#grafikstudio QComboBox QAbstractItemView { background:#FFFFFF; color:#111111; border:1px solid #C9C9C9; selection-background-color:#E4EDF5; selection-color:#172B3E; }
QDialog#grafikstudio QPushButton { background:#F4F4F4; color:#111111; border:1px solid #C8C8C8; border-radius:5px; padding:5px 8px; min-height:20px; }
QDialog#grafikstudio QPushButton:hover { background:#EAEAEA; border-color:#AFAFAF; }
QDialog#grafikstudio QPushButton:pressed { background:#DDDDDD; }
QDialog#grafikstudio QPushButton:disabled { background:#F5F5F5; color:#888888; border-color:#DDDDDD; }
QDialog#grafikstudio QPushButton#studioPrimary { background:#F0F0F0; color:#111111; border:1px solid #BFBFBF; font-weight:600; }
QDialog#grafikstudio QPushButton#studioPrimary:hover { background:#E6E6E6; border-color:#AAAAAA; }
QDialog#grafikstudio QPushButton#studioPrimary:pressed { background:#DDDDDD; }
QDialog#grafikstudio QPushButton#studioPrimary:disabled { background:#F5F5F5; color:#888888; border-color:#DDDDDD; }
QDialog#grafikstudio QTabWidget::pane { border:1px solid #D2D2D2; border-radius:3px; background:#FFFFFF; }
QDialog#grafikstudio QTabBar::tab { background:#F4F4F4; color:#333333; padding:8px 10px; border:1px solid #D2D2D2; }
QDialog#grafikstudio QTabBar::tab:selected { background:#FFFFFF; color:#111111; }
QDialog#grafikstudio QScrollArea { background:#FFFFFF; border:0; }
QDialog#grafikstudio QScrollArea > QWidget > QWidget,
QDialog#grafikstudio QWidget#studioForm { background:#FFFFFF; }
QDialog#grafikstudio QCheckBox { color:#111111; background:transparent; spacing:8px; }
QDialog#grafikstudio QCheckBox::indicator { width:16px; height:16px; border:1px solid #888; border-radius:3px; background:white; }
QDialog#grafikstudio QCheckBox::indicator:checked { background:#365C80; border-color:#365C80; image:url("STUDIO_CHECK_ICON"); }
QDialog#grafikstudio QCheckBox::indicator:disabled { border-color:#B8B8B8; background:#F0F0F0; }
QDialog#grafikstudio QCheckBox::indicator:checked:disabled { background:#888; border-color:#888; image:url("STUDIO_CHECK_ICON"); }
QDialog#grafikstudio QCheckBox:disabled, QDialog#grafikstudio QLabel:disabled { color:#777777; }
QDialog#grafikstudio QGraphicsView { background:#FFFFFF; border:1px solid #D2D2D2; border-radius:3px; }
QDialog#grafikstudio QProgressBar { background:#F2F2F2; color:#111111; border:1px solid #C9C9C9; border-radius:4px; text-align:center; }
QDialog#grafikstudio QProgressBar::chunk { background:#C5C5C5; border-radius:3px; }
QDialog#grafikstudio QSplitter::handle:horizontal { background:#E8E8E8; width:10px; }
QDialog#grafikstudio QSplitter::handle:horizontal:hover { background:#C8C8C8; }
QDialog#grafikstudio QLabel#studioPreviewTitle { font-weight:600; }
QDialog#grafikstudio QLabel#studioDetails { color:#444444; padding:3px 0; }
QDialog#grafikstudio QPlainTextEdit#studioLog { font-size:11px; }
QDialog#grafikstudio QSlider::groove:horizontal { height:4px; background:#D4D4D4; border-radius:2px; }
QDialog#grafikstudio QSlider::handle:horizontal { background:#666666; width:12px; margin:-4px 0; border-radius:6px; }
QDialog#grafikstudio QSlider::handle:horizontal:disabled { background:#BFBFBF; }
"""


# Local icons override inherited application rules, including checked/disabled states.
_ICON_DIR = Path(__file__).resolve().parent / "models"
_CHECK_ICON = (_ICON_DIR / "studio_check.svg").as_posix()
_DOWN_ICON = (_ICON_DIR / "studio_down.svg").as_posix()
STUDIO_STYLE = STUDIO_STYLE.replace("STUDIO_CHECK_ICON", _CHECK_ICON).replace("STUDIO_DOWN_ICON", _DOWN_ICON)


def studio_light_palette(base):
    """Keep native controls, popups and unstyled viewport backgrounds light."""
    palette=QPalette(base)
    roles=QPalette.ColorRole
    for role,color in {
        roles.Window:"#FFFFFF", roles.Base:"#FFFFFF", roles.AlternateBase:"#F7F7F7",
        roles.WindowText:"#111111", roles.Text:"#111111", roles.ButtonText:"#111111",
        roles.Button:"#F4F4F4", roles.Highlight:"#E4EDF5", roles.HighlightedText:"#172B3E",
        roles.ToolTipBase:"#FFFFFF", roles.ToolTipText:"#111111", roles.PlaceholderText:"#777777",
        roles.Light:"#FFFFFF", roles.Midlight:"#EDEDED", roles.Mid:"#C9C9C9",
        roles.Dark:"#777777", roles.Shadow:"#444444",
    }.items():
        palette.setColor(role,QColor(color))
    for role in (roles.WindowText,roles.Text,roles.ButtonText,roles.PlaceholderText):
        palette.setColor(QPalette.ColorGroup.Disabled,role,QColor("#777777"))
    return palette


# Explicit checked-state icon: the application stylesheet can otherwise hide
# native item indicators on the light result dialogs.
STUDIO_MENU_STYLE = """
QMenu { background:#FFFFFF; color:#172B3E; border:1px solid #CBD5DF; padding:4px; }
QMenu::item { background:transparent; color:#172B3E; padding:7px 22px 7px 12px; border-radius:3px; }
QMenu::item:selected { background:#E4EDF5; color:#172B3E; }
QMenu::item:disabled { color:#949BA3; background:transparent; }
QMenu::separator { height:1px; background:#DCE3EA; margin:4px 6px; }
"""

STUDIO_SELECTION_STYLE = f"""
QDialog {{ background:white; color:#111; }}
QLabel, QCheckBox {{ color:#111; }}
QLineEdit, QComboBox {{ background:white; color:#172B3E; border:1px solid #C9C9C9; border-radius:5px; padding:5px 7px; min-height:20px; }}
QComboBox {{ padding-right:28px; }}
QComboBox::drop-down {{ subcontrol-origin:border; subcontrol-position:top right; width:24px; border:0; }}
QComboBox::down-arrow {{ image:url("{_DOWN_ICON}"); width:12px; height:12px; }}
QComboBox QAbstractItemView {{ background:white; color:#172B3E; selection-background-color:#E4EDF5; selection-color:#172B3E; }}
QPushButton {{ background:#F4F6F8; color:#172B3E; border:1px solid #C9D2DB; border-radius:5px; padding:5px 9px; min-height:20px; }}
QPushButton:hover {{ background:#E4EDF5; border-color:#A5B9CB; }}
QPushButton:disabled {{ background:#F4F4F4; color:#929292; border-color:#DDD; }}
QListWidget {{ background:white; color:#111; border:1px solid #D2D2D2; border-radius:4px; }}
QListWidget::item {{ padding:3px; }}
QListWidget::item:selected {{ background:#E4EDF5; color:#172B3E; }}
QListWidget::item:hover:!selected {{ background:#F2F6FA; }}
QListWidget::item:disabled {{ color:#888; }}
QListWidget::indicator, QCheckBox::indicator {{ width:16px; height:16px; border:1px solid #888; border-radius:3px; background:white; }}
QListWidget::indicator:checked, QCheckBox::indicator:checked {{ border:1px solid #365C80; background:#365C80; image:url("{_CHECK_ICON}"); }}
QListWidget::indicator:disabled, QCheckBox::indicator:disabled {{ border-color:#CCC; background:#EEE; }}
"""


class StudioCasePicker(QDialog):
    """Check existing cases; filtering never changes the checked selection."""
    def __init__(self,parent,cases,selected):
        super().__init__(parent)
        self.setWindowTitle("Lastfälle auswählen")
        self.setPalette(studio_light_palette(self.palette()))
        self.setStyleSheet(STUDIO_SELECTION_STYLE)
        self.resize(860,510)
        layout=QVBoxLayout(self);layout.setSpacing(8)
        self.cases=list(cases);selected=set(selected)
        filters=QGridLayout()
        models=sorted({c.model for c in cases if c.model})
        tracks=sorted({c.track for c in cases if c.track})
        damping=["Ohne Dämpfung","Mit Dämpfung","Statisch"]
        if any(c.damping=="Unbekannt" for c in cases):damping.append("Unbekannt")
        variants=sorted({c.damping_label for c in cases if c.damping=="Mit Dämpfung" and c.damping_label})
        self.model_filter=self.filter_combo(filters,0,"Lastmodell",[(v,v) for v in models])
        self.track_filter=self.filter_combo(filters,1,"Gleis",[(v.replace("track","Gleis "),v) for v in tracks])
        self.damping_filter=self.filter_combo(filters,2,"Dämpfung",[(v,v) for v in damping+variants])
        layout.addLayout(filters)
        self.search=QLineEdit();self.search.setPlaceholderText("Geschwindigkeit / Suche (z. B. 169 km/h)");layout.addWidget(self.search)
        self.items=QListWidget();self.items.setUniformItemSizes(True);layout.addWidget(self.items,1)
        counts=Counter(c.label for c in cases);seen=Counter()
        for case in cases:
            seen[case.label]+=1
            label=case.label+(f" · Variante {seen[case.label]}" if counts[case.label]>1 else "")
            item=QListWidgetItem(label + ("" if case.db else " · DB fehlt"),self.items)
            item.setSizeHint(QSize(0,30))
            item.setData(Qt.ItemDataRole.UserRole,str(case.rst))
            item.setToolTip(str(case.rst) if case.db else "Keine eindeutige passende Begleit-DB vorhanden.")
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if case.db and case.rst in selected else Qt.CheckState.Unchecked)
            if not case.db:item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
        self.search.textChanged.connect(self.filter_items)
        for combo in (self.model_filter,self.track_filter,self.damping_filter):combo.currentIndexChanged.connect(self.filter_items)
        row=QHBoxLayout()
        for label,check in [("Sichtbare auswählen",True),("Auswahl leeren",False)]:
            btn=QPushButton(label);btn.clicked.connect(lambda _,c=check:self.mark(c));row.addWidget(btn)
        row.addStretch();self.hint=QLabel();row.addWidget(self.hint);layout.addLayout(row)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Übernehmen");buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Abbrechen")
        buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
        self.items.itemChanged.connect(self.update_count);self.filter_items()

    @staticmethod
    def filter_combo(layout,column,label,options):
        combo=NoWheelComboBox();combo.addItem("Alle","")
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(12)
        for text,value in options:combo.addItem(text,value)
        layout.addWidget(QLabel(label),0,column);layout.addWidget(combo,1,column)
        layout.setColumnStretch(column,1)
        return combo

    def filter_items(self,*_):
        from models.studio_cases import matches_case
        for i,case in enumerate(self.cases):
            self.items.item(i).setHidden(not matches_case(case,self.search.text(),
                self.model_filter.currentData(),self.track_filter.currentData(),self.damping_filter.currentData()))
        self.update_count()

    def update_count(self,*_):
        visible=sum(not self.items.item(i).isHidden() for i in range(self.items.count()))
        self.hint.setText(f"{visible} sichtbar · {len(self.chosen())} ausgewählt")

    def mark(self,checked):
        self.items.blockSignals(True)
        try:
            for i in range(self.items.count()):
                item=self.items.item(i)
                if item.flags() & Qt.ItemFlag.ItemIsEnabled and (not checked or not item.isHidden()):
                    item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:self.items.blockSignals(False)
        self.update_count()

    def chosen(self):
        return [c for i,c in enumerate(self.cases) if c.db and self.items.item(i).checkState()==Qt.CheckState.Checked]

    def preview_choice(self):
        visible=[c for i,c in enumerate(self.cases) if c.db and not self.items.item(i).isHidden()
                 and self.items.item(i).checkState()==Qt.CheckState.Checked]
        row=self.items.currentRow()
        if 0<=row<len(self.cases) and self.cases[row] in visible:return self.cases[row].rst
        if len(visible)==1:return visible[0].rst
        return None


class StudioBatchDialog(QDialog):
    """Configure the existing export action; no additional toolbar entry."""
    def __init__(self,parent,cases,quantities,modes,overview,shared_scale):
        super().__init__(parent)
        self.setWindowTitle("Stapelexport")
        self.setPalette(studio_light_palette(self.palette()))
        self.setStyleSheet(STUDIO_SELECTION_STYLE)
        self.dynamic_count=sum(not c.modal for c in cases);self.modal_count=len(cases)-self.dynamic_count
        self.resize(460,340)
        layout=QVBoxLayout(self);layout.setSpacing(10)
        layout.addWidget(QLabel(f"{self.dynamic_count} Lastfälle · {self.modal_count} Modal-RST"))
        self.quantities={}
        if self.dynamic_count:
            layout.addWidget(QLabel("Ergebnisgrößen"));grid=QGridLayout()
            for i,q in enumerate(q for q in QUANTITIES if q!="Eigenform"):
                box=QCheckBox(q);box.setChecked(q in quantities);box.toggled.connect(self.update_count)
                self.quantities[q]=box;grid.addWidget(box,i//4,i%4)
            layout.addLayout(grid)
        self.modes=QLineEdit(modes,self);self.modes.setPlaceholderText("5, 9");self.modes.textChanged.connect(self.update_count)
        if self.modal_count:
            layout.addWidget(QLabel("Eigenformen / Moden (z. B. 5, 9)"));layout.addWidget(self.modes)
        else:self.modes.hide()
        self.overview=QCheckBox("Ergebnisübersicht (CSV)");self.overview.setChecked(overview);layout.addWidget(self.overview)
        self.shared=QCheckBox("Einheitliche Farbskala je Ergebnisgröße");self.shared.setChecked(shared_scale);self.shared.setEnabled(bool(self.dynamic_count));layout.addWidget(self.shared)
        note=QLabel("Gemeinsame Skala aus den tatsächlich exportierten Bildern; überschreibt den manuellen Farbbereich. Eigenformen separat und normiert.")
        note.setWordWrap(True);layout.addWidget(note)
        self.count=QLabel();self.count.setWordWrap(True);layout.addWidget(self.count)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Exportieren …");self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Abbrechen")
        self.buttons.accepted.connect(self.accept);self.buttons.rejected.connect(self.reject);layout.addWidget(self.buttons)
        self.overview.toggled.connect(self.update_count);self.update_count()

    def chosen_quantities(self):
        return [q for q,w in self.quantities.items() if w.isChecked()]

    def chosen_modes(self):
        from models.studio_batch import parse_modes
        return parse_modes(self.modes.text()) if self.modal_count else ()

    def update_count(self,*_):
        try:
            quantities=self.chosen_quantities();modes=self.chosen_modes()
            if self.dynamic_count and not quantities:raise ValueError("Bitte Ergebnisgröße(n) auswählen.")
            count=self.dynamic_count*len(quantities)+self.modal_count*len(modes)
            self.count.setText(f"{count} PNG-Dateien" + (" + Ergebnisübersicht.csv" if self.overview.isChecked() else ""))
            valid=count>0
        except ValueError as exc:
            self.count.setText(str(exc));valid=False
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(valid)


class GrafikstudioDialog(QDialog):
    background_stopped=Signal()
    def __init__(self,parent,executable,rst=None,modal_dir=None,project_dir=None,current_set=1):
        super().__init__(parent);self.setObjectName("grafikstudio");self.setPalette(studio_light_palette(self.palette()));self.setStyleSheet(STUDIO_STYLE)
        self.setWindowTitle("BridgeTool – Grafikstudio");self.setMinimumSize(900,620)
        from window_controls import native_window_controls, hide_on_native_minimize
        native_window_controls(self, independent=True)
        hide_on_native_minimize(self)
        self.setModal(False);self.setWindowModality(Qt.WindowModality.NonModal)
        screen=self.screen().availableGeometry();self.resize(min(1450,screen.width()-45),min(900,screen.height()-65))
        self.exe=Path(executable);self.modal_dir=Path(modal_dir) if modal_dir else None
        self.project_dir=Path(project_dir) if project_dir else Path.home()
        self._native_session=NativePlotSession();self._session_closing=False
        self._template_settings=PlotSettings();self.widgets={};self._row_forms={};self.result=None;self.worker=None;self.preview_signature=None;self.index=0
        self.timer=QTimer(self);self.timer.timeout.connect(self.advance);self._db_rst="";self._failed=False
        self._close_pending=False;self._pending_export=None;self._cancel_requested=False;self._result_received=False
        layout=QVBoxLayout(self);layout.setContentsMargins(12,10,12,10);layout.setSpacing(10)
        source=QGroupBox("Lastfälle")
        sl=QGridLayout(source);sl.setContentsMargins(10,8,10,8);sl.setSpacing(5)
        # Internal paths are retained for rendering/signatures, not shown to users.
        self.rst=QLineEdit(self);self.rst.hide();self.db=QLineEdit(self);self.db.hide()
        self._selected_cases=[];self._initial_rst=Path(rst) if rst else None
        self._batch_options=(["Uz","Az"],"5, 9",True,True)
        self._last_dynamic_settings=None;self._last_modal_settings=None
        self._modal=False;self._switching=False;self._mode_frequencies={}
        self.case_combo=NoWheelComboBox();self.case_combo.setMinimumContentsLength(12)
        self.case_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.case_combo.addItem("Noch kein Lastfall ausgewählt")
        self.case_combo.currentTextChanged.connect(self.case_combo.setToolTip)
        sl.addWidget(QLabel("Vorschau"),0,0);sl.addWidget(self.case_combo,0,1)
        self.case_button=self.btn("Auswählen …",self.select_cases);self.case_button.setToolTip("Lastfälle auswählen (einzeln oder mehrfach)");self.case_button.setFixedWidth(124);self.case_button.setFixedHeight(32);sl.addWidget(self.case_button,0,2,Qt.AlignmentFlag.AlignVCenter)
        self.db_info=QLabel("Vorhandene Lastfälle einzeln oder mehrfach auswählen.");self.db_info.setWordWrap(True);sl.addWidget(self.db_info,1,0,1,3)
        sl.setColumnStretch(1,1);layout.addWidget(source)
        self.source_box=source
        split=QSplitter(Qt.Horizontal);split.setHandleWidth(10);layout.addWidget(split,1)
        left=QWidget();left.setMinimumWidth(300);ll=QVBoxLayout(left);ll.setContentsMargins(0,0,6,0);ll.setSpacing(8)
        self.section_picker=NoWheelComboBox();self.section_picker.setToolTip("Einstellungsbereich wählen");ll.addWidget(self.section_picker)
        self.tabs=QTabWidget();self.tabs.tabBar().hide();ll.addWidget(self.tabs,1)
        self.section_picker.currentIndexChanged.connect(self.tabs.setCurrentIndex)
        self.form("Grundeinstellungen")
        self.combo("quantity","Ergebnisgröße",[(q,q) for q in QUANTITIES if q!="Eigenform"],"Uz")
        self.combo("mode","Eigenform / Mode",[("5",5)],5)
        self.combo("selection","Ergebniszeitpunkt",[("Globales Extremum","peak"),("Ergebnissatz (SET)","set"),("Zeitpunkt – nächster gespeicherter Satz","time")],"peak")
        self.integer("result_set","SET-Nummer",1,100000000,max(1,current_set));self.real("at_time","Zeit [s]",0,1e9,0,6)
        self.combo("peak_kind","Extremum",[("Max. Absolutbetrag","abs"),("Minimum","min"),("Maximum","max")],"abs")
        self.combo("view","Ansicht",[(x,x) for x in [*VIEWS,"Benutzerdefiniert"]],"Seitenansicht")
        self.line("custom_view","Blickrichtung x,y,z","1,-1,-1.5")
        self.real("scale","Verformungsfaktor",-1,1000000,300,3)
        self.widgets["scale"].setToolTip("-1 = automatisch, 0 = aus");self.widgets["scale"].setSpecialValueText("Auto")
        self.check("marker","Extremknoten markieren",True)
        self.check("animation","Animation / mehrere Sätze",False)
        self.form("Darstellung")
        self.combo("vertical","Vertikalachse",[(v,v) for v in ["-Z","Z","X","-X","Y","-Y"]],"-Z")
        self.real("zoom","Abstandsfaktor (kleiner = größer)",.1,10,.88,2)
        self.combo("outline","Unverformte Geometrie",[("Aus",0),("Kontur",1),("Kanten",2)],0)
        self.combo("graphics","Grafikmodus",[("PowerGraphics","POWER"),("Full Graphics","FULL")],"POWER")
        self.check("section","Balkenquerschnitte darstellen",True)
        self.combo("edge","Kantenmodus",[("Elementkanten",0),("Nur sichtbare Kanten",1)],1)
        self.combo("color","Farbbereich",[("Automatisch je Bild","auto"),("Gesamter Zeitbereich / Scan","global"),("Symmetrisch","symmetric"),("Benutzerdefiniert","fixed")],"auto")
        self.real("cmin","Minimum (U: mm, A: m/s²)",-1e9,1e9,-22,5);self.real("cmax","Maximum (U: mm, A: m/s²)",-1e9,1e9,22,5)
        self.integer("contours","Farbstufen",2,128,9)
        self.combo("background","Hintergrund",[("Weiß","white"),("Schwarz","black")],"white")
        for key,label,default in [("legend","Farblegende",True),("header","Ergebnisinformationen",True),("title","Ergebnisfuß",True),("triad","Koordinatensystem",True),("marker_value","Ergebniswert in der Fußzeile",True)]:self.check(key,label,default)
        self.real("annotation_scale","Beschriftungsgröße",.1,10,1.35,2)
        self.integer("pixels","PNG-Auflösung [px]",256,2400,2400)
        self.check("crop","Leerraum kürzen (Einzelbild)",True)
        self.check("compact","Kompaktes Querformat",True)
        self.form("Animation")
        self.real("start_time","Startzeit [s]",0,1e9,0,6);self.real("end_time","Endzeit [s] (0 = letzte)",0,1e9,0,6)
        self.integer("fps","FPS",1,60,25);self.real("speed","Wiedergabegeschwindigkeit",.05,20,1,2);self.integer("max_frames","Max. Bilder",2,1000,300)
        self.note("Für Zeitverläufe: Farbskala 'Gesamter Zeitbereich' empfohlen.\nModale Animation: normierte Eigenform, keine realen Verschiebungen.")
        split.addWidget(left)
        right=QWidget();rl=QVBoxLayout(right);rl.setContentsMargins(6,0,0,0);rl.setSpacing(8)
        toolbar=QHBoxLayout();toolbar.setSpacing(6)
        self.preview_title=QLabel("VORSCHAU");self.preview_title.setObjectName("studioPreviewTitle");toolbar.addWidget(self.preview_title,1)
        self.zoom_label=QLabel("100 % (Fit)");self.zoom_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter);self.zoom_label.setMinimumWidth(74)
        self.canvas=PreviewView(self);self.canvas.zoom_changed.connect(self.zoom_label.setText)
        for b in [self.btn("−",lambda:self.canvas.zoom_by(1/1.2)),self.btn("+",lambda:self.canvas.zoom_by(1.2)),self.btn("Einpassen",self.canvas.fit_image)]:toolbar.addWidget(b)
        toolbar.addWidget(self.zoom_label);rl.addLayout(toolbar)
        rl.addWidget(self.canvas,1)
        self.details=QLabel("Keine Vorschau");self.details.setObjectName("studioDetails");self.details.setWordWrap(True);self.details.setMinimumWidth(0);self.details.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred);self.details.setTextInteractionFlags(Qt.TextSelectableByMouse);rl.addWidget(self.details)
        self.animation_controls=QWidget();controls=QHBoxLayout(self.animation_controls);controls.setContentsMargins(0,0,0,0);self.play=self.btn("▶ / Pause",self.toggle_play);self.back=self.btn("◀",lambda:self.set_index(self.index-1));self.forward=self.btn("▶",lambda:self.set_index(self.index+1));self.slider=QSlider(Qt.Horizontal);self.slider.valueChanged.connect(self.set_index);self.slider.setRange(0,0)
        for b in [self.back,self.play,self.forward,self.slider]:controls.addWidget(b)
        rl.addWidget(self.animation_controls)
        self.export_button = QPushButton("Exportieren …")
        self.export_button.setAutoDefault(False)
        export_menu = QMenu(self.export_button);export_menu.setStyleSheet(STUDIO_MENU_STYLE)
        self.export = export_menu.addAction("Aktuelles Bild (PNG)", lambda: self.export_current(False))
        self.batch = export_menu.addAction("Ausgewählte Lastfälle (PNG)", self.batch_export)
        self.movie = export_menu.addAction("Animation (GIF / MP4 / ZIP)", lambda: self.export_current(True))
        self.export_button.setMenu(export_menu)
        self.export_button.setMinimumWidth(115)
        split.addWidget(right);split.setStretchFactor(0,0);split.setStretchFactor(1,1);split.setSizes([330,1030]);split.setChildrenCollapsible(False)
        # One full-width action row. Keep the preview and export controls together.
        actions=QHBoxLayout();actions.setSpacing(6)
        template=QPushButton("Vorlagen …");template.setAutoDefault(False);menu=QMenu(template);menu.setStyleSheet(STUDIO_MENU_STYLE)
        menu.addAction("Vorlage laden",self.load_template);menu.addAction("Vorlage speichern",self.save_template);menu.addAction("Standard",lambda:self.apply(self.default_settings(self._modal)));template.setMenu(menu);self.template_buttons=[template]
        self.go=self.btn("Vorschau erstellen",self.start);self.go.setObjectName("studioPrimary")
        self.abort=self.btn("Abbrechen",self.abort_task);self.abort.setEnabled(False);self.abort.hide()
        self.log_btn=self.btn("+",self.toggle_log);self.log_btn.setFixedWidth(34);self.log_btn.setToolTip("Protokoll anzeigen");self.log_btn.setAccessibleName("Protokoll anzeigen")
        self.close_btn=self.btn("Beenden",self.reject);self.close_btn.setToolTip("Grafikstudio beenden und MAPDL-Sitzung freigeben; laufende Aufgaben werden sicher abgebrochen.")
        self.status=QLabel("Bereit");self.status.setWordWrap(True);self.status.setMinimumWidth(0);self.status.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred);self.status.setTextInteractionFlags(Qt.TextSelectableByMouse);layout.addWidget(self.status)
        self.progress=QProgressBar();self.progress.setRange(0,100);self.progress.setValue(0);self.progress.setFormat("Fortschritt: %p%")
        self.progress.setMinimumWidth(125);self.progress.setMaximumWidth(185);self.progress.setFixedHeight(22)
        self.progress.setSizePolicy(QSizePolicy.Preferred,QSizePolicy.Fixed)
        for w in (template,self.go,self.abort,self.export_button):actions.addWidget(w)
        actions.addStretch(1)
        actions.addWidget(self.progress,0,Qt.AlignVCenter)
        actions.addStretch(1)
        for w in (self.log_btn,self.close_btn):actions.addWidget(w)
        for w in (template,self.go,self.abort,self.export_button,self.log_btn,self.close_btn):w.setFixedHeight(32)
        layout.addLayout(actions)
        self.log=QPlainTextEdit();self.log.setObjectName("studioLog");self.log.setReadOnly(True);self.log.setMinimumHeight(65);self.log.setMaximumHeight(100);self.log.document().setMaximumBlockCount(300);self.log.hide();layout.addWidget(self.log)
        self._refresh_buttons()
        self.widgets["selection"].currentIndexChanged.connect(self.update_controls)
        self.widgets["mode"].editTextChanged.connect(self.changed)
        self.widgets["animation"].toggled.connect(self.update_controls)
        self.widgets["color"].currentIndexChanged.connect(self.update_controls)
        self.widgets["crop"].toggled.connect(self.update_controls)
        self.widgets["view"].currentIndexChanged.connect(self.update_controls)
        self.update_controls()
        for w in self.widgets.values():
            if isinstance(w,QComboBox):w.currentIndexChanged.connect(self.changed)
            elif isinstance(w,QCheckBox):w.toggled.connect(self.changed)
            elif isinstance(w,(QSpinBox,QDoubleSpinBox)):w.valueChanged.connect(self.changed)
            elif isinstance(w,QPlainTextEdit):w.textChanged.connect(self.changed)
            else:w.textChanged.connect(self.changed)
        self.rst.textChanged.connect(self.changed);self.db.textChanged.connect(self.changed)
        self.case_combo.currentIndexChanged.connect(self.activate_case)
        if self._initial_rst and self._initial_rst.is_file():
            from models.studio_cases import StudioCase
            path=self._initial_rst.resolve()
            self.set_cases([StudioCase(path,path.stem,paired_db(path),path.stem.lower()=="modal_analysis")])
        from window_controls import remember_window_geometry
        remember_window_geometry(self,"grafikstudio")

    def update_controls(self,*_):
        modal=self._modal;anim=self.widgets["animation"].isChecked();mode=self.widgets["selection"].currentData()
        for key,on in [("mode",modal),("selection",not modal and not anim),("result_set",not modal and not anim and mode=="set"),("at_time",not modal and not anim and mode=="time"),("start_time",anim and not modal),("end_time",anim and not modal),("fps",anim),("speed",anim),("max_frames",anim),("cmin",self.widgets["color"].currentData()=="fixed"),("cmax",self.widgets["color"].currentData()=="fixed"),("compact",self.widgets["crop"].isChecked() and not anim)]:
            self.widgets[key].setEnabled(on)
        visible={"quantity":not modal,"marker":not modal,"marker_value":not modal,"color":not modal,"contours":not modal,"legend":not modal,"mode":modal,"selection":not modal and not anim,"result_set":not modal and not anim and mode=="set","at_time":not modal and not anim and mode=="time","peak_kind":not modal and not anim and mode=="peak","start_time":anim and not modal,"end_time":anim and not modal,"fps":anim,"speed":anim,"max_frames":anim,"cmin":not modal and self.widgets["color"].currentData()=="fixed","cmax":not modal and self.widgets["color"].currentData()=="fixed","custom_view":self.widgets["view"].currentData()=="Benutzerdefiniert"}
        for key,on in visible.items():
            w=self.widgets[key];form=self._row_forms[key]
            if hasattr(form,"setRowVisible"):form.setRowVisible(w,on)
            else:
                w.setVisible(on);label=form.labelForField(w)
                if label:label.setVisible(on)
        many=self.result is not None and len(self.result.images)>1
        self.animation_controls.setVisible(anim or many);self.movie.setVisible(anim or many)
    def mode_value(self):
        mode=self.widgets["mode"]
        if mode.isEditable():
            text=mode.currentText().strip()
            if not text.isdecimal() or not 1<=int(text)<=10000:
                raise ValueError("Bitte eine gültige Eigenformnummer (1–10000) eingeben.")
            return int(text)
        return int(mode.currentData())

    def refresh_modes(self,preferred):
        """Use actual mode IDs; never assume a CSV has consecutive modes."""
        mode=self.widgets["mode"]
        blocked=mode.blockSignals(True)
        try:
            mode.clear()
            mode.setEditable(not bool(self._mode_frequencies))
            if self._mode_frequencies:
                for number,frequency in sorted(self._mode_frequencies.items()):
                    mode.addItem(f"{number} · {frequency:.4f} Hz",number)
                idx=mode.findData(preferred)
                mode.setCurrentIndex(idx if idx>=0 else 0)
                mode.setToolTip("Eigenform aus der Frequenzliste auswählen.")
            else:
                mode.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
                if mode.validator() is None:mode.setValidator(QIntValidator(1,10000,mode.lineEdit()))
                mode.addItem(str(preferred),preferred)
                mode.setEditText(str(preferred))
                mode.setToolTip("Keine Frequenzliste vorhanden – Eigenformnummer direkt eingeben.")
        finally:
            mode.blockSignals(blocked)

    def set_log_visible(self,visible):
        self.log.setVisible(visible);self.log_btn.setText("−" if visible else "+")
        label="Protokoll ausblenden" if visible else "Protokoll anzeigen"
        self.log_btn.setToolTip(label);self.log_btn.setAccessibleName(label)
    def toggle_log(self):
        self.set_log_visible(self.log.isHidden())
    def task_info(self,message):
        if self._close_pending:return
        if not self._cancel_requested:self.status.setText(message)
        self.log.appendPlainText(message)
        batch=re.match(r"Stapel: (\d+)/(\d+)",message)
        if batch:
            self.progress.setRange(0,100);self.progress.setValue(round(100*int(batch.group(1))/max(1,int(batch.group(2)))))
            return
        m=re.search(r"(?:RST:|MAPDL:|Bildaufbereitung:)\s*(\d+)/(\d+)",message)
        if m and int(m.group(2))>0:
            part=min(1,int(m.group(1))/int(m.group(2)))
            if "RST:" in message:value=round(5+35*part)
            elif "MAPDL:" in message:value=round(40+50*part)
            elif "Bildaufbereitung:" in message:value=round(90+9*part)
            else:return
            self.progress.setRange(0,100);self.progress.setValue(value)
        elif "DPF:" in message or "MAPDL:" in message:
            self.progress.setRange(0,0)
    def btn(self,text,slot):
        b=QPushButton(text);b.setAutoDefault(False);b.setDefault(False);b.clicked.connect(slot);return b
    def form(self,name):
        scroll=QScrollArea();scroll.setWidgetResizable(True);scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        w=QWidget();w.setObjectName("studioForm");self._form=QFormLayout(w);self._form.setRowWrapPolicy(QFormLayout.WrapAllRows);self._form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow);self._form.setContentsMargins(12,10,12,10);self._form.setVerticalSpacing(7);scroll.setWidget(w);self.tabs.addTab(scroll,name);self.section_picker.addItem(name)
    def note(self,text):
        label=QLabel(text);label.setWordWrap(True);self._form.addRow(label)
    def add(self,key,label,w):
        self.widgets[key]=w;self._row_forms[key]=self._form;lab=QLabel(label);lab.setWordWrap(True);w.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Fixed);self._form.addRow(lab,w);return w
    def combo(self,key,label,options,default):
        w=NoWheelComboBox();[w.addItem(x,v) for x,v in options];w.setCurrentIndex(w.findData(default));return self.add(key,label,w)
    def integer(self,key,label,lo,hi,val):
        w=NoWheelSpinBox();w.setRange(lo,hi);w.setValue(val)
        if key=="pixels":w.setSingleStep(100)
        return self.add(key,label,w)
    def real(self,key,label,lo,hi,val,decimals):
        w=NoWheelDoubleSpinBox();w.setDecimals(decimals);w.setRange(lo,hi);w.setValue(val)
        w.setSingleStep({"zoom":0.1,"annotation_scale":0.05,"speed":0.1,
                         "at_time":0.001,"start_time":0.001,"end_time":0.001,
                         "cmin":0.1,"cmax":0.1}.get(key,1.0))
        return self.add(key,label,w)
    def line(self,key,label,val):return self.add(key,label,QLineEdit(val))
    def check(self,key,label,val):
        w=QCheckBox(label);w.setChecked(val);self.widgets[key]=w;self._row_forms[key]=self._form;self._form.addRow(w);return w
    def select_cases(self):
        if self.worker or self._close_pending:return
        try:
            from models.studio_cases import studio_cases
            cases=studio_cases(self.project_dir,self.modal_dir,self._initial_rst)
            dialog=StudioCasePicker(self,cases,[c.rst for c in self._selected_cases])
            if dialog.exec()==QDialog.DialogCode.Accepted:self.set_cases(dialog.chosen(),dialog.preview_choice())
            dialog.deleteLater()
        except Exception as e:self.error(str(e))
    @staticmethod
    def default_settings(modal):
        s=PlotSettings()
        if modal:return replace(s,modal=True,quantity="Eigenform",scale=-1,marker=False,
                                marker_value=False,legend=False,view="Seitenansicht",outline=1)
        return s

    def set_cases(self,cases,preferred=None):
        old=self.rst.text();previous={c.rst for c in self._selected_cases}
        self._selected_cases=list(cases)
        self.case_combo.blockSignals(True);self.case_combo.clear()
        if not cases:self.case_combo.addItem("Noch kein Lastfall ausgewählt")
        for case in cases:self.case_combo.addItem(case.label,str(case.rst))
        if preferred is None:
            preferred=next((c.rst for c in cases if c.modal and c.rst not in previous),old)
        index=next((i for i,c in enumerate(cases) if str(c.rst)==str(preferred)),0)
        self.case_combo.setCurrentIndex(index);self.case_combo.blockSignals(False);self.case_combo.setToolTip(self.case_combo.currentText())
        self.activate_case(index)

    def activate_case(self,index):
        case=self._selected_cases[index] if 0<=index<len(self._selected_cases) else None
        modal=bool(case and case.modal)
        self._switching=True
        try:
            try:preferred_mode=self.mode_value()
            except (TypeError,ValueError):preferred_mode=5
            switched=self._modal!=modal
            if switched:
                try:
                    previous=self.settings()
                    if self._modal:self._last_modal_settings=previous
                    else:self._last_dynamic_settings=previous
                except ValueError:pass
                self._modal=modal
            self.rst.setText(str(case.rst) if case else "");self.db.setText(str(case.db or "") if case else "")
            if modal:
                from models.modal_analysis import read_modal_frequencies
                try:self._mode_frequencies=dict(read_modal_frequencies(case.rst.parent/"modal_frequencies.csv"))
                except OSError:self._mode_frequencies={}
                if switched:preferred_mode=(self._last_modal_settings or self.default_settings(True)).mode
                self.refresh_modes(preferred_mode)
            if switched:
                saved=self._last_modal_settings if modal else self._last_dynamic_settings
                self.apply(saved or self.default_settings(modal))
                self.section_picker.setCurrentIndex(0)
            self.update_controls()
            self.db_info.setText((f"{len(self._selected_cases)} Lastfall/-fälle ausgewählt"+
                (" · Vorschau / Stapel-PNG" if case.db else " · passende DB fehlt")) if case else
                "Vorhandene Lastfälle einzeln oder mehrfach auswählen.")
        finally:self._switching=False
        self.changed();self._refresh_buttons()

    def settings(self):
        # Unexposed legacy options retain their defaults or loaded template values.
        data=asdict(self._template_settings)
        for k,w in self.widgets.items():
            if k=="mode":
                if self._modal:data[k]=self.mode_value()
            elif isinstance(w,QComboBox):data[k]=w.currentData()
            elif isinstance(w,QCheckBox):data[k]=w.isChecked()
            elif isinstance(w,(QSpinBox,QDoubleSpinBox)):data[k]=w.value()
            elif isinstance(w,QPlainTextEdit):data[k]=w.toPlainText()
            else:data[k]=w.text()
        data["modal"]=self._modal
        if self._modal:data.update(quantity="Eigenform",peak_kind="abs",selection="peak",color="auto",legend=False,marker=False,marker_value=False)
        for k in ("custom_view","offset"):
            if isinstance(data[k],str):data[k]=parse_vec(data[k])
        if data["view"]=="Draufsicht" and data["vertical"] in ("Z","-Z"):data["vertical"]="Y"  # meaningful top-view up axis
        return PlotSettings(**data).validate()
    def apply(self,s):
        if s.modal!=self._modal:raise ValueError("Vorlage passt nicht zur Analyseart des ausgewählten Lastfalls.")
        self._template_settings=s
        for k,v in asdict(s).items():
            w=self.widgets.get(k)
            if w is None:continue
            if k=="mode":
                if not self._modal:continue
                if w.isEditable():w.setEditText(str(v))
                else:
                    index=w.findData(v)
                    if index>=0:w.setCurrentIndex(index)
                    elif not self._switching:raise ValueError(f"Eigenform {v} fehlt in der Frequenzliste.")
            elif isinstance(w,QComboBox):
                index=w.findData(v)
                if index>=0:w.setCurrentIndex(index)
            elif isinstance(w,QCheckBox):w.setChecked(v)
            elif isinstance(w,(QSpinBox,QDoubleSpinBox)):w.setValue(v)
            elif isinstance(w,QPlainTextEdit):w.setPlainText(v)
            else:w.setText(",".join(map(str,v)) if isinstance(v,(list,tuple)) else str(v))
    def save_template(self):
        try:
            s=self.settings();name,_=QFileDialog.getSaveFileName(self,"Grafikvorlage",str(self.project_dir/"Grafikvorlage.json"),"JSON (*.json)")
            if name:Path(name).write_text(json.dumps(asdict(s),indent=2),encoding="utf-8")
        except Exception as e:self.error(str(e))
    def load_template(self):
        name,_=QFileDialog.getOpenFileName(self,"Grafikvorlage",str(self.project_dir),"JSON (*.json)")
        if name:
            try:
                d=json.loads(Path(name).read_text(encoding="utf-8"));s=PlotSettings(**{k:v for k,v in d.items() if k in {f.name for f in fields(PlotSettings)}}).validate();self.apply(s)
            except Exception as e:self.error(str(e))
    def signature(self,s):
        def sig(p):
            try:
                x=Path(p).stat();return (str(Path(p).resolve()),x.st_size,x.st_mtime_ns)
            except OSError:return (p,None,None)
        # Force rescan is a one-shot action, not an image property.
        return (sig(self.rst.text()),sig(self.db.text()),str(self.exe),json.dumps(asdict(replace(s,force_rescan=False)),sort_keys=True))
    def changed(self,*_):
        if self._switching or self.worker or self._close_pending or not self.result:return
        try:
            s=self.settings()
            if self.signature(s)==self.preview_signature and not s.force_rescan:
                self.preview_title.setText("VORSCHAU");self.status.setText("Vorschau aktuell.");return
            self.preview_title.setText("VORSCHAU · vorheriges Bild")
            self.status.setText("Einstellungen geändert – Vorschau erstellen oder direkt exportieren.")
        except Exception as e:self.preview_title.setText("VORSCHAU · vorheriges Bild");self.status.setText(str(e))
    def start(self):
        if self.worker or self._close_pending:return False
        try:
            s=self.settings();rst=Path(self.rst.text());db=Path(self.db.text());sig=self.signature(s)
            if not self._selected_cases:raise ValueError("Bitte zuerst einen Lastfall auswählen.")
            if self._selected_cases[self.case_combo.currentIndex()].modal!=s.modal:raise ValueError("Analyseart passt nicht zum ausgewählten Lastfall.")
            if not s.force_rescan and self.result and sig==self.preview_signature and all(p.exists() for p in self.result.images):
                self.status.setText("Vorschau aus Cache – unveränderte Einstellungen");return True
            if not rst.is_file() or not db.is_file():raise ValueError("Bitte passende RST und DB auswählen. Gelöschte DB muss aus dem Original gesichert oder passend wiederhergestellt werden.")
            local=not s.force_rescan and self.result and self.preview_signature and sig[:3]==self.preview_signature[:3] and can_reprepare(self.result,s)
            self.timer.stop()
            if local:
                previous=self.result
                self.run_task(lambda p,c:reprepare(previous,s,p,c),lambda result:self.set_result(result,sig))
            else:
                exe=self.exe
                self.run_task(lambda p,c:render(rst,db,exe,s,p,c,session=self._native_session),lambda result:self.set_result(result,sig))
            return True
        except Exception as e:self.error(str(e));return False
    def set_result(self,result,sig):
        old=self.result;self.result=result;self.preview_signature=sig;self.index=0;self.preview_title.setText("VORSCHAU")
        self.slider.blockSignals(True);self.slider.setRange(0,len(result.images)-1);self.slider.setValue(0);self.slider.blockSignals(False);self.show_frame()
        self.status.setText(f"Vorschau fertig – {len(result.images)} Bild(er). Arbeitsordner: {result.root}")
        # A successful manual scan resets the force option without invalidating the image.
        self._template_settings=replace(self._template_settings,force_rescan=False)
        if old and old.root!=result.root:self._remove_preview(old.root)
    def run_task(self,func,success):
        if self.worker or self._close_pending:return False
        self.timer.stop();self.worker=Task(func,self);self._callback=success;self.worker.info.connect(self.task_info,Qt.QueuedConnection);self.worker.success.connect(self.on_success,Qt.QueuedConnection);self.worker.failure.connect(self.error,Qt.QueuedConnection);self.worker.finished.connect(self._worker_finished,Qt.QueuedConnection)
        self._failed=False;self._result_received=False;self._cancel_requested=False;self.log.clear();self.progress.setRange(0,0);self.source_box.setEnabled(False);self.tabs.setEnabled(False);self.section_picker.setEnabled(False);self.abort.show();self.abort.setEnabled(True);self.go.setEnabled(False);self.export_button.setEnabled(False);self.export.setEnabled(False);self.movie.setEnabled(False);self.batch.setEnabled(False);self.play.setEnabled(False);self.back.setEnabled(False);self.forward.setEnabled(False);self.slider.setEnabled(False)
        for b in self.template_buttons:b.setEnabled(False)
        self.worker.start();return True
    def on_success(self,result):
        self._result_received=True
        if self._cancel_requested or self._close_pending:
            if isinstance(result,Rendered):self._remove_preview(result.root)
            self._failed=True;return
        try:self._callback(result)
        except Exception as e:self.error(str(e))
    def _worker_finished(self):
        # Do not name this slot done(): QDialog.done(int) ends the modal dialog.
        worker=self.worker;self.worker=None
        if worker:worker.deleteLater()
        self._callback=None
        if self._close_pending:
            self._cleanup_preview()
            if self._close_native_session():return
            self.background_stopped.emit()
            return
        failed=self._failed or self._cancel_requested or not self._result_received
        self.progress.setRange(0,100);self.progress.setValue(0 if failed else 100)
        self.source_box.setEnabled(True);self.tabs.setEnabled(True);self.section_picker.setEnabled(True);self.abort.setEnabled(False);self.abort.hide();self.go.setEnabled(True);self._refresh_buttons()
        for b in self.template_buttons:b.setEnabled(True)
        self.update_controls()
        pending=self._pending_export;self._pending_export=None
        if self._cancel_requested:self.status.setText("Vorgang abgebrochen.")
        elif pending is not None and not failed:
            self.export_current(pending)
    def abort_task(self):
        self._pending_export=None
        if self.worker:
            self._cancel_requested=True;self.worker.requestInterruption();self.status.setText("Abbruch angefordert – laufender Lese-/Export-Schritt wird beendet …");self.abort.setEnabled(False)
    def _refresh_buttons(self):
        has=self.result is not None;many=has and len(self.result.images)>1
        self.export.setEnabled(has);self.movie.setEnabled(many);self.play.setEnabled(many);self.back.setEnabled(many);self.forward.setEnabled(many);self.slider.setEnabled(many);self.batch.setEnabled(bool(self._selected_cases));self.export_button.setEnabled(has or self.batch.isEnabled());self.animation_controls.setVisible(many or self.widgets["animation"].isChecked());self.movie.setVisible(many or self.widgets["animation"].isChecked())
    def set_index(self,i):
        if not self.result:return
        self.index=max(0,min(i,len(self.result.images)-1));self.slider.blockSignals(True);self.slider.setValue(self.index);self.slider.blockSignals(False);self.show_frame()
    def show_frame(self):
        if not self.result:return
        pix=QPixmap(str(self.result.images[self.index]));self.canvas.show_image(pix)
        f=self.result.frames[self.index];s=self.result.settings
        info=f"Mode {s.mode} · {f.time:.5g} Hz (normiert)" if s.modal else f"SET {f.set_id} · t = {f.time:.6g} s"
        if s.modal and s.animation:info+=f" · Phase {f.phase:.3f}"
        self.details.setText(f"{self.result.source.name} | Bild {self.index+1}/{len(self.result.images)} | {info} | Node {f.node} | {s.quantity} = {f.value*(1000 if s.quantity.startswith('U') and not s.modal else 1):.6g} {'mm' if s.quantity.startswith('U') and not s.modal else ('normiert' if s.modal else 'm/s²')}")
    def advance(self):
        if self.result:self.set_index((self.index+1)%len(self.result.images))
    def toggle_play(self):
        if self.timer.isActive():self.timer.stop()
        elif self.result:self.timer.start(max(1,round(1000/self.result.settings.fps)))
    def export_current(self,movie):
        if not self.result or self.worker or self._close_pending:return
        try:
            current=self.settings()
            if current.force_rescan or self.signature(current)!=self.preview_signature or not all(p.is_file() for p in self.result.images):
                self._pending_export=movie
                if not self.start():self._pending_export=None
                return
            s=self.result.settings
            if movie and len(self.result.images)<2:raise ValueError("Animation benötigt mindestens zwei Bilder.")
            f=self.result.frames[self.index];name=self.result.source.stem+f"_{s.quantity}_set{f.set_id}"
            file,chosen=QFileDialog.getSaveFileName(self,"Grafik exportieren",str(self.result.source.parent/(name+(".gif" if movie else ".png"))),"GIF (*.gif);;MP4 (*.mp4);;PNG-Sequenz (*.zip)" if movie else "PNG (*.png)")
            if not file:return
            if not Path(file).suffix:file += {"GIF (*.gif)":".gif","MP4 (*.mp4)":".mp4","PNG-Sequenz (*.zip)":".zip","PNG (*.png)":".png"}.get(chosen,".png")
            result=self.result;idx=self.index
            self.run_task(lambda p,c:export_rendered(result,file,idx,cancel=c),lambda target:self.status.setText(f"Exportiert: {target}"))
        except Exception as e:self.error(str(e))
    def batch_export(self):
        from models.studio_batch import build_items, export_batch
        if self.worker or self._close_pending:return
        try:
            cases=list(self._selected_cases)
            if not cases:raise ValueError("Bitte zuerst Lastfälle / Modalanalyse auswählen.")
            s=self.settings()
            if s.animation:raise ValueError("Stapel-PNG: Animation vorher deaktivieren.")
            dynamic=s if not s.modal else self._last_dynamic_settings
            if dynamic is None:dynamic=self.default_settings(False)
            modal=s if s.modal else self._last_modal_settings
            if modal is None:modal=self.default_settings(True)
            dialog=StudioBatchDialog(self,cases,*self._batch_options)
            try:
                if dialog.exec()!=QDialog.DialogCode.Accepted:return
                quantities=dialog.chosen_quantities();modes=dialog.chosen_modes()
                overview=dialog.overview.isChecked();shared=dialog.shared.isChecked()
                oldq,oldm,_,_=self._batch_options
                self._batch_options=(quantities or oldq,dialog.modes.text() if modes else oldm,overview,shared)
                items=build_items(cases,quantities,modes,dynamic,modal)
            finally:dialog.deleteLater()
            dest=QFileDialog.getExistingDirectory(self,f"Exportordner wählen – {len(items)} PNG-Dateien",str(self.project_dir))
            if not dest:return
            def finished(result):
                message=f"{len(result.images)}/{len(items)} PNG-Dateien exportiert: {dest}"
                if result.summary:message+=f" · {result.summary.name}"
                if result.errors:
                    message+=f" · {len(result.errors)} Fehler (Protokoll)"
                    self.set_log_visible(True)
                self.status.setText(message)
            self.run_task(lambda p,c:export_batch(items,dest,self.exe,p,c,session=self._native_session,overview=overview,shared_scale=shared),finished)
        except Exception as e:self.error(str(e))
    def error(self,message):
        self._failed=True;self._pending_export=None
        if self._close_pending:return
        self.status.setText(message);self.log.appendPlainText(message)
        # Never enter a nested modal event loop, including while a worker finishes.
        self.set_log_visible(True)
    @staticmethod
    def _remove_preview(root):
        # Only Rendered.root, never a user-selected export or RST/DB directory.
        # Removing a long animation must not block the GUI thread.
        Thread(target=shutil.rmtree,args=(root,),kwargs={"ignore_errors":True},daemon=True).start()

    def _cleanup_preview(self):
        result=self.result;self.result=None;self.preview_signature=None
        if result:self._remove_preview(result.root)

    def _close_native_session(self):
        # Keep the controller's existing worker guard active while releasing
        # the private graphics license. No synchronous exit in the GUI thread.
        if self._session_closing or not self._native_session.active:return False
        self._session_closing=True
        worker=Task(lambda p,c:self._native_session.close(),self)
        self.worker=worker
        worker.failure.connect(self._native_session_close_failed,Qt.QueuedConnection)
        worker.finished.connect(self._worker_finished,Qt.QueuedConnection)
        worker.start()
        return True

    def _native_session_close_failed(self,message):
        # Closing the dialog must not suppress a failed license-release warning.
        parent=self.parent()
        if parent is not None and hasattr(parent,"append_log"):
            parent.append_log(f"WARNUNG Grafikstudio MAPDL-Sitzung: {message}")

    def closeEvent(self,event):
        # Caption X hides, like minimize. The explicit Schließen button
        # retains reject() for safe cleanup and release of the MAPDL session.
        self.hide()
        event.ignore()

    def reject(self):
        # Closing is independent of cancellation. DPF calls may not respond to
        # interruption immediately. Keep this QObject alive until the worker
        # emits finished; the controller owns it even after exec() returns.
        if self._close_pending:return
        self._close_pending=True;self.timer.stop()
        self._pending_export=None
        if self.worker:
            self._cancel_requested=True;self.worker.requestInterruption()
        # Call QDialog's own reject/done(int), not a worker-finished slot.
        super().reject()
        if self.worker is None:
            self._cleanup_preview()
            self._close_native_session()
