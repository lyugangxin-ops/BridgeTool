"""Compact, light BridgeTool LM71 queue editor, independent of live solver controls."""
from PySide6.QtCore import Qt, QRectF, QSize
from PySide6.QtGui import QPainter, QColor, QPen
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel,
    QDialogButtonBox, QFrame, QRadioButton, QButtonGroup, QScrollArea,
    QWidget, QLineEdit, QPushButton)
from message_dialogs import MessageBox as QMessageBox
from models.lm71_queue import reference_fingerprint, archive_signature, parse_nodes
from models.lm71_lastfalls import list_lastfalls
from models.lm71_sections import parse_sections
from models.damping import model_digest
from models.lm71 import dynamic_factor


class CompactRadioButton(QRadioButton):
    """Native radio interaction, fixed-size print-neutral custom indicator."""
    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(24 + fm.horizontalAdvance(self.text()), max(24, fm.height() + 6))

    def minimumSizeHint(self):
        return self.sizeHint()

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        enabled = self.isEnabled()
        circle = QRectF(1.5, (self.height() - 14) / 2, 14, 14)
        painter.setPen(QPen(QColor('#777777' if enabled else '#B8B8B8'), 1.0))
        painter.setBrush(QColor('#FFFFFF'))
        painter.drawEllipse(circle)
        if self.isChecked():
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor('#333333' if enabled else '#999999'))
            painter.drawEllipse(circle.center(), 3.0, 3.0)
        painter.setPen(QColor('#202020' if enabled else '#8A8A8A'))
        painter.setFont(self.font())
        painter.drawText(QRectF(23, 0, max(0, self.width()-23), self.height()), Qt.AlignLeft | Qt.AlignVCenter, self.text())
        if self.hasFocus() and self.window().isActiveWindow():
            painter.setPen(QPen(QColor('#777777'), 1.0, Qt.DotLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(QRectF(21, 1, max(0, self.width()-22), max(0, self.height()-2)), 2, 2)
        painter.end()


class LM71QueueDialog(QDialog):
    def __init__(self, owner, candidates, initial=None, *, editing=False):
        super().__init__(owner)
        from gui import PlainCheckBox
        from workflow_widgets import WorkflowComboBox, themed_spin_box
        self.setWindowTitle('LM71 · Berechnung')
        from window_controls import native_window_controls
        native_window_controls(self)
        self.editing = editing
        self.run_immediately = False
        owner._apply_analysis_dialog_theme(self)
        self.setObjectName('lm71QueueDialog')
        self.owner, self.candidates = owner, candidates
        self.result_state = None
        self.initial = initial or {}
        initial = self.initial
        self.model = owner.bridge_model_edit.text().strip()
        self.output = owner.output_dir_edit.text().strip()
        self.archive_loaded = False
        self.archive_boxes = []
        screen = owner.screen().availableGeometry()
        self.resize(min(700, screen.width()-48), min(710, screen.height()-80))
        self.setStyleSheet('''
            QDialog#lm71QueueDialog, QWidget#lm71Body, QScrollArea#lm71Scroll {background:#FFFFFF; color:#111111;}
            QDialog#lm71QueueDialog QLabel, QDialog#lm71QueueDialog QRadioButton, QDialog#lm71QueueDialog QCheckBox {color:#202020; background:transparent;}
            QDialog#lm71QueueDialog QLabel#sectionTitle {font-size:11px; font-weight:650; color:#454545;}
            QDialog#lm71QueueDialog QLabel#hint {color:#686868; font-size:11px;}
            QDialog#lm71QueueDialog QFrame#referenceBox {background:#FFFFFF; border:1px solid #D5D5D5; border-radius:8px;}
            QDialog#lm71QueueDialog QFrame#factorBox {background:#F3F3F3; border:1px solid #E1E1E1; border-radius:8px;}
            QDialog#lm71QueueDialog QLabel#factorValue {font-size:18px; font-weight:650;}
            QDialog#lm71QueueDialog QLineEdit, QDialog#lm71QueueDialog QComboBox, QDialog#lm71QueueDialog QDoubleSpinBox {background:#F5F5F5; color:#111111; border:1px solid #D4D4D4; border-radius:8px; padding:4px 10px; min-height:30px;}
            QDialog#lm71QueueDialog QDoubleSpinBox QLineEdit {border:0; background:transparent; padding:0; min-height:0; max-height:16777215px;}
            QDialog#lm71QueueDialog QComboBox::drop-down {border:0; width:30px;}
            QDialog#lm71QueueDialog QComboBox::down-arrow {image:none;}
            QDialog#lm71QueueDialog QRadioButton {spacing:8px; min-height:24px;}
            QDialog#lm71QueueDialog QRadioButton:disabled {color:#999999;}
            QDialog#lm71QueueDialog QPushButton {background:#F4F4F4; color:#111111; border:1px solid #CCCCCC; border-radius:8px; padding:8px 16px;}
            QDialog#lm71QueueDialog QPushButton:hover {background:#E8E8E8;}
            QDialog#lm71QueueDialog QPushButton:disabled {background:#F5F5F5; color:#A0A0A0; border-color:#E0E0E0;}
        ''')
        outer=QVBoxLayout(self); outer.setContentsMargins(12,12,12,12); outer.setSpacing(8)
        scroll=QScrollArea(); scroll.setObjectName('lm71Scroll'); scroll.setFrameShape(QFrame.NoFrame); scroll.setWidgetResizable(True); outer.addWidget(scroll,1)
        scroll.viewport().setStyleSheet('background:#FFFFFF;')
        body=QWidget(); body.setObjectName('lm71Body'); scroll.setWidget(body)
        layout=QVBoxLayout(body); layout.setContentsMargins(2,2,8,2); layout.setSpacing(6)
        def heading(text, first=False):
            line=None
            if not first:
                line=QFrame(); line.setFrameShape(QFrame.HLine); line.setStyleSheet('color:#DDDDDD;'); layout.addWidget(line)
            title=QLabel(text); title.setObjectName('sectionTitle'); layout.addWidget(title)
            return line,title
        def note(text, parent):
            w=QLabel(text); w.setObjectName('hint'); w.setWordWrap(True); parent.addWidget(w); return w
        def form_row(form, text, widget):
            label=QLabel(text); label.setWordWrap(True); label.setMinimumWidth(166); form.addRow(label,widget); return label
        heading('REFERENZ UND KONTROLLPUNKTE',True)
        self.source_group=QButtonGroup(self); self.sources={}
        for key,text in [('queue','Aus Auftragsliste'),('archive','Aus vorhandenen Lastfällen'),('manual','Manuelle Eingabe')]:
            r=CompactRadioButton(text); self.source_group.addButton(r); self.sources[key]=r; layout.addWidget(r)
        self.queue_box=QFrame(); self.queue_box.setObjectName('referenceBox'); ql=QVBoxLayout(self.queue_box); ql.setContentsMargins(10,8,10,8); ql.setSpacing(3); layout.addWidget(self.queue_box)
        self.queue_boxes=[]; order=owner._ordered_analysis_task_ids()
        if len(candidates)>5:
            inner_scroll=QScrollArea(); inner_scroll.setWidgetResizable(True); inner_scroll.setFrameShape(QFrame.NoFrame); inner_scroll.setMaximumHeight(150); ql.addWidget(inner_scroll)
            inner=QWidget(); inner.setStyleSheet('background:#FFFFFF;'); inner_scroll.setWidget(inner); ql=QVBoxLayout(inner); ql.setContentsMargins(0,0,0,0); ql.setSpacing(3)
        selected_ids={r['id'] for r in initial.get('references',[])} or ({initial['reference_id']} if 'reference_id' in initial else set())
        if not initial and candidates: selected_ids={next(i for i in order if i in candidates)}
        for ident in order:
            if ident not in candidates: continue
            state=candidates[ident]; c=PlainCheckBox(f"Nr. {order.index(ident)+1} · {state['train']} · {state['speed']} km/h · Gleis {state['track']+1}"); c.setMinimumHeight(25); c.setChecked(ident in selected_ids); ql.addWidget(c); self.queue_boxes.append((ident,c)); c.toggled.connect(self.sync_actions)
        if not candidates: note('Keine geeigneten transienten Einzelaufträge vorhanden.', ql)
        self.queue_hint=note('Kontrollknoten und Schnitte nach Abschluss automatisch übernehmen.',layout)
        self.archive_box=QFrame(); self.archive_box.setObjectName('referenceBox'); self.archive_layout=QVBoxLayout(self.archive_box); self.archive_layout.setContentsMargins(8,8,8,8); layout.addWidget(self.archive_box)
        self.archive_hint=note('Nur vollständige Lastfälle mit nachgewiesener Modellidentität.',layout)
        self.manual_box=QWidget(); manual=QFormLayout(self.manual_box); manual.setContentsMargins(0,0,0,0); layout.addWidget(self.manual_box)
        from models.track_detection import track_items
        self.track=WorkflowComboBox()
        for label, key, tooltip in track_items(owner.bridge_model_edit.text().strip()):
            self.track.addItem(label,key)
            self.track.setItemData(self.track.count()-1,tooltip,Qt.ToolTipRole)
        self.track.setCurrentIndex(self.track.findData(initial.get('track','track1')))
        form_row(manual,'Gleis',self.track)
        self.nodes=QLineEdit(initial.get('nodes','')); self.nodes.setPlaceholderText('z. B. 662, 1216'); self.nodes_label=form_row(manual,'Kontrollknoten (Uz)',self.nodes)
        self.manual_sections=QLineEdit(initial.get('manual_sections','')); self.manual_sections.setPlaceholderText('z. B. 35:I; 86:J'); self.sections_label=form_row(manual,'Balkenschnitte (V/M)',self.manual_sections)
        self.scope_separator,self.scope_heading=heading('AUSWERTEBEREICH')
        from models.beam_scope import DECK_SCOPES
        self.beam_selection = initial.get('beam_selection') or dict(method='groups', groups=list(DECK_SCOPES),
            limits=[['0','65.5'],['0','10.2'],['10.049','10.051']], rule='all', ids='', extra_ids=False)
        self.beam_scope_row = QWidget(); sr=QHBoxLayout(self.beam_scope_row); sr.setContentsMargins(0,0,0,0)
        self.beam_scope_label=QLabel(); self.beam_scope_label.setWordWrap(True); sr.addWidget(self.beam_scope_label,1)
        choose=QPushButton('Bereich wählen …'); choose.clicked.connect(self.choose_beam_scope); sr.addWidget(choose)
        layout.addWidget(self.beam_scope_row)
        self.refresh_beam_scope_label()
        self.scope_note=note('Für V/M wird das Extremum im gewählten Bereich gesucht. Bei nur Uz hat die Bereichswahl keine Auswirkung.',layout)
        heading('BERECHNUNGSEINSTELLUNGEN')
        form=QFormLayout(); form.setHorizontalSpacing(12); form.setVerticalSpacing(7); layout.addLayout(form)
        def spin(label,key,default,low,high,step=.05):
            w=themed_spin_box(body); w.setDecimals(3); w.setRange(low,high); w.setSingleStep(step); w.setValue(initial.get(key,default)); w.setMinimumHeight(40); lbl=form_row(form,label,w); return w,lbl
        self.dx,_=spin('Ortsinkrement Δs [m]','dx',.25,.001,20)
        self.mode=WorkflowComboBox(); self.mode.addItem('Direkt','direct'); self.mode.addItem('Einflusslinie','influence'); self.mode.setCurrentIndex(max(0,self.mode.findData(initial.get('mode','direct')))); form_row(form,'Auswertung',self.mode)
        self.alpha,_=spin('Klassifizierungsfaktor α','alpha',1.,.01,10)
        self.phi_group=QButtonGroup(self); self.phis={}; phi_row=QHBoxLayout(); phi_row.setSpacing(18)
        for variant,text in [(0,'Φ = 1'),(2,'Φ₂'),(3,'Φ₃')]:
            r=CompactRadioButton(text); self.phi_group.addButton(r,variant); phi_row.addWidget(r); self.phis[variant]=r; r.setMinimumWidth(r.sizeHint().width()+4)
        phi_row.addStretch(); form.addRow('Schwingbeiwert',phi_row)
        self.phis.get(initial.get('phi_variant',2),self.phis[2]).setChecked(True)
        self.length,self.length_label=spin('Maßgebende Länge LΦ [m]','length',65.5,.041,9999)
        factor=QFrame(); factor.setObjectName('factorBox'); fl=QHBoxLayout(factor); layout.addWidget(factor)
        self.phi_value=QLabel(); self.total_value=QLabel()
        for label,value in [('Schwingbeiwert Φ',self.phi_value),('Gesamtfaktor α · Φ',self.total_value)]:
            col=QVBoxLayout(); col.addWidget(QLabel(label)); value.setObjectName('factorValue'); col.addWidget(value); fl.addLayout(col,1)
        heading('ERGEBNISVERGLEICH')
        qs=initial.get('quantities',['uz','v','m'] if initial.get('sections',False) else ['uz'])
        self.quantities={}; row=QHBoxLayout(); layout.addLayout(row)
        for key,label in [('uz','Uz'),('v','Querkraft V'),('m','Biegemoment M')]:
            w=PlainCheckBox(label); w.setMinimumHeight(26); w.setMinimumWidth(28+w.fontMetrics().horizontalAdvance(label)); w.setChecked(key in qs); row.addWidget(w,1); self.quantities[key]=w; w.toggled.connect(self.sync_quantities)
        layout.addStretch(1)
        buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText('Übernehmen' if editing else 'Zur Warteschlange hinzufügen')
        buttons.button(QDialogButtonBox.Cancel).setText('Abbrechen')
        buttons.accepted.connect(lambda: self.commit(False)); buttons.rejected.connect(self.reject)
        self.run_button = None
        if not editing:
            self.run_button = QPushButton('Jetzt berechnen')
            self.run_button.setAutoDefault(False)
            buttons.addButton(self.run_button, QDialogButtonBox.ActionRole)
            self.run_button.clicked.connect(lambda: self.commit(True))
        outer.addWidget(buttons)
        self.source_group.buttonToggled.connect(self.sync_source)
        self.phi_group.buttonToggled.connect(self.update_factor); self.alpha.valueChanged.connect(self.update_factor); self.length.valueChanged.connect(self.update_factor)
        source=initial.get('source','queue' if candidates else 'archive'); self.sources.get(source,self.sources['manual']).setChecked(True)
        self.sync_source(); self.sync_quantities(); self.update_factor(); self.sync_actions()

    def source(self):
        return next((k for k,r in self.sources.items() if r.isChecked()),'queue')

    def load_archive(self):
        if self.archive_loaded: return
        self.archive_loaded=True
        from gui import PlainCheckBox
        selected={r['rst'] for r in self.initial.get('archives',[])}
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.NoFrame); scroll.setMaximumHeight(150); self.archive_layout.addWidget(scroll)
        w=QWidget(); w.setStyleSheet('background:#FFFFFF;'); scroll.setWidget(w); ll=QVBoxLayout(w); ll.setContentsMargins(1,1,1,1); ll.setSpacing(2)
        try: cases=list_lastfalls(self.output,self.model)
        except (ValueError,OSError) as exc:
            cases=[]
            error_label=QLabel(str(exc))
            error_label.setWordWrap(True)
            error_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            ll.addWidget(error_label)
        for case in cases:
            c=PlainCheckBox(case.label); c.setMinimumHeight(26); c.setEnabled(not (case.blocked or case.model_warning)); c.setToolTip(case.blocked or case.model_warning or str(case.rst)); c.setChecked(c.isEnabled() and str(case.rst) in selected); ll.addWidget(c); self.archive_boxes.append((case,c))
        if not cases: ll.addWidget(QLabel('Keine vorhandenen Referenzlastfälle.'))
        ll.addStretch()

    def sync_source(self,*_):
        source=self.source()
        self.queue_box.setVisible(source=='queue'); self.queue_hint.setVisible(source=='queue')
        self.archive_box.setVisible(source=='archive'); self.archive_hint.setVisible(source=='archive'); self.manual_box.setVisible(source=='manual')
        if source=='archive': self.load_archive()
        self.sync_quantities()
        self.sync_actions()

    def sync_actions(self,*_):
        button = getattr(self, "run_button", None)
        if button is None: return
        from models.lm71_queue import can_run_now
        selected = [ident for ident, w in self.queue_boxes if w.isChecked()]
        idle = self.owner._analysis_edit_allowed() and not self.owner._solver_ui_locked()
        enabled = can_run_now(self.source(), selected, self.owner._queue_states, idle)
        button.setEnabled(enabled)
        button.setToolTip("Nur diesen LM71-Auftrag starten." if enabled else "Laufende Berechnung oder offene Referenzaufträge: zur Warteschlange hinzufügen.")

    def sync_quantities(self,*_):
        vm=self.quantities['v'].isChecked() or self.quantities['m'].isChecked()
        self.mode.model().item(1).setEnabled(not vm)
        if vm: self.mode.setCurrentIndex(0)
        uz=self.quantities['uz'].isChecked()
        self.nodes.setVisible(uz); self.nodes_label.setVisible(uz); self.manual_sections.setVisible(vm); self.sections_label.setVisible(vm)
        for widget in (self.scope_separator,self.scope_heading,self.scope_note,self.beam_scope_row):
            widget.setVisible(self.source()!='manual')

    def refresh_beam_scope_label(self):
        from models.beam_scope import selection_args, scope_label, preview_count, read_model_lines
        try:
            scopes,manual,bounds,rule=selection_args(self.beam_selection)
            count=preview_count(read_model_lines(self.model),scopes,bounds,rule)
            title='Koordinaten' if bounds is not None else ', '.join(scope_label(k) for k in scopes)
            self.beam_scope_label.setText(f'Auswertebereich: {title} · {count} Balken' + (f' + {len(manual)} FE-ID(s)' if manual else ''))
        except (ValueError,OSError) as exc:
            self.beam_scope_label.setText('Auswertebereich: '+str(exc))

    def choose_beam_scope(self):
        from beam_scope_dialog import SelectionDialog
        from models.beam_scope import read_model_lines, selection_args, preview_keys
        try:
            lines=read_model_lines(self.model)
            dialog=SelectionDialog(self,lines,self.beam_selection)
            if dialog.exec()==QDialog.Accepted:
                self.beam_selection=dialog.state()
                self.refresh_beam_scope_label()
                scopes,manual,bounds,rule=selection_args(self.beam_selection)
                if not manual and not self.owner._solver_ui_locked():
                    keys=preview_keys(lines,scopes,bounds,rule)
                    self.owner._show_workflow_page(0)
                    self.owner.model_geometry_preview.set_beam_selection(keys,f'{len(keys)} Balken ausgewählt')
                    self.owner.show_model_preview()
            dialog.deleteLater()
        except (ValueError,OSError) as exc:
            QMessageBox.warning(self,'Auswertebereich',str(exc))

    def update_factor(self,*_):
        variant=self.phi_group.checkedId()
        if variant not in (0,2,3): return
        self.length.setVisible(bool(variant)); self.length_label.setVisible(bool(variant))
        factor=dynamic_factor(self.length.value(),variant) if variant else 1.
        self.phi_value.setText(f'{factor:.5f}'); self.total_value.setText(f'{factor*self.alpha.value():.5f}')

    def commit(self, immediate=False):
        import copy
        try:
            source=self.source(); qs=[k for k,w in self.quantities.items() if w.isChecked()]; vm=any(q!='uz' for q in qs)
            if not qs: raise ValueError('Bitte mindestens eine Ergebnisgröße auswählen.')
            variant=self.phi_group.checkedId(); length=self.length.value()
            if variant: dynamic_factor(length,variant)
            cfg=dict(source=source,model_hash=model_digest(self.model),dx=self.dx.value(),alpha=self.alpha.value(),phi_variant=variant,length=length,mode=self.mode.currentData(),quantities=qs,sections=vm)
            if vm and source!='manual':
                import json
                from models.beam_scope import selection_args, read_model_lines, preview_count
                scopes,manual,bounds,rule=selection_args(self.beam_selection)
                lines=read_model_lines(self.model)
                if not manual and not preview_count(lines,scopes,bounds,rule):
                    raise ValueError('Keine Balken im Auswertebereich.')
                cfg['beam_selection']=json.loads(json.dumps(self.beam_selection))
            if immediate:
                from models.lm71_queue import can_run_now
                selected = [ident for ident, w in self.queue_boxes if w.isChecked()]
                if not can_run_now(source, selected, self.owner._queue_states, self.owner._analysis_edit_allowed() and not self.owner._solver_ui_locked()):
                    raise ValueError('Bitte zuerst die laufende Berechnung bzw. die Referenzaufträge abschließen.')
            template=None; tracks=set(); speeds=[]
            if source=='queue':
                refs=[]
                for ident,w in self.queue_boxes:
                    if not w.isChecked(): continue
                    ref=self.candidates[ident]; template=template or ref
                    speed=self.owner._parse_speed_expression(ref['speed'])['start']; train=self.owner._parse_train_expression(ref['train'])[0]; track=f"track{ref['track']+1}"
                    refs.append(dict(id=ident,fingerprint=reference_fingerprint(ref),train=train,speed=speed,track=track)); tracks.add(track); speeds.append(f'{speed:g}')
                if not refs: raise ValueError('Bitte mindestens einen Referenzauftrag auswählen.')
                cfg['references']=refs
            elif source=='archive':
                archives=[]
                for case,w in self.archive_boxes:
                    if not w.isChecked(): continue
                    archives.append(dict(rst=str(case.rst),signature=archive_signature(case.rst))); tracks.add(case.track)
                if not archives: raise ValueError('Bitte mindestens einen vollständigen Lastfall auswählen.')
                cfg['archives']=archives
            else:
                nodes=parse_nodes(self.nodes.text()) if 'uz' in qs else (); sections=parse_sections(self.manual_sections.text()) if vm else ()
                if ('uz' in qs and not nodes) or (vm and not sections): raise ValueError('Kontrollknoten bzw. Balkenschnitte eingeben.')
                if len(sections)>16 or len(set(sections))!=len(sections): raise ValueError('Maximal 16 unterschiedliche Balkenschnitte.')
                cfg.update(nodes=self.nodes.text(),manual_sections=self.manual_sections.text()); tracks.add(self.track.currentData())
            if len(tracks)!=1: raise ValueError('Nur Referenzen desselben Gleises gemeinsam auswählen.')
            track=tracks.pop()
            from models.track_detection import track_coordinates
            track_coordinates(self.owner.bridge_model_edit.text().strip(),track,require_confirmed=True)
            cfg['track']=track
            if template is None:
                template=next((s for s in self.owner._analysis_tasks.values() if s['kind']!='lm71'),None)
                if template is None: template=self.owner._analysis_snapshot()
            state=copy.deepcopy(template); state.update(kind='lm71',train='LM71',speed=', '.join(speeds) if speeds else '—',track=int(track[5:])-1,lm71=cfg)
            self.result_state=state
            self.run_immediately=bool(immediate)
        except (ValueError,OSError,KeyError,TypeError) as e:
            QMessageBox.warning(self,'LM71',str(e)); return
        self.accept()
