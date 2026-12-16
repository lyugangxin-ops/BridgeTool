"""User confirmation of candidate rails; the 3D geometry is not modified."""
from pathlib import Path
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,
                               QPushButton,QDialogButtonBox,QScrollArea,QWidget,QFormLayout,QLineEdit)
from PySide6.QtCore import QTimer
from models.track_detection import automatic_candidates, manual_candidate, selection, confirm
from models.model_inspector import inspect_apdl_model


class ManualTrackDialog(QDialog):
    """Enter two rail centreline positions; validate before returning a pair."""
    def __init__(self,parent,model,initial=None):
        super().__init__(parent)
        self.model = model
        self.pair = None
        self.setWindowTitle("Gleis manuell definieren")
        self.setObjectName("workflowDialog")
        self.setMinimumWidth(500)
        self.setStyleSheet("""
            QDialog#workflowDialog { background: #ECECEC; }
            QLabel { color: #202020; background: transparent; }
            QLineEdit { background: #FFFFFF; color: #202020; border: 1px solid #C8C8C8;
                        border-radius: 6px; padding: 6px 9px; min-height: 26px; }
            QPushButton { background: #FFFFFF; color: #202020; border: 1px solid #C8C8C8;
                          border-radius: 6px; padding: 5px 12px; min-height: 26px; }
            QPushButton:hover { background: #F2F2F2; }
            QPushButton:disabled { color: #999999; }
        """)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(18,16,18,16)
        layout.setSpacing(12)
        info=QLabel("Globale Koordinaten der beiden geraden Schienenachsen eingeben (in m). "
                    "Die vorhandenen Linien werden geprüft, nicht verändert.")
        info.setWordWrap(True); layout.addWidget(info)
        form=QFormLayout()
        self.edits=[]
        values=([initial.left.y,initial.right.y,initial.left.z,
                 None,None] if initial else [None]*5)
        for label,placeholder,value in zip(
                ("Y – linke Schiene [m]", "Y – rechte Schiene [m]", "Z – Schienenhöhe [m]",
                 "X – Anfang [m] (optional)", "X – Ende [m] (optional)"),
                ("z. B. 2,05","z. B. 3,55","z. B. 10,05","Automatisch","Automatisch"),values):
            edit=QLineEdit()
            edit.setPlaceholderText(placeholder)
            if value is not None:
                edit.setText(f"{value:.9f}".rstrip("0").rstrip("."))
            form.addRow(label,edit); self.edits.append(edit)
        layout.addLayout(form)
        hint=QLabel("X-Anfang und X-Ende leer lassen, um die gesamte Schienenlinie zu verwenden. "
                    "Angegebene X-Werte müssen den tatsächlichen Endpunkten entsprechen.")
        hint.setWordWrap(True); layout.addWidget(hint)
        self.error=QLabel(); self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #9B1532; background: transparent;")
        layout.addWidget(self.error)
        buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Gleis prüfen und hinzufügen")
        buttons.button(QDialogButtonBox.Cancel).setText("Abbrechen")
        buttons.accepted.connect(self.validate_input)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.edits[0].setFocus()
        title_bar=getattr(parent.parent(),"_apply_dark_title_bar",None)
        if title_bar:
            QTimer.singleShot(0,lambda:title_bar(self))

    def validate_input(self):
        try:
            values=[edit.text().strip().replace(",",".") for edit in self.edits]
            try:
                y1,y2,z=map(float,values[:3])
            except ValueError:
                raise ValueError("Bitte Y- und Z-Koordinaten als Zahlen eingeben.") from None
            if bool(values[3]) != bool(values[4]):
                raise ValueError("Bitte beide X-Werte eingeben oder beide leer lassen.")
            try:
                x_bounds=tuple(map(float,values[3:])) if values[3] else None
            except ValueError:
                raise ValueError("Bitte X-Anfang und X-Ende als Zahlen eingeben.") from None
            self.pair=manual_candidate(self.model,y1,y2,z,x_bounds=x_bounds)
        except (OSError,ValueError,OverflowError) as error:
            self.error.setText(f"Koordinaten nicht übernommen: {error}")
            return
        self.accept()


