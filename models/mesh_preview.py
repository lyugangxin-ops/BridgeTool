"""Read the actual MAPDL node IDs from a preprocessing-only model.

This auxiliary run is independent of track selection and never refines a mesh
or runs a solution. Only self-contained, recognised preprocessing commands
are allowed to execute automatically; other files retain the APDL preview.
"""
from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path
import re
import tempfile
from dataclasses import dataclass

from .mapdl_runner import MAPDLRunRequest, MAPDLRunner

Node = tuple[int, float, float, float]
# Conservative recognised commands. Unknown macros and commands that can read
# external files, execute programs, or solve are deliberately not auto-run.
_PREP = frozenset("""
/CLE /CLEAR /PREP7 /TITLE /COM /NOPR /GOPR FINISH
ALLSEL CSYS RSYS DSYS LOCAL CLOCAL NROTAT SELTOL
K KGEN KSEL KMODIF KDELE KPLOT KATT KMESH
L LSTR LARC LGEN LSEL LATT LESIZE LMESH LCCAT
A AL AGEN ASEL AATT AMESH ASBA ASBL AGLUE ARSYM
V VGEN VSEL VATT VMESH VGLUE VSBV BLOCK CYLIND CYL4
N NGEN NSEL NMODIF NDELE E EN EGEN ESEL EMODIF EDELE
ET ETDELE KEYOPT TYPE MAT REAL R RMORE MP MPDATA MPTEMP
SECTYPE SECDATA SECOFFSET SECCONTROL SECNUM
DK D DL DA FK F SF SFE
CM CMSEL CMDELE NUMMRG NUMCMP NUMSTR
ESIZE SMRTSIZE MSHKEY MSHAPE MSHMID ESLL NSLL NSLE
CP CE CERIG *GET *DIM *SET *DO *ENDDO *IF *ELSE *ELSEIF *ENDIF
""".split())
_ASSIGN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\([^=]*\))?\s*=")


@dataclass(frozen=True)
class MeshPreview:
    model: Path
    source_sha: str
    nodes: tuple[Node, ...]
    cached: bool


def source_bytes(model: Path) -> bytes:
    raw = model.read_bytes()
    text = raw.decode("utf-8-sig")
    for number, line in enumerate(text.splitlines(), 1):
        # APDL permits multiple commands on the same line separated by $. Do
        # not let a second command bypass the recognised-command check.
        for statement in line.split("!", 1)[0].split("$"):
            statement = statement.strip()
            if not statement:
                continue
            command = statement.split(",", 1)[0].strip().upper()
            if command in _PREP or _ASSIGN.match(statement):
                # A one-line *IF can execute a command in its final fields.
                if command == "*IF" and statement.upper().split(",")[-1].strip() != "THEN":
                    raise ValueError(f"Automatische FE-Netzprüfung: Inline-*IF nicht unterstützt (Zeile {number}).")
                if "%" not in statement:
                    continue
            raise ValueError(f"Automatische FE-Netzprüfung nicht verfügbar (Zeile {number}: {command[:65]}). "
                             "Nur eigenständige PREP7-Modelle ohne externe Makros oder Lösungsbefehle werden automatisch ausgeführt.")
    return raw


def source_sha(model: Path) -> str:
    return hashlib.sha256(Path(model).read_bytes()).hexdigest()


def export_input() -> str:
    # The immutable copy has a fixed ASCII filename in the isolated work dir.
    # No SOLVE, no new meshing, no refinement: run the existing input then
    # export every node, including BEAM189 midside/internal nodes.
    return "\n".join([
        "/INPUT,model_source,apdl", "FINISH", "/PREP7", "CSYS,0", "ALLSEL,ALL",
        "*GET,bt_cnt,NODE,0,COUNT", "*CFOPEN,mesh_nodes,csv",
        "*VWRITE,bt_cnt", "(F20.0)", "bt_id=0",
        "*DO,bt_i,1,bt_cnt", "bt_id=NDNEXT(bt_id)",
        "*GET,bt_x,NODE,bt_id,LOC,X", "*GET,bt_y,NODE,bt_id,LOC,Y",
        "*GET,bt_z,NODE,bt_id,LOC,Z", "*VWRITE,bt_id,bt_x,bt_y,bt_z",
        "(F20.0,',',ES24.16,',',ES24.16,',',ES24.16)", "*ENDDO",
        "*VWRITE,bt_cnt", "(F20.0)", "*CFCLOS", "ALLSEL,ALL", "FINISH", "/EXIT,NOSAVE", "",
    ])


