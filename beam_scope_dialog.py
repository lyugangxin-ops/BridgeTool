"""Independent, read-only extrema analysis of existing transient RST files."""
from __future__ import annotations

import threading
from PySide6.QtCore import Qt, QThread, Signal, QSettings
from PySide6.QtWidgets import (QApplication, QDialog, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QComboBox, QLineEdit, QListWidget, QListWidgetItem,
    QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView, QPushButton,
    QProgressBar, QFileDialog, QFrame, QButtonGroup, QDialogButtonBox, QWidget)
from message_dialogs import MessageBox as QMessageBox
from input_controls import NoWheelComboBox
from models.beam_scope import (read_model_lines, read_extrema_multi, result_rows, export_rows,
    parse_ids, PRESETS, DEFAULT_SCOPES, DECK_SCOPES, MODE_LABELS, scope_counts, scope_label, parse_bounds, preview_count, bounds_text, RULE_LABELS, selection_args, preview_keys, read_preview_keys)
from lm71_queue_dialog import CompactRadioButton
from models.result_series import series_cases


class ScopeWorker(QThread):
    progress = Signal(int, str)
    completed = Signal(object, object)

    def __init__(self, cases, lines, scopes, manual, series, mode, parent=None, *, bounds=None, rule='all'):
        super().__init__(parent)
        self.args = cases, lines, scopes, manual, series, mode
        self.stop = threading.Event()
        self.bounds, self.rule = bounds, rule

    def run(self):
        cases, lines, scopes, manual, series, mode = self.args
        rows, errors = [], []
        for i, (label, path) in enumerate(cases):
            if self.stop.is_set():
                break
            def progress(p, msg):
                self.progress.emit(int((i + p/100) * 100 / len(cases)), f'{label} · {msg}')
            try:
                results = read_extrema_multi(path, lines, scopes, manual, mode,
                    progress=progress, cancelled=self.stop.is_set, bounds=self.bounds, rule=self.rule)
                if not self.stop.is_set():
                    for key, (peaks, count, sets) in results.items():
                        rows.extend(result_rows(label, series, path, key, peaks, count, sets,
                                                mode=mode, selected_scopes=scopes, bounds=self.bounds, rule=self.rule))
            except InterruptedError:
                break
            except Exception as exc:
                errors.append(f'{label}: {exc}')
        if self.stop.is_set():
            errors.append('Abgebrochen. Nur vollständig ausgewertete Lastfälle werden angezeigt.')
        self.completed.emit(rows, errors)


class PreviewWorker(QThread):
    completed = Signal(object, str)

    def __init__(self, path, lines, scopes, manual, bounds, rule, parent=None):
        super().__init__(parent)
        self.args = path, lines, scopes, manual, bounds, rule
        self.stop = threading.Event()

    def run(self):
        try:
            keys = read_preview_keys(*self.args)
            if not self.stop.is_set():
                self.completed.emit(keys, '')
        except Exception as exc:
            if not self.stop.is_set():
                self.completed.emit(None, str(exc))


