"""German Rayleigh calibration dialog; no assumed bridge frequencies."""
from __future__ import annotations
import math
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel,
    QFrame, QTableWidget, QTableWidgetItem, QHeaderView,
    QDialogButtonBox, QAbstractItemView)
from message_dialogs import MessageBox as QMessageBox
from gui import PlainCheckBox
from workflow_widgets import WorkflowComboBox, themed_spin_box
from models.damping import RayleighDamping


class DampingDialog(QDialog):
    def __init__(self, parent, modes, characteristics, current=None, initial_enabled=None):
        super().__init__(parent)
        # Reuse the parent window's shared workflow-dialog stylesheet.
        self.setObjectName("workflowDialog")
        self.setWindowTitle('Rayleigh-Dämpfung · Transient FULL')
        from window_controls import native_window_controls
        native_window_controls(self)
        self.setMinimumSize(720, 580)
        self.resize(780, 650)
        self.calibration = current
        self.modes = [(int(m), float(f)) for m,f in modes if math.isfinite(f) and f > 0]
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        header = QFrame()
        header.setObjectName("dialogHeaderCard")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(14, 10, 14, 10)
        header_layout.setSpacing(4)
        title = QLabel("Rayleigh-Dämpfung")
        title.setObjectName("dialogSectionTitle")
        header_layout.addWidget(title)
        self.enabled = PlainCheckBox('Rayleigh-Dämpfung berücksichtigen')
        self.enabled.setChecked(current is not None if initial_enabled is None else initial_enabled)
        header_layout.addWidget(self.enabled)
        explanation = QLabel('Zwei Referenzfrequenzen wählen oder manuell eingeben. '
            'Bei beiden Frequenzen gilt das vorgegebene Lehr’sche Dämpfungsmaß. '
            'Für andere Moden kann die Dämpfung abweichen. 0,5 % ist ein Vorschlagswert, keine Messung.')
        explanation.setWordWrap(True)
        header_layout.addWidget(explanation)
        layout.addWidget(header)
        settings = QFrame()
        settings.setObjectName("panelCard")
        form = QFormLayout(settings)
        form.setContentsMargins(14, 12, 14, 12)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.addWidget(settings)
        self.zeta = themed_spin_box(); self.zeta.setDecimals(4); self.zeta.setRange(0.0001, 99.9999)
        self.zeta.setSuffix(' %'); self.zeta.setSingleStep(.1); self.zeta.setValue(current.zeta_percent if current else .5)
        form.addRow('Lehr’sches Dämpfungsmaß ζ', self.zeta)
        self.selectors = []; self.spins = []
        for index in range(2):
            row = QHBoxLayout(); selector = WorkflowComboBox(); selector.addItem('Manuelle Eingabe', None)
            for m,f in self.modes:
                c = characteristics.get(m)
                label = f'Mode {m}: {f:.6g} Hz' + (f' · {c.classification}' if c else '')
                selector.addItem(label, f)
            spin = themed_spin_box(); spin.setDecimals(9); spin.setRange(0, 100000); spin.setSuffix(' Hz')
            spin.setValue((current.f1_hz,current.f2_hz)[index] if current else 0.)
            if current:
                for j in range(1, selector.count()):
                    if math.isclose(selector.itemData(j),spin.value(),rel_tol=1e-9,abs_tol=1e-9):
                        selector.setCurrentIndex(j); spin.setEnabled(False); break
            row.addWidget(selector, 2); row.addWidget(spin, 1)
            form.addRow(f'Referenzfrequenz f{index+1}', row)
            self.selectors.append(selector); self.spins.append(spin)
            selector.currentIndexChanged.connect(lambda _, s=selector, b=spin: self._select(s,b))
            spin.valueChanged.connect(self.refresh)
        self.coefficients = QLabel()
        self.coefficients.setObjectName("modalStatusLabel")
        self.coefficients.setWordWrap(True)
        layout.addWidget(self.coefficients)
        self.table = QTableWidget(0,3); self.table.setHorizontalHeaderLabels(['Mode','f [Hz]','ζ(f) [%]'])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        hint = QLabel('Hinweis: Für Beschleunigungen auch höhere relevante Moden prüfen. '
            'Bei deaktivierter Option werden ALPHAD und BETAD auf null gesetzt. '
            'Andere Dämpfungsvorgaben im Ausgangsmodell sind gesondert zu prüfen. '
            'Gedämpfte Serien erhalten einen separaten Ergebnisordner.')
        hint.setWordWrap(True)
        hint.setObjectName("inputHintLabel")
        layout.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Übernehmen'); buttons.button(QDialogButtonBox.Cancel).setText('Abbrechen')
        buttons.button(QDialogButtonBox.Ok).setObjectName("primaryButton")
        buttons.accepted.connect(self.apply); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
        self.enabled.toggled.connect(self.refresh); self.zeta.valueChanged.connect(self.refresh)
        self.refresh()

    def _select(self, selector, spin):
        freq = selector.currentData()
        spin.setEnabled(freq is None)
        if freq is not None: spin.setValue(freq)
        self.refresh()

    def candidate(self):
        if not self.enabled.isChecked(): return None
        values = [s.currentData() if s.currentData() is not None else b.value() for s,b in zip(self.selectors,self.spins)]
        return RayleighDamping(*values, self.zeta.value())

    def refresh(self, *_):
        try: d = self.candidate()
        except ValueError as exc:
            self.coefficients.setText(str(exc)); self.table.setRowCount(0); return
        self.coefficients.setText('ALPHAD = 0 · BETAD = 0' if d is None else
            f'ALPHAD = {d.alpha:.12g} 1/s\nBETAD = {d.beta:.12g} s')
        self.table.setRowCount(len(self.modes))
        for row,(m,f) in enumerate(self.modes):
            for col,value in enumerate((str(m),f'{f:.9g}', f'{d.ratio_percent(f):.6g}' if d else '0')):
                self.table.setItem(row,col,QTableWidgetItem(value))

    def apply(self):
        try: self.calibration = self.candidate()
        except ValueError as exc:
            QMessageBox.warning(self,'Dämpfung',str(exc)); return
        self.accept()