def read_nodes(path: Path) -> tuple[Node, ...]:
    def number(value):
        out = float(value.strip().replace("D", "E").replace("d", "e"))
        if not math.isfinite(out):
            raise ValueError("Nicht endlicher MAPDL-Knotenwert.")
        return out

    def integer(value):
        n = number(value)
        if n <= 0 or int(n) != n:
            raise ValueError("Ungültige MAPDL-Knoten-ID/-Anzahl.")
        return int(n)

    with Path(path).open(encoding="ascii", newline="") as stream:
        rows = [r for r in csv.reader(stream) if r and any(x.strip() for x in r)]
    if len(rows) < 3 or len(rows[0]) != 1 or len(rows[-1]) != 1:
        raise ValueError("Unvollständiger FE-Knotenexport.")
    count = integer(rows[0][0])
    if integer(rows[-1][0]) != count or len(rows) != count + 2:
        raise ValueError("FE-Knotenexport: Knotenzahl stimmt nicht überein.")
    result = []
    ids = set()
    for row in rows[1:-1]:
        if len(row) != 4:
            raise ValueError("Ungültige FE-Knoten-Zeile.")
        ident = integer(row[0])
        if ident in ids:
            raise ValueError("Doppelte FE-Knoten-ID.")
        ids.add(ident)
        result.append((ident, number(row[1]), number(row[2]), number(row[3])))
    return tuple(sorted(result))


def load_mesh(model: Path, cache_root: Path, executable: Path, *, runner=None) -> MeshPreview:
    model, executable = Path(model).resolve(), Path(executable).resolve()
    raw = source_bytes(model)
    digest = hashlib.sha256(raw).hexdigest()
    if not executable.is_file():
        raise ValueError("MAPDL nicht verfügbar; APDL-Vorschau bleibt aktiv.")
    stat = executable.stat()
    # Content, source path, MAPDL executable/version and export schema scope
    # the cache. Use one CPU for reproducible preliminary meshing.
    key = hashlib.sha256(repr(("mesh-v1", str(model), digest, str(executable),
                               stat.st_size, stat.st_mtime_ns)).encode()).hexdigest()
    root = Path(cache_root) / key[:32]
    root.mkdir(parents=True, exist_ok=True)
    target = root / "mesh_nodes.csv"
    try:
        nodes = read_nodes(target)
    except (OSError, ValueError):
        nodes = ()
    if nodes:
        if source_sha(model) != digest:
            raise ValueError("Modelldatei wurde während der Prüfung geändert.")
        return MeshPreview(model, digest, nodes, True)

    # Every solver invocation gets a fresh directory, so an incomplete export
    # can never look like the prior successful run. Preserve failed job logs.
    directory = Path(tempfile.mkdtemp(prefix="run_", dir=root))
    try:
        (directory / "model_source.apdl").write_bytes(raw)
        script = directory / "mesh_export.apdl"
        script.write_text(export_input(), encoding="ascii")
        result = (runner or MAPDLRunner()).run(MAPDLRunRequest(
            apdl_file=script, working_directory=directory, job_name="mesh_preview",
            executable=executable, number_of_processors=1, timeout_seconds=120,
            require_result_file=False,
        ))
        log = Path(result.output_file).read_text(encoding="utf-8", errors="replace")
        if re.search(r"\*\*\*\s*ERROR\s*\*\*\*|NUMBER OF ERROR MESSAGES\s*[:=]\s*[1-9]", log, re.I):
            raise ValueError("MAPDL meldet Fehler beim Modellaufbau.")
        nodes = read_nodes(directory / "mesh_nodes.csv")
        if source_sha(model) != digest:
            raise ValueError("Modelldatei wurde während der Prüfung geändert.")
        # Atomic publish from same filesystem. Only complete validated data.
        (directory / "mesh_nodes.csv").replace(target)
    except Exception as error:
        raise ValueError(f"{error}\nProtokoll: {directory}") from error
    else:
        import shutil
        shutil.rmtree(directory, ignore_errors=True)
        return MeshPreview(model, digest, nodes, False)
