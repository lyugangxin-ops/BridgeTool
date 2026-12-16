"""Modeless, multi-train fixed-node speed scan. RST reads run in a QThread."""
from __future__ import annotations
import threading
from pathlib import Path
from PySide6.QtCore import QThread, Signal, Qt, QUrl, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel,
    QComboBox, QLineEdit, QDoubleSpinBox, QPushButton, QProgressBar, QPlainTextEdit,
    QFileDialog, QFrame, QWidget, QScrollArea, QTabWidget, QListWidget, QMenu)
from message_dialogs import MessageBox as QMessageBox
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from input_controls import NoWheelComboBox, NoWheelDoubleSpinBox
from models.node_speed_scan import parse_nodes, plot_curves, write_csv
from models.node_scan_batch import new_export_dir, curve_filename, run_batch, job_identity, job_label
from models.result_series import series_cases
from models.node_scan_state import load_state, save_state, pending_snapshot, validate_jobs


class NodeScanWorker(QThread):
    progress = Signal(int, int, str)
    group_done = Signal(object, object, bool)
    group_update = Signal(object, object)
    completed = Signal(bool)
    failed = Signal(str)
    warning = Signal(str)

    def __init__(self, jobs, directory, parent=None):
        super().__init__(parent)
        self.jobs, self.directory = jobs, directory
        self.stop_requested = threading.Event()

    def run(self):
        try:
            run_batch(self.jobs, self.directory, progress=self.progress.emit,
                      cancelled=self.stop_requested.is_set, group_done=self.group_done.emit,
                      group_update=self.group_update.emit, warning=self.warning.emit)
            self.completed.emit(self.stop_requested.is_set())
        except Exception as exc:
            self.failed.emit(str(exc))


