"""Read-only interactive MAPDL postprocessing in an isolated work directory."""
from pathlib import Path
import subprocess
import tempfile
import math
import uuid
import threading
import time
import os
from .grafikstudio import paired_db, apdl_path, PlotSettings, VIEWS


def studio_marker_offset(view, *, right=6.0, up=5.0):
    """Place the leader in the initial camera plane, not along its sightline.

    The bridge is in metres; the Studio side-view offset is not directly
    transferable to the oblique view. Keep the arrow tip at the true node.
    """
    vx, vy, vz = view
    length = math.sqrt(vx*vx + vy*vy + vz*vz)
    vx, vy, vz = vx/length, vy/length, vz/length
    # Screen right = (-Z) cross view; screen up = view cross right.
    h = math.hypot(vx, vy)
    if h < 1e-12:
        raise ValueError("Blickrichtung parallel zur Vertikalachse.")
    rx, ry = vy/h, -vx/h
    ux, uy, uz = -vz*ry, vz*rx, vx*ry-vy*rx
    return (right*rx+up*ux, right*ry+up*uy, up*uz)


# Old modal jobs did not explicitly SAVE. Only replay the archived model-building
# prefix when it consists exclusively of the supported, deterministic FE commands.
_MODEL_COMMANDS = frozenset(' /CLE /CLEAR /PREP7 FINISH ET SECTYPE SECOFFSET SECDATA MP K L LSEL LATT ALLSEL LESIZE LMESH DK R TYPE NSEL E '.split())

def archived_modal_model(rst):
    rst = Path(rst)
    source = rst.parent / 'modal_analysis.apdl'
    if rst.stem.lower() not in {"modal_analysis", "file"} or not source.is_file():
        raise FileNotFoundError(f'Passende DB fehlt: {rst.with_suffix(".db")} (kein archiviertes Modalmodell).')
    if source.stat().st_mtime_ns > rst.stat().st_mtime_ns:
        raise ValueError('Archiviertes Modal-APDL ist neuer als die RST. Passende DB erforderlich.')
    text = source.read_text(encoding='utf-8-sig')
    prefix, sep, _ = text.partition('! ===== BridgeTool Modalanalyse =====')
    if not sep or not prefix.strip():
        raise ValueError('Kein eindeutiger Modellabschnitt im archivierten Modal-APDL.')
    for raw in prefix.splitlines():
        line = raw.split('!', 1)[0].strip()
        if not line:
            continue
        command = line.split(',', 1)[0].strip().upper()
        if command not in _MODEL_COMMANDS or any(c in line for c in '$;\'"%*'):
            raise ValueError(f'Archiviertes Modell kann nicht sicher ohne SOLVE wiederhergestellt werden: {command}. Passende DB erforderlich.')
        if command in {'/CLE','/CLEAR'} and line.upper().replace(' ','') not in {'/CLE,NOSTART','/CLEAR,NOSTART'}:
            raise ValueError('Archiviertes Modell enthält nicht unterstütztes /CLEAR.')
    return prefix.rstrip() + '\nFINISH\n'


def result_set_command(*, mode=None, result_set=None, peak_time=None):
    if mode is not None:
        if int(mode)<1: raise ValueError('Ungültige Eigenform.')
        return f'SET,1,{int(mode)}'
    if result_set is not None and int(result_set)>0:
        return f'SET,,,,,,,{int(result_set)}'
    if peak_time is not None and math.isfinite(float(peak_time)):
        return f'SET,NEAR,,,,{float(peak_time):.12g}'
    return 'SET,LAST'


def selected_displacement_peak(summary, selected):
    """Keep the displayed displacement quantity and cached peak SET consistent."""
    key = str(selected or getattr(summary, 'displacement_mode', 'TOTAL')).upper()
    if key not in {'TOTAL', 'X', 'Y', 'Z'}:
        key = 'TOTAL'
    peak = (getattr(summary, 'displacement_peaks', {}) or {}).get(key) or {}
    return ('SUM' if key == 'TOTAL' else key), peak


