"""Project-local, atomic storage of resumable control-node scan configurations.

Only configuration is stored here; validated per-RST caches remain the source of
numerical values. Interrupted jobs are restarted through the normal cache-aware
reader, not through an unvalidated partial CSV.
"""
from pathlib import Path
import json
import os
import tempfile
from .result_series import project_result_root
from .node_scan_batch import job_identity


def state_path(base):
    return project_result_root(base) / 'Kontrollknoten' / 'queue_state.json'


def pending_snapshot(active, pending, completed=()):
    done=set(completed); seen=set(); result=[]
    for job in list(active)+list(pending):
        if job.get('job_id') is not None and job['job_id'] in done:
            continue
        ident=job_identity(job)
        if ident in seen: continue
        seen.add(ident)
        item={k:job[k] for k in ('train','track','series','series_id','series_root','quantity','nodes','cases')}
        item['nodes']=list(item['nodes'])
        item['cases']=[[float(v),str(p)] for v,p in item['cases']]
        result.append(item)
    return result


def save_state(base, jobs, draft):
    path=state_path(base); path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.queue_',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump({'version':1,'jobs':jobs,'draft':draft},f,ensure_ascii=False,allow_nan=False)
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def load_state(base):
    path=state_path(base)
    if not path.exists(): return [],{}
    data=json.loads(path.read_text(encoding='utf-8'))
    if data.get('version')!=1: raise ValueError('Unbekannte Warteschlangenversion.')
    jobs=[]
    for item in data['jobs']:
        if item['quantity'] not in ('uz','az'): raise ValueError('Ungültige Ergebnisgröße.')
        job=dict(item)
        job['nodes']=[int(n) for n in item['nodes']]
        job['cases']=[(float(v),Path(p)) for v,p in item['cases']]
        job.pop('job_id',None)
        jobs.append(job)
    return jobs,data.get('draft',{})


def validate_jobs(jobs, sources, catalogs):
    """Reject removed or replaced catalog entries; the reader checks RST freshness."""
    lookup={(str(Path(s.root).resolve()),s.series_id):c for s,c in zip(sources,catalogs)}
    for job in jobs:
        catalog=lookup.get((str(Path(job['series_root']).resolve()),job['series_id']),{})
        for v,p in job['cases']:
            candidate=catalog.get((job['train'],v,job['track'],'transient'))
            # Some catalog versions use numeric strings for speed keys.
            if candidate is None:
                candidate=next((x for k,x in catalog.items() if k[0]==job['train'] and float(k[1])==float(v) and k[2]==job['track'] and k[-1]=='transient'),None)
            if candidate is None or Path(candidate).resolve()!=Path(p).resolve():
                raise ValueError(f"Lastfall nicht mehr verfügbar: {job['train']} · {v:g} km/h · {job['series']}. Auftrag entfernen und neu auswählen.")
