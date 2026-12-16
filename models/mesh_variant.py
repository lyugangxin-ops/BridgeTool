"""Conservative mesh variants for the supplied, audited line model.

Never modify the source or reuse its result root. The original APDL input has
node-number-based MASS21 attachments; a mesh-size edit alone is unsafe.
"""
from __future__ import annotations

from collections import Counter
from . import mesh_variant_generic as generic
from dataclasses import dataclass
import csv
import hashlib
import json
from pathlib import Path
import tempfile
import math
import re

# Normalized text digest, intentionally restricted to the supplied model.
SOURCE_SHA = 'f30b32aa357b8219c209c9ebf747284bd2b42f1e81c3425d1eeeb186b71e0056'
MANIFEST = 'netzvariante.json'
VARIANT = 'netzvariante.apdl'


def digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def source_text(path: Path) -> str:
    text = Path(path).read_text(encoding='utf-8-sig')
    if digest(text) != SOURCE_SHA:
        generic.plan(text)
    return text


def preview_counts(text: str) -> tuple[int, int | None]:
    if digest(text) == SOURCE_SHA:
        return 1401, 2421
    p = generic.plan(text)
    return p.beams * p.base_divisions, None


def refined_text(text: str, divisions: int) -> str:
    if digest(text) != SOURCE_SHA:
        return generic.refined_text(text, divisions)
    if type(divisions) is not int or not 2 <= divisions <= 64:
        raise ValueError('Bitte 2 bis 64 Elemente je geometrischer Linie wählen.')
    lines = text.splitlines()
    mesh = next(i for i, line in enumerate(lines) if line == 'LMESH,ALL,,')
    if lines[mesh-1] != 'LESIZE,ALL, , ,1,,,,,':
        raise ValueError('Unbekannter LESIZE-Befehl.')
    lines[mesh-1] = f'LESIZE,ALL,,, {divisions},1,1,,,0'
    # The source already supplies XYZ selectors for each MASS21. Bind to
    # the uniquely selected new node, not to an old numeric ID. Do not edit
    # any real constants/materials/sections or keypoint constraints.
    tail = lines[mesh+1:]
    result = lines[:mesh+1] + ['! BridgeTool: MASS21 an geometrischen Positionen anbinden', 'CSYS,0', 'SELTOL,0.0000001']
    n = 0
    for i, line in enumerate(tail):
        if re.fullmatch(r'E,\d+(?:\.0)?,*', line):
            previous = tail[i-3:i]
            if len(previous) != 3 or not all(p.startswith(prefix) for p,prefix in zip(previous, ('NSEL,S,LOC,X,','NSEL,R,LOC,Y,','NSEL,R,LOC,Z,'))):
                raise ValueError('MASS21-Position nicht eindeutig beschrieben.')
            result += ['*GET,bt_mc,NODE,0,COUNT', '*IF,bt_mc,EQ,1,THEN', 'bt_mn=NDNEXT(0)', 'E,bt_mn', '*ENDIF']
            n += 1
        else:
            result.append(line)
    if n != 32:
        raise ValueError('Unerwartete Anzahl MASS21-Definitionen.')
    result += ['SELTOL,', 'ALLSEL,ALL', '']
    return '\n'.join(result)


@dataclass(frozen=True)
class MeshAudit:
    beams: int
    nodes: int
    masses: tuple[tuple[int,int,float,float,float], ...]


