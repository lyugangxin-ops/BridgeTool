"""Dialogs use BridgeTool's existing workflowDialog theme."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, QFrame,
    QPushButton, QComboBox, QFormLayout, QSpinBox, QPlainTextEdit)

from input_controls import NoWheelComboBox, NoWheelSpinBox

def _header(layout, title, text):
    frame=QFrame(); frame.setObjectName('dialogHeaderCard')
    box=QVBoxLayout(frame); box.setContentsMargins(14,10,14,10)
    label=QLabel(title); label.setObjectName('dialogSectionTitle'); box.addWidget(label)
    label=QLabel(text); label.setWordWrap(True); label.setTextFormat(Qt.PlainText); box.addWidget(label)
    layout.addWidget(frame)


def confirm_acceleration(parent, path, error):
    dialog=QDialog(parent); dialog.setObjectName('workflowDialog'); dialog.setWindowTitle('Beschleunigung · RST-Auswertung')
    dialog.setMinimumWidth(620)
    layout=QVBoxLayout(dialog); layout.setContentsMargins(14,14,14,14); layout.setSpacing(10)
    _header(layout,'Direkte Beschleunigung nicht verfügbar', f'{path.name}\n\nSoll Az durch die numerische zweite Ableitung der Verschiebung Uz bestimmt werden? Die Methode kann insbesondere hochfrequente Spitzen verändern. Die RST-Datei bleibt unverändert.')
    text=QPlainTextEdit(str(error)); text.setReadOnly(True); text.setMaximumHeight(120); layout.addWidget(text)
    label=QLabel('Bei Abbrechen wird nur die Auswertung abgebrochen. Bereits berechnete RST-Dateien bleiben erhalten.'); label.setWordWrap(True); layout.addWidget(label)
    buttons=QHBoxLayout(); buttons.addStretch(1)
    yes=QPushButton('Numerisch ableiten'); no=QPushButton('Abbrechen'); no.setDefault(True)
    yes.clicked.connect(dialog.accept); no.clicked.connect(dialog.reject)
    buttons.addWidget(yes); buttons.addWidget(no); layout.addLayout(buttons)
    result=dialog.exec()==QDialog.Accepted; dialog.deleteLater(); return result


class SeriesComparisonDialog(QDialog):
    def __init__(self,parent,series,train,track,speed,node):
        super().__init__(parent); self.setObjectName('workflowDialog'); self.setWindowTitle('Vergleich der Ergebnisserien'); self.setMinimumWidth(650)
        from window_controls import native_window_controls
        native_window_controls(self)
        self.series=series; layout=QVBoxLayout(self); layout.setContentsMargins(14,14,14,14); layout.setSpacing(10)
        _header(layout,'Mit / ohne Dämpfung vergleichen','Zwei Ergebnisserien auswählen. Für Zeitverläufe wird genau derselbe FE-Knoten verwendet. Unterschiedliche Az-Quellen werden getrennt gekennzeichnet.')
        card=QFrame(); card.setObjectName('panelCard'); form=QFormLayout(card); form.setContentsMargins(14,12,14,12)
        self.first=NoWheelComboBox(); self.second=NoWheelComboBox()
        for item in series:
            self.first.addItem(item.label); self.second.addItem(item.label)
        self.first.setCurrentIndex(next((i for i,x in enumerate(series) if x.series_id=='Ohne_Daempfung'),0))
        self.second.setCurrentIndex(next((i for i,x in enumerate(series) if x.series_id.lower().startswith('rayleigh_')),min(1,len(series)-1)))
        form.addRow('Ergebnisserie 1',self.first); form.addRow('Ergebnisserie 2',self.second)
        self.kind=NoWheelComboBox()
        for label,key in [('Uz · Geschwindigkeit','speed_uz'),('Az · Geschwindigkeit','speed_az'),('Uz · Zeitverlauf','time_uz'),('Az · Zeitverlauf','time_az')]:self.kind.addItem(label,key)
        form.addRow('Darstellung',self.kind)
        self.train=NoWheelComboBox(); self.train.addItems([f'A{i}' for i in range(1,11)]+['B']); self.train.setCurrentText(train)
        self.track=NoWheelComboBox()
        tracks={'track1','track2',track}
        try:
            from models.track_detection import track_items
            window=getattr(parent,'window',None)
            owner=parent if hasattr(parent,'bridge_model_edit') else window() if callable(window) else None
            if owner is not None and hasattr(owner,'bridge_model_edit'):
                tracks.update(k for _,k,_ in track_items(owner.bridge_model_edit.text().strip()))
        except (OSError,ValueError):
            pass
        self.track.addItems(sorted(tracks,key=lambda t:(len(t),t))); self.track.setCurrentText(track)
        self.speed=NoWheelComboBox(); self.speed.setEditable(True); self.speed.addItem(f'{speed:g}'); self.speed.setCurrentText(f'{speed:g}')
        self.node=NoWheelSpinBox(); self.node.setRange(0,999999999); self.node.setSpecialValueText('Auto (Serie 1)'); self.node.setValue(node or 0)
        form.addRow('Lastmodell HSLM',self.train); form.addRow('Gleis',self.track); form.addRow('Geschwindigkeit [km/h]',self.speed); form.addRow('Kontrollknoten',self.node)
        layout.addWidget(card)
        buttons=QHBoxLayout(); buttons.addStretch(1); ok=QPushButton('Vergleichen'); cancel=QPushButton('Abbrechen'); buttons.addWidget(ok); buttons.addWidget(cancel); layout.addLayout(buttons)
        self.kind.currentIndexChanged.connect(self._sync); self.first.currentIndexChanged.connect(self._sync); self.second.currentIndexChanged.connect(self._sync); self.train.currentIndexChanged.connect(self._sync); self.track.currentIndexChanged.connect(self._sync)
        self._ok=ok; self._sync(); ok.clicked.connect(self.accept); cancel.clicked.connect(self.reject)
    def _sync(self,*_):
        is_time=self.kind.currentData().startswith('time'); self.speed.setEnabled(is_time); self.node.setEnabled(is_time)
        self._ok.setEnabled(self.first.currentIndex()!=self.second.currentIndex())
    def selection(self):
        return self.series[self.first.currentIndex()], self.series[self.second.currentIndex()], self.kind.currentData(), self.train.currentText(), self.track.currentText(), float(self.speed.currentText().replace(',','.')) if self.kind.currentData().startswith('time') else None, self.node.value()