class TrackDetectionDialog(QDialog):
    def __init__(self,parent,model):
        super().__init__(parent)
        self.model = Path(model)
        self.result_tracks = None
        self.setWindowTitle("Gleise erkennen / prüfen")
        self.setObjectName("workflowDialog")
        self.resize(820,680)
        layout = QVBoxLayout(self)
        auto = automatic_candidates(self.model)
        previous, verified = selection(self.model)
        self.pairs = list(dict.fromkeys((*auto,*previous)))
        self.auto_pairs = set(auto)
        info = QLabel(f"{self.model.name}\n"
            "Gerade, zusammenhängende Schienenpaare in X-Richtung. "
            "Bitte nur tatsächlich befahrene Gleise markieren. "
            "Alternativ Koordinaten manuell eingeben. "
            "Die Nummerierung erfolgt in aufsteigender Y-Richtung.")
        info.setWordWrap(True)
        layout.addWidget(info)
        from gui import ModelGeometryPreview, PlainCheckBox
        self.preview = ModelGeometryPreview()
        self.preview.set_inspection(inspect_apdl_model(self.model))
        self.preview.set_fe_nodes_visible(False)
        layout.addWidget(self.preview,1)
        views = QHBoxLayout()
        for title,view in [("3D","3D"),("Draufsicht","XY"),("Seitenansicht","XZ")]:
            button=QPushButton(title); button.clicked.connect(lambda _,v=view:self.preview.set_view(v))
            views.addWidget(button)
        views.addStretch(1)
        manual=QPushButton("Gleis manuell definieren …")
        manual.clicked.connect(self.add_manual)
        views.addWidget(manual)
        layout.addLayout(views)
        # The application has a dark base QWidget style, while workflow
        # dialogs are light. Paint both the scroll viewport and its child
        # explicitly; PlainCheckBox supplies a visible check mark in both themes.
        self.boxes=[]
        self.extra_boxes=[]
        self.checkbox_class=PlainCheckBox
        has_named=any(p.named for p in self.pairs)
        scroll=QScrollArea()
        scroll.setObjectName("trackCandidateScroll")
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(210)
        scroll.setStyleSheet("""
            QScrollArea#trackCandidateScroll {
                background: #FFFFFF; border: 1px solid #D4D4D4;
                border-radius: 5px;
            }
            QWidget#trackCandidateViewport, QWidget#trackCandidateBody {
                background: #FFFFFF; color: #202020;
            }
            QCheckBox {
                background: #FFFFFF; color: #202020;
                padding: 3px 0px;
            }
        """)
        scroll.viewport().setObjectName("trackCandidateViewport")
        body=QWidget()
        body.setObjectName("trackCandidateBody")
        rows=QVBoxLayout(body)
        self.rows=rows
        rows.setContentsMargins(10,6,10,6)
        rows.setSpacing(4)
        primary=[]
        for pair in self.pairs:
            hint=("Manuell definiert" if pair not in self.auto_pairs else
                  "Schienenquerschnitt benannt" if pair.named else "Geometriekandidat")
            box=PlainCheckBox(pair.label + " · " + hint)
            box.setMinimumHeight(26)
            box.setChecked(pair in previous)
            box.toggled.connect(self.update_preview)
            self.boxes.append(box)
            if has_named and not pair.named and pair in self.auto_pairs:
                self.extra_boxes.append(box)
            else:
                primary.append(box)
        # Keep the canonical candidate order in self.boxes for confirmation.
        # Only the visual order changes. Additional checked pairs stay visible.
        for box in primary:
            rows.addWidget(box)
        self.show_extra=None
        if self.extra_boxes:
            self.show_extra=PlainCheckBox(
                f"Weitere geometrische Kandidaten anzeigen ({len(self.extra_boxes)})")
            self.show_extra.setMinimumHeight(26)
            self.show_extra.toggled.connect(self._update_candidate_visibility)
            rows.addWidget(self.show_extra)
        for box in self.extra_boxes:
            rows.addWidget(box)
        self.empty_hint=QLabel("Keine automatischen Gleispaare erkannt. Bitte ein Gleis manuell definieren.")
        self.empty_hint.setStyleSheet("color: #202020; background: #FFFFFF;")
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setVisible(not self.pairs)
        rows.addWidget(self.empty_hint)
        rows.addStretch(1)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        self._update_candidate_visibility()
        self.status=QLabel(); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.buttons=QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Gleise bestätigen")
        self.buttons.button(QDialogButtonBox.Cancel).setText("Abbrechen")
        self.buttons.accepted.connect(self.commit); self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.update_preview()

    def add_manual(self):
        chosen=self.chosen()
        dialog=ManualTrackDialog(self,self.model,chosen[0] if len(chosen)==1 else None)
        if dialog.exec()!=QDialog.Accepted or dialog.pair is None:
            return
        pair=dialog.pair
        # A manual entry may coincide with an already recognised pair.
        if pair in self.pairs:
            box=self.boxes[self.pairs.index(pair)]
            box.setChecked(True)
            self.update_preview()
            return
        box=self.checkbox_class(pair.label+" · Manuell definiert")
        box.setMinimumHeight(26)
        box.setChecked(True)
        self.pairs.append(pair)
        self.boxes.append(box)
        self.rows.insertWidget(self.rows.count()-1,box)
        self.empty_hint.hide()
        box.toggled.connect(self.update_preview)
        self.update_preview()

    def _update_candidate_visibility(self,*_):
        expanded=bool(self.show_extra and self.show_extra.isChecked())
        for box in self.extra_boxes:
            box.setVisible(expanded or box.isChecked())

    def chosen(self):
        return sorted((p for p,b in zip(self.pairs,self.boxes) if b.isChecked()),
                      key=lambda p:(p.left.y,p.left.z,p.right.y))

    def update_preview(self,*_):
        self._update_candidate_visibility()
        pairs=self.chosen(); coords=[c for p in pairs for c in p.coordinates]
        valid=bool(pairs) and len(coords)==len(set(coords))
        self.preview.set_beam_selection([key for p in pairs for rail in (p.left,p.right) for key in rail.keys],
                                        f"{len(pairs)} Gleis(e) · Schienen rot")
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(valid)
        if valid:
            extent = (f" · X = {pairs[0].left.stations[0]:g} bis {pairs[0].left.stations[-1]:g} m"
                      if len(pairs)==1 else "")
            self.status.setText(f"{len(pairs)} Gleis(e) ausgewählt."+extent)
        elif not pairs:
            self.status.setText("Bitte ein Gleis auswählen oder manuell definieren.")
        else:
            self.status.setText("Eine Schiene darf nicht zwei Gleisen zugeordnet werden.")

    def commit(self):
        # Changing a track-to-ID mapping with existing queued tasks would
        # silently change their loads. Ask for a new queue first.
        previous, verified=selection(self.model)
        chosen=tuple(self.chosen())
        if chosen!=previous and getattr(self.parent(),"_analysis_tasks",{}):
            self.status.setText("Bitte vorhandene Aufträge zuerst sichern bzw. entfernen. "
                "Eine neue Gleiszuordnung darf bestehende Aufträge nicht verändern.")
            return
        try:
            self.result_tracks=confirm(self.model,chosen)
        except (OSError,ValueError) as error:
            self.status.setText(str(error)); return
        self.accept()