class NodeSpeedScanDialog(QDialog):
    def __init__(self, parent, sources, *, active_root=None, train='A1', track='track1', node=0, project_base=None):
        super().__init__(parent)
        from gui import PlainCheckBox
        self._checkbox_type = PlainCheckBox
        self.setObjectName('workflowDialog')
        # Override the main window dark background only inside this dialog.
        self.setStyleSheet("""
            QDialog#workflowDialog { background: #ECECEC; }
            QDialog#workflowDialog QPushButton { background:#F4F4F4; color:#111111; border:1px solid #D4D4D4; border-radius:6px; min-height:20px; padding:5px 9px; }
            QDialog#workflowDialog QPushButton:hover {background:#E7E7E7;}
            QDialog#workflowDialog QPushButton:disabled {background:#F4F4F4;color:#999999;}
            QDialog#workflowDialog QComboBox { min-height:26px; padding:2px 8px; border:1px solid #D4D4D4; border-radius:6px; background:#F7F7F7; color:#111111; }
            QDialog#workflowDialog QComboBox QAbstractItemView {background:#FFFFFF;color:#111111;selection-background-color:#E4E4E4;selection-color:#111111;}
            QScrollArea#nodeScanRows, QWidget#nodeScanRowContent {
                background: #FFFFFF; border: none;
            }
            QWidget#nodeScanRowContent QLabel {
                background: transparent; color: #202020; font-weight: 600;
            }
            QWidget#nodeScanRowContent QLineEdit {
                background: #F7F7F7; color: #111111; border: 1px solid #D4D4D4;
                border-radius: 6px; min-height: 28px; max-height: 28px;
                padding: 0px 8px;
            }
            QTabWidget#nodeScanTabs, QTabWidget#nodeScanTabs::pane,
            QWidget#nodeScanPlotPage { background: #FFFFFF; border: none; }
            QTabBar::tab { background: #E8E8E8; color: #202020;
                border: 1px solid #D2D2D2; padding: 7px 15px; }
            QTabBar::tab:selected { background: #FFFFFF; color: #111111; }
        """)
        self.setWindowTitle('Geschwindigkeitsverlauf · Kontrollknoten')
        from window_controls import native_window_controls, hide_on_native_minimize
        native_window_controls(self, independent=True)
        hide_on_native_minimize(self)
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(1060, 720)
        self.setMinimumSize(720, 490)
        self.worker = None
        self.export_dir = None
        self.results = {}
        self.pages = {}
        self.rows = {}
        self.drafts = {}
        self.pending_jobs = []
        self._active_jobs = []
        self._stop_queue = False
        self._batch_failed = False
        self._row_context = None
        self._job_counter = 0
        self._completed_ids = set()
        self._job_status = {}
        self._history_jobs = []
        self._state_ready = False
        self._state_invalid = False
        self._last_snapshot = None
        self._state_timer = QTimer(self); self._state_timer.setSingleShot(True); self._state_timer.setInterval(400); self._state_timer.timeout.connect(self._save_state)
        self.sources, self.catalogs = [], []
        self.initial_train, self.initial_track, self.initial_node = train, track, node
        self.project_base = project_base
        for source in sources:
            catalog = {k:p for k,p in series_cases(source, require_rst=False).items() if k[-1]=='transient'}
            if catalog:
                self.sources.append(source); self.catalogs.append(catalog)
        layout = QVBoxLayout(self); layout.setContentsMargins(12,12,12,12); layout.setSpacing(7)
        card = QFrame(); card.setObjectName('panelCard'); grid = QGridLayout(card)
        grid.setContentsMargins(10,8,10,8); grid.setSpacing(5)
        self.series = NoWheelComboBox()
        for source in self.sources: self.series.addItem(source.label)
        self.series.setCurrentIndex(next((i for i,s in enumerate(self.sources) if s.root==active_root),0))
        self.track = NoWheelComboBox()
        grid.addWidget(QLabel('Ergebnisserie'),0,0); grid.addWidget(self.series,0,1,1,3)
        grid.addWidget(QLabel('Gleis'),1,0); grid.addWidget(self.track,1,1)
        self.overlay = self._checkbox_type('Globales Maximum anzeigen')
        self.overlay.setMinimumWidth(210); self.overlay.setChecked(True)
        grid.addWidget(self.overlay,1,2,1,2)
        self.row_scroll = QScrollArea(); self.row_scroll.setObjectName('nodeScanRows'); self.row_scroll.setWidgetResizable(True); self.row_scroll.setMaximumHeight(190)
        self.row_scroll.viewport().setStyleSheet('background: #FFFFFF;')
        self.row_scroll.setFrameShape(QFrame.NoFrame); grid.addWidget(self.row_scroll,4,0,1,4)
        self.row_widget=QWidget(); self.row_widget.setObjectName('nodeScanRowContent'); self.row_grid=QGridLayout(self.row_widget); self.row_grid.setContentsMargins(0,0,0,0); self.row_grid.setSpacing(4); self.row_scroll.setWidget(self.row_widget)
        self.range_btn=QPushButton('Geschwindigkeitsbereich …'); self.range_btn.setCheckable(True); grid.addWidget(self.range_btn,2,0,1,4)
        self.range_box=QWidget(); rg=QHBoxLayout(self.range_box); rg.setContentsMargins(0,0,0,0)
        self.v_from=NoWheelDoubleSpinBox(); self.v_to=NoWheelDoubleSpinBox()
        for w in (self.v_from,self.v_to): w.setRange(0,1000000); w.setDecimals(3); w.setSuffix(' km/h')
        rg.addWidget(QLabel('Von')); rg.addWidget(self.v_from,1); rg.addWidget(QLabel('Bis')); rg.addWidget(self.v_to,1)
        grid.addWidget(self.range_box,3,0,1,4); self.range_box.hide(); self.range_btn.toggled.connect(self.range_box.setVisible)
        self.case_info=QLabel(); self.case_info.setWordWrap(True); grid.addWidget(self.case_info,5,0,1,4)
        actions=QHBoxLayout()
        self.add_job=QPushButton('+ Lastfall hinzufügen'); self.remove_job=QPushButton('Entfernen')
        actions.addWidget(self.add_job,1); actions.addWidget(self.remove_job)
        grid.addLayout(actions,6,0,1,4)
        self.queue_list=QListWidget(); self.queue_list.setMaximumHeight(94)
        self.queue_list.setStyleSheet('QListWidget {background:#FFFFFF;color:#202020;border:1px solid #D4D4D4;border-radius:6px;} QListWidget::item:selected {background:#E0E0E0;color:#111111;}')
        grid.addWidget(self.queue_list,7,0,1,4)
        self.queue_hint=QLabel(); self.queue_hint.setWordWrap(True); grid.addWidget(self.queue_hint,8,0,1,4)
        self.add_job.clicked.connect(self._add_jobs); self.remove_job.clicked.connect(self._remove_job)
        self.queue_list.currentRowChanged.connect(self._queue_buttons)
        grid.setColumnStretch(1,1); grid.setColumnStretch(3,1); layout.addWidget(card)
        self.tabs=QTabWidget(); self.tabs.setObjectName('nodeScanTabs'); layout.addWidget(self.tabs,1)
        self.progress=QProgressBar(); self.progress.setRange(0,100); layout.addWidget(self.progress); self.progress.hide()
        self.status=QLabel('Bereit'); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.log=QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumHeight(85); self.log.hide(); layout.addWidget(self.log)
        buttons=QHBoxLayout(); layout.addLayout(buttons)
        self.start=QPushButton('Auswertung starten'); self.cancel=QPushButton('Abbrechen'); self.folder=QPushButton('Ordner öffnen')
        self.export_button = QPushButton('Exportieren …')
        menu = QMenu(self.export_button)
        self.png = menu.addAction('Aktuelle Grafik (PNG)', self._export_png)
        self.all_png = menu.addAction('Alle Grafiken (PNG)', self._export_all_png)
        self.csv = menu.addAction('Aktuelle Kurvendaten (CSV)', self._export_csv)
        self.export_button.setMenu(menu)
        buttons.addWidget(self.start); buttons.addWidget(self.cancel); buttons.addStretch(1)
        buttons.addWidget(self.folder); buttons.addWidget(self.export_button)
        self.start.clicked.connect(self._start); self.cancel.clicked.connect(self._cancel); self.folder.clicked.connect(self._open_folder)
        self.series.currentIndexChanged.connect(self._update_tracks); self.track.currentIndexChanged.connect(self._update_rows)
        self.v_from.valueChanged.connect(self._update_info); self.v_to.valueChanged.connect(self._update_info)
        self.range_btn.toggled.connect(self._update_info); self.overlay.toggled.connect(self._redraw_all); self.tabs.currentChanged.connect(self._buttons)
        self._update_tracks(); self._restore_state(); self._state_ready=True; self._set_busy(False); self._refresh_queue()
        from window_controls import remember_window_geometry
        remember_window_geometry(self,"node_scan")

    def _save_state(self):
        if not self._state_ready or self._state_invalid or not self.project_base: return
        for train,(check,uz,az) in self.rows.items():
            self.drafts[(self._row_context,train)]=(check.isChecked(),uz.text(),az.text())
        draft=dict(context=self._row_context, rows=[[list(ctx),train,list(values)] for (ctx,train),values in self.drafts.items() if ctx],
                   overlay=self.overlay.isChecked(), limited=self.range_btn.isChecked(), low=self.v_from.value(), high=self.v_to.value())
        try:
            snapshot=(pending_snapshot(self._active_jobs,self.pending_jobs,self._completed_ids),draft)
            if snapshot!=self._last_snapshot:
                save_state(self.project_base,*snapshot); self._last_snapshot=snapshot
        except (OSError,ValueError,TypeError) as exc:
            self.queue_hint.setText(f'Warteschlange konnte nicht gespeichert werden: {exc}')

    def _restore_state(self):
        if not self.project_base: return
        try:
            jobs,draft=load_state(self.project_base)
            self.pending_jobs=jobs
            if draft:
                context=draft.get('context') or ['',None]
                # Clear defaults before applying the saved configuration.
                self.rows={}
                self.drafts={(tuple(ctx),train):tuple(values) for ctx,train,values in draft.get('rows',[])}
                i=next((i for i,src in enumerate(self.sources) if str(src.root)==context[0]),-1)
                if i>=0: self.series.setCurrentIndex(i)
                self._update_tracks()
                t=self.track.findData(context[1]);
                if t>=0: self.track.setCurrentIndex(t)
                self._update_rows()
                self.overlay.setChecked(bool(draft.get('overlay',True)))
                self.range_btn.setChecked(bool(draft.get('limited',False)))
                self.v_from.setValue(float(draft.get('low',self.v_from.value())))
                self.v_to.setValue(float(draft.get('high',self.v_to.value())))
            if jobs: self.status.setText(f'{len(jobs)} Auswertungen wiederhergestellt · Warteschlange starten zum Fortsetzen (Cache wird geprüft).')
        except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
            self._state_invalid=True
            self._warning(f'Warteschlange konnte nicht wiederhergestellt werden (Datei bleibt unverändert): {exc}')

    def _catalog(self):
        i=self.series.currentIndex(); return self.catalogs[i] if 0<=i<len(self.catalogs) else {}

    def _update_tracks(self,*_):
        previous=self.track.currentData() or self.initial_track
        self.track.blockSignals(True); self.track.clear()
        for tr in sorted({k[2] for k in self._catalog()}): self.track.addItem(tr.replace('track','Gleis '),tr)
        i=self.track.findData(previous)
        if i>=0: self.track.setCurrentIndex(i)
        self.track.blockSignals(False); self._update_rows()

    def _update_rows(self,*_):
        for train,(check,uz,az) in self.rows.items(): self.drafts[(self._row_context,train)]=(check.isChecked(),uz.text(),az.text())
        self._row_context=(str(self.sources[self.series.currentIndex()].root) if 0<=self.series.currentIndex()<len(self.sources) else "",self.track.currentData())
        while self.row_grid.count():
            item=self.row_grid.takeAt(0)
            if item.widget(): item.widget().deleteLater()
        self.rows={}
        for col,label in enumerate(('Lastmodell','Uz · Node-ID(s)','Az · Node-ID(s)')): self.row_grid.addWidget(QLabel(label),0,col)
        trains=sorted({k[0] for k in self._catalog() if k[2]==self.track.currentData()},key=lambda t:(t[0],int(t[1:]) if t[1:].isdigit() else 0))
        for i,train in enumerate(trains,1):
            check=self._checkbox_type(train); check.setMinimumWidth(100); check.setMinimumHeight(30); uz=QLineEdit(); az=QLineEdit()
            for edit in (uz,az): edit.setPlaceholderText('Node-ID(s), optional'); edit.setToolTip('Max. 20 IDs, getrennt durch Komma oder Leerzeichen. Leer = keine Kurve.')
            selected,u,a=self.drafts.get((self._row_context,train),(train==self.initial_train,str(self.initial_node) if train==self.initial_train and self.initial_node else '', ''))
            check.setChecked(selected); uz.setText(u); az.setText(a)
            self.rows[train]=(check,uz,az)
            for col,w in enumerate((check,uz,az)): self.row_grid.addWidget(w,i,col)
            check.toggled.connect(self._update_info); uz.textChanged.connect(self._update_info); az.textChanged.connect(self._update_info)
        self.row_grid.setColumnMinimumWidth(0,100); self.row_grid.setColumnStretch(1,1); self.row_grid.setColumnStretch(2,1)
        speeds=[float(k[1]) for k in self._catalog() if k[2]==self.track.currentData()]
        for widget,value in ((self.v_from,min(speeds,default=0)),(self.v_to,max(speeds,default=0))):
            widget.blockSignals(True); widget.setValue(value); widget.blockSignals(False)
        self._update_info()

    def _cases(self,train):
        return sorted((float(k[1]),Path(p)) for k,p in self._catalog().items() if k[0]==train and k[2]==self.track.currentData() and (not self.range_btn.isChecked() or self.v_from.value()-1e-8<=float(k[1])<=self.v_to.value()+1e-8))

    def _jobs(self):
        jobs=[]
        if not self.sources or not 0 <= self.series.currentIndex() < len(self.sources): return jobs
        source=self.sources[self.series.currentIndex()]
        for train,(check,uz,az) in self.rows.items():
            if not check.isChecked(): continue
            cases=self._cases(train)
            if not cases: continue
            for quantity,edit in (('uz',uz),('az',az)):
                if edit.text().strip():
                    jobs.append(dict(train=train,track=self.track.currentData(),series=source.label,series_id=source.series_id,series_root=str(source.root),quantity=quantity,nodes=parse_nodes(edit.text()),cases=cases))
            if not uz.text().strip() and not az.text().strip() and self.overlay.isChecked():
                for quantity in ('uz','az'): jobs.append(dict(train=train,track=self.track.currentData(),series=source.label,series_id=source.series_id,series_root=str(source.root),quantity=quantity,nodes=[],cases=cases))
        return jobs

    def _update_info(self,*_):
        if self._state_ready: self._state_timer.start()
        try:
            jobs=self._jobs(); total=sum(len(j['cases']) for j in jobs)
            self.case_info.setText(f'Aktuelle Auswahl: {len(jobs)} Grafiken · {total} Lastfall-/Ergebnis-Auswertungen · CSV automatisch')
            self.add_job.setEnabled(bool(jobs))
            self.start.setEnabled(self.worker is None and bool(self.pending_jobs or jobs))
        except ValueError as exc:
            self.case_info.setText(str(exc)); self.add_job.setEnabled(False)
            self.start.setEnabled(self.worker is None and bool(self.pending_jobs))

    def _queue_buttons(self,*_):
        self.remove_job.setEnabled(0 <= self.queue_list.currentRow()-len(self._history_jobs) < len(self.pending_jobs))

    def _refresh_queue(self):
        selected=self.queue_list.currentRow()
        self.queue_list.clear()
        for job in self._history_jobs:
            self.queue_list.addItem(f"{self._job_status.get(job['job_id'],'Läuft')} · {job_label(job)}")
        for job in self.pending_jobs: self.queue_list.addItem("Wartet · "+job_label(job))
        self.queue_list.setVisible(bool(self.pending_jobs or self._history_jobs))
        if 0<=selected<self.queue_list.count(): self.queue_list.setCurrentRow(selected)
        self.queue_hint.setText(f'{len(self.pending_jobs)} Auswertungen vorgemerkt' + (' · starten nach der laufenden Auswertung' if self.worker is not None and not self._stop_queue else ' · weitere Serien oder Gleise können hinzugefügt werden'))
        self.start.setText('Warteschlange starten' if self.pending_jobs else 'Auswertung starten')
        self._queue_buttons(); self._update_info(); self._save_state()

    def _add_jobs(self):
        try:
            jobs=self._jobs()
            if not jobs: raise ValueError('Lastmodell und Node-ID(s) auswählen.')
            existing={job_identity(j) for j in self.pending_jobs+self._active_jobs}
            added=0
            for job in jobs:
                ident=job_identity(job)
                if ident in existing: continue
                self.pending_jobs.append(job); existing.add(ident); added+=1
            self._refresh_queue()
            if not added: self.case_info.setText('Diese Auswertungen sind bereits vorgemerkt oder laufen.')
        except ValueError as exc: QMessageBox.warning(self,'Kontrollknoten',str(exc))

    def _remove_job(self):
        index=self.queue_list.currentRow()-len(self._history_jobs)
        if 0<=index<len(self.pending_jobs): self.pending_jobs.pop(index); self._refresh_queue()

    def _set_busy(self,busy):
        # The configuration editor stays available for independent future jobs.
        self.cancel.setVisible(busy); self.cancel.setEnabled(busy); self.progress.setVisible(busy)
        self._update_info(); self._buttons()

    def _start(self):
        if self.worker is not None: return
        try:
            jobs=list(self.pending_jobs) if self.pending_jobs else self._jobs()
            if not jobs: raise ValueError('Lastmodell und Node-ID(s) auswählen.')
            self._stop_queue=False
            self._launch(jobs, fresh=True)
            self.pending_jobs.clear(); self._refresh_queue()
        except (ValueError,OSError) as exc: QMessageBox.warning(self,'Kontrollknoten',str(exc))

    def _launch(self,jobs,*,fresh=False):
        validate_jobs(jobs,self.sources,self.catalogs)
        if fresh:
            # Further series may be appended while the session is running.
            self.export_dir=new_export_dir(self.project_base or jobs[0]['series_root'],'MultiScan')
            self.tabs.clear()
            for page,fig,ax,canvas in self.pages.values(): page.deleteLater()
            self.results={}; self.pages={}; self.log.clear(); self.log.hide(); self._job_counter=0
            self._history_jobs=[]; self._completed_ids=set(); self._job_status={}
        self._batch_failed=False
        jobs=[dict(j) for j in jobs]
        # Unique keys and file names even for repeated trains, quantities or series.
        for job in jobs:
            self._job_counter+=1; job['job_id']=self._job_counter
            key=job['job_id']; page=QWidget(); page.setObjectName('nodeScanPlotPage'); l=QVBoxLayout(page); l.setContentsMargins(0,0,0,0)
            fig=Figure(figsize=(9,4.5),facecolor='white',layout='constrained'); ax=fig.add_subplot(111); canvas=FigureCanvasQTAgg(fig); l.addWidget(canvas)
            ax.set_axis_off(); ax.text(.5,.5,'Auswertung ausstehend',ha='center',va='center',transform=ax.transAxes)
            self.pages[key]=(page,fig,ax,canvas)
            tab=f"{key} · {job['train']} · {job['quantity'].upper()}"
            self.tabs.addTab(page,tab); self.tabs.setTabToolTip(self.tabs.count()-1,job_label(job))
        self._active_jobs=jobs
        self._history_jobs.extend(jobs)
        for job in jobs: self._job_status[job['job_id']]='Läuft / wartet'
        self._save_state()
        self.worker=NodeScanWorker(jobs,self.export_dir,self); self.worker.progress.connect(self._progress)
        self.worker.group_done.connect(self._group_done); self.worker.group_update.connect(self._group_update); self.worker.completed.connect(self._completed)
        self.worker.failed.connect(self._failed); self.worker.warning.connect(self._warning); self.worker.finished.connect(self._finished)
        self.progress.setValue(0); self._set_busy(True); self.status.setText(f'RST-Auswertung · CSV: {self.export_dir}'); self.worker.start()

    def _progress(self,done,total,message):
        self.progress.setValue(round(done/max(total,1)*100)); self.status.setText(f'{done}/{total} · {message}')
        for job in self._active_jobs:
            if job['job_id'] not in self._completed_ids and message.startswith(job_label(job)+' · '):
                self._job_status[job['job_id']]='Läuft'
                break

    def _group_update(self,job,points):
        self._show_group(job,points,False)
        self._job_status[job['job_id']]=f"{len({p.speed_kmh for p in points})}/{len(job['cases'])} v"
        self._refresh_queue()

    def _group_done(self,job,points,cancelled):
        key=job['job_id']
        self._job_status[key]='Teil-Auswertung' if cancelled else ('Fertig · Hinweise' if any(p.max_abs is None for p in points) else 'Fertig')
        if not cancelled: self._completed_ids.add(key)
        self._show_group(job,points,cancelled)
        self._refresh_queue()

    def _show_group(self,job,points,cancelled):
        key=job['job_id']; self.results[key]=(job,points,cancelled); self._draw(key); self._buttons()

    def _draw(self,key):
        job,points,cancelled=self.results[key]; _,fig,ax,canvas=self.pages[key]
        plot_curves(ax,points,job['nodes'],job['quantity'],self.overlay.isChecked()); ax.set_axis_on()
        ax.set_title(f"HSLM-{job['train']} · {job['track'].replace('track','Gleis ')}\n{job['series']}"+(' · Teil-Auswertung' if cancelled else ''),fontsize=10)
        if not ax.lines: ax.text(.5,.5,'Keine gültigen Werte vorhanden',ha='center',va='center',transform=ax.transAxes)
        canvas.draw_idle()

    def _redraw_all(self,*_):
        for key in self.results: self._draw(key)
        self._update_info(); self._buttons()

    def _current(self):
        page=self.tabs.currentWidget(); return next((key for key,items in self.pages.items() if items[0] is page and key in self.results),None)

    def _buttons(self,*_):
        key = self._current()
        self.png.setEnabled(bool(key and self.pages[key][2].lines))
        self.csv.setEnabled(bool(key and self.results[key][1]))
        self.all_png.setEnabled(self.worker is None and any(self.pages[k][2].lines for k in self.results))
        self.export_button.setEnabled(any(a.isEnabled() for a in (self.png, self.csv, self.all_png)))
        self.folder.setEnabled(self.export_dir is not None)

    def _cancel(self):
        if self.worker is not None:
            self._stop_queue=True; self.worker.stop_requested.set(); self.cancel.setEnabled(False); self.status.setText('Abbruch angefordert – laufender Lastfall wird beendet.'); self._refresh_queue()

    def _completed(self,cancelled):
        if not cancelled: self.progress.setValue(100)
        self.status.setText(('Teil-Auswertung gespeichert' if cancelled else 'Auswertung abgeschlossen')+f' · CSV: {self.export_dir}')

    def _failed(self,message):
        self._batch_failed=True
        self.status.setText(f'Auswertung fehlgeschlagen · vorhandene CSV: {self.export_dir}')
        self._warning(message)

    def _warning(self,message):
        self.log.appendPlainText(message); self.log.show()

    def _finished(self):
        worker=self.worker; self.worker=None
        if worker: worker.deleteLater()
        if self._stop_queue or self._batch_failed:
            remaining=[{k:v for k,v in j.items() if k!='job_id'} for j in self._active_jobs if j['job_id'] not in self._completed_ids]
            for j in self._active_jobs:
                if j['job_id'] not in self._completed_ids: self._job_status[j['job_id']]='Unterbrochen'
            existing={job_identity(j) for j in self.pending_jobs}
            self.pending_jobs=[j for j in remaining if job_identity(j) not in existing]+self.pending_jobs
        self._active_jobs=[]
        if self.pending_jobs and not self._stop_queue and not self._batch_failed:
            jobs=list(self.pending_jobs)
            try:
                self._launch(jobs); self.pending_jobs.clear(); self._refresh_queue(); return
            except (OSError,ValueError) as exc: self._warning(str(exc))
        self._set_busy(False); self._refresh_queue()

    def reject(self):
        # Hide without interrupting the reader; controller retains the dialog.
        self._save_state(); self.hide()

    def closeEvent(self,event):
        self.reject(); event.ignore()

    def _open_folder(self):
        if self.export_dir: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.export_dir)))

    def _save_png(self, key, path):
        self.pages[key][1].savefig(path, dpi=300, facecolor='white', bbox_inches='tight')

    def _export_all_png(self):
        import tempfile
        if self.worker is not None or not self.export_dir: return
        try:
            directory=Path(tempfile.mkdtemp(prefix='PNG_',dir=self.export_dir))
            count=0
            for key,(job,points,partial) in self.results.items():
                if not self.pages[key][2].lines: continue
                self._save_png(key, directory / curve_filename(job, '.png'))
                count+=1
            self.status.setText(f'{count} PNG exportiert · {directory}')
        except Exception as exc: QMessageBox.warning(self,'Export',str(exc))

    def _export_png(self):
        key=self._current()
        if key is None: return
        job,_,_=self.results[key]
        name,_=QFileDialog.getSaveFileName(self,'Grafik exportieren',str(self.export_dir/curve_filename(job,'.png')),'PNG (*.png)')
        if name:
            try: self._save_png(key, Path(name).with_suffix('.png'))
            except Exception as exc: QMessageBox.warning(self,'Export',str(exc))

    def _export_csv(self):
        key=self._current()
        if key is None: return
        job,points,_=self.results[key]
        name,_=QFileDialog.getSaveFileName(self,'Kurvendaten exportieren',str(self.export_dir/curve_filename(job,'_Auswahl.csv')),'CSV (*.csv)')
        if name:
            try: write_csv(Path(name).with_suffix('.csv'),[p for p in points if p.scope=='node' or self.overlay.isChecked()],**{k:job[k] for k in ('train','track','series','quantity')})
            except Exception as exc: QMessageBox.warning(self,'Export',str(exc))
