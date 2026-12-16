# BridgeTool

**Version 3.4.20** · Gangxin Lyu

Python-Anwendung zur automatisierten Erzeugung und Auswertung dynamischer Lastfälle für Eisenbahnbrücken unter Hochgeschwindigkeitsverkehr.

## Funktionen

- Automatische Erkennung und manuelle Prüfung gerader Schienenpaare in APDL-Modellen
- Erzeugung von Lastfällen für HSLM-A, HSLM-B und LM71
- Einzelberechnungen, Geschwindigkeitsstudien und Zeitschrittkonvergenz
- MAPDL-Berechnung und DPF-Ergebnisauswertung
- Interaktive Modell- und Ergebnisdarstellung sowie Export

## Start unter Windows

Voraussetzungen: Python 3.10 oder neuer, eine funktionsfähige ANSYS-MAPDL-Installation und ein kompatibler DPF-Server.

Im Projektordner eine virtuelle Umgebung anlegen:

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
START_BRIDGETOOL.bat
```

Der MAPDL-Pfad wird nach Möglichkeit automatisch gefunden. Alternativ kann die Umgebungsvariable `MAPDL_EXECUTABLE` auf die installierte ausführbare Datei gesetzt werden.

## Beispielmodelle

Im Ordner `examples/` stehen sechs vereinfachte APDL-Testmodelle bereit. Sie dienen zur Funktionsprüfung, nicht als Bemessungsmodelle.
Die beiden 30-m-Testmodelle im Hauptordner prüfen die Gleiserkennung bei unterschiedlichen Koordinaten.

Das ursprüngliche IBB-Referenzmodell und die Forschungsdaten werden nicht über dieses Repository verteilt. Bei bestehender Zugangsberechtigung kann das Modell separat geladen werden. Für andere Modelle sind die Kontrollpunkte, Dämpfung und Berechnungsparameter neu zu prüfen.

Die automatisierte Gleiserkennung ist auf gerade, durchgehende Schienenlinien parallel zur globalen X-Achse mit expliziter K-/L-Geometrie ausgelegt. Das bisher verwendete Einheitensystem ist m, kN, t, s, mit positiver Z-Richtung nach unten.

## Version 3.4.20

- Korrigierte Darstellung des Gleisdialoges (Hintergrund, Schrift, Haken)
- Benannte Schienenpaare zuerst; weitere geometrische Kandidaten ausklappbar
- Berechnungslogik gegenüber 3.4.19 unverändert

Weitere Hinweise: [Gleiserkennung](README_Gleiserkennung.txt), [Änderungen in 3.4.20](README_Gleisdialog_3.4.20.txt).

## Tests und Windows-EXE

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Die Tests zur Gleiserkennung benötigen keinen MAPDL-Solver. Der Test des IBB-Referenzmodells wird übersprungen, wenn dieses nicht vorliegt. Eine interaktive Windows-Prüfung der Version 3.4.20 steht noch aus.

Die Windows-EXE ist nicht Teil dieses Quellcode-Repositories. Die vorhandenen Build-Batchdateien benötigen die ursprüngliche `BUILD_WINDOWS.ps1`, die im vorliegenden Quellcode nicht enthalten ist. Eine neue EXE muss in der vollständigen Windows-Buildumgebung erstellt und geprüft werden.
