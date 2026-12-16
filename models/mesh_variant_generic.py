"""Conservative remeshing of self-contained, explicit straight-line beam models.

The source is never edited. Only a single uniform LESIZE/LMESH is changed.
Nodal constraints are accepted only by unique XYZ selections. Numeric MASS21
connectivity may be rewritten only when an explicit XYZ selection precedes it.
Actual MAPDL preprocessing must reproduce all point attachments and supports.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import csv
import math
from pathlib import Path
import re

_PRE = set("""FINISH /CLEAR /CLE /PREP7 /TITLE /COM /NOPR /GOPR
CSYS K L ET KEYOPT MP MPDATA MPTEMP SECTYPE SECDATA SECOFFSET
SECCONTROL R RMORE TYPE MAT REAL SECNUM LSEL LATT ALLSEL SELTOL""".split())
_POST = set("ALLSEL CSYS SELTOL NSEL CM CMSEL D TYPE MAT REAL E *GET FINISH /COM".split())
_NUM = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][+-]?\d+)?$")
_INT = re.compile(r"^\d+$")


def _number(s):
    if not _NUM.fullmatch(s):
        raise ValueError(f"Nur numerische Werte erlaubt: {s}")
    n = float(s.replace("D", "E").replace("d", "e"))
    if not math.isfinite(n):
        raise ValueError("Nicht endlicher Wert.")
    return n


def _positive_id(s):
    if not _INT.fullmatch(s) or int(s) <= 0:
        raise ValueError(f"Explizite positive Nummer erwartet: {s}")
    return int(s)


@dataclass(frozen=True)
class GenericPlan:
    beams: int
    mass_type: int | None
    mesh_line: int
    mass_lines: tuple[int, ...]
    support_lines: tuple[int, ...]
    base_divisions: int = 1


def plan(text: str) -> GenericPlan:
    lines = text.splitlines()
    points, beam_lines, types = set(), [], {}
    mass_lines, support_lines = [], []
    mesh_line = None
    base_divisions = 1
    meshed = False
    last = ""
    axes = set()
    selected_type = None
    prep = False
    def fail(i, msg):
        raise ValueError(f"Netzverfeinerung: Zeile {i+1}: {msg}")
    for i, original in enumerate(lines):
        line = original.split("!", 1)[0].strip()
        if not line:
            continue
        if "$" in line or "%" in line or re.search(r"\bbt_", line, re.I):
            fail(i, "Mehrfachbefehle, dynamische Parameter oder reservierte Namen nicht unterstützt.")
        fields = [x.strip().upper() for x in line.split(",")]
        while len(fields) > 1 and not fields[-1]:
            fields.pop()
        cmd, args = fields[0], fields[1:]
        try:
            if cmd == "LESIZE":
                if meshed or mesh_line is not None or not prep or last != "ALLSEL" or len(args) != 4 or args[:3] != ["ALL", "", ""]:
                    fail(i, "Erwartet wird ein einheitliches LESIZE,ALL,,,NDIV nach ALLSEL,ALL.")
                base_divisions = _positive_id(args[3])
                mesh_line = i
            elif cmd == "LMESH":
                if meshed or mesh_line is None or last != "LESIZE" or args != ["ALL"]:
                    fail(i, "Erwartet wird genau ein LMESH,ALL direkt nach LESIZE.")
                meshed = True
                axes.clear()
            elif cmd not in (_POST if meshed else _PRE):
                fail(i, f"Befehl {cmd} wird für die automatische Netzänderung nicht unterstützt.")
            elif cmd == "/PREP7":
                prep = True
            elif cmd == "CSYS":
                if args != ["0"]:
                    fail(i, "Nur globales Koordinatensystem CSYS,0 unterstützt.")
            elif cmd == "ALLSEL":
                if args not in ([], ["ALL"]):
                    fail(i, "Nur vollständiges ALLSEL,ALL unterstützt.")
                axes.clear()
            elif cmd == "ET":
                if len(args) != 2 or args[1] not in {"BEAM188","BEAM189","188","189","MASS21","21"}:
                    fail(i, "Nur BEAM188, BEAM189 und MASS21 unterstützt.")
                ident = _positive_id(args[0])
                if ident in types:
                    fail(i, "Redefinition des Elementtyps nicht unterstützt.")
                types[ident] = args[1]
            elif cmd == "K":
                if len(args) != 4:
                    fail(i, "Explizite K,ID,X,Y,Z-Definition erforderlich.")
                ident = _positive_id(args[0])
                if ident in points:
                    fail(i, "Doppelte Keypoint-ID.")
                points.add(ident)
                for x in args[1:]:
                    _number(x)
            elif cmd == "L":
                if len(args) != 2:
                    fail(i, "Nur gerade Linien zwischen zwei Keypoints unterstützt.")
                pair = tuple(_positive_id(x) for x in args)
                if pair[0] == pair[1] or not set(pair) <= points:
                    fail(i, "Ungültige Keypoint-Verbindung.")
                beam_lines.append(tuple(sorted(pair)))
            elif cmd == "NSEL":
                if len(args) not in (3,4) or args[0] not in ("S","R") or args[1] != "LOC" or args[2] not in ("X","Y","Z"):
                    # Canonical NSEL,S,LOC,X,0 has four args.
                    fail(i, "Nur geometrische NSEL, S/R, LOC, X/Y/Z, Wert unterstützt.")
                if len(args) != 4:
                    fail(i, "Ein einzelner Koordinatenwert ist erforderlich.")
                _number(args[3])
                if args[0] == "S":
                    axes = {args[2]}
                elif axes:
                    axes.add(args[2])
            elif cmd == "CMSEL":
                axes.clear()
            elif cmd == "CM":
                if len(args) != 2 or args[1] != "NODE":
                    fail(i, "Nur geometrisch ausgewählte Knotenkomponenten unterstützt.")
            elif cmd == "D":
                if (axes != {"X","Y","Z"} or len(args) != 3 or args[0] != "ALL" or
                    args[1] not in {"UX","UY","UZ","ROTX","ROTY","ROTZ","ALL"}):
                    fail(i, "Lager müssen mit eindeutiger XYZ-Auswahl und D,ALL,DOF,Wert definiert sein.")
                _number(args[2])
                support_lines.append(i)
            elif cmd == "TYPE":
                if len(args) != 1:
                    fail(i, "Explizite Typnummer erwartet.")
                selected_type = _positive_id(args[0])
            elif cmd == "E":
                if (axes != {"X","Y","Z"} or len(args) != 1 or
                    types.get(selected_type) not in {"MASS21","21"}):
                    fail(i, "Numerische Elementverbindung ohne eindeutige geometrische MASS21-Position.")
                _positive_id(args[0])
                mass_lines.append(i)
            elif cmd == "*GET":
                if len(args) != 4 or args[1] not in {"NODE","ELEM"} or args[2:] != ["0","COUNT"]:
                    fail(i, "Nur rein informative Knoten-/Elementzählung unterstützt.")
            last = cmd
        except ValueError as exc:
            if str(exc).startswith("Netzverfeinerung:"):
                raise
            fail(i, str(exc))
    mt = [k for k,v in types.items() if v in {"MASS21","21"}]
    if not meshed or not beam_lines or not any(v in {"BEAM188","BEAM189","188","189"} for v in types.values()):
        raise ValueError("Netzverfeinerung benötigt ein eigenständiges K/L-Balkenmodell mit LESIZE und LMESH.")
    if len(set(beam_lines)) != len(beam_lines) or len(mt) > 1:
        raise ValueError("Doppelte Linien oder mehrere MASS21-Typen werden nicht automatisch verfeinert.")
    return GenericPlan(len(beam_lines), mt[0] if mt else None, mesh_line, tuple(mass_lines), tuple(support_lines), base_divisions)


def refined_text(text, divisions):
    p = plan(text)
    if type(divisions) is not int or not p.base_divisions < divisions <= 64:
        raise ValueError("Bitte eine größere Zielteilung (max. 64) wählen.")
    result = []
    for i, line in enumerate(text.splitlines()):
        if i == p.mesh_line:
            result.append(f"LESIZE,ALL,,,{divisions}")
        elif i in p.mass_lines:
            result += ["*GET,bt_mc,NODE,0,COUNT", "*IF,bt_mc,EQ,1,THEN",
                       "bt_mn=NDNEXT(0)", "E,bt_mn", "*ENDIF"]
        else:
            result.append(line)
    return "\n".join(result) + "\n"


def support_probe(text, indices):
    """Instrument each unchanged constraint before application, preserving selection."""
    lookup = {line: n+1 for n,line in enumerate(indices)}
    out = []
    for i, line in enumerate(text.splitlines()):
        if i in lookup:
            out += [f"bt_si={lookup[i]}", "*GET,bt_sc,NODE,0,COUNT",
                    "bt_sx=0", "bt_sy=0", "bt_sz=0", "*IF,bt_sc,EQ,1,THEN",
                    "bt_sn=NDNEXT(0)", "*GET,bt_sx,NODE,bt_sn,LOC,X",
                    "*GET,bt_sy,NODE,bt_sn,LOC,Y", "*GET,bt_sz,NODE,bt_sn,LOC,Z",
                    "*ENDIF", "*CFOPEN,mesh_support,csv,,APPEND",
                    "*VWRITE,bt_si,bt_sc,bt_sx,bt_sy,bt_sz",
                    "(F12.0,',',F12.0,',',E24.16,',',E24.16,',',E24.16)", "*CFCLOS"]
        out.append(line)
    return "\n".join(out) + "\n"


def candidate_support_indices(p):
    # Each rewritten MASS21 E adds four lines before subsequent D commands.
    return tuple(i + 4*sum(m<i for m in p.mass_lines) for i in p.support_lines)


def audit_input(mass_type):
    commands = ["/INPUT,probe_source,apdl","FINISH","/PREP7","CSYS,0","ALLSEL,ALL",
                "*GET,bt_nn,NODE,0,COUNT","*GET,bt_ne,ELEM,0,COUNT","bt_nm=0"]
    if mass_type is not None:
        commands += [f"ESEL,S,TYPE,,{mass_type}", "*GET,bt_nm,ELEM,0,COUNT"]
    commands += ["bt_nb=bt_ne-bt_nm", "*CFOPEN,mesh_audit,csv",
                 "*VWRITE,bt_nb,bt_nn,bt_nm", "(F12.0,',',F12.0,',',F12.0)"]
    if mass_type is not None:
        commands += ["bt_e=0","*DO,bt_i,1,bt_nm","bt_e=ELNEXT(bt_e)",
                     "*GET,bt_n,ELEM,bt_e,NODE,1","*GET,bt_r,ELEM,bt_e,ATTR,REAL",
                     "*GET,bt_m,ELEM,bt_e,ATTR,MAT","*GET,bt_x,NODE,bt_n,LOC,X",
                     "*GET,bt_y,NODE,bt_n,LOC,Y","*GET,bt_z,NODE,bt_n,LOC,Z",
                     "*VWRITE,bt_r,bt_m,bt_x,bt_y,bt_z",
                     "(F12.0,',',F12.0,',',E24.16,',',E24.16,',',E24.16)","*ENDDO"]
    commands += ["*CFCLOS","ALLSEL,ALL","FINISH","/EXIT,NOSAVE",""]
    return "\n".join(commands)


@dataclass(frozen=True)
class GenericAudit:
    beams: int
    nodes: int
    masses: tuple
    supports: tuple


def _rows(path):
    with path.open(encoding="ascii", newline="") as f:
        return [[_number(x.strip().upper()) for x in row] for row in csv.reader(f)
                if row and any(x.strip() for x in row)]


def read_audit(folder, p):
    rows = _rows(folder/"mesh_audit.csv")
    if not rows or len(rows[0]) != 3:
        raise ValueError("Unvollständiger MAPDL-Netzexport.")
    beams, nodes, nm = rows[0]
    if not all(v == int(v) for v in (beams,nodes,nm)) or beams <= 0 or nodes <= 0 or nm != len(p.mass_lines) or len(rows) != nm+1:
        raise ValueError("Element-/Knotenzahl oder MASS21-Anzahl stimmt nicht überein.")
    masses = []
    for r in rows[1:]:
        if len(r) != 5 or any(v != int(v) for v in r[:2]):
            raise ValueError("Ungültige MASS21-Auditzeile.")
        masses.append((int(r[0]),int(r[1]),*(round(x,7) for x in r[2:])))
    supports = []
    if p.support_lines:
        for i,r in enumerate(_rows(folder/"mesh_support.csv"),1):
            if len(r)!=5 or r[:2]!=[i,1]:
                raise ValueError("Lagerposition nicht eindeutig ausgewählt.")
            supports.append((i,*(round(x,7) for x in r[2:])))
        if len(supports)!=len(p.support_lines):
            raise ValueError("Lagerprüfung unvollständig.")
    return GenericAudit(int(beams),int(nodes),tuple(masses),tuple(supports))


def compare(base, candidate, p, divisions, *, current_divisions=None):
    current_divisions = p.base_divisions if current_divisions is None else current_divisions
    if base.beams!=p.beams*current_divisions or candidate.beams!=p.beams*divisions or candidate.nodes<=base.nodes:
        raise ValueError("Die tatsächliche Netzteilung stimmt nicht mit dem Soll überein.")
    if len(base.masses)!=len(p.mass_lines) or Counter(base.masses)!=Counter(candidate.masses):
        raise ValueError("MASS21-Anbindungen oder Attribute unterscheiden sich.")
    if len(base.supports)!=len(p.support_lines) or base.supports!=candidate.supports:
        raise ValueError("Lagerpositionen unterscheiden sich.")


def run_audit(text, folder, p, *, candidate=False):
    from .mapdl_runner import MAPDLRunner, MAPDLRunRequest
    folder.mkdir()
    indices = candidate_support_indices(p) if candidate else p.support_lines
    (folder/"probe_source.apdl").write_text(support_probe(text,indices),encoding="utf-8")
    script = folder/"audit.apdl"
    script.write_text(audit_input(p.mass_type), encoding="ascii")
    result = MAPDLRunner().run(MAPDLRunRequest(apdl_file=script,working_directory=folder,
        job_name="mesh_audit", require_result_file=False,timeout_seconds=180))
    log = Path(result.output_file).read_text(encoding="utf-8",errors="replace")
    if re.search(r"\*\*\*\s*(?:ERROR|FATAL)\s*\*\*\*|NUMBER OF ERROR MESSAGES\s*[:=]\s*[1-9]",log,re.I):
        raise ValueError(f"MAPDL meldet Fehler: {result.output_file}")
    return read_audit(folder,p)
