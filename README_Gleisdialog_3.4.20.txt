BridgeTool 3.4.20 – Korrektur des Gleisdialoges
=============================================
Basis: BridgeTool 3.4.19 (Automatische Gleiserkennung).

Änderungen
- Weißer Hintergrund im Scrollbereich, dunkle Schrift und sichtbare Haken.
- Erkannte benannte Schienenpaare werden oben angezeigt.
- Andere Geometriekandidaten sind standardmäßig eingeklappt, sofern benannte
  Schienenpaare vorliegen. Sie können manuell eingeblendet werden.
- Bereits ausgewählte Geometriekandidaten bleiben immer sichtbar.
- Ohne benannte Schienenpaare werden alle Kandidaten angezeigt.

Unverändert: APDL-Erkennung, Koordinaten, Gleisnummerierung, gespeicherte
Bestätigung, Lastaufbringung, Solver, Auswertung und übrige Oberfläche.

Installation
1. Vorhandenes Projekt sichern.
2. ZIP entpacken. Der Patch enthält die Dateien direkt ohne zusätzlichen Unterordner.
3. main.py und track_detection_dialog.py im Python-Quellcode (3.4.19)
   durch die neuen Dateien ersetzen.
4. Über START_BRIDGETOOL.bat oder python main.py starten.
   Für die Windows-EXE ist ein erneuter Build in der ursprünglichen
   Build-Umgebung nötig. Diese ZIP enthält keine neu gebaute EXE.
5. Gleise erkennen / prüfen erneut öffnen und das 18-m-Testmodell wählen.

Hinweis: Quellcodeprüfung und bestehende Gleiserkennungstests durchgeführt.
Windows/MAPDL/PySide6 standen im Bearbeitungsumfeld nicht zur Verfügung.
Die visuelle Prüfung des Dialogs muss daher in Windows erfolgen.