def peak_node_commands(component):
    """Find the signed absolute maximum in the active result set only.

    NSORT is supported in FULL graphics, not POWER. No SET, no solve and
    no dependence on a cached node ID or a node from a different result set.
    """
    return [
        "/GRAPHICS,FULL", "BTPKN=0", "BTPKMIN=0", "BTPKMAX=0",
        "BTPKNMIN=0", "BTPKNMAX=0",
        f"NSORT,U,{component},0,0",
        "*GET,BTPKMIN,SORT,0,MIN", "*GET,BTPKMAX,SORT,0,MAX",
        "*GET,BTPKNMIN,SORT,0,IMIN", "*GET,BTPKNMAX,SORT,0,IMAX",
        "NUSORT", "BTPKABS=ABS(BTPKMIN)", "BTPKPOS=ABS(BTPKMAX)",
        "BTPKN=BTPKNMAX", "BTPKVAL=BTPKMAX",
        "*IF,BTPKABS,GT,BTPKPOS,THEN", "BTPKN=BTPKNMIN", "BTPKVAL=BTPKMIN", "*ENDIF",
        "ALLSEL,ALL", "/GRAPHICS,POWER",
    ]


def peak_annotation_commands(settings, *, mode=None, component="SUM", marker_value=False):
    """Anchor a Studio-style leader at the actual deformed node."""
    offset = studio_marker_offset(VIEWS["3D"])
    text_scale = max(settings.annotation_scale, 2.2)
    arrow_size = max(settings.arrow_size, 1.8)
    # Freeze the actual AUTO multiplier after the calibration plot, not 300x
    # (nor a nominal 1x) for a normalized mode shape.
    scale = ["BTPKSCL=0", "/DSCALE,1,USER", "*GET,BTPKSCL,GRAPH,1,DSCALE,DMULT"] if mode is not None else [f"BTPKSCL={settings.scale:g}"]
    value = []
    label = "Node %BTPKN%"
    if marker_value:
        if mode is None:
            value = ["BTPKSHOW=BTPKVAL*1000"]
            label += f" | U{component}=%BTPKSHOW% mm"
        else:
            value = ["BTPKSHOW=BTPKVAL"]
            label += " | %BTPKSHOW% (norm.)"
    return scale + [
        "*IF,BTPKN,GT,0,THEN", "*IF,BTPKSCL,GT,0,THEN",
        "*GET,BTPKX,NODE,BTPKN,LOC,X", "*GET,BTPKY,NODE,BTPKN,LOC,Y", "*GET,BTPKZ,NODE,BTPKN,LOC,Z",
        "*GET,BTPKUX,NODE,BTPKN,U,X", "*GET,BTPKUY,NODE,BTPKN,U,Y", "*GET,BTPKUZ,NODE,BTPKN,U,Z",
        "BTPKXD=BTPKX+BTPKSCL*BTPKUX", "BTPKYD=BTPKY+BTPKSCL*BTPKUY", "BTPKZD=BTPKZ+BTPKSCL*BTPKUZ",
        f"BTPKXT=BTPKXD+({offset[0]:.9g})", f"BTPKYT=BTPKYD+({offset[1]:.9g})", f"BTPKZT=BTPKZD+({offset[2]:.9g})",
        "/ANNOT,ON", f"/ANNOT,SCALE,{text_scale:g}",
    ] + value + [
        f"/AN3D,ARROW,{arrow_size:g},BTPKXT,BTPKYT,BTPKZT,BTPKXD,BTPKYD,BTPKZD",
        f"/AN3D,TEXT,BTPKXT,BTPKYT,BTPKZT,{label}",
        "*ENDIF", "*ENDIF",
    ]