def audit_input(model: Path) -> str:
    model = model.resolve()
    path = model.with_suffix('').as_posix()
    if "'" in path or ',' in path:
        raise ValueError('Der Modellpfad darf keine Apostrophe oder Kommas enthalten.')
    return '\n'.join([
        f"/INPUT,'{path}',{model.suffix.lstrip('.')}", 'ALLSEL,ALL','FINISH','/PREP7','CSYS,0',
        '*GET,bt_nn,NODE,0,COUNT','ESEL,S,TYPE,,1','*GET,bt_nb,ELEM,0,COUNT',
        'ESEL,S,TYPE,,2','*GET,bt_nm,ELEM,0,COUNT',
        '*CFOPEN,mesh_audit,csv', '*VWRITE,bt_nb,bt_nn,bt_nm', "(F12.0,',',F12.0,',',F12.0)",
        'bt_e=0','*DO,bt_i,1,bt_nm','bt_e=ELNEXT(bt_e)',
        '*GET,bt_n,ELEM,bt_e,NODE,1','*GET,bt_r,ELEM,bt_e,ATTR,REAL','*GET,bt_m,ELEM,bt_e,ATTR,MAT',
        '*GET,bt_x,NODE,bt_n,LOC,X','*GET,bt_y,NODE,bt_n,LOC,Y','*GET,bt_z,NODE,bt_n,LOC,Z',
        '*VWRITE,bt_r,bt_m,bt_x,bt_y,bt_z',"(F12.0,',',F12.0,',',E24.16,',',E24.16,',',E24.16)",
        '*ENDDO','*CFCLOS','ALLSEL,ALL','FINISH','/EXIT,NOSAVE',''])


def read_audit(path: Path) -> MeshAudit:
    with path.open(encoding='ascii') as f:
        rows = [r for r in csv.reader(f) if r and any(x.strip() for x in r)]
    def num(value):
        n = float(value.strip().replace('D','E'))
        if not math.isfinite(n): raise ValueError('Ungültiger Auditwert.')
        return n
    def integer(value):
        n = num(value)
        if n != int(n): raise ValueError('Ungültige Ganzzahl im Audit.')
        return int(n)
    beams,nodes,nm = map(integer,rows[0])
    masses = tuple((integer(r[0]),integer(r[1]),*(round(num(v),7) for v in r[2:])) for r in rows[1:])
    if beams <= 0 or nodes <= 0 or nm != 32 or len(masses) != nm or any(len(m)!=5 for m in masses):
        raise ValueError('MAPDL-Audit unvollständig (erwartet: 32 MASS21).')
    return MeshAudit(beams,nodes,masses)


def compare_audits(base: MeshAudit, new: MeshAudit, divisions: int, *, current_divisions=1) -> None:
    if base.beams != 1401 * current_divisions or new.beams != 1401 * divisions or new.nodes <= base.nodes:
        raise ValueError('Die tatsächliche Netzteilung stimmt nicht mit dem Soll überein.')
    if len(base.masses)!=32 or len(new.masses)!=32 or Counter(base.masses)!=Counter(new.masses):
        raise ValueError('MASS21-Positionen oder Attribute unterscheiden sich vom Original. Netzvariante wird nicht freigegeben.')


def run_audit(model: Path, folder: Path) -> MeshAudit:
    from .mapdl_runner import MAPDLRunner, MAPDLRunRequest
    folder.mkdir()
    script = folder/'audit.apdl'
    script.write_text(audit_input(model),encoding='utf-8')
    result = MAPDLRunner().run(MAPDLRunRequest(apdl_file=script,working_directory=folder,
        job_name='mesh_audit',require_result_file=False,timeout_seconds=180))
    # The runner can accept certain nonzero return codes. Reject MAPDL errors
    # here even if a partial CSV was produced.
    out = Path(result.output_file).read_text(encoding='utf-8',errors='replace')
    if re.search(r'\*\*\*\s*(?:ERROR|FATAL)\s*\*\*\*',out,re.I):
        raise ValueError(f'MAPDL meldet Fehler: {result.output_file}')
    return read_audit(folder/'mesh_audit.csv')


@dataclass(frozen=True)
class MeshSource:
    seed: str
    current: str
    divisions: int
    beams: int
    nodes: int | None
    generated: bool = False


def describe_mesh_source(path: Path) -> MeshSource:
    path = path.resolve()
    if path.name == VARIANT:
        validate_variant_context(path, path.parent)
        data = json.loads((path.parent / MANIFEST).read_text(encoding="utf-8"))
        seed = source_text(path.parent / "original_snapshot.apdl")
        current = path.read_text(encoding="utf-8-sig")
        divisions = data["divisions"]
        if (type(divisions) is not int or digest(seed) != data["source_sha256"]
                or refined_text(seed, divisions) != current):
            raise ValueError("Netzvariante oder ursprünglicher Modellsnapshot wurde verändert.")
        line_count = 1401 if digest(seed) == SOURCE_SHA else generic.plan(seed).beams
        if data["beams"] != line_count * divisions or not isinstance(data["nodes"], int) or data["nodes"] <= 0:
            raise ValueError("Netzmanifest enthält ungültige Element- oder Knotenzahlen.")
        return MeshSource(seed, current, divisions, data["beams"], data["nodes"], True)
    seed = source_text(path)
    beams, nodes = preview_counts(seed)
    divisions = 1 if digest(seed) == SOURCE_SHA else generic.plan(seed).base_divisions
    return MeshSource(seed, seed, divisions, beams, nodes)


