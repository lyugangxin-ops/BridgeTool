"""Read-only modal RST beam-centreline preview (separate process, no solver)."""
from pathlib import Path
import sys
import math
import numpy as np


def beam_segments(node_ids, coordinates, result_ids, vectors, beams):
    """Align by actual node IDs, never by row position. DPF beams: corners first."""
    coords = np.asarray(coordinates, dtype=float)
    u = np.asarray(vectors, dtype=float)
    if coords.shape != (len(node_ids), 3) or u.shape != (len(result_ids), 3):
        raise ValueError('Ungültige Koordinaten oder Verschiebungsvektoren.')
    if len(set(node_ids)) != len(node_ids) or len(set(result_ids)) != len(result_ids):
        raise ValueError('Mehrdeutige Knoten-IDs.')
    c = dict(zip(map(int,node_ids), coords)); d = dict(zip(map(int,result_ids), u))
    if not beams:
        raise ValueError('Keine unterstützten Balkenelemente im RST.')
    ids = {int(i) for beam in beams for i in beam}
    if not ids.issubset(c) or not ids.issubset(d):
        raise ValueError('Verschiebungsdaten fehlen für Balkenknoten.')
    xyz = np.asarray([c[i] for i in ids]); uv = np.asarray([d[i] for i in ids])
    if not np.isfinite(xyz).all() or not np.isfinite(uv).all():
        raise ValueError('Nicht endliche RST-Daten.')
    length = float(np.ptp(xyz,axis=0).max()); amp=float(np.linalg.norm(uv,axis=1).max())
    if length <= 0 or amp <= 0: raise ValueError('Eigenform kann nicht normiert werden.')
    factor = .05 * length / amp
    original=[]; deformed=[]; magnitudes=[]
    for beam in beams:
        # For a three-node beam: endpoints I,J then midpoint K. Interpolate
        # coordinates and translations with the quadratic Lagrange basis.
        t=np.linspace(0,1,9) if len(beam)==3 else np.array([0.,1.])
        weights=(np.column_stack(((1-t)*(1-2*t),t*(2*t-1),4*t*(1-t)))
                 if len(beam)==3 else np.column_stack((1-t,t)))
        x=weights@np.asarray([c[i] for i in beam]); v=weights@np.asarray([d[i] for i in beam])
        y=x+factor*v
        original.extend(np.stack((x[:-1],x[1:]),axis=1)); deformed.extend(np.stack((y[:-1],y[1:]),axis=1))
        a=np.linalg.norm(v,axis=1)/amp; magnitudes.extend((a[:-1]+a[1:])*.5)
    return np.asarray(original), np.asarray(deformed), np.asarray(magnitudes), factor


def element_type_id(value):
    """DPF enum.Enum and legacy integer element IDs."""
    return int(getattr(value, "value", value))

def render(rst, mode, frequency, target):
    from ansys.dpf import core as dpf
    from ansys.dpf.core.elements import element_types
    import matplotlib
    matplotlib.use('Agg')
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import Normalize
    from matplotlib.cm import ScalarMappable
    from mpl_toolkits.mplot3d.art3d import Line3DCollection
    before=Path(rst).stat()
    model=dpf.Model(str(rst))
    analysis=str(model.metadata.result_info.analysis_type).lower()
    if 'modal' not in analysis: raise ValueError('Keine Modal-RST.')
    times=np.asarray(model.metadata.time_freq_support.time_frequencies.data,dtype=float).reshape(-1)
    if not 1<=mode<=len(times) or not math.isclose(float(times[mode-1]),frequency,rel_tol=1e-5,abs_tol=1e-5):
        raise ValueError('Mode/Frequenz stimmt nicht mit der RST überein.')
    mesh=model.metadata.meshed_region
    field=mesh.nodes.coordinates_field
    op=dpf.operators.result.displacement()
    op.inputs.data_sources.connect(model.metadata.data_sources)
    op.inputs.time_scoping.connect(dpf.Scoping(ids=[mode],location=dpf.locations.time_freq))
    rotate=getattr(op.inputs,'bool_rotate_to_global',None)
    if rotate is not None: rotate.connect(True)
    fc=op.outputs.fields_container()
    if len(fc)!=1 or int(fc.get_label_space(0)['time'])!=mode: raise ValueError('DPF lieferte nicht den gewählten Mode.')
    u=fc[0]
    beams=[]
    counts={element_type_id(getattr(element_types,n)):k for n,k in [('Line2',2),('Line3',3),('Beam2',2),('Beam3',3)] if hasattr(element_types,n)}
    for el in mesh.elements:
        n=counts.get(element_type_id(el.type))
        if n:
            ids=list(map(int,el.node_ids))
            if len(ids)<n: raise ValueError('Unvollständige Balkenkonnektivität.')
            beams.append(tuple(ids[:n]))
    orig,deform,mag,factor=beam_segments(list(map(int,field.scoping.ids)),field.data,list(map(int,u.scoping.ids)),u.data,beams)
    after=Path(rst).stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns): raise ValueError('RST wurde während des Lesens geändert.')
    fig=Figure(figsize=(10,6),dpi=140,facecolor='white'); FigureCanvasAgg(fig)
    ax=fig.add_subplot(111,projection='3d')
    ax.add_collection3d(Line3DCollection(orig,colors='#b8bec5',linewidths=.65,linestyles='dashed'))
    norm=Normalize(0,max(1.,float(mag.max())))
    colored=Line3DCollection(deform,cmap='viridis',norm=norm,linewidths=1.5); colored.set_array(mag); ax.add_collection3d(colored)
    allp=np.concatenate((orig.reshape(-1,3),deform.reshape(-1,3)))
    lo=allp.min(axis=0); hi=allp.max(axis=0); span=hi-lo; pad=max(float(span.max())*.015,1e-8)
    ax.set_xlim(lo[0]-pad,hi[0]+pad); ax.set_ylim(lo[1]-pad,hi[1]+pad); ax.set_zlim(hi[2]+pad,lo[2]-pad)
    ax.set_box_aspect(span+2*pad); ax.view_init(elev=15,azim=-75); ax.set_axis_off()
    ax.set_title(f'Eigenform {mode}   |   f = {frequency:.6f} Hz',fontsize=14,pad=10)
    fig.colorbar(ScalarMappable(norm=norm,cmap='viridis'),ax=ax,orientation='horizontal',fraction=.05,pad=.02,label='Relative Verschiebung |u| / max. Knoten-|u| [-]')
    fig.text(.5,.025,'Normierte Balkenmittellinien · Grau: unverformt · keine reale Verschiebung',ha='center',fontsize=10,color='#505962')
    fig.subplots_adjust(left=.025,right=.975,top=.92,bottom=.12)
    fig.savefig(target,dpi=140)


if __name__=='__main__':
    try: render(sys.argv[1],int(sys.argv[2]),float(sys.argv[3]),sys.argv[4])
    except Exception as exc:
        print(str(exc),file=sys.stderr); sys.exit(1)
