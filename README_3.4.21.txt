BridgeTool 3.4.21 – Modellwechsel und manuelle Gleisdefinition
===========================================================

1. Modellwechsel
   Die Bestätigung nutzt das vorhandene BridgeTool-Dialogdesign:
   korrekt umgebrochener Text, schwarze Titelleiste, Wechseln / Abbrechen.
   Vorhandene Aufträge werden wie bisher gesichert.

2. Gleise definieren
   Nach dem Öffnen einer APDL-Datei oder unter Gleis > Prüfen …:
   - Automatische Vorschläge prüfen.
   - Bei Bedarf auf „Gleis manuell definieren …“ klicken.
   - Y-Koordinaten beider Schienenachsen und gemeinsame Z-Koordinate
     in Metern eingeben (Punkt oder Dezimalkomma).
   - X-Anfang und X-Ende leer lassen oder beide tatsächlichen Endpunkte
     angeben. Teilstrecken derselben Schienenlinie werden nicht unterstützt.
   - „Gleis prüfen und hinzufügen“: BridgeTool prüft die vorhandene
     Geometrie und markiert die Auswahl rot.
   - Nur die tatsächlich befahrenen Gleise auswählen und bestätigen.
   - Mehrere Gleise können nacheinander hinzugefügt werden.
   Die Gleise werden weiterhin aufsteigend nach Y nummeriert. Bestehende
   Aufträge werden bei einer veränderten Gleiszuordnung geschützt.

3. Voraussetzungen und Grenzen
   Gerade globale X-Richtung, explizite K-/L-Geometrie, zwei getrennte
   durchgehende Schienen auf gleicher Z-Höhe und mit identischen X-Stationen.
   Manuell sind auch von der automatischen Filterung abweichende Abstände
   und kürzere vollständige Schienenlinien möglich. Keine gekrümmten
   Gleise, keine beliebigen APDL-Makros oder Teilstrecken.
   Die tatsächlichen FE-Knoten müssen nach dem Meshing ebenfalls dieselben
   X-Stationen besitzen. Das APDL-Modell bleibt unverändert.
   Gespeicherte Gleiszuordnungen sind an den Datei-Hash gebunden.

4. Installation
   Vollständiges Quellcodepaket in einen neuen Ordner entpacken.
   Python-Start: START_BRIDGETOOL.bat (Abhängigkeiten gemäß requirements.txt).
   Alternativ Patch im bestehenden 3.4.20-QUELLCODEORDNER entpacken
   und gleichnamige Dateien ersetzen. Vorher sichern.
   Ein Patch allein ändert eine bereits kompilierte EXE nicht.

   Windows-EXE aus dem vollständigen Quellcodepaket:
   Python 3.11 x64 installieren und BUILD_WINDOWS_LOCAL.bat starten.
   Das Skript bereitet eine isolierte Build-Umgebung vor, führt Tests aus,
   baut beide EXE-Dateien und prüft ihre Startfähigkeit ohne Solver.
   Ausgabe nach erfolgreichem Build: release-assets/BridgeTool_3.4.21_Windows_x64.zip.
   ANSYS MAPDL und DPF-Server/Lizenz bleiben separat erforderlich.

5. Prüfergebnis dieser Bearbeitung
   Acht automatische Python-Tests erfolgreich, einschließlich des
   ursprünglichen Referenzmodells (nicht im öffentlichen Quellcodepaket),
   manueller Auswahl ohne automatische Vorschläge, fehlerhafter Eingaben,
   Speicherung, Vorschau, Zeitschritt, APDL-Erzeugung und LM71-Validierung.
   Die FE-Knotendateien wurden für die Tests synthetisch erzeugt.
   Keine neue Windows-EXE erstellt; interaktive GUI- und MAPDL-Prüfung
   unter Windows noch ausstehend.
