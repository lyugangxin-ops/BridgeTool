"""User confirmation of candidate rails; the 3D geometry is not modified."""
from pathlib import Path
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,
                               QPushButton,QDialogButtonBox,QScrollArea,QWidget,QMessageBox)
from models.track_detection import candidates, selection, confirm
from models.model_inspector import inspect_apdl_model


class TrackDetectionDialog(QDialog):
    def __init__(self,parent,model):
        super().__init__(parent)
        self.model = Path(model)
        self.result_tracks = None
        self.setWindowTitle("Gleise erkennen / prüfen")
        self.setObjectName("workflowDialog")
        self.resize(820,680)
        layout = QVBoxLayout(self)
        self.pairs = candidates(self.model)
        previous, verified = selection(self.model)
        info = QLabel(f"{self.model.name}\n"
            "Gerade, zusammenhängende Schienenpaare in X-Richtung. "
            "Bitte nur die tatsächlich befahrenen Gleise markieren. "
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
        views.addStretch(1); layout.addLayout(views)
        # The application has a dark base QWidget style, while workflow
        # dialogs are light. Paint both the scroll viewport and its child
        # explicitly; PlainCheckBox supplies a visible check mark in both themes.
        self.boxes=[]
        self.extra_boxes=[]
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
        rows.setContentsMargins(10,6,10,6)
        rows.setSpacing(4)
        primary=[]
        for pair in self.pairs:
            hint="Schienenquerschnitt benannt" if pair.named else "Geometriekandidat"
            box=PlainCheckBox(pair.label + " · " + hint)
            box.setMinimumHeight(26)
            box.setChecked(pair in previous)
            box.toggled.connect(self.update_preview)
            self.boxes.append(box)
            if has_named and not pair.named:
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

    def _update_candidate_visibility(self,*_):
        expanded=bool(self.show_extra and self.show_extra.isChecked())
        for box in self.extra_boxes:
            box.setVisible(expanded or box.isChecked())

    def chosen(self):
        return [p for p,b in zip(self.pairs,self.boxes) if b.isChecked()]

    def update_preview(self,*_):
        self._update_candidate_visibility()
        pairs=self.chosen(); coords=[c for p in pairs for c in p.coordinates]
        valid=bool(pairs) and len(coords)==len(set(coords))
        self.preview.set_beam_selection([key for p in pairs for rail in (p.left,p.right) for key in rail.keys],
                                        f"{len(pairs)} Gleis(e) · Schienen rot")
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(valid)
        self.status.setText(f"{len(pairs)} Gleis(e) ausgewählt." if valid else
                            "Mindestens ein Gleis wählen; keine Schiene darf zwei Gleisen zugeordnet werden.")

    def commit(self):
        # Changing a track-to-ID mapping with existing queued tasks would
        # silently change their loads. Ask for a new queue first.
        previous, verified=selection(self.model)
        chosen=tuple(self.chosen())
        if chosen!=previous and getattr(self.parent(),"_analysis_tasks",{}):
            QMessageBox.warning(self,"Gleiszuordnung",
                "Bitte die vorhandenen Aufträge zuerst sichern bzw. entfernen. "
                "Eine neue Gleiszuordnung darf bestehende Aufträge nicht verändern.")
            return
        try:
            self.result_tracks=confirm(self.model,chosen)
        except (OSError,ValueError) as error:
            QMessageBox.warning(self,"Gleiszuordnung",str(error)); return
        self.accept()
