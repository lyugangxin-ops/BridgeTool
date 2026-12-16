"""Independent draft editor: never reparent or mutate live solver controls."""
from __future__ import annotations

import copy
import math
from input_controls import NoWheelComboBox, NoWheelSpinBox, NoWheelDoubleSpinBox
from models.apdl_generator import APDLGeneratorError
from models.time_step_preview import preview_stations, preview_dt, format_dt_range
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSpinBox, QFrame, QLayout, QSizePolicy,
    QTabWidget, QVBoxLayout, QWidget, QGridLayout,
)
from message_dialogs import MessageBox as QMessageBox


class QueuedTaskDialog(QDialog):
    def __init__(self, owner, state, kind, templates):
        super().__init__(owner)
        from gui import PlainCheckBox
        self.checkbox_class = PlainCheckBox
        self.owner = owner
        self.state = copy.deepcopy(state)
        self.kind = kind
        self.result_state = None
        # Share the read-only rail lookup during construction and refreshes.
        self._rail_preview_cache = {}
        self.setWindowTitle('Auftrag hinzufügen · ' + owner._ANALYSIS_KIND_NAMES[kind])
        from window_controls import native_window_controls
        native_window_controls(self)
        owner._apply_analysis_dialog_theme(self)
        screen = owner.screen().availableGeometry()
        self.resize(min(730, screen.width() - 48), min(820, screen.height() - 80))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)
        note = QLabel('Der neue Auftrag wird am Ende der Warteschlange eingefügt.')
        note.setWordWrap(True); note.setObjectName("inputHintLabel")
        outer.addWidget(note)
        scroll = QScrollArea(); scroll.setObjectName("queuedTaskScroll")
        scroll.setFrameShape(QFrame.NoFrame); scroll.setWidgetResizable(True)
        scroll.viewport().setObjectName("queuedTaskViewport")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer.addWidget(scroll, 1)
        body = QWidget(); body.setObjectName("analysisDialogForm")
        scroll.setWidget(body); layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 8, 0); layout.setSpacing(8)
        layout.setSizeConstraint(QLayout.SetMinimumSize)
        self.body = body
        common_card, common = self.section(layout, "LASTMODELL UND GLEIS")
        self.train = QLineEdit(state['train']); train_row=QHBoxLayout(); train_row.addWidget(self.train,1); pick=QPushButton('Auswählen …'); pick.clicked.connect(self.pick_trains); train_row.addWidget(pick); common.addRow('Zugmodell(e)', train_row)
        speed = owner._parse_speed_expression(state['speed'])
        default_speed = state['speed']
        if kind == 'search' and speed['scope'] != 'range': default_speed = '144-360'
        if kind == 'convergence' and speed['scope'] != 'single': default_speed = str(speed['start'])
        self.speed = QLineEdit(default_speed); common.addRow('Geschwindigkeit(en) [km/h]', self.speed)
        self.track = NoWheelComboBox()
        for i in range(owner.track_combo.count()): self.track.addItem(owner.track_combo.itemText(i), owner.track_combo.itemData(i))
        self.track.setCurrentIndex(state['track'] if 0<=state['track']<self.track.count() else -1); common.addRow('Gleis', self.track)
        self.axles = self.spin(common, 'HSLM-B · Achsen', state['axles'], 2, 100, 0)
        self.spacing = self.spin(common, 'HSLM-B · Achsabstand [m]', state['spacing'], .1, 50, 3)
        self.load = self.spin(common, 'HSLM-B · Achslast [kN]', state['load'], 1, 1000, 3)
        self.speed_step = self.spin(common, 'Δv für Einzelfallbereich [km/h]', state['speed_step'], .01, 600, 2)
        def sync_common(*_, common=common):
            try:
                trains = owner._parse_train_expression(self.train.text())
                show_b = 'HSLM-B' in trains
            except ValueError:
                show_b = False
            for field in (self.axles, self.spacing, self.load):
                self.show_row(common, field, show_b)
            try:
                scope = owner._parse_speed_expression(self.speed.text())['scope']
            except ValueError:
                scope = None
            self.show_row(common, self.speed_step, kind == 'cases' and scope == 'range')
        self.train.textChanged.connect(sync_common)
        self.speed.textChanged.connect(sync_common)
        sync_common()
        analysis_card, common = self.section(layout, "ANALYSE UND DÄMPFUNG")
        self.transient = self.checkbox_class('Transient', analysis_card); self.transient.setChecked('transient' in state['types'] or kind != 'cases')
        self.transient.setEnabled(kind == 'cases')
        self.static = self.checkbox_class('Statisch', analysis_card); self.static.setChecked('static' in state['types'] and kind != 'convergence')
        types = QHBoxLayout(); types.addWidget(self.transient); types.addWidget(self.static)
        common.addRow('Analyse', types)
        self.static.setHidden(kind == 'convergence')
        self.damping = NoWheelComboBox(); self.damping.addItem('Ohne Rayleigh-Dämpfung')
        self.damping_choices = [(None, "")]
        for s in [state, *templates]:
            d = s.get('damping'); h = s.get('damping_hash')
            if d is not None and (d,h) not in self.damping_choices:
                self.damping.addItem(f'Rayleigh · ζ = {d.zeta_percent:g} % · Kalibrierung {self.damping.count()}')
                self.damping_choices.append((d,h))
        for i in range(self.damping.count()):
            if self.damping_choices[i] == (state.get('damping'), state.get('damping_hash')):
                self.damping.setCurrentIndex(i); break
        damping_row=QHBoxLayout(); damping_row.addWidget(self.damping,1); calibrate=QPushButton('Einstellen …'); calibrate.clicked.connect(self.calibrate_damping); damping_row.addWidget(calibrate); common.addRow('Dämpfung', damping_row)
        self.transient.setMinimumHeight(28); self.static.setMinimumHeight(28)
        self.tabs = QTabWidget(); self.tabs.setObjectName("queuedTaskTabs"); layout.addWidget(self.tabs)
        if kind != 'search': self.tabs.tabBar().hide()
        self.profiles = []
        self.result_labels = {key: cb.text() for key, cb in owner._result_checkboxes.items()}
        if kind == 'search':
            for profile in state['search']: self.add_profile(profile)
            if not self.profiles: self.add_profile(state['case'])
            actions = QHBoxLayout(); add = QPushButton('+ Suchschritt'); remove = QPushButton('− Suchschritt')
            add.clicked.connect(self.add_step); remove.clicked.connect(self.remove_step)
            actions.addWidget(add); actions.addWidget(remove); layout.addLayout(actions)
        else:
            profile = copy.deepcopy(state['case'])
            if kind == 'cases' and profile.get('time_step_mode') == 'convergence': profile['time_step_mode'] = 'auto'
            self.add_profile(profile)
        self.speed.textChanged.connect(self.refresh_dt_previews)
        self.track.currentIndexChanged.connect(self.refresh_dt_previews)
        controls = QHBoxLayout(); controls.addStretch(1)
        cancel = QPushButton('Abbrechen'); cancel.clicked.connect(self.reject)
        ok = QPushButton('Hinzufügen'); ok.clicked.connect(self.commit)
        for button in (cancel, ok):
            button.setMinimumHeight(42)
        cancel.setMinimumWidth(126); ok.setMinimumWidth(126)
        controls.addWidget(cancel); controls.addWidget(ok); outer.addLayout(controls)
        layout.addStretch(1)
        owner._normalize_analysis_dialog_layout(self, body, [body], independent=True)
        self.setStyleSheet(self.styleSheet() + """
            QDialog#settingsDialog, QWidget#analysisDialogForm,
            QScrollArea#queuedTaskScroll, QWidget#queuedTaskViewport,
            QWidget#queuedProfilePage { background: #FFFFFF; color: #111111; }
            QFrame#queuedTaskCard { background: #FFFFFF; border: 1px solid #D2D2D2; border-radius: 14px; }
            QLabel { color: #111111; background: transparent; }
            QLabel#effectiveDtPreview { color: #202020; font-weight: 600; }
            QLabel#sectionLabel { color: #333333; font-size: 11px; font-weight: 650; }
            QCheckBox { color: #111111; background: transparent; spacing: 8px; }
            QCheckBox:disabled { color: #777777; }
            QTabWidget#queuedTaskTabs::pane { background: #FFFFFF; border: 1px solid #D2D2D2; border-radius: 6px; }
            QTabWidget#queuedTaskTabs QTabBar::tab { background: #E5E5E5; color: #202020; border: none; border-bottom: 3px solid transparent; padding: 8px 16px; }
            QTabWidget#queuedTaskTabs QTabBar::tab:selected { background: #FFFFFF; color: #111111; border-bottom: 3px solid #C8102E; }
            QComboBox QAbstractItemView { background: #FFFFFF; color: #111111; selection-background-color: #E4E4E4; selection-color: #111111; }
            QPushButton { background: #F4F4F4; color: #111111; border: 1px solid #C8C8C8; border-radius: 9px; padding: 6px 12px; }
            QPushButton:hover { background: #EAEAEA; }
        """)
        # The scroll viewport is a separate internal QWidget; name and fill it
        # explicitly rather than relying on a Windows dark-system palette.
        scroll.viewport().setAutoFillBackground(True)
        body.setAutoFillBackground(True)
        # Re-evaluate the initial visibility after all fields have parents.
        sync_common()
        # The main application applies the native title bar on QEvent.Show.
        self._rail_preview_cache = None

    def pick_trains(self):
        dialog=QDialog(self); self.owner._apply_analysis_dialog_theme(dialog); dialog.setWindowTitle('Zugmodelle auswählen')
        layout=QVBoxLayout(dialog); grid=QGridLayout(); layout.addLayout(grid)
        try: selected=set(self.owner._parse_train_expression(self.train.text()))
        except ValueError: selected=set()
        checks={}
        for i,name in enumerate([f'HSLM-A{j}' for j in range(1,11)]+['HSLM-B']):
            cb=self.checkbox_class(name); cb.setMinimumHeight(28); cb.setChecked(name in selected); grid.addWidget(cb,i%6,i//6); checks[name]=cb
        row=QHBoxLayout(); layout.addLayout(row)
        for label, fn in [('A1–A10',lambda: [checks[f'HSLM-A{j}'].setChecked(True) for j in range(1,11)]),('Auswahl löschen',lambda:[c.setChecked(False) for c in checks.values()]),('Abbrechen',dialog.reject),('Übernehmen',dialog.accept)]:
            b=QPushButton(label); b.clicked.connect(fn); row.addWidget(b)
        if dialog.exec()==QDialog.Accepted:
            names=[k for k,c in checks.items() if c.isChecked()]
            if names: self.train.setText(self.owner._format_train_selection(names))

    def calibrate_damping(self):
        from damping_dialog import DampingDialog
        from models.damping import model_digest
        from models.result_series import project_result_root
        from models.modal_analysis import read_modal_frequencies, read_modal_characteristics
        try: digest=model_digest(self.owner.bridge_model_edit.text().strip())
        except (OSError,ValueError) as error:
            QMessageBox.warning(self,'Dämpfung',str(error)); return
        modes=[]; characteristics={}
        if digest==getattr(self.owner,'_modal_model_hash',None):
            modes=list(self.owner._modal_rows); characteristics=dict(self.owner._modal_characteristics_by_mode)
        if not modes:
            try:
                directory=project_result_root(self.owner.output_dir_edit.text().strip())/'modal_analysis'
                if (directory/'modal_model_hash.txt').read_text(encoding='ascii').strip()==digest:
                    modes=read_modal_frequencies(directory/'modal_frequencies.csv'); characteristics=read_modal_characteristics(directory/'modal_characteristics.csv')
            except OSError: pass
        current,_=self.damping_choices[self.damping.currentIndex()]
        dialog=DampingDialog(self,modes,characteristics,current,initial_enabled=current is not None); self.owner._apply_analysis_dialog_theme(dialog)
        if dialog.exec()==QDialog.Accepted:
            d=dialog.calibration; entry=(d,digest if d else '')
            if entry not in self.damping_choices:
                self.damping_choices.append(entry); self.damping.addItem(f'Rayleigh · ζ = {d.zeta_percent:g} % · Kalibrierung {len(self.damping_choices)-1}')
            self.damping.setCurrentIndex(self.damping_choices.index(entry))

    @staticmethod
    def section(layout, title):
        card = QFrame(); card.setObjectName("queuedTaskCard")
        box = QVBoxLayout(card); box.setContentsMargins(12, 10, 12, 12); box.setSpacing(8)
        heading = QLabel(title); heading.setObjectName("sectionLabel"); box.addWidget(heading)
        form = QFormLayout(); form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows); form.setHorizontalSpacing(12); form.setVerticalSpacing(8)
        box.addLayout(form); layout.addWidget(card)
        return card, form

    @staticmethod
    def show_row(form, field, visible):
        # Qt >= 6.4 hides the entire row, including its label and spacing.
        if hasattr(form, 'setRowVisible'):
            form.setRowVisible(field, visible)
        # Explicit hidden state also works before the dialog is first shown.
        label = form.labelForField(field)
        if label is not None:
            label.setHidden(not visible)
        field.setHidden(not visible)
        field.setEnabled(visible)
        form.invalidate()

    @staticmethod
    def spin(form, label, value, low, high, decimals):
        w = NoWheelDoubleSpinBox(form.parentWidget()) if decimals else NoWheelSpinBox(form.parentWidget())
        if decimals: w.setDecimals(decimals); w.setSingleStep(10**(-min(decimals,3)))
        w.setRange(low, high); w.setValue(float(value) if decimals else int(value))
        w.setFixedHeight(42); w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        form.addRow(label,w); return w

    def add_profile(self, base):
        base = copy.deepcopy(base)
        page = QWidget(self.tabs); page.setObjectName("queuedProfilePage")
        form = QFormLayout(page); form.setContentsMargins(12, 12, 12, 12)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows); form.setHorizontalSpacing(12); form.setVerticalSpacing(8)
        fields = {}; i = len(self.profiles)
        if self.kind == 'search':
            fields['speed_step_kmh'] = self.spin(form, 'Δv [km/h]', base.get('speed_step_kmh', 1), .1, 200, 2)
            fields['half_width_kmh'] = self.spin(form, 'Suchfenster ± [km/h]', base.get('half_width_kmh') or 4, .1, 300, 2)
            self.show_row(form, fields['half_width_kmh'], i != 0)
        if self.kind == 'convergence':
            for key, label, default in [('dt_convergence_from_s','Δt von [s]',.001),('dt_convergence_to_s','Δt bis [s]',.00025),('dt_convergence_step_s','Δt Differenz [s]',.00025)]:
                fields[key] = self.spin(form,label,base.get(key,default),.000001,.1,6)
            metric = NoWheelComboBox(); metric.addItem('Max. |Az|','az'); metric.addItem('Max. |Uz|','uz')
            metric.setCurrentIndex(max(0,metric.findData(base.get('dt_convergence_keep_metric','az')))); form.addRow('RST behalten nach',metric); fields['dt_convergence_keep_metric']=metric
            for key,label in [('dt_convergence_uz_control_node_id','Uz Kontrollknoten (0 = automatisch)'),('dt_convergence_control_node_id','Az Kontrollknoten (0 = automatisch)')]:
                fields[key]=self.spin(form,label,base.get(key,0),0,99999999,0)
            for key,label,default in [('dt_convergence_uz_tolerance_percent','Uz Toleranz [%]',1),('dt_convergence_tolerance_percent','Az Toleranz [%]',2)]:
                fields[key]=self.spin(form,label,base.get(key,default),.1,20,2)
        else:
            mode = NoWheelComboBox(); mode.addItem('Automatisch','auto'); mode.addItem('Manuell','manual')
            mode.setCurrentIndex(max(0, mode.findData(base.get('time_step_mode','auto')))); mode.setFixedHeight(42); form.addRow('Zeitschritt',mode); fields['time_step_mode']=mode
            fields['manual_dt_s']=self.spin(form,'Manuell Δt [s]',base.get('manual_dt_s',.001),.000001,.1,6)
            fields['max_dt_s']=self.spin(form,'Max. Δt [s]',base.get('max_dt_s',.002),.00001,.1,6)
            fields['spatial_substeps']=self.spin(form,'Mindestanzahl nₛ',base.get('spatial_substeps',2),1,32,0)
            preview = QLabel('—'); preview.setObjectName('effectiveDtPreview')
            preview.setWordWrap(True); preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
            form.addRow('Effektives Δt', preview)
            page.dt_preview = preview
            def sync(*_):
                manual=mode.currentData()=='manual'
                self.show_row(form, fields['manual_dt_s'], manual)
                self.show_row(form, fields['max_dt_s'], not manual)
                self.show_row(form, fields['spatial_substeps'], not manual)
                self.show_row(form, preview, not manual)
                if not manual:
                    self.update_dt_preview(fields, preview)
            mode.currentIndexChanged.connect(sync)
            fields['max_dt_s'].valueChanged.connect(sync)
            fields['spatial_substeps'].valueChanged.connect(sync)
        checks={}
        result_box = QFrame(); result_box.setObjectName("queuedTaskCard")
        result_grid = QGridLayout(result_box); result_grid.setContentsMargins(10,8,10,8)
        result_grid.setHorizontalSpacing(12); result_grid.setVerticalSpacing(4)
        heading = QLabel("ERGEBNISGRÖSSEN"); heading.setObjectName("sectionLabel")
        result_grid.addWidget(heading, 0, 0, 1, 2)
        for index,(key,label) in enumerate(self.result_labels.items()):
            cb=self.checkbox_class(label); cb.setMinimumHeight(28)
            cb.setChecked(key in base.get('selected_results',[])); checks[key]=cb
            result_grid.addWidget(cb, 1+index//2, index%2)
        form.addRow(result_box)
        def update_acceleration(*_):
            if 'acceleration' in checks:
                checks['acceleration'].setEnabled(self.transient.isChecked())
        self.transient.toggled.connect(update_acceleration); update_acceleration()
        self.profiles.append((base,fields,checks))
        self.tabs.addTab(page, f'Schritt {i+1}' if self.kind=='search' else 'Zeitschritt / Ergebnisse')
        if self.kind != 'convergence':
            sync()
        if self.kind == 'search':
            self.show_row(form, fields['half_width_kmh'], i != 0)
        for field in page.findChildren(QComboBox):
            field.setFixedHeight(42)

    def update_dt_preview(self, fields, label):
        if fields['time_step_mode'].currentData() != 'auto':
            return
        try:
            speed = self.owner._parse_speed_expression(self.speed.text())
            key = (self.owner.bridge_model_edit.text().strip(),
                   self.owner.output_dir_edit.text().strip(),
                   self.track.currentData() or f'track{self.track.currentIndex()+1}')
            if self._rail_preview_cache is not None:
                if key not in self._rail_preview_cache:
                    self._rail_preview_cache[key] = preview_stations(*key)
                stations, source, estimated = self._rail_preview_cache[key]
            else:
                stations, source, estimated = preview_stations(*key)
            if not stations:
                label.setText('— · ' + source); label.setToolTip(source); return
            ns = int(fields['spatial_substeps'].value())
            max_dt = float(fields['max_dt_s'].value())
            bounds = preview_dt(stations, speed, ns, max_dt)
            # Later refinement stages are limited to the overall speed interval;
            # their actual subranges depend on peaks found by the prior stage.
            text = format_dt_range(bounds, estimated)
            if estimated:
                text += ' · Vorschau (FE-Knoten fehlen)'
            if self.kind == 'search' and speed['scope'] == 'range':
                text += ' · Gesamtbereich'
            label.setText(text)
            minimum = min(b-a for a,b in zip(stations, stations[1:]))
            label.setToolTip(f'{source}\nLₑ,min = {minimum:.6f} m · nₛ = {ns}\n'
                f'v = {speed["start"]:g}–{speed["end"]:g} km/h · Δt max = {max_dt:.6f} s\n'
                'Δt = min(Δt max, Lₑ,min / (nₛ · v))\n'
                'Bei verfeinerten Suchschritten hängt der tatsächliche Bereich von den vorherigen Ergebnissen ab.')
        except (ValueError, APDLGeneratorError, OSError) as exc:
            label.setText('—'); label.setToolTip(str(exc))

    def refresh_dt_previews(self, *_):
        # Refresh the data once for all profiles, not once for each tab.
        self._rail_preview_cache = {}
        try:
            for i, (_, fields, _) in enumerate(self.profiles):
                label = getattr(self.tabs.widget(i), 'dt_preview', None)
                if label is not None:
                    self.update_dt_preview(fields, label)
        finally:
            self._rail_preview_cache = None

    def profile_value(self, i):
        base,fields,checks=self.profiles[i]; value=copy.deepcopy(base)
        for key,w in fields.items(): value[key]=w.currentData() if isinstance(w,QComboBox) else w.value()
        value['selected_results']=[k for k,cb in checks.items() if cb.isChecked() and (k!='acceleration' or self.transient.isChecked())]
        if self.kind=='search':
            value['name']=f'Schritt {i+1}'
            if i==0: value['half_width_kmh']=None
        if self.kind=='convergence': value['time_step_mode']='convergence'
        return value

    def add_step(self):
        if len(self.profiles)>=8: return
        value=self.profile_value(len(self.profiles)-1)
        value['speed_step_kmh']=max(.1,value['speed_step_kmh']/2)
        value['half_width_kmh']=max(.5,value['speed_step_kmh']*2)
        self.add_profile(value); self.tabs.setCurrentIndex(len(self.profiles)-1)

    def remove_step(self):
        if len(self.profiles)<=1: return
        i=self.tabs.currentIndex(); page=self.tabs.widget(i); self.tabs.removeTab(i); page.deleteLater(); self.profiles.pop(i)
        for j,(_,fields,_) in enumerate(self.profiles):
            self.tabs.setTabText(j,f'Schritt {j+1}')
            self.show_row(self.tabs.widget(j).layout(), fields['half_width_kmh'], j!=0)

    def commit(self):
        try:
            trains=self.owner._parse_train_expression(self.train.text())
            speed=self.owner._parse_speed_expression(self.speed.text())
            types=tuple(k for k,w in [('transient',self.transient),('static',self.static)] if w.isChecked())
            if not types: raise ValueError('Bitte mindestens eine Analyseart wählen.')
            if self.track.currentIndex()<0: raise ValueError('Bitte ein erkanntes Gleis auswählen.')
            if self.kind=='search' and (speed['scope']!='range' or speed['end']<=speed['start']): raise ValueError('Bitte einen gültigen Geschwindigkeitsbereich eingeben.')
            if self.kind=='convergence' and (len(trains)!=1 or speed['scope']!='single'): raise ValueError('Konvergenz benötigt genau ein Zugmodell und eine Geschwindigkeit.')
            profiles=[self.profile_value(i) for i in range(len(self.profiles))]
            if any(not p['selected_results'] for p in profiles): raise ValueError('Bitte je Schritt mindestens eine Ergebnisgröße auswählen.')
            state=copy.deepcopy(self.state)
            state.update(kind=self.kind,train=self.owner._format_train_selection(trains),speed=self.owner._format_speed_expression(speed),track=self.track.currentIndex(),axles=self.axles.value(),spacing=self.spacing.value(),load=self.load.value(),speed_step=speed.get('inline_step') or self.speed_step.value(),types=types)
            state['damping'],state['damping_hash']=self.damping_choices[self.damping.currentIndex()]
            state['damping_hash'] = state['damping_hash'] or ''
            if self.kind=='search':
                state['search']=profiles; state['step']=0
            else:
                state['case']=profiles[0]
                if self.kind=='convergence':
                    p=profiles[0]; span=abs(p['dt_convergence_from_s']-p['dt_convergence_to_s']); step=p['dt_convergence_step_s']
                    count=math.ceil(span/step-1e-9)+1
                    if not 2<=count<=200: raise ValueError('Bitte 2–200 Δt-Punkte definieren.')
                    state['dt_sync']='step'; state['dt_count']=count
            self.result_state=state
        except ValueError as exc:
            QMessageBox.warning(self,'Ungültige Eingaben',str(exc)); return
        self.accept()
