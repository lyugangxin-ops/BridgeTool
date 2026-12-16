"""BridgeTool model package.

Die fachlichen Implementierungen liegen in den jeweiligen Untermodulen
(`result_reader`, `mapdl_runner`, `apdl_generator`, ...).  Frühere Versionen
enthielten hier eine komplette, veraltete Kopie des Ergebnislesers.  Das führte
zu zwei unterschiedlichen `ResultSummary`-/`ResultReader`-Definitionen und
unnötigen Imports bei jedem `import models.*`.

Absichtlich keine Re-Exports: interne Aufrufer importieren immer aus dem
konkreten Untermodul. Dadurch bleibt die Abhängigkeitsstruktur eindeutig und
zyklische Imports werden vermieden.
"""
