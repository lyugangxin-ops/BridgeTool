"""Read-only MAPDL Grafikstudio: real RST data, native batch plots, no SOLVE.
The GUI exports precisely the cached PNG(s) that the user previews.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, replace
from pathlib import Path
import math
import json
import re
import os
import shutil
import subprocess
import time
import tempfile
import zipfile
from collections import OrderedDict
from threading import RLock
import numpy as np

QUANTITIES = {"Uz": ("U", "Z", "m", "displacement", 2),
              "Ux": ("U", "X", "m", "displacement", 0),
              "Uy": ("U", "Y", "m", "displacement", 1),
              "Usum": ("U", "SUM", "m", "displacement", None),
              "Az": ("ACC", "Z", "m/s^2", "acceleration", 2),
              "Ax": ("ACC", "X", "m/s^2", "acceleration", 0),
              "Ay": ("ACC", "Y", "m/s^2", "acceleration", 1),
              "Asum": ("ACC", "SUM", "m/s^2", "acceleration", None),
              "Eigenform": ("U", "SUM", "normiert", "displacement", None)}
VIEWS = {"Seitenansicht": (0,1,0), "Gegenseite": (0,-1,0),
         "3D": (1,-1,-1.5), "Stirnansicht": (1,0,0), "Draufsicht": (0,0,-1)}
# Only drawing settings, never command separators, parameters or file operations.
ADVANCED = {"/ANGLE", "/VIEW", "/VUP", "/FOCUS", "/DIST", "/VCONE", "/TRIAD", "/EDGE",
            "/GLINE", "/GFORMAT", "/PLOPTS", "/UDOC", "/RGB", "/CVAL", "/CONTOUR",
            "/RATIO", "/WINDOW", "/TYPE", "/FACET", "/EFACET", "/ESHAPE", "/PNUM",
            "/NUMBER", "/ANNOT", "/TSPEC", "/LSPEC", "/PSPEC", "/SHRINK", "/DSCALE"}

@dataclass(frozen=True)
class PlotSettings:
    quantity: str = "Uz"
    selection: str = "peak" # peak, set, time
    result_set: int = 1
    at_time: float = 0.0
    peak_kind: str = "abs"
    force_rescan: bool = False  # bypass summary and extrema cache for verification
    view: str = "Seitenansicht"
    custom_view: tuple = (1,-1,-1.5)
    vertical: str = "-Z"
    angle: float = 0.0
    zoom: float = 0.88
    focus: str = "" # optional x,y,z
    perspective: float = 0.0
    scale: float = 300.0 # 0 = undeformed, -1 = auto
    graphics: str = "POWER"
    section: bool = True
    facet: int = 2
    edge: int = 1
    outline: int = 0
    background: str = "white"
    palette: str = "color"
    color: str = "auto" # auto, global, symmetric, fixed
    cmin: float = -22.0 # mm for displacements; native for others
    cmax: float = 22.0
    contours: int = 9
    legend: bool = True
    header: bool = False
    title: bool = True
    frame: bool = False
    triad: bool = True
    minmax: bool = False
    node_numbers: bool = False
    element_numbers: bool = False
    marker: bool = True
    marker_value: bool = True
    arrow_size: float = 1.0
    offset: tuple = (3,-2,-3)
    annotation_scale: float = 1.35
    pixels: int = 2400
    crop: bool = True
    compact: bool = True
    legend_text_percent: int = 125
    caption_percent: int = 100
    show_symbols: bool = False
    plot_number: bool = False
    advanced: str = ""
    animation: bool = False
    start_time: float = 0.0
    end_time: float = 0.0 # 0 = last
    fps: int = 25
    speed: float = 1.0
    max_frames: int = 300
    modal: bool = False
    mode: int = 5

    def validate(self):
        if self.quantity not in QUANTITIES: raise ValueError("Unbekannte Ergebnisgröße.")
        if self.quantity=="Eigenform" and not self.modal: raise ValueError("Eigenform benötigt eine Modal-RST.")
        if self.modal and self.quantity.startswith("A"): raise ValueError("Eigenformen: keine transienten Beschleunigungen.")
        if self.selection not in {"peak","set","time"} or self.peak_kind not in {"abs","min","max"}: raise ValueError("Ungültige Ergebnisauswahl.")
        if self.color not in {"auto","global","symmetric","fixed"}: raise ValueError("Ungültige Farbskala.")
        if self.vertical not in {"X","Y","Z","-X","-Y","-Z"} or self.graphics not in {"POWER","FULL"}: raise ValueError("Ungültige Ansicht.")
        vec = self.custom_view if self.view == "Benutzerdefiniert" else VIEWS.get(self.view)
        if vec is None or len(vec)!=3 or not all(math.isfinite(float(x)) for x in vec) or np.linalg.norm(vec)==0: raise ValueError("Blickrichtung darf nicht Null sein.")
        up = np.zeros(3); up["XYZ".index(self.vertical[-1])] = 1
        if np.linalg.norm(np.cross(vec,up))<1e-10: raise ValueError("Blickrichtung und Vertikalachse sind parallel.")
        if not (0<=self.perspective<=85): raise ValueError("Perspektivwinkel: 0 bis 85 Grad.")
        if not (256<=self.pixels<=2400 and 2<=self.contours<=128 and self.zoom>0 and self.scale>=-1 and self.fps>0 and self.speed>0 and 2<=self.max_frames<=1000): raise ValueError("Grafikparameter außerhalb des zulässigen Bereichs.")
        if self.color=="fixed" and not self.cmin<self.cmax: raise ValueError("Minimum muss kleiner als Maximum sein.")
        if self.animation and self.scale==-1 and not self.modal: raise ValueError("Zeitverlauf: einen festen Verformungsfaktor verwenden.")
        if self.modal and self.animation and self.peak_kind!="abs": raise ValueError("Modale Animation: Max. Absolutbetrag wählen.")
        if self.scale < 0 and self.scale != -1: raise ValueError("Verformungsfaktor: -1, 0 oder positiver Wert.")
        if self.scale==-1 and self.marker and not (self.modal and self.animation): raise ValueError("Automatische Skalierung: Extremmarkierung deaktivieren oder festen Faktor wählen.")
        if not (50 <= self.legend_text_percent <= 200 and 50 <= self.caption_percent <= 200): raise ValueError("Schriftgröße: 50–200 %.")
        if self.focus: parse_vec(self.focus)
        if self.animation and not self.modal and self.end_time and self.end_time<=self.start_time: raise ValueError("Endzeit muss größer als Startzeit sein.")
        safe_commands(self.advanced)
        if self.advanced and self.marker and any(line.upper().startswith("/DSCALE") for line in safe_commands(self.advanced)):
            raise ValueError("/DSCALE im Expertenmodus verändert die Pfeilposition. Faktor über Verformung einstellen.")
        return self


def parse_vec(text):
    v=tuple(float(s.strip()) for s in text.split(","))
    if len(v)!=3 or not all(math.isfinite(x) for x in v): raise ValueError("Bitte drei Koordinaten x,y,z eingeben.")
    return v


def safe_commands(text):
    lines=[]
    for raw in text.splitlines():
        line=raw.strip()
        if not line or line.startswith("!"): continue
        if any(c in line[1:] for c in "$!%*;'\"\\/"):
            raise ValueError(f"Nicht zulässige Zeichen im Grafikbefehl: {line}")
        cmd=line.split(",",1)[0].strip().upper()
        if cmd not in ADVANCED: raise ValueError(f"Nur Grafikbefehle erlaubt: {cmd}")
        if cmd=="/ANNOT" and (line.split(",")+[""])[1].strip().upper() not in {"SCALE","TMOD","DEFA"}: raise ValueError("/ANNOT: nur SCALE, TMOD, DEFA erlaubt.")
        lines.append(line)
    return lines


def paired_db(rst: Path):
    rst=Path(rst)
    # Prefer exact companion; case-insensitive on all platforms. Do not silently
    # use a DB from another load case or select an unrelated file.db.
    if not rst.is_file(): return None
    direct=rst.with_suffix(".db")
    if direct.is_file(): return direct
    same=[p for p in rst.parent.iterdir() if p.is_file() and p.suffix.lower()==".db" and p.stem.lower()==rst.stem.lower()]
    if len(same)==1: return same[0]
    # Some exports place the companion in a local subdirectory.
    nearby=[]
    for sub in rst.parent.iterdir():
        if sub.is_dir() and sub.name.lower() in {"db","database","model","modell","mapdl"}:
            nearby.extend(p for p in sub.iterdir() if p.is_file() and p.suffix.lower()==".db" and p.stem.lower()==rst.stem.lower())
    return nearby[0] if len(nearby)==1 else None


def cancel_check(cancel):
    if cancel(): raise InterruptedError("Grafikvorschau abgebrochen.")


def frame_indices(times, start, end, fps, speed, cap):
    t=np.asarray(times,dtype=float)
    if len(t)<2 or np.any(np.diff(t)<0): raise ValueError("Zeitwerte nicht monoton oder weniger als zwei Ergebnissätze.")
    a=max(float(t[0]),start); b=min(float(t[-1]),end if end else float(t[-1]))
    if b<=a: raise ValueError("Kein gültiger Animationszeitbereich.")
    candidates=np.flatnonzero((t>=a-1e-12)&(t<=b+1e-12))
    if len(candidates)<2: raise ValueError("Zeitbereich enthält weniger als zwei Sätze.")
    n=min(cap,max(2,round((b-a)*fps/speed)+1))
    desired=np.linspace(a,b,n)
    pos=np.searchsorted(t[candidates],desired)
    pos=np.clip(pos,1,len(candidates)-1)
    pos=np.where(abs(t[candidates[pos]]-desired)<abs(t[candidates[pos-1]]-desired),pos,pos-1)
    return list(dict.fromkeys(int(candidates[i])+1 for i in pos)), list(map(int,candidates+1))


@dataclass
class Frame:
    set_id: int
    time: float
    node: int
    value: float
    low: float
    high: float
    phase: float = 1.0


def summarize(ids, values, peak_kind, sid, t):
    ids=np.asarray(ids,dtype=int); v=np.asarray(values,dtype=float).reshape(-1)
    if not len(v) or len(ids)!=len(v) or not np.isfinite(v).all() or len(np.unique(ids))!=len(ids):
        raise ValueError(f"Ungültiges RST-Ergebnisfeld in Satz {sid}.")
    i={"abs":lambda:np.argmax(np.abs(v)),"min":lambda:np.argmin(v),"max":lambda:np.argmax(v)}[peak_kind]()
    return Frame(int(sid),float(t),int(ids[i]),float(v[i]),float(v.min()),float(v.max()))


# Only compact per-set extrema, never full nodal arrays or solver results.
# Separate from the normal BridgeTool result cache; invalidated on RST changes.
_CACHE_VERSION = 1
_MEMORY_CACHE = OrderedDict()
_CACHE_LOCK = RLock()


def _rst_identity(rst):
    try:
        p=Path(rst).resolve(); st=p.stat()
        return {"path":str(p),"size":st.st_size,"mtime_ns":st.st_mtime_ns,
                "ctime_ns":st.st_ctime_ns,"inode":st.st_ino,"device":st.st_dev}
    except OSError:
        return None


def _cache_path(rst, q):
    p=Path(rst)
    return p.with_name(p.stem+".grafikstudio_"+q+".json")


def _read_extrema_cache(rst,q,identity,times):
    if identity is None:return {}
    key=(identity["path"],q)
    with _CACHE_LOCK:
        try:
            payload=_MEMORY_CACHE.get(key)
            if payload is None or payload.get("identity")!=identity:
                payload=json.loads(_cache_path(rst,q).read_text(encoding="utf-8"))
            if (payload.get("version")!=_CACHE_VERSION or payload.get("identity")!=identity
                or payload.get("quantity")!=q or payload.get("sets")!=len(times)):
                return {}
            rows={}
            for row in payload["rows"]:
                sid,t,lo,hi,imin,imax,ia,va=row
                if (not isinstance(sid,int) or not 1<=sid<=len(times) or sid in rows
                    or not all(math.isfinite(x) for x in (t,lo,hi,va))
                    or t!=float(times[sid-1]) or lo>hi or not lo<=va<=hi
                    or abs(va)!=max(abs(lo),abs(hi))
                    or any(not isinstance(n,int) or n<=0 for n in (imin,imax,ia))):
                    return {}
                rows[sid]=tuple(row)
            return rows
        except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
            return {}


def _write_extrema_cache(rst,q,identity,times,rows):
    if identity is None or _rst_identity(rst)!=identity:return
    key=(identity["path"],q)
    with _CACHE_LOCK:
        # Merge earlier partial reads, including those from another preview.
        merged=_read_extrema_cache(rst,q,identity,times);merged.update(rows)
        payload={"version":_CACHE_VERSION,"identity":identity,"quantity":q,
                 "sets":len(times),"rows":list(merged.values())}
        _MEMORY_CACHE[key]=payload;_MEMORY_CACHE.move_to_end(key)
        while len(_MEMORY_CACHE)>12:_MEMORY_CACHE.popitem(last=False)
        tmp=None
        try:
            path=_cache_path(rst,q)
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,
                                             prefix=".grafikstudio_",suffix=".tmp",delete=False) as fp:
                tmp=Path(fp.name);json.dump(payload,fp,separators=(",",":"),allow_nan=False)
            if _rst_identity(rst)==identity:tmp.replace(path)
        except OSError:
            # Read-only result directory: the session cache still works.
            pass
        finally:
            if tmp is not None:
                try:tmp.unlink(missing_ok=True)
                except OSError:pass


def _row_from_field(ids,values,sid,t):
    ids=np.asarray(ids,dtype=int).reshape(-1);v=np.asarray(values,dtype=float).reshape(-1)
    if not len(v) or len(ids)!=len(v) or not np.isfinite(v).all() or len(np.unique(ids))!=len(ids):
        raise ValueError(f"Ungültiges RST-Ergebnisfeld in Satz {sid}.")
    i=int(np.argmin(v));j=int(np.argmax(v));k=int(np.argmax(np.abs(v)))
    return (int(sid),float(t),float(v[i]),float(v[j]),int(ids[i]),int(ids[j]),int(ids[k]),float(v[k]))


def _row_frame(row,kind):
    sid,t,lo,hi,imin,imax,ia,va=row
    node,value={"min":(imin,lo),"max":(imax,hi),"abs":(ia,va)}[kind]
    return Frame(sid,t,node,value,lo,hi)


def _summary_peak(rst,q,identity,times):
    """Use only the global displacement peak, never the control node or derivative.
    Legacy summaries require the original path and freshness, signed cache files
    require exact size/mtime. The candidate must still match the actual RST field.
    No legacy acceleration reuse: its component is not recorded unambiguously.
    """
    if identity is None or q not in {"Uz","Ux","Uy","Usum"}:return None
    p=Path(rst).resolve(); mode={"Uz":"Z","Ux":"X","Uy":"Y","Usum":"TOTAL"}[q]
    for path in (p.with_name(p.stem+".bridgetool_cache.json"),p.with_name(p.stem+"_results.json")):
        try:
            payload=json.loads(path.read_text(encoding="utf-8-sig")); data=payload.get("summary",payload)
            meta=payload.get("metadata",{}); sig=meta.get("rst")
            if sig is not None:
                if sig!={k:identity[k] for k in ("size","mtime_ns")}:continue
            else:
                if path.stat().st_mtime_ns<identity["mtime_ns"] or Path(data["rst_file"]).resolve()!=p:continue
            if int(data["number_of_result_sets"])!=len(times):continue
            if Path(str(data["rst_file"]).replace("\\","/")).name!=p.name:continue
            peak=data["displacement_peaks"][mode]
            if peak.get("mode")!=mode:continue
            sid=int(peak["result_set"]);node=int(peak["node_id"]);value=float(peak["maximum_m"]);t=float(peak["time_s"])
            if not (1<=sid<=len(times) and node>0 and math.isfinite(value) and value>=0
                    and math.isclose(t,float(times[sid-1]),rel_tol=1e-10,abs_tol=1e-10)):continue
            history=data.get("displacement_history_mm",{}).get(mode,[])
            if history:
                arr=np.asarray(history,dtype=float)
                if (arr.shape!=(len(times),) or not np.isfinite(arr).all() or np.any(arr<0)
                    or not math.isclose(float(arr.max())*.001,value,rel_tol=1e-10,abs_tol=1e-12)
                    or not math.isclose(float(arr[sid-1])*.001,value,rel_tol=1e-10,abs_tol=1e-12)):continue
            return sid,node,value
        except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
            continue
    return None


def read_plan(rst, s:PlotSettings, progress, cancel):
    from dataclasses import replace
    from ansys.dpf import core as dpf
    cancel_check(cancel); identity=_rst_identity(rst)
    model=dpf.Model(str(rst))
    support=model.metadata.time_freq_support
    try:analysis=str(model.metadata.result_info.analysis_type).lower()
    except Exception:analysis=""
    if "modal" in analysis and not s.modal: raise ValueError("Modal-RST: Modalanalyse aktivieren.")
    if any(x in analysis for x in ("static","transient")) and s.modal: raise ValueError("Diese RST ist keine Modalanalyse.")
    times=np.asarray(support.time_frequencies.data,dtype=float).reshape(-1)
    if not len(times) or not np.isfinite(times).all(): raise ValueError("RST enthält keine gültigen Zeit-/Frequenzwerte.")
    q=s.quantity;_,_,_,name,comp=QUANTITIES[q]
    if s.modal:
        if not 1<=s.mode<=len(times): raise ValueError(f"Eigenform {s.mode} nicht in RST (1–{len(times)}).")
        wanted=[s.mode];scan=wanted
    elif s.animation:
        wanted,interval=frame_indices(times,s.start_time,s.end_time,s.fps,s.speed,s.max_frames)
        scan=interval if s.color in ("global","symmetric") else wanted
    elif s.selection=="set":
        if not 1<=s.result_set<=len(times): raise ValueError(f"Ergebnissatz außerhalb 1–{len(times)}.")
        wanted=[s.result_set];scan=wanted
    elif s.selection=="time":
        if not times.min()<=s.at_time<=times.max(): raise ValueError("Zeit liegt außerhalb der RST.")
        wanted=[int(np.argmin(abs(times-s.at_time)))+1];scan=wanted
    else:
        wanted=None;scan=list(range(1,len(times)+1))
    # Modal autoscale also needs the raw vector field and geometry.
    cacheable=not s.modal
    rows=_read_extrema_cache(rst,q,identity,times) if cacheable and not s.force_rescan else {}
    initial_count=len(rows)
    # Scalar component transfer is optional. Fall back to the original vector
    # reader if this DPF server does not support a scalar global-coordinate field.
    scalar=comp is not None and not s.modal
    op=None
    def operator(use_scalar):
        n=name+"_"+"XYZ"[comp] if use_scalar else name
        o=getattr(dpf.operators.result,n)()
        o.inputs.data_sources.connect(model.metadata.data_sources)
        rotate=getattr(o.inputs,"bool_rotate_to_global",None)
        if use_scalar and rotate is None:raise ValueError("Skalaroperator ohne globale Rotation")
        if rotate is not None:rotate.connect(True)
        return o
    try:
        n_nodes=int(model.metadata.meshed_region.nodes.n_nodes)
    except Exception:n_nodes=0
    def batch_size():
        return min(512,max(1,(32*1024**2)//(max(1,n_nodes)*(8 if scalar else 24)))) if n_nodes else 128
    size=batch_size()
    def fetch(ids):
        nonlocal op,scalar,size,s
        cursor=0
        while cursor<len(ids):
            cancel_check(cancel);group=ids[cursor:cursor+size]
            try:
                if op is None:op=operator(scalar)
                op.inputs.time_scoping.connect(dpf.Scoping(ids=group,location=dpf.locations.time_freq))
                fc=op.outputs.fields_container()
                lookup={int(fc.get_label_space(i)["time"]):i for i in range(len(fc))}
                if len(fc)!=len(group) or set(lookup)!=set(group):raise ValueError("DPF lieferte nicht alle geforderten Sätze.")
                batch={}
                for sid in group:
                    cancel_check(cancel);f=fc[lookup[sid]];data=np.asarray(f.data,dtype=float)
                    if scalar:
                        if data.ndim==2 and data.shape[1]==1:data=data[:,0]
                        if data.ndim!=1:raise ValueError("Kein skalares Knotenfeld.")
                        values=data
                    else:
                        if data.ndim!=2 or data.shape[1]<3:raise ValueError("Kein vollständiges Vektorfeld.")
                        if s.modal and s.animation and s.scale==-1:
                            coords=np.asarray(model.metadata.meshed_region.nodes.coordinates_field.data,dtype=float)
                            length=float(np.ptp(coords,axis=0).max());amp=float(np.linalg.norm(data[:,:3],axis=1).max())
                            if not length>0 or not amp>0:raise ValueError("Eigenform kann nicht skaliert werden.")
                            s=replace(s,scale=.05*length/amp)
                        values=np.linalg.norm(data[:,:3],axis=1) if comp is None else data[:,comp]
                    batch[sid]=_row_from_field(f.scoping.ids,values,sid,times[sid-1])
            except InterruptedError:raise
            except Exception as e:
                if scalar:
                    scalar=False;op=None;size=batch_size();progress("DPF: Vektoroperator als Rückfall.");continue
                if len(group)>1:size=max(1,len(group)//2);continue
                raise RuntimeError(f"{q}: direkte RST-Daten fehlen oder sind ungültig (Satz {group[0]}): {e}") from e
            rows.update(batch);cursor+=len(group)
            progress(f"RST: {cursor}/{len(ids)} Ergebnissätze neu gelesen ({100*cursor/len(ids):.0f} %)")
    missing=[i for i in scan if i not in rows]
    # For AUTO/FIXED or symmetric absolute scaling the signed global min/max
    # are not needed. Never pretend that local bounds are the global range.
    if wanted is None and missing and s.peak_kind=="abs" and s.color in {"auto","fixed","symmetric"} and cacheable and not s.force_rescan:
        candidate=_summary_peak(rst,q,identity,times)
        if candidate is not None:
            sid,node,value=candidate
            from_cache=sid in rows
            if not from_cache:fetch([sid])
            frame=_row_frame(rows[sid],"abs")
            if (frame.node==node and math.isclose(abs(frame.value),value,rel_tol=1e-10,abs_tol=1e-12)
                and all(abs(r[7])<=value+max(1e-12,abs(value)*1e-10) for r in rows.values())):
                cancel_check(cancel)
                if _rst_identity(rst)!=identity:raise RuntimeError("RST wurde während des Lesens geändert.")
                if len(rows)>initial_count:_write_extrema_cache(rst,q,identity,times,rows)
                progress(f"RST: 1/1 SET {sid} {'aus Grafikstudio-Cache' if from_cache else 'direkt geprüft'} – globales Maximum aus BridgeTool-Zusammenfassung bestätigt.")
                return [frame],(frame.low,frame.high),s
            progress("RST: Zusammenfassung nicht bestätigt – vollständige Prüfung.")
            missing=[i for i in scan if i not in rows]
    if missing:
        if len(missing)<len(scan):progress(f"RST: {len(scan)-len(missing)}/{len(scan)} Sätze aus Grafikstudio-Cache; fehlende Sätze werden gelesen.")
        fetch(missing)
    else:progress(f"RST: {len(scan)}/{len(scan)} Ergebnissätze aus Grafikstudio-Cache – kein erneutes Scannen.")
    cancel_check(cancel)
    if _rst_identity(rst)!=identity:raise RuntimeError("RST wurde während des Lesens geändert.")
    if cacheable and len(rows)>initial_count:_write_extrema_cache(rst,q,identity,times,rows)
    low=min(rows[i][2] for i in scan);high=max(rows[i][3] for i in scan)
    if wanted:frames=[_row_frame(rows[i],s.peak_kind) for i in wanted]
    else:
        key=lambda r:abs(r.value) if s.peak_kind=="abs" else (-r.value if s.peak_kind=="min" else r.value)
        frames=[max((_row_frame(rows[i],s.peak_kind) for i in scan),key=key)]
    if s.modal and s.animation:
        base=frames[0]; n=min(s.max_frames,max(12,round(s.fps*2/s.speed)))
        frames=[Frame(base.set_id,base.time,base.node,base.value*(abs(math.cos(2*math.pi*i/n)) if comp is None else math.cos(2*math.pi*i/n)),base.low,base.high,math.cos(2*math.pi*i/n) or 1e-12) for i in range(n)]
        bound=max(abs(low),abs(high));low=-bound if comp is not None else 0;high=bound
    return frames,(low,high),s


def contour_command(s, bounds):
    if s.color=="auto" and not s.animation: return f"/CONTOUR,1,{s.contours},AUTO"
    if s.color=="auto": return f"/CONTOUR,1,{s.contours},AUTO"
    lo,hi=bounds
    if s.color=="fixed":
        factor=.001 if s.quantity.startswith("U") and not s.modal else 1
        lo,hi=s.cmin*factor,s.cmax*factor
    elif s.color=="symmetric": hi=max(abs(lo),abs(hi));lo=-hi
    if hi<=lo:
        delta=max(abs(lo)*1e-6,1e-12);lo-=delta;hi+=delta
    return f"/CONTOUR,1,{s.contours},{lo:.13g},,{hi:.13g}"


def apdl_path(path):
    v=Path(path).resolve().as_posix()
    if "'" in v or "\n" in v: raise ValueError("Apostroph/Zeilenumbruch im Dateipfad nicht unterstützt.")
    return v


def make_script(rst, db, s, frames, bounds):
    s.validate(); item,comp,unit,_,_=QUANTITIES[s.quantity]
    view=s.custom_view if s.view=="Benutzerdefiniert" else VIEWS[s.view]
    fac="AUTO" if s.scale==-1 else ("OFF" if s.scale==0 else f"{s.scale:g}")
    plot=f"PLNSOL,{item},{comp},{s.outline}"
    if s.modal and s.quantity=="Eigenform": plot=f"PLDISP,{s.outline}"
    # Resume in isolated directory, never write back into the case directory.
    a=["FINISH",f"RESUME,'{apdl_path(db.with_suffix(''))}',db,,0,1","/POST1",f"FILE,'{apdl_path(rst.with_suffix(''))}',rst","ALLSEL,ALL","CSYS,0","RSYS,0",
       f"/GRAPHICS,{s.graphics}",f"/ESHAPE,{int(s.section)}",f"/EFACET,{s.facet}",f"/EDGE,1,{s.edge}",
       f"/VIEW,1,{','.join(str(x) for x in view)}",f"/VUP,1,{s.vertical}",f"/ANGLE,1,{s.angle:g}","/AUTO,1",f"/DSCALE,1,{fac}",
       f"/PNUM,NODE,{int(s.node_numbers)}",f"/PNUM,ELEM,{int(s.element_numbers)}",f"/PLOPTS,INFO,{3 if s.legend or s.header else 0}",f"/PLOPTS,LEG1,{int(s.header)}",f"/PLOPTS,LEG3,{int(s.legend)}","/PLOPTS,TITLE,0",f"/PLOPTS,FRAME,{int(s.frame)}","/PLOPTS,DATE,0",f"/PLOPTS,MINM,{int(s.minmax)}",f"/TRIAD,{'ORIG' if s.triad else 'OFF'}",f"/VCONE,1,{s.perspective:g}"]
    # RESUME can restore unwanted boundary/symbol labels from the solver DB.
    a += ["/PNUM,DEFA",f"/PNUM,NODE,{int(s.node_numbers)}",f"/PNUM,ELEM,{int(s.element_numbers)}", "/PLOPTS,LEG2,0", "/PLOPTS,FILE,0", "/PNUM,SVAL,0", "/PNUM,TABNAM,0", f"/PLOPTS,SPNO,{int(s.plot_number)}",
          "/PNUM,KP,0","/PNUM,LINE,0","/PNUM,AREA,0","/PNUM,VOLU,0","/PNUM,MAT,0","/PNUM,TYPE,0","/PNUM,REAL,0","/PNUM,ESYS,0",
          "/PSYMB,ESYS,0"]
    if not s.show_symbols: a += ["/PBC,ALL,,0", "/PSYMB,DEFA", "/PSYMB,ECON,0", "/PSYMB,LDIV,-1", "/PSF,DEFA", "/PBF,DEFA"]
    bg=100 if s.background=="white" else 0
    a += [f"/RGB,INDEX,{bg},{bg},{bg},0",f"/RGB,INDEX,{100-bg},{100-bg},{100-bg},15"]
    # Use the same tested black outlines on white as the interactive viewer.
    if s.background == "white": a += ["/COLOR,OUTL,WHIT"]
    # Use native PNG Z-buffer; resolution range 256–2400 in MAPDL 2026 R1.
    a += ["/SHOW,PNG",f"/GFILE,{s.pixels}","/TYPE,1,ZBUF",f"PNGR,COLOR,{1 if s.palette=='gray' else 2}","PNGR,TMOD,1", f"/DEVICE,TEXT,1,{s.legend_text_percent}", "/GFORMAT,G,12,6"]
    # First plot is a calibration image (discarded). Fit once, then use fixed view.
    # Hide MASS21 glyphs only for display and only when symbols are disabled.
    # Keep every node selected; the DPF peak is calculated independently.
    mass_filter = ["ESEL,U,ENAME,,21", "*GET,GSVISNE,ELEM,0,COUNT",
                   "*IF,GSVISNE,LE,0,THEN", "ESEL,ALL", "*ENDIF"] if not s.show_symbols else []
    a += [f"SET,,,,,,,{frames[0].set_id}","/ANNOT,DELE",contour_command(s,bounds),*mass_filter,plot,"/USER,1",f"/DIST,1,{s.zoom:g},1"]
    if s.focus: a.append("/FOCUS,1,"+",".join(str(x) for x in parse_vec(s.focus)))
    a += safe_commands(s.advanced)
    for f in frames:
        if s.modal and s.animation:
            phase=f.phase if abs(f.phase)>1e-10 else 1e-10
            a.append(f"SET,1,{s.mode},{phase:.13g}")
        else: a.append(f"SET,,,,,,,{f.set_id}")
        a += ["ALLSEL,ALL","CSYS,0","RSYS,0","/ANNOT,DELE",contour_command(s,bounds)]
        if not s.show_symbols:
            a += ["/PBC,ALL,,0", "/PSYMB,DEFA", "/PSYMB,ECON,0", "/PSYMB,LDIV,-1", "/PSF,DEFA", "/PBF,DEFA"]
        # Set the legend master and individual switches on each plot, after SET.
        a += [f"/PLOPTS,INFO,{3 if s.legend or s.header else 0}",f"/PLOPTS,LEG1,{int(s.header)}", "/PLOPTS,LEG2,0",f"/PLOPTS,LEG3,{int(s.legend)}"]
        a += [line for line in safe_commands(s.advanced) if line.split(",",1)[0].upper()=="/PLOPTS"]
        a += [line for line in safe_commands(s.advanced) if line.split(",",1)[0].upper() in {"/CONTOUR","/CVAL","/ANNOT","/TSPEC","/LSPEC","/PSPEC"}]
        shown=f.value*1000 if s.quantity.startswith("U") and not s.modal else f.value
        valunit="mm" if s.quantity.startswith("U") and not s.modal else ("normiert" if s.modal else unit)
        desc=f"Mode {s.mode} - {f.time:.4f} Hz" if s.modal else f"Set {f.set_id} - t={f.time:.6g} s"
        if s.modal and s.animation: desc+=f" - Phase {f.phase:.3f}"
        if s.marker and s.marker_value: desc+=f" - Node {f.node}: {s.quantity}={shown:.3f} {valunit}"
        desc+=f" - Skala {fac} - Legende [{('normiert' if s.modal else unit)}]"
        a.append(f"/TITLE,{desc}")
        if s.marker:
            scale=0 if s.scale==0 else s.scale
            a += [f"*GET,GSX,NODE,{f.node},LOC,X",f"*GET,GSY,NODE,{f.node},LOC,Y",f"*GET,GSZ,NODE,{f.node},LOC,Z",
                  f"*GET,GSUX,NODE,{f.node},U,X",f"*GET,GSUY,NODE,{f.node},U,Y",f"*GET,GSUZ,NODE,{f.node},U,Z",
                  f"GSXD=GSX+{scale:g}*GSUX",f"GSYD=GSY+{scale:g}*GSUY",f"GSZD=GSZ+{scale:g}*GSUZ",
                  f"GSXT=GSXD+({s.offset[0]})",f"GSYT=GSYD+({s.offset[1]})",f"GSZT=GSZD+({s.offset[2]})",
                  "/ANNOT,ON",f"/ANNOT,SCALE,{s.annotation_scale:g}",f"/AN3D,ARROW,{s.arrow_size:g},GSXT,GSYT,GSZT,GSXD,GSYD,GSZD",f"/AN3D,TEXT,GSXT,GSYT,GSZT,Node {f.node}"]
        a += [*mass_filter, plot, f"/COM,GS_FRAME_DONE {f.set_id}"]
    a += ["/SHOW,CLOSE","FINISH","/EXIT,NOSAV"]
    return "\n".join(a)+"\n"


@dataclass
class Rendered:
    root: Path
    images: list[Path]
    frames: list[Frame]
    settings: PlotSettings
    source: Path
    raw_images: tuple[Path, ...] = ()
    requested: PlotSettings | None = None


# These settings only change the postprocessing/footer, not the native plot.
_LOCAL_FIELDS = frozenset({"title", "crop", "compact", "caption_percent", "force_rescan"})


def can_reprepare(result, settings):
    original = result.requested or result.settings
    return (not settings.force_rescan and not settings.advanced and bool(result.raw_images)
            and len(result.raw_images)==len(result.frames)
            and all(p.is_file() for p in result.raw_images)
            and all(v==getattr(original,k) for k,v in asdict(settings).items() if k not in _LOCAL_FIELDS))


def reprepare(result, settings, progress=lambda m:None, cancel=lambda:False, *, workbase=None):
    """Rebuild only the PNG layout from original native plots. Never run DPF/MAPDL."""
    from PIL import Image
    settings.validate()
    if not can_reprepare(result,settings):raise ValueError("Originalbilder nicht verfügbar oder native Grafikeinstellungen geändert.")
    cancel_check(cancel)
    root=Path(tempfile.mkdtemp(prefix="bt_grafik_",dir=workbase))
    # Effective modal autoscale etc. must survive a local layout change.
    effective=replace(result.settings,**{k:getattr(settings,k) for k in _LOCAL_FIELDS})
    try:
        raw=[];images=[]
        for i,p in enumerate(result.raw_images):
            cancel_check(cancel)
            src=root/f"native_{i:04d}.png";shutil.copy2(p,src);raw.append(src)
            dst=root/f"frame_{i:04d}.png"
            with Image.open(src) as im:
                if effective.crop or effective.title:prepare_image(im,effective,result.frames[i],single=len(result.frames)==1).save(dst)
                else:shutil.copy2(src,dst)
            images.append(dst);progress(f"Bildaufbereitung: {i+1}/{len(result.frames)}")
        manifest=json.loads((result.root/"manifest.json").read_text(encoding="utf-8"))
        manifest.update(settings=asdict(effective),requested_settings=asdict(settings))
        (root/"manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
        cancel_check(cancel)
        return Rendered(root,images,result.frames,effective,result.source,tuple(raw),settings)
    except BaseException:
        shutil.rmtree(root,ignore_errors=True);raise


# A drawing-only change does not change the RST fields, extrema, or selected SET.
# Retain the requested settings separately from the effective modal scale.
_PLAN_FIELDS = ("quantity", "selection", "result_set", "at_time", "peak_kind",
                "animation", "start_time", "end_time", "fps", "speed",
                "max_frames", "modal", "mode")

def plan_key(rst, s):
    global_bounds = s.color == "global" or (s.animation and s.color == "symmetric")
    return (_rst_identity(rst), tuple(getattr(s,k) for k in _PLAN_FIELDS),
            global_bounds, s.scale if s.modal and s.animation else None)


class NativePlotSession:
    """One private PyMAPDL instance per Grafikstudio; no solver operations.

    If the optional client or native PNG output is unavailable, the caller
    closes this instance and uses the existing isolated batch renderer.
    """
    def __init__(self):
        self.mapdl=None; self.root=None; self.exe=None; self.loaded=None
        self.disabled=False; self.plan=None

    @property
    def active(self):
        return self.mapdl is not None

    def close(self):
        m=self.mapdl; root=self.root
        if m is not None:
            # PyMAPDL owns only this locally launched instance.
            m.exit()
        self.mapdl=None;self.root=None;self.loaded=None;self.exe=None
        if root is not None:shutil.rmtree(root,ignore_errors=True)

    def get_plan(self,rst,s,progress,cancel):
        key=plan_key(rst,s)
        if not s.force_rescan and key[0] is not None and self.plan is not None and self.plan[0]==key:
            frames,bounds,scale=self.plan[1:]
            progress("RST: ausgewählte SETs und Extremwerte aus Sitzung – keine erneute DPF-Abfrage.")
            return frames,bounds,replace(s,scale=scale) if s.modal and s.animation and s.scale==-1 else s
        frames,bounds,effective=read_plan(rst,s,progress,cancel)
        cancel_check(cancel)
        if key[0] is not None and _rst_identity(rst)==key[0]:self.plan=(key,frames,bounds,effective.scale)
        return frames,bounds,effective

    def plot(self,rst,db,exe,s,frames,bounds,root,progress,cancel):
        cancel_check(cancel)
        if self.disabled: return None
        if s.animation or s.advanced:
            # Long animations keep the existing interruptible batch process;
            # arbitrary graphics options may have persistent side effects.
            self.close();return None
        try:
            if self.mapdl is not None and self.exe!=exe:self.close()
            if self.mapdl is None:
                from ansys.mapdl.core import launch_mapdl
                self.root=Path(tempfile.mkdtemp(prefix="bt_grafik_session_"))
                self.exe=exe
                progress("MAPDL: private PyMAPDL-Grafiksitzung wird gestartet …")
                self.mapdl=launch_mapdl(exec_file=str(exe),run_location=str(self.root),
                    jobname="grafik",nproc=1,mode="grpc",start_timeout=45,
                    cleanup_on_exit=True,remove_temp_dir_on_exit=False,loglevel="ERROR")
            else:progress("MAPDL: bestehende Grafiksitzung wird wiederverwendet.")
            cancel_check(cancel)
            identity=(_rst_identity(rst),_rst_identity(db))
            reuse=all(x is not None for x in identity) and self.loaded==identity
            code=make_script(rst,db,s,frames,bounds).splitlines()
            if reuse:
                code=[line for line in code if not line.startswith(("RESUME,","FILE,"))]
            else:
                code.insert(1,"/CLEAR,NOSTART")
            code.insert(code.index("/POST1")+1,"/RESET")
            # The script already closes PNG output; do not terminate the session.
            code=[line for line in code if line!="/EXIT,NOSAV"]
            code.append("/COM,BT_GRAFIK_DONE")
            for old in self.root.glob("*.png"):old.unlink()
            script=self.root/"grafik.inp";script.write_text("\n".join(code)+"\n",encoding="utf-8")
            response=self.mapdl.input(str(script))
            log=str(response or "")
            (root/"grafik_session.out").write_text(log,encoding="utf-8")
            cancel_check(cancel)
            if re.search(r"\*\*\*\s*(?:ERROR|FATAL)\s*\*\*\*",log,re.I):raise RuntimeError("MAPDL meldet einen Grafikfehler.")
            pngs=sorted(self.root.glob("*.png"),key=lambda p:[int(x) if x.isdigit() else x for x in re.split(r"(\d+)",p.name)])
            if len(pngs)!=len(frames)+1:raise RuntimeError(f"Native PNG-Ausgabe: {len(pngs)} statt {len(frames)+1} Bilder.")
            if (_rst_identity(rst),_rst_identity(db))!=identity:raise RuntimeError("RST/DB wurde während der Grafik geändert.")
            targets=[]
            for i,src in enumerate(pngs):
                dst=root/f"grafik{i:04d}.png";shutil.copy2(src,dst);targets.append(dst)
            self.loaded=identity
            return targets
        except InterruptedError:
            self.close();raise
        except Exception as exc:
            # Close before fallback: the two renderers must not use a license concurrently.
            self.close();self.disabled=True
            progress(f"PyMAPDL-Sitzung nicht verfügbar: {exc}. Standard-MAPDL-Stapelmodus.")
            return None


def render(rst, db, executable, s, progress=lambda m:None, cancel=lambda:False, *, workbase=None, session=None, prepared_plan=None):
    s.validate();rst=Path(rst).resolve();db=Path(db).resolve();exe=Path(executable).resolve()
    if not rst.is_file() or rst.suffix.lower()!=".rst": raise FileNotFoundError(f"RST fehlt: {rst}")
    if not db.is_file() or db.suffix.lower()!=".db": raise FileNotFoundError("Passende MAPDL-DB fehlt. Keine Neuberechnung gestartet.")
    if not exe.is_file(): raise FileNotFoundError(f"MAPDL fehlt: {exe}")
    root=Path(tempfile.mkdtemp(prefix="bt_grafik_",dir=workbase));progress(f"Arbeitsordner: {root}")
    try:
        requested=s
        progress("RST: Grafikauswahl wird vorbereitet …")
        if prepared_plan is None:
            frames,bounds,s=(session.get_plan(rst,s,progress,cancel) if session is not None else read_plan(rst,s,progress,cancel))
        else:
            identity,frames,bounds=prepared_plan
            if identity!=(_rst_identity(rst),_rst_identity(db)):
                raise RuntimeError("RST/DB wurde nach der Farbskalen-Vorbereitung geändert.")
        cancel_check(cancel)
        pngs=session.plot(rst,db,exe,s,frames,bounds,root,progress,cancel) if session is not None else None
        if pngs is None:
            # Copy DB only; RST can be huge and is opened read-only by FILE/SET.
            localdb=root/"source.db"; shutil.copy2(db,localdb)
            script=root/"grafik.inp";script.write_text(make_script(rst,localdb,s,frames,bounds),encoding="ascii")
            out=root/"grafik.out"
            command=[str(exe),"-b","-p","ansys","-np","1","-j","grafik","-dir",str(root),"-i",str(script),"-o",str(out)]
            cancel_check(cancel)
            progress(f"MAPDL: {len(frames)} echte Grafik(en) werden erzeugt")
            proc=subprocess.Popen(command,cwd=root,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0) if os.name=="nt" else 0)
            try:
                started=time.monotonic(); last_report=0
                while proc.poll() is None:
                    if cancel() or time.monotonic()-started>7200: raise InterruptedError("MAPDL-Grafiklauf abgebrochen oder Zeitlimit erreicht.")
                    elapsed=time.monotonic()-started
                    if elapsed-last_report>=1:
                        count=max(0,len(list(root.glob("*.png")))-1)
                        tail=""
                        try:
                            with out.open("rb") as fp:
                                fp.seek(max(0,out.stat().st_size-8192)); raw=fp.read().decode(errors="replace")
                            # Short, meaningful lines only. Full log remains in work directory.
                            lines=[l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("*")]
                            tail=lines[-1][:160] if lines else ""
                        except OSError: pass
                        progress(f"MAPDL: {min(count,len(frames))}/{len(frames)} Bilder · {elapsed:.0f} s"+(f" | {tail}" if tail else ""))
                        last_report=elapsed
                    time.sleep(.25)
            finally:
                if proc.poll() is None:
                    if os.name=="nt":
                        try:subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],capture_output=True,timeout=8,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
                        except (OSError,subprocess.TimeoutExpired):proc.terminate()
                    else: proc.terminate()
                    try: proc.wait(timeout=10)
                    except subprocess.TimeoutExpired: proc.kill();proc.wait()
            log=out.read_text(errors="replace") if out.exists() else ""
            if proc.returncode not in (0,7) or not log or re.search(r"\*\*\*\s*(?:ERROR|FATAL)\s*\*\*\*",log,re.I):
                raise RuntimeError(f"MAPDL-Grafiklauf fehlgeschlagen (Code {proc.returncode}). Protokoll: {out}")
            pngs=sorted(root.glob("*.png"),key=lambda p:[int(x) if x.isdigit() else x for x in re.split(r"(\d+)",p.name)])
            if len(pngs)!=len(frames)+1: raise RuntimeError(f"MAPDL lieferte {len(pngs)} statt {len(frames)+1} PNG-Dateien. Protokoll: {out}")
        if prepared_plan is not None and identity!=(_rst_identity(rst),_rst_identity(db)):
            raise RuntimeError("RST/DB wurde während der Grafik geändert.")
        from PIL import Image
        result=[]
        for i,p in enumerate(pngs[1:]):
            cancel_check(cancel)
            target=root/f"frame_{i:04d}.png"
            with Image.open(p) as im:
                im.load()
                if s.crop or s.title:
                    prepare_image(im,s,frames[i],single=len(frames)==1).save(target)
                else: shutil.copy2(p,target)
            result.append(target)
            progress(f"Bildaufbereitung: {i+1}/{len(frames)}")
        (root/"manifest.json").write_text(json.dumps({"rst":str(rst),"db":str(db),"settings":asdict(s),"requested_settings":asdict(requested),"frames":[asdict(f) for f in frames]},indent=2),encoding="utf-8")
        return Rendered(root,result,frames,s,rst,tuple(pngs[1:]),requested)

    except InterruptedError:
        shutil.rmtree(root,ignore_errors=True)
        raise


def prepare_image(image, s, f, *, single=True):
    """Only remove genuinely empty rows; never redraw the contour or node arrow.
    For animation all images retain native dimensions to avoid camera jumps.
    The separate caption is derived from the exact selected RST field.
    """
    from PIL import Image, ImageDraw, ImageFont
    rgb=image.convert("RGB")
    bg=(255,255,255) if s.background=="white" else (0,0,0)
    fg=(20,20,20) if s.background=="white" else (240,240,240)
    w,h=rgb.size
    if s.crop and single and not s.frame and w>=200 and h>=200:
        arr=np.asarray(rgb,dtype=np.int16)
        occupied=np.any(np.abs(arr-np.array(bg,dtype=np.int16))>8,axis=2)
        # Do not clip even small labels: require every pixel in a row to be background.
        rows=np.flatnonzero(occupied.any(axis=1))
        if len(rows):
            margin=max(8,round(h*.022)); cap=max(12,round(h*.07))
            if s.compact:
                # Preserve all content and modest whitespace between header/model/legend.
                parts=[]; start=max(0,int(rows[0])-margin)
                for a,b in zip(rows[:-1],rows[1:]):
                    if b-a>cap+2*margin:
                        parts.append((start,int(a)+margin+1));start=int(b)-margin
                parts.append((start,min(h,int(rows[-1])+margin+1)))
                out=Image.new("RGB",(w,sum(b-a for a,b in parts)),bg);y=0
                for a,b in parts:
                    out.paste(rgb.crop((0,a,w,b)),(0,y));y+=b-a
                rgb=out
            else:
                rgb=rgb.crop((0,max(0,int(rows[0])-margin),w,min(h,int(rows[-1])+margin+1)))
    if not s.title: return rgb
    w,h=rgb.size
    valunit="mm" if s.quantity.startswith("U") and not s.modal else ("normiert" if s.modal else "m/s²")
    value=f.value*(1000 if valunit=="mm" else 1)
    desc=f"Mode {s.mode}  |  f = {f.time:.4f} Hz" if s.modal else f"SET {f.set_id}  |  t = {f.time:.6g} s"
    if s.modal and s.animation: desc+=f"  |  Phase {f.phase:.3f}"
    if s.marker and s.marker_value: desc+=f"  |  Node {f.node}: {s.quantity} = {value:.3f} {valunit}"
    scale="Auto" if s.scale==-1 else f"{s.scale:g}×"
    legend=QUANTITIES[s.quantity][2] if not s.modal else "normiert"
    detail=f"Verformungsfaktor: {scale if scale!="Auto" else "Auto"}"+(f"  |  Farbskala [{legend}]" if s.legend else "")
    font_size=max(10,round(w*.015*s.caption_percent/100)); pad=max(6,round(w*.012))
    base_font_size=font_size
    def _load_font(sz:int):
        candidates=[
            '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
            '/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf',
            'DejaVuSans.ttf',
            'arial.ttf',
        ]
        for fp in candidates:
            try:
                return ImageFont.truetype(fp, sz)
            except Exception:
                pass
        try:
            return ImageFont.load_default(size=sz)
        except TypeError:
            return ImageFont.load_default()
    font=_load_font(font_size)
    draw=ImageDraw.Draw(rgb)
    while max(draw.textlength(desc,font=font),draw.textlength(detail,font=font))>w-2*pad and font_size>9:
        font_size-=1
        font=_load_font(font_size)
    lineh=max(base_font_size+5,draw.textbbox((0,0),"Ag",font=font)[3]+5)
    out=Image.new("RGB",(w,h+2*lineh+2*pad),bg);out.paste(rgb,(0,0));d=ImageDraw.Draw(out)
    d.text((pad,h+pad),desc,font=font,fill=fg)
    d.text((pad,h+pad+lineh),detail,font=font,fill=fg)
    return out


def export_rendered(result:Rendered, target, frame=0, *, cancel=lambda:False):
    target=Path(target)
    suffix=target.suffix.lower()
    if suffix not in {".png",".zip",".gif",".mp4"}:raise ValueError("Dateiformat nicht unterstützt.")
    cancel_check(cancel)
    fd,temp=tempfile.mkstemp(prefix=".bt_export_",suffix=suffix,dir=target.parent)
    os.close(fd);tmp=Path(temp)
    try:
        if suffix==".png": shutil.copy2(result.images[frame],tmp)
        elif suffix==".zip":
            with zipfile.ZipFile(tmp,"w",zipfile.ZIP_DEFLATED) as z:
                for p in result.images:
                    cancel_check(cancel);z.write(p,p.name)
                z.write(result.root/"manifest.json","manifest.json")
        elif suffix==".gif":
            from PIL import Image
            images=[]
            try:
                for p in result.images:
                    cancel_check(cancel)
                    with Image.open(p) as im: images.append(im.convert("RGB").quantize(colors=256))
                cancel_check(cancel)
                images[0].save(tmp,save_all=True,append_images=images[1:],duration=round(1000/result.settings.fps),loop=0,disposal=2)
            finally:
                for im in images:im.close()
        elif suffix==".mp4":
            exe=shutil.which("ffmpeg")
            if not exe: raise RuntimeError("MP4 benötigt FFmpeg im PATH. Alternativ GIF oder PNG-ZIP wählen.")
            # File-backed stderr avoids a full pipe blocking the child process.
            with tempfile.TemporaryFile() as err:
                proc=subprocess.Popen([exe,"-hide_banner","-loglevel","error","-y","-framerate",str(result.settings.fps),"-i",str(result.root/"frame_%04d.png"),"-vf","pad=ceil(iw/2)*2:ceil(ih/2)*2","-c:v","libx264","-pix_fmt","yuv420p",str(tmp)],stdout=subprocess.DEVNULL,stderr=err,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0) if os.name=="nt" else 0)
                try:
                    while proc.poll() is None:
                        cancel_check(cancel);time.sleep(.15)
                    if proc.returncode:
                        err.seek(0);raise RuntimeError(err.read().decode(errors="replace"))
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        try:proc.wait(timeout=3)
                        except subprocess.TimeoutExpired:proc.kill();proc.wait()
        cancel_check(cancel);os.replace(tmp,target)
        return target
    finally:
        tmp.unlink(missing_ok=True)
