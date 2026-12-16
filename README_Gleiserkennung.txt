BridgeTool 3.4.19 – Automatische Gleiserkennung
=============================================

Basis: korrigierter BridgeTool-Quellcode (3.4.18, FZ positiv nach unten).
Originalmodell und bisherige Berechnungsmethoden wurden beibehalten.

START / UPDATE
--------------
Vor einer Aktualisierung Programm und bestehende Ergebnisse sichern.
Der Ordner BridgeTool enthält den vollständigen vorliegenden Python-Quellcode
inklusive der neuen Gleiserkennung, zweier Testmodelle und Unit-Tests.
Die bestehende Windows-EXE ist nicht aktualisiert: Python-Start über
START_BRIDGETOOL.bat oder im bestehenden Python-Environment:
    python main.py
Falls kein Python-Environment vorhanden ist, empfiehlt sich ein neues venv
(Python 3.10+):
    python -m venv .venv
    .venv\Scripts\python.exe -m pip install -r requirements.txt
    .venv\Scripts\python.exe main.py
ANSYS MAPDL sowie ein kompatibler DPF-Server sind weiterhin erforderlich.
Die mitgelieferten ursprünglichen BUILD_EXE.bat/ERNEUT_KOMPILIEREN.bat
benötigen das ursprüngliche BUILD_WINDOWS.ps1; dieses war im vorliegenden
Quellcode-Archiv nicht enthalten. Falls vorhanden, die geänderten Dateien
in die eigene Build-Umgebung übernehmen und dort die EXE neu bauen.
Die Patch-ZIP enthält nur neue/geänderte Dateien (Ordnerstruktur identisch).
Die bereits vorhandenen EXE-Dateien werden nicht durch Kopieren der .py
Dateien aktualisiert. Nicht über die vorhandenen Ergebnisse entpacken.

ANWENDUNG
---------
1. Modell öffnen: die Software erkennt Kandidaten aus K-/L-Geometrie.
2. Gleise prüfen: rote Schienen in 3D bzw. Drauf-/Seitenansicht prüfen.
   Nur echte Schienenpaare markieren, dann „Gleise bestätigen“.
   Das bekannte unveränderte Originalmodell ist bereits verifiziert.
3. Gleis in Einzelfall, Geschwindigkeitsscan, Konvergenz bzw. LM71 wählen.
   Die Gleise werden nach steigender Y-Koordinate nummeriert.
4. MAPDL exportiert beim ersten Lauf reale FE-Knoten. Erst nach
   Koordinaten- und Stationenprüfung wird mit der Berechnung fortgefahren.
   Eine fehlgeschlagene Erkennung wird nicht mehr durch die alten
   Y-/Z-Koordinaten ersetzt.

Die Bestätigung wird neben dem Modell als
<Modellname>.bridgetool-tracks.json gespeichert, gebunden an SHA-256 des
APDL-Inhalts. Das Modell selbst wird nicht geändert. Geänderte Modelle
müssen erneut bestätigt werden. Alte Aufträge nicht für andere Modelle
übernehmen; einen eigenen Ausgabeordner je Modell verwenden.

GÜLTIGKEITSBEREICH
------------------
Gerade, durchgehende Schienenlinien parallel zur globalen X-Achse;
explizite numerische K- und L-Befehle, LSEL/LATT-Querschnittsinformation
soweit verfügbar. Parallelpaare: Y-Abstand 1,40–1,60 m, gleiche Höhe,
gleiche Längsstationen, zusammenhängende Linienketten mit mindestens
70 % der globalen X-Ausdehnung. Benannte Schienenquerschnitte werden
bei der Vorschlagsbildung bevorzugt. Diese Kriterien sind eine
Erkennungshilfe, keine Prüfung der tatsächlichen Schienenfunktion.
Bei mehreren konkurrierenden Paaren ist die Auswahl verpflichtend.
Abschnitte anderer Längen, gekrümmte/gedrehte Gleise, nur aus NODE/E-
oder NBLOCK/EBLOCK-Daten bestehende Modelle und beliebige
parametrische APDL-Modelle sind mit dieser Erkennung nicht abgedeckt.
MAPDL-Netz und Lastpfad müssen fachlich geeignet sein.
Wie bisher gelten m, kN, t, s und +Z nach unten (FZ positiv).
Andere Achsensysteme/Einheiten benötigen separate Anpassung. Der
LM71- und HSLM-Lastansatz, Interpolation, Dämpfung und Zeitschritt-
Berechnung sind nicht geändert. Die benannte Bauteilgruppen-Auswertung
bleibt für das Referenzmodell kalibriert.

TESTMODELLE
-----------
Testbruecke_30m_Z0.apdl: 30 m, zwei Gleise; Z=0, Y=2.05/3.55 und 6.65/8.15.
Testbruecke_30m_Verschoben.apdl: gleiches 30-m-Modell; Z=-4, Y um
20 m verschoben; Schienenquerschnitt 27 statt 2.
Beide Testmodelle sind vereinfachte Balkenroste in m, kN, t, s.
Sie dienen ausschließlich der Funktionsprüfung, nicht dem Brückenentwurf.
Für neue Modelle bitte geeignete Kontrollknoten und Dämpfung neu festlegen.

VERIFIKATION
------------
    python -m unittest discover -s tests -v
Geprüft: Originalmodell, verschobene Koordinaten/Sektionsnummer,
einzelnes Gleis, mehrdeutige und getrennte Schienenlinien, Widerruf einer
Bestätigung bei Modelländerung, gemeinsame Geometrie in Lastvorschau
und Zeitschrittvorschau, lokale Erzeugung der Export- und Last-APDL
mit synthetischer FE-Knotendatei, LM71-Validierung ohne Solver.
Im Bearbeitungsumfeld war Windows/MAPDL/PySide6 nicht verfügbar:
keine tatsächliche MAPDL-Berechnung, kein interaktiver Qt-Test
und kein Build einer Windows-EXE. Vor produktiver Verwendung auf
dem Rechner des Nutzers zunächst Testmodell bei 300 km/h rechnen.