def paper_view_commands(*, mode=None, component="SUM", marker=True, marker_value=False):
    """PaperMode graphics options, adapted to the interactive device.

    Do not select another SET, write PNG, or exit MAPDL. Modal amplitudes
    are normalized, so use automatic magnification for modes only.
    """
    if component not in {"SUM", "X", "Y", "Z"}:
        raise ValueError("Ungültige Verschiebungskomponente.")
    # Share the Grafikstudio defaults for section, facet, palette and fit.
    settings = PlotSettings()
    scale = "AUTO" if mode is not None else f"{settings.scale:g}"
    view = ",".join(str(x) for x in VIEWS["3D"])
    plot = f"PLNSOL,U,{component},0"
    return [
        "ALLSEL,ALL", "CSYS,0", "RSYS,0",
        *(peak_node_commands(component) if marker else []),
        "/GRAPHICS,POWER", "/DEVICE,VECTOR,0", "/TYPE,1,ZBUF",
        f"/ESHAPE,{int(settings.section)}", f"/EFACET,{settings.facet}",
        # Restore the element mesh without switching off filled contours.
        "/EDGE,1,1", "/GLINE,1,0",
        f"/VIEW,1,{view}", f"/VUP,1,{settings.vertical}", f"/ANGLE,1,{settings.angle:g}", "/AUTO,1",
        f"/DSCALE,1,{scale}",
        "/PNUM,DEFA", "/PNUM,NODE,0", "/PNUM,ELEM,0", "/PNUM,SVAL,0",
        "/PNUM,TABNAM,0", "/PNUM,KP,0", "/PNUM,LINE,0", "/PNUM,AREA,0",
        "/PNUM,VOLU,0", "/PNUM,MAT,0", "/PNUM,TYPE,0", "/PNUM,REAL,0",
        "/PNUM,ESYS,0",
        "/PBC,DEFA", "/PBC,ALL,,0", "/PSYMB,DEFA", "/PSYMB,ECON,0", "/PSYMB,LDIV,-1",
        "/PSF,DEFA", "/PBF,DEFA", "/ANNOT,DELE",
        "/CMAP", "/COLOR,DEFA", "/RGB,INDEX,100,100,100,0", "/RGB,INDEX,0,0,0,15",
        "/COLOR,OUTL,WHIT",  # Index 15 is black on the white background.
        "/TITLE,", "/PLOPTS,INFO,3", "/PLOPTS,LEG1,1", "/PLOPTS,LEG2,0", "/PLOPTS,LEG3,1",
        "/PLOPTS,FILE,0", "/PLOPTS,SPNO,0", "/PLOPTS,TITLE,0", "/PLOPTS,FRAME,0",
        "/PLOPTS,DATE,0", "/PLOPTS,LOGO,1", f"/PLOPTS,MINM,{int(settings.minmax)}", "/TRIAD,ORIG", "/VCONE,1,0",
        f"/DEVICE,TEXT,1,{settings.legend_text_percent}", "/GFORMAT,G,12,6", f"/CONTOUR,1,{settings.contours},AUTO",
        # MASS21 icons (M0) are element glyphs, not ordinary plot symbols.
        # Filter by element library number, not the user-assigned TYPE ID.
        # All nodes remain selected; extrema were obtained before this filter.
        # Keep the display selection for subsequent interactive replots.
        "ESEL,U,ENAME,,21", "*GET,BTVISNE,ELEM,0,COUNT",
        "*IF,BTVISNE,LE,0,THEN", "ESEL,ALL", "*ENDIF",
        # Fit on the current deformed result, then use the same modest zoom as Grafikstudio.
        plot, "/USER,1", f"/DIST,1,{settings.zoom:g},1",
        "/PLOPTS,TITLE,0",
        *(peak_annotation_commands(settings, mode=mode, component=component, marker_value=marker_value) if marker else []),
        plot,
    ]


