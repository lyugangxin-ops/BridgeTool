# BridgeTool

**Version 3.4.25** · Gangxin Lyu

Python-Anwendung zur automatisierten Erzeugung und Auswertung dynamischer Lastfälle für Eisenbahnbrücken unter Hochgeschwindigkeitsverkehr.

## Funktionen

- Automatische Erkennung und manuelle Koordinatendefinition gerader Schienenpaare in APDL-Modellen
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

## Version 3.4.25

- Bereits geprüfte Netzvarianten und geeignete Modelle mit einheitlicher LESIZE-Teilung können weiter verfeinert werden (Zielteilung größer als aktuell, höchstens 64). Das bestehende Netz und die neue Variante werden separat in MAPDL geprüft; die ursprüngliche APDL-Datei bleibt unverändert.
- HSLM- und LM71-Vorschau verwenden verfügbare echte FE-Schienenknoten samt Node-ID; dieselbe Stationsinterpolation wie in der Berechnung. Ohne FE-Export bleibt die Keypoint-Vorschau eindeutig gekennzeichnet.
- Belastete Knoten haben Vorrang bei der Mausabfrage (Node-ID, FZ, XYZ). Bei ausreichendem Zoom werden Knotenkräfte direkt angezeigt; Achslast und Knotenkraft bleiben unterscheidbar.
- Keine Änderung am Solververfahren oder gespeicherten Ergebnissen. Reale MAPDL-Ausführung mit lokaler Lizenz bleibt erforderlich.

## Version 3.4.24

- Einstellungen lassen sich wiederholt öffnen und schließen; Steuerelemente bleiben erhalten.
- Kompakte, inhaltsabhängige Hinweisdialoge.
- Netzverfeinerung für geeignete eigenständige K/L-Modelle mit BEAM188/189, einheitlich einem Element je Linie und geometrisch definierten Lagern; MASS21 nach eindeutiger XYZ-Auswahl. Vor Freigabe müssen die MAPDL-Preprocessing-Audits für Original und Variante übereinstimmen.
- Modelle mit unklaren Knotenbezügen, externen Makros oder nicht unterstützten Befehlen werden nicht automatisch verändert. Kontrollpunkte und Dämpfung für die neue Variante erneut wählen. Die Quelldatei bleibt unverändert.
- Keine reale MAPDL-Lizenzprüfung in der CI; die Netzprüfungen müssen beim Anwender erfolgreich sein.

## Version 3.4.23

- Beim Öffnen eines eigenständigen APDL-Modells werden tatsächliche FE-Knoten in einem separaten MAPDL-Hilfslauf ohne SOLVE eingelesen. Unter MODELL → FE-Netz laden kann die Prüfung erneut gestartet werden.
- Node-ID und Koordinaten stammen aus dem fertig aufgebauten MAPDL-Netz. Die Anzeige nennt ihre Quelle (MAPDL / RST / APDL-Vorschau). Der Modellbaum zeigt die tatsächliche Knotenzahl.
- Geprüfte Exporte werden modell- und MAPDL-versionsbezogen gespeichert; beim Modellwechsel werden alte Knoten sofort entfernt.
- Der automatische Hilfslauf ist auf erkannte, eigenständige PREP7-Modelle beschränkt. Wenn MAPDL fehlt, die Datei nicht unterstützt wird oder ein Fehler auftritt, bleibt die APDL-Vorschau verfügbar.
- Keine Änderung an Netzteilung, Gleisdefinition oder Lastverteilung. Eine tatsächliche MAPDL-Prüfung mit lokaler ANSYS-Lizenz steht noch aus.

## Version 3.4.22

- Einheitliche Meldungs-, Frage- und Fehlerdialoge in Modell, FE-Netz, Dämpfung, HSLM, LM71, Kontrollknoten und Ergebnisauswertung.
- Vollständige Zeilenumbrüche, deutsche Schaltflächen, scrollbar bei langen Protokollen und Pfaden; kein überbreiter Symbolbereich.
- Netzverfeinerung weiterhin nur für das geprüfte, unveränderte Referenzmodell; klarer Hinweis für andere APDL-Modelle.
- Keine Änderung am Solver, an der Gleisdefinition oder am Lastverteilungsverfahren.
- Zusätzliche Qt-Layout- und Entscheidungstests im Windows-Build.

## Version 3.4.21

- Modellwechsel mit einheitlichem Dialog, vollständigem Zeilenumbruch und deutschen Schaltflächen.
- Gleise manuell anhand Y links / Y rechts / Z definieren. X-Anfang und X-Ende sind optional zur Prüfung der vollständigen Schienenlinie.
- Die manuelle Auswahl bleibt auch bei fehlendem automatischem Gleispaar möglich, sofern zwei durchgehende und kompatible Linien vorhanden sind.
- Gleise nach der Vorschau bestätigen. Die Zuordnung wird modellbezogen gespeichert und von HSLM und LM71 verwendet.
- Keine Änderung am APDL-Ausgangsmodell oder am Lastverteilungsverfahren.

[Kurzanleitung zum Update](README_3.4.21.txt)

## Version 3.4.20

- Korrigierte Darstellung des Gleisdialoges (Hintergrund, Schrift, Haken)
- Benannte Schienenpaare zuerst; weitere geometrische Kandidaten ausklappbar
- Berechnungslogik gegenüber 3.4.19 unverändert

Weitere Hinweise: [Gleiserkennung](README_Gleiserkennung.txt), [Änderungen in 3.4.20](README_Gleisdialog_3.4.20.txt).

## Tests und Windows-EXE

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Die Tests zur Gleiserkennung benötigen keinen MAPDL-Solver. Der Test des IBB-Referenzmodells wird übersprungen, wenn dieses nicht vorliegt. Die interaktive Prüfung auf einem realen Windows-Bildschirm und die MAPDL-Rechnung der Version 3.4.23 stehen noch aus.

Die Windows-EXE ist nicht Teil dieses Quellcodepakets. Unter Windows kann mit `BUILD_WINDOWS_LOCAL.bat` und Python 3.11 x64 ein neues Paket gebaut werden. Die bestehende klassische Build-Umgebung bleibt unverändert. Ein erfolgreicher Build ersetzt keine MAPDL-Verifikation.