def create_verified_variant(source: Path, divisions: int, parent: Path) -> tuple[Path,MeshAudit,MeshAudit]:
    source=source.resolve()
    context=describe_mesh_source(source)
    if type(divisions) is not int or not context.divisions < divisions <= 64:
        raise ValueError("Bitte eine größere Zielteilung (max. 64) wählen.")
    text=context.seed
    plan = None if digest(text) == SOURCE_SHA else generic.plan(text)
    candidate=refined_text(text,divisions)
    parent=parent.resolve()
    if any(p.name.casefold()=='output_analysis' for p in (parent,*parent.parents)):
        raise ValueError('Bitte einen Ordner außerhalb von output_analysis verwenden.')
    folder=Path(tempfile.mkdtemp(prefix=f'Netz_{divisions}_',dir=parent))
    pending=folder/'netz_pruefung.apdl'
    pending.write_text(candidate,encoding='utf-8')
    # Keep a snapshot so the audit and candidate use exactly the same source.
    original=folder/'original_snapshot.apdl'
    original.write_text(text,encoding='utf-8')
    current=folder/'current_snapshot.apdl'
    current.write_text(context.current, encoding='utf-8')
    try:
        if plan is None:
            base=run_audit(current,folder/'audit_original')
            new=run_audit(pending,folder/'audit_variante')
            compare_audits(base,new,divisions,current_divisions=context.divisions)
        else:
            base=generic.run_audit(context.current,folder/'audit_original',plan,candidate=context.generated)
            new=generic.run_audit(candidate,folder/'audit_variante',plan,candidate=True)
            generic.compare(base,new,plan,divisions,current_divisions=context.divisions)
        target=folder/VARIANT
        pending.rename(target)
        meta={'original':str(source),'source_sha256':digest(text),'model_sha256':hashlib.sha256(target.read_bytes()).hexdigest(),
              'divisions':divisions,'previous_divisions':context.divisions,'original_beams':base.beams,'beams':new.beams,'original_nodes':base.nodes,'nodes':new.nodes,
              'mass_count':len(new.masses),'mass_positions_attributes_equal':True,
              'support_positions_equal':bool(plan is not None),
              'support_constraint_count':len(plan.support_lines) if plan is not None else None}
        (folder/MANIFEST).write_text(json.dumps(meta,indent=2),encoding='utf-8')
        return target,base,new
    except Exception as exc:
        # Do not publish a loadable candidate when verification fails.
        pending.unlink(missing_ok=True)
        (folder/VARIANT).unlink(missing_ok=True)
        raise RuntimeError(f'{exc}\nPrüfprotokolle: {folder}') from exc


def validate_variant_context(model: Path, output: Path) -> None:
    model=model.resolve(); output=output.resolve()
    manifest=model.parent/MANIFEST
    if model.name=='netz_pruefung.apdl':
        raise ValueError('Ungeprüfte Netzvariante ist nicht zur Berechnung freigegeben.')
    if model.name==VARIANT or manifest.is_file():
        data=json.loads(manifest.read_text(encoding='utf-8'))
        if model.name!=VARIANT or data.get('model_sha256')!=hashlib.sha256(model.read_bytes()).hexdigest() or not data.get('mass_positions_attributes_equal'):
            raise ValueError('Netzvariante wurde verändert oder nicht freigegeben.')
        if output!=model.parent:
            raise ValueError('Für eine Netzvariante muss der eigene Variantenordner als Ausgabeordner gewählt werden.')
    elif (output/MANIFEST).is_file():
        raise ValueError('Dieser Ausgabeordner gehört zu einer anderen Netzvariante.')
