"""RST-first train/quantity scans with durable, atomic curve export."""
from pathlib import Path
from datetime import datetime
import tempfile
import os
import re
from .node_speed_scan import CaseNodeSession, scan_cases, write_csv
from .result_series import project_result_root


def new_export_dir(base, series_id):
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(series_id)).strip('.') or 'Serie'
    parent = project_result_root(base) / 'Kontrollknoten' / safe
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=datetime.now().strftime('%Y%m%d_%H%M%S_'), dir=parent))


def job_identity(job):
    """Independent selection snapshot; the same train in another series is distinct."""
    return (job.get('series_root', job.get('series')), job['track'], job['train'], job['quantity'],
            tuple(sorted(job['nodes'])), tuple((float(v), str(p)) for v,p in job['cases']))


def job_label(job):
    nodes=', '.join(map(str, job['nodes'])) or 'Global'
    return f"{job['series']} · {job['track'].replace('track','Gleis ')} · {job['train']} · {job['quantity'].upper()} · {nodes} · {len(job['cases'])} v"


def curve_filename(job, suffix):
    extra=''
    if 'job_id' in job:
        safe=re.sub(r'[^A-Za-z0-9_.-]+', '_', str(job.get('series_id','Serie'))).strip('.') or 'Serie'
        extra=f"_{job['job_id']:03d}_{safe}"
    return f"HSLM-{job['train']}_{job['track']}_{job['quantity'].upper()}_Kontrollknoten{extra}{suffix}"


def save_curve(directory, job, points):
    target = Path(directory) / curve_filename(job, '.csv')
    fd, temp = tempfile.mkstemp(prefix='.curve_', suffix='.tmp', dir=target.parent)
    os.close(fd)
    try:
        write_csv(temp, points, **{k:job[k] for k in ('train','track','series','quantity')})
        os.replace(temp, target)
    finally:
        Path(temp).unlink(missing_ok=True)
    return target


def _case_schedule(jobs):
    """Group compatible jobs by series, train and track, then visit each RST once.

    Keep distinct result series separate even if paths happen to coincide.
    Sort by speed so each curve establishes its reference mesh at its first speed.
    """
    groups = {}
    for i, job in enumerate(jobs):
        context = (job.get('series_root', job['series']), job.get('series_id'),
                   job['track'], job['train'])
        cases = groups.setdefault(context, {})
        for speed, path in job['cases']:
            path = Path(path)
            key = (float(speed), path.resolve())
            cases.setdefault(key, (path, []))[1].append(i)
    for cases in groups.values():
        for (speed, _), (path, indices) in sorted(cases.items(), key=lambda item: item[0][0]):
            yield speed, path, indices


def run_batch(jobs, directory, *, progress=None, cancelled=None, group_done=None,
              group_update=None, warning=None, scanner=scan_cases, session_factory=CaseNodeSession):
    total = sum(len(job['cases']) for job in jobs)
    completed = 0
    points = [[] for _ in jobs]
    references = [{} for _ in jobs]
    counts = [0 for _ in jobs]
    finished = set()
    def stopped():
        return bool(cancelled and cancelled())

    def save(i):
        job = jobs[i]
        try:
            save_curve(directory, job, points[i])
        except OSError as exc:
            if warning: warning(f'{job_label(job)}: CSV konnte nicht gespeichert werden: {exc}')

    try:
        for speed, path, indices in _case_schedule(jobs):
            if stopped(): break
            # The session opens lazily only for missing node data. Both quantities
            # use the same DPF model/streams, but separate operators and caches.
            with session_factory(path) as session:
                for i in indices:
                    if stopped(): break
                    job = jobs[i]
                    label = job_label(job)
                    def report(done, _total, message):
                        if progress: progress(completed+done, total, f'{label} · {message}')
                    current = scanner([(speed, path)], job['nodes'], job['quantity'], overlay=True,
                                      progress=report, cancelled=cancelled, on_case=None,
                                      read_case=session.read, reference=references[i])
                    if not current:
                        if stopped(): break
                        continue
                    points[i].extend(current)
                    counts[i] += 1
                    completed += 1
                    save(i)
                    if counts[i] == len(job['cases']):
                        finished.add(i)
                        if group_done: group_done(job, list(points[i]), False)
                    elif group_update:
                        group_update(job, list(points[i]))
    finally:
        # On cancellation or exception, publish already completed speeds for
        # every affected curve, without marking unprocessed speeds as results.
        for i, job in enumerate(jobs):
            if i not in finished and points[i] and group_done:
                group_done(job, list(points[i]), True)