def prepare_view(rst, *, mode=None, result_set=None, peak_time=None, component="SUM", workbase=None):
    rst=Path(rst).resolve()
    if not rst.is_file(): raise FileNotFoundError(f'RST fehlt: {rst}')
    db=paired_db(rst)
    model=None
    if db is None:
        if mode is None: raise FileNotFoundError(f'Passende MAPDL-DB fehlt: {rst.with_suffix(".db")}')
        model=archived_modal_model(rst)
    root=Path(tempfile.mkdtemp(prefix='bt_mapdl_view_',dir=workbase))
    script=root/'view.inp'
    commands=['/UIS,REPLOT,0','FINISH']
    if db:
        commands += [f"RESUME,'{apdl_path(db.with_suffix(''))}',db,,0,1"]
    else:
        (root/'model_only.inp').write_text(model,encoding='utf-8')
        commands += ['! Archived FE model only; no solution commands.', '/INPUT,model_only,inp']
    commands += ['*ABBR,BT_PLOT,/INPUT,paper_view,inp', '/POST1',f"FILE,'{apdl_path(rst.with_suffix(''))}',rst",result_set_command(mode=mode,result_set=result_set,peak_time=peak_time)]
    # Keep the original result component and SET; change only the graphics.
    redraw = paper_view_commands(mode=mode, component=component)
    redraw.insert(0, "/UIS,REPLOT,0")
    (root/'paper_view.inp').write_text('\n'.join(redraw)+'\n',encoding='ascii')
    # Optional manual redraws; do not add toolbar buttons (the verified
    # five-button BT_PLOT dispatch depends on the existing toolbar layout).
    for name, options in [('paper_view_value', {'marker_value': True}), ('paper_view_plain', {'marker': False})]:
        variant = paper_view_commands(mode=mode, component=component, **options)
        (root/f'{name}.inp').write_text('/UIS,REPLOT,0\n'+'\n'.join(variant)+'\n', encoding='ascii')
    # Inline for startup; standalone redraw is available if GUI initialization
    # replaces the first plot with NPLOT or EPLOT.
    script.write_text('\n'.join(commands+redraw+['*CFOPEN,bt_loaded,flag','*CFCLOS'])+'\n',encoding='utf-8')
    # Separate marker confirms the command submitted AFTER the GUI exists ran.
    (root/'gui_redraw.inp').write_text('/INPUT,paper_view,inp\n*CFOPEN,bt_redrawn,flag\n*CFCLOS\n',encoding='ascii')
    # Do not load or plot before GUI initialization. The toolbar remains a
    # one-click fallback even if the foreground Tk dispatch cannot run.
    (root/'start.ans').write_text(
        '*ABBR,BT_PLOT,/INPUT,view,inp\n', encoding='ascii')
    return script


def observe_native_redraw(root, *, timeout=120, clock=time.monotonic, sleep=time.sleep):
    """Observe script markers only; never inject commands or claim plot success."""
    root = Path(root)
    status_file = root / 'bt_view_status.txt'
    def report(message):
        try:
            status_file.write_text(message + '\n', encoding='utf-8')
        except OSError:
            pass
        return message
    report('Tcl/Tk-Neuzeichnung in start.ans geplant; warte auf Skriptmarker.')
    deadline = clock() + timeout
    while clock() < deadline:
        if (root/'bt_loaded.flag').is_file() and (root/'bt_redrawn.flag').is_file():
            return report('Lade- und Neuzeichnungsskript beendet; Darstellung in MAPDL pruefen.')
        sleep(0.25)
    if not (root/'bt_loaded.flag').is_file():
        return report('Ladeskript nicht bestaetigt; MAPDL-Meldungen und Jobname.err pruefen.')
    return report('Tcl/Tk-Neuzeichnung nicht bestaetigt; BT_PLOT oder /INPUT,paper_view,inp manuell ausfuehren.')


def launch_view(executable, script):
    exe=Path(executable).resolve();script=Path(script).resolve()
    if not exe.is_file(): raise FileNotFoundError(f'MAPDL nicht gefunden: {exe}')
    job = 'btview_' + uuid.uuid4().hex[:10]
    process = subprocess.Popen([str(exe),'-g','-s','read','-np','1','-j',job,'-dir',str(script.parent)],cwd=script.parent)
    if os.name == 'nt':
        from .mapdl_tk_dispatch import dispatch_view
        threading.Thread(target=dispatch_view, args=(process,job,script.parent),
                         daemon=True, name='BridgeTool MAPDL GUI-first').start()
    return process