class EvaluationSettingsDialog(QDialog):
    """Only evaluation mode; accepting persists, cancelling changes nothing."""
    def __init__(self, parent, mode):
        super().__init__(parent)
        self.setObjectName('scopeSettingsDialog')
        self.setWindowTitle('Auswertungseinstellungen')
        self.setStyleSheet('QDialog#scopeSettingsDialog {background:white;} QLabel {color:#333;} QPushButton {background:#f5f5f5; color:#222; border:1px solid #ccc; border-radius:6px; padding:6px 12px;} QPushButton:hover {background:#e8e8e8;}')
        layout = QVBoxLayout(self); layout.setContentsMargins(16,16,16,16); layout.setSpacing(8)
        self.group = QButtonGroup(self); self.radios = {}
        for key, desc in [('combined','Ein gemeinsames Minimum und Maximum je Größe und Lastfall.'),
                          ('groups','Minimum und Maximum getrennt für jede gewählte Bauteilgruppe.')]:
            radio = CompactRadioButton(MODE_LABELS[key]); self.group.addButton(radio)
            self.radios[key] = radio; layout.addWidget(radio)
            hint = QLabel(desc); hint.setWordWrap(True); hint.setStyleSheet('color:#666; padding-left:23px;'); layout.addWidget(hint)
        self.radios.get(mode,self.radios['combined']).setChecked(True)
        buttons = QDialogButtonBox(); buttons.addButton('Übernehmen',QDialogButtonBox.ButtonRole.AcceptRole); buttons.addButton('Abbrechen',QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
        self.setFixedWidth(390); self.adjustSize()

    def selected_mode(self):
        return next(key for key, radio in self.radios.items() if radio.isChecked())


class SelectionDialog(QDialog):
    """One compact selector; only show fields relevant to the chosen method."""
    def __init__(self, parent, lines, state):
        super().__init__(parent)
        from gui import PlainCheckBox
        self.lines = lines
        self.setObjectName('scopeSelectionDialog')
        self.setWindowTitle('Auswertebereich')
        self.setStyleSheet('QDialog#scopeSelectionDialog {background:white;} QLabel {color:#333;} QPushButton {background:#f5f5f5; color:#222; border:1px solid #ccc; border-radius:5px; padding:5px 10px;} QPushButton:hover {background:#e8e8e8;}')
        layout = QVBoxLayout(self); layout.setContentsMargins(14,14,14,14); layout.setSpacing(8)
        self.method = NoWheelComboBox()
        for key,label in [('groups','Bauteilgruppen'),('coords','Koordinaten'),('ids','Element-IDs')]:
            self.method.addItem(label,key)
        layout.addWidget(self.method)
        self.group_panel = QWidget(); g = QVBoxLayout(self.group_panel); g.setContentsMargins(0,0,0,0); g.setSpacing(3)
        tools = QHBoxLayout()
        for label, keys in [('Alle',tuple(PRESETS)),('Fahrbahnebene',DECK_SCOPES),('Keine',())]:
            button=QPushButton(label); tools.addWidget(button); button.clicked.connect(lambda _,k=keys:self._choose(k))
        tools.addStretch(1); g.addLayout(tools)
        self.checks={}; counts=scope_counts(lines)
        for key,(label,_) in PRESETS.items():
            box=PlainCheckBox(f'{label} ({counts[key]})'); box.setMinimumHeight(24)
            box.setChecked(key in state['groups']); self.checks[key]=box; g.addWidget(box)
        layout.addWidget(self.group_panel)
        self.coord_panel=QWidget(); c=QGridLayout(self.coord_panel); c.setContentsMargins(0,0,0,0); c.setSpacing(5)
        c.addWidget(QLabel('Achse'),0,0); c.addWidget(QLabel('Min [m]'),0,1); c.addWidget(QLabel('Max [m]'),0,2)
        self.fields=[]
        for i,(axis,pair) in enumerate(zip('XYZ',state['limits']),1):
            c.addWidget(QLabel(axis),i,0); edits=[]
            for j,value in enumerate(pair,1):
                edit=QLineEdit(value); edit.setPlaceholderText('offen'); c.addWidget(edit,i,j); edits.append(edit)
            self.fields.append(edits)
        preset=QPushButton('Fahrbahnebene Z = 10,05 m'); preset.clicked.connect(self._deck_bounds); c.addWidget(preset,4,0,1,3)
        self.rule=NoWheelComboBox()
        for key,label in RULE_LABELS.items(): self.rule.addItem(label,key)
        self.rule.setCurrentIndex(max(0,self.rule.findData(state['rule'])))
        self.rule.setToolTip('Gerade Balken: Endknoten und geometrischer Mittelknoten; keine Orientierungsknoten.')
        c.addWidget(QLabel('Kriterium'),5,0); c.addWidget(self.rule,5,1,1,2)
        layout.addWidget(self.coord_panel)
        self.id_panel=QWidget(); h=QVBoxLayout(self.id_panel); h.setContentsMargins(0,0,0,0); h.setSpacing(3)
        self.manual_check=PlainCheckBox('Zusätzliche Element-IDs'); self.manual_check.setChecked(state['extra_ids']); h.addWidget(self.manual_check)
        self.ids=QLineEdit(state['ids']); self.ids.setPlaceholderText('z. B. 1, 48, 86'); h.addWidget(self.ids); layout.addWidget(self.id_panel)
        self.summary=QLabel(); self.summary.setWordWrap(True); layout.addWidget(self.summary)
        buttons=QDialogButtonBox(); self.apply=buttons.addButton('Übernehmen',QDialogButtonBox.ButtonRole.AcceptRole); buttons.addButton('Abbrechen',QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
        self.method.setCurrentIndex(max(0,self.method.findData(state['method'])))
        self.method.currentIndexChanged.connect(self._refresh); self.rule.currentIndexChanged.connect(self._refresh)
        for box in (*self.checks.values(),self.manual_check): box.toggled.connect(self._refresh)
        for edits in self.fields:
            for edit in edits: edit.textChanged.connect(self._refresh)
        self.ids.textChanged.connect(self._refresh)
        self.setFixedWidth(410); self._refresh()

    def _choose(self, keys):
        for key,box in self.checks.items():
            box.blockSignals(True); box.setChecked(key in keys); box.blockSignals(False)
        self._refresh()

    def _deck_bounds(self):
        for edits,pair in zip(self.fields,(('0','65.5'),('0','10.2'),('10.049','10.051'))):
            for edit,value in zip(edits,pair): edit.setText(value)
        self.rule.setCurrentIndex(0)
        self._refresh()

    def state(self):
        return dict(method=self.method.currentData(),groups=tuple(k for k,b in self.checks.items() if b.isChecked()),
                    limits=tuple(tuple(e.text() for e in pair) for pair in self.fields),rule=self.rule.currentData(),
                    ids=self.ids.text(),extra_ids=self.manual_check.isChecked())

    def _refresh(self,*_):
        method=self.method.currentData()
        self.group_panel.setVisible(method=='groups'); self.coord_panel.setVisible(method=='coords')
        self.id_panel.setVisible(method in ('groups','ids')); self.manual_check.setVisible(method!='ids')
        self.ids.setVisible(method=='ids' or self.manual_check.isChecked())
        try:
            scopes,manual,bounds,rule=selection_args(self.state())
            count=preview_count(self.lines,scopes,bounds,rule)
            if not manual and not count: raise ValueError('Keine Balken ausgewählt.')
            self.summary.setText(selection_summary(self.lines,scopes,manual,bounds,rule)); self.summary.setToolTip(bounds_text(bounds,rule)); self.apply.setEnabled(True)
        except ValueError as exc:
            self.summary.setText(str(exc)); self.apply.setEnabled(False)
        self.adjustSize()


def selection_summary(lines,scopes,manual,bounds,rule):
    count=preview_count(lines,scopes,bounds,rule)
    if bounds is not None: title='Koordinaten'
    elif scopes==('manual',): return f'Element-IDs · {len(manual)} ID(s), RST-Prüfung'
    elif scopes==tuple(PRESETS): title='Gesamtes Tragwerk'
    else: title='Bauteilgruppen'
    extra=f' + {len(manual)} ID(s), RST-Prüfung' if manual else ''
    return f'{title} · {count} / {len(lines)} Balken{extra}'


class BeamScopeDialog(QDialog):
    def __init__(self, parent, sources, model_path, active_root=None):
        super().__init__(parent)
        self.setObjectName('workflowDialog')
        self.setWindowTitle('Schnittgrößen · Auswertebereich')
        from window_controls import native_window_controls
        native_window_controls(self)
        area = self.screen().availableGeometry()
        self.resize(min(1080, area.width()-40), min(720, area.height()-70))
        self.lines = read_model_lines(model_path)
        self.counts = scope_counts(self.lines)
        self.settings = QSettings('BridgeTool','BridgeTool')
        self.mode = self.settings.value('beam_scope/evaluation_mode','combined')
        if self.mode not in MODE_LABELS: self.mode = 'combined'
        self.worker = None
        self.rows = []
        self.sources, self.catalogs = [], []
        for source in sources:
            catalog = {k:p for k,p in series_cases(source).items() if k[-1]=='transient'}
            if catalog:
                self.sources.append(source); self.catalogs.append(catalog)
        layout = QVBoxLayout(self); layout.setContentsMargins(12,12,12,12); layout.setSpacing(8)
        card = QFrame(); card.setObjectName('panelCard'); grid = QGridLayout(card)
        self.series = NoWheelComboBox()
        for source in self.sources: self.series.addItem(source.label)
        self.series.setCurrentIndex(next((i for i,s in enumerate(self.sources) if s.root==active_root),0))
        self.selection = dict(method='groups', groups=DEFAULT_SCOPES,
            limits=(('0','65.5'),('0','10.2'),('10.049','10.051')), rule='all', ids='', extra_ids=False)
        self.scope = QWidget(); scope_layout=QHBoxLayout(self.scope); scope_layout.setContentsMargins(0,0,0,0); scope_layout.setSpacing(6)
        self.scope_summary=QLabel(); self.scope_summary.setWordWrap(True); scope_layout.addWidget(self.scope_summary,1)
        self.select_btn=QPushButton('Bereich wählen …'); scope_layout.addWidget(self.select_btn)
        self.options_btn=QPushButton('Auswertung …'); scope_layout.addWidget(self.options_btn)
        self.preview_btn=QPushButton('Im Modell anzeigen'); scope_layout.addWidget(self.preview_btn)
        grid.addWidget(QLabel('Ergebnisserie'),0,0); grid.addWidget(self.series,0,1)
        grid.addWidget(QLabel('Auswertebereich'),1,0,Qt.AlignmentFlag.AlignTop); grid.addWidget(self.scope,1,1)
        self.cases = QListWidget(); self.cases.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.cases.setMaximumHeight(115)
        self.cases.setToolTip('Mehrere Lastfälle mit Strg oder Umschalt auswählen.')
        grid.addWidget(QLabel('Lastfälle'),2,0,Qt.AlignmentFlag.AlignTop); grid.addWidget(self.cases,2,1)
        grid.setColumnStretch(1,1); layout.addWidget(card)
        note=QLabel('Lokale Schnittgrößen Vz und My an I/J über alle gespeicherten Zeitschritte. Keine neue MAPDL-Berechnung.'); note.setWordWrap(True); layout.addWidget(note)
        self.table=QTableWidget(0,10); self.table.setHorizontalHeaderLabels(['Lastfall','Auswertebereich','Größe','Extremum','Wert','Element:Ende','Sektion','Node','t [s]','Satz'])
        self.table.setAlternatingRowColors(True); self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide(); self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table,1)
        self.status=QLabel('Bereit'); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.progress=QProgressBar(); self.progress.hide(); layout.addWidget(self.progress)
        buttons=QHBoxLayout(); self.start=QPushButton('Auswertung starten'); self.cancel=QPushButton('Abbrechen'); self.cancel.hide()
        self.copy=QPushButton('Maßgebende Schnitte kopieren'); self.csv=QPushButton('CSV'); self.close_btn=QPushButton('Schließen')
        buttons.addWidget(self.start); buttons.addWidget(self.cancel); buttons.addStretch(1)
        for b in (self.copy,self.csv,self.close_btn): buttons.addWidget(b)
        layout.addLayout(buttons)
        self.start.clicked.connect(self._start); self.cancel.clicked.connect(self._cancel); self.close_btn.clicked.connect(self.reject)
        self.copy.clicked.connect(self._copy); self.csv.clicked.connect(self._export)
        self.series.currentIndexChanged.connect(self._catalog)
        self.select_btn.clicked.connect(self._select)
        self.options_btn.clicked.connect(self._settings)
        self.preview_btn.clicked.connect(self._show_selection)
        self.cases.itemSelectionChanged.connect(self._case_changed)
        self._catalog(); self._scope_changed()

    def _select(self):
        dialog=SelectionDialog(self,self.lines,self.selection)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            state=dialog.state()
            if state!=self.selection:
                self.selection=state; self._scope_changed()
            self._show_selection()
        dialog.deleteLater()

    def _case_changed(self):
        self._clear()
        if selection_args(self.selection)[1]:
            self.parentWidget().model_geometry_preview.clear_beam_selection()

    def _publish_selection(self, keys, label):
        window = self.parentWidget()
        if getattr(window, "_active_workflow_id", 0) == 2:
            window._show_workflow_page(0)
        window.model_geometry_preview.set_beam_selection(keys, label)
        window.show_model_preview()

    def _show_selection(self):
        if self.worker is not None:
            return
        scopes,manual,bounds,rule=selection_args(self.selection)
        if not manual:
            keys=preview_keys(self.lines, scopes, bounds, rule)
            self._publish_selection(keys, f'{len(keys)} Balken ausgewählt')
            return
        # IDs cannot be mapped safely from APDL line numbers. Resolve against
        # the first explicitly selected RST; subsequent cases are still verified
        # individually by the existing evaluator.
        items=sorted(self.cases.selectedItems(), key=self.cases.row)
        if not items:
            QMessageBox.warning(self,'Modell','Bitte einen Lastfall für die FE-Netzprüfung auswählen.')
            return
        item=items[0]
        self._preview_label=item.text()
        self.parentWidget().model_geometry_preview.clear_beam_selection()
        self._busy(True); self.progress.setRange(0,0)
        self.status.setText('FE-Netz wird gelesen …')
        self.worker=PreviewWorker(item.data(Qt.ItemDataRole.UserRole),self.lines,scopes,manual,bounds,rule,self)
        self.worker.completed.connect(self._preview_done)
        self.worker.finished.connect(self._finished); self.worker.start()

    def _preview_done(self, keys, error):
        if error:
            self.status.setText('FE-Netzprüfung fehlgeschlagen: '+error)
        elif keys is not None:
            self._publish_selection(keys, f'{len(keys)} Balken · {self._preview_label}')
            self.status.setText('Auswahl im Modell markiert.')

    def _settings(self):
        dialog = EvaluationSettingsDialog(self,self.mode)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            mode = dialog.selected_mode()
            if mode != self.mode:
                self.mode = mode; self.settings.setValue('beam_scope/evaluation_mode',mode); self._scope_changed()
        dialog.deleteLater()

    def _catalog(self,*_):
        self.cases.clear(); i=self.series.currentIndex()
        if 0<=i<len(self.catalogs):
            for (train,v,track,_),path in sorted(self.catalogs[i].items()):
                item=QListWidgetItem(f'HSLM-{train} · {float(v):g} km/h · {track.replace("track","Gleis ")}')
                item.setData(Qt.ItemDataRole.UserRole,str(path)); item.setToolTip(str(path)); self.cases.addItem(item)
            if self.cases.count(): self.cases.setCurrentRow(0)
        self._clear()

    def _scope_changed(self,*_):
        scopes,manual,bounds,rule=selection_args(self.selection)
        self.scope_summary.setText(selection_summary(self.lines,scopes,manual,bounds,rule)+' · '+MODE_LABELS[self.mode])
        self.scope_summary.setToolTip(bounds_text(bounds,rule) or ', '.join(scope_label(k) for k in scopes))
        self._clear()

    def _can_start(self):
        if not self.cases.selectedItems(): return False
        try:
            scopes,manual,bounds,rule=selection_args(self.selection)
            return bool(manual or preview_count(self.lines,scopes,bounds,rule))
        except ValueError: return False

    def _clear(self,*_):
        self.rows=[]; self.table.setRowCount(0); self.status.setText('Bereit'); self.status.setToolTip('')
        self.copy.setEnabled(False); self.csv.setEnabled(False); self.start.setEnabled(self._can_start())

    def _busy(self,busy):
        for w in (self.series,self.scope,self.cases,self.close_btn): w.setEnabled(not busy)
        self.cancel.setVisible(busy); self.progress.setVisible(busy)
        self.start.setEnabled(not busy and self._can_start())
        self.copy.setEnabled(not busy and bool(self.rows)); self.csv.setEnabled(not busy and bool(self.rows))

    def _start(self):
        items=self.cases.selectedItems()
        if not self._can_start(): return
        try:
            scopes,manual,bounds,rule=selection_args(self.selection)
        except ValueError as exc:
            QMessageBox.warning(self,'Auswertebereich',str(exc)); return
        self._clear(); self._busy(True); self.progress.setValue(0)
        self.worker=ScopeWorker([(i.text(),i.data(Qt.ItemDataRole.UserRole)) for i in items], self.lines,
            scopes,manual,self.series.currentText(),self.mode,self,bounds=bounds,rule=rule)
        self.worker.progress.connect(self._progress); self.worker.completed.connect(self._display)
        self.worker.finished.connect(self._finished); self.worker.start()

    def _progress(self,p,msg):
        self.progress.setValue(p); self.status.setText(msg)

    def _cancel(self):
        if self.worker is not None: self.worker.stop.set(); self.status.setText('Abbruch angefordert …')

    def _display(self,rows,errors):
        self.rows=rows; self.table.setRowCount(len(rows))
        for i,r in enumerate(rows):
            scope_text = ('Gemeinsam' if r['mode']=='combined' else scope_label(r['scope']))
            values=(r['case'],scope_text,f"{r['component']} [{r['unit']}]",r['limit']+(' *' if r['governing'] else ''),
                f"{r['value']:.3f}",f"{r['element']}:{r['end']}",r['section'],r['node'],f"{r['time_s']:.6g}",r['result_set'])
            for j,value in enumerate(values):
                item=QTableWidgetItem(str(value)); item.setToolTip(f"x={r['x_m']:.6g}, y={r['y_m']:.6g}, z={r['z_m']:.6g} m\n{r['rst_path']}\n{r['selected_scopes']}\n{r.get('coordinate_filter','')}")
                if r['governing']:
                    font=item.font(); font.setBold(True); item.setFont(font)
                self.table.setItem(i,j,item)
        self.status.setText(f'{len({r["rst_path"] for r in rows})} Lastfälle · {len(rows)//4} Auswertegruppen · * größter Betrag je Größe und Gruppe' + (f' · {len(errors)} Hinweis(e)' if errors else ''))
        self.status.setToolTip('\n'.join(errors))
        if errors: QMessageBox.warning(self,'Auswertung · Hinweise','\n'.join(errors))

    def _finished(self):
        worker=self.worker; self.worker=None
        if worker: worker.deleteLater()
        self.progress.setRange(0,100)
        self._busy(False)

    def _copy(self):
        ids=list(dict.fromkeys(f"{r['element']}:{r['end']}" for r in self.rows if r['governing']))
        QApplication.clipboard().setText('; '.join(ids))
        self.status.setText('Maßgebende Schnitte kopiert: '+ '; '.join(ids))

    def _export(self):
        path,_=QFileDialog.getSaveFileName(self,'Schnittgrößen exportieren','Schnittgroessen_Auswertebereich.csv','CSV (*.csv)')
        if path:
            try: export_rows(path,self.rows)
            except Exception as exc: QMessageBox.warning(self,'CSV',str(exc))

    def reject(self):
        if self.worker is not None: self._cancel(); return
        super().reject()

    def closeEvent(self,event):
        if self.worker is not None: self._cancel(); event.ignore(); return
        super().closeEvent(event)
