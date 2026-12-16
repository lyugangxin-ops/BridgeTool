"""Physical speed-first result storage and backwards-compatible series views.

The _series directories contain only indexes, reports and calibration metadata.
RSTs, APDL inputs and convergence workbooks stay together in their own case.
"""
from __future__ import annotations
from dataclasses import dataclass
import json
import math
import re
from pathlib import Path

SERIES_RE = re.compile(r"(?:Ohne_Daempfung|Rayleigh_[0-9a-f]{16}|Statisch)(?:_Archiv(?:_\d+)?)?", re.I)
CASE_RE = re.compile(r"(?P<train>A(?:10|[1-9])|B)_(?P<speed>\d+(?:[._]\d+)?)kmh_(?P<track>track\d+)(?:_(?P<analysis>static|transient))?", re.I)


def project_result_root(base: str | Path) -> Path:
    p = Path(base).resolve()
    roots = [x for x in (p, *p.parents) if x.name.lower() == 'output_analysis']
    if roots:
        outer = roots[-1]
        if SERIES_RE.fullmatch(outer.parent.name):
            return outer.parent.parent / 'output_analysis'
        return outer
    for x in (p, *p.parents):
        if SERIES_RE.fullmatch(x.name):
            return x.parent / 'output_analysis'
    from .result_paths import LEGACY
    if LEGACY.fullmatch(p.name): return p.parent / 'output_analysis'
    return p / 'output_analysis'


def undamped_output_base(base: str | Path) -> Path:
    return project_result_root(base) / '_series' / 'Ohne_Daempfung'


def _json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding='utf-8-sig'))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


@dataclass(frozen=True)
class ResultSeries:
    root: Path
    label: str
    series_id: str
    damping: dict


def _label(series: str, meta: dict) -> str:
    """Readable labels; identity stays in the internal series_id and paths."""
    if series == 'legacy':
        return 'Ohne Dämpfung · Altstruktur'
    archive = re.search(r'_Archiv(?:_(\d+))?$', series, re.I)
    suffix = (' · Archiv' + (' ' + archive[1] if archive[1] else '')) if archive else ''
    if series.startswith('Ohne_Daempfung'):
        return 'Ohne Dämpfung' + suffix
    if series.startswith('Statisch'):
        return 'Statisch' + suffix
    try:
        name = f"Rayleigh ζ={float(meta['damping_zeta_percent']):g}%"
        if all(k in meta for k in ('damping_f1_hz', 'damping_f2_hz')):
            name += f" · f₁={float(meta['damping_f1_hz']):.3f} Hz · f₂={float(meta['damping_f2_hz']):.3f} Hz"
    except (ValueError, KeyError, TypeError):
        name = 'Rayleigh-Dämpfung'
    return name + suffix


def legacy_series_roots(root: Path):
    """Previous layouts: direct legacy root, inner and external series."""
    if root.is_dir():
        yield root, 'legacy', {}
    for parent in (root, root.parent):
        if not parent.is_dir():
            continue
        for p in sorted(parent.iterdir()):
            if p.is_dir() and SERIES_RE.fullmatch(p.name) and (p/'output_analysis').is_dir():
                ident = p.name + ('@extern' if parent == root.parent else '')
                yield p/'output_analysis', ident, _json(p/'rayleigh_settings.json')


def _speed_dirs(root: Path):
    from .result_paths import SPEED_TRACK
    if not root.is_dir():
        return
    for train in sorted(root.iterdir()):
        if not train.is_dir() or not re.fullmatch(r'HSLM-[AB]\d*|CUSTOM', train.name, re.I):
            continue
        for case in sorted(train.iterdir()):
            if case.is_dir() and SPEED_TRACK.fullmatch(case.name):
                yield case


def _physical_dirs(root: Path):
    """Direct case branches in both layouts, never protected/backup RSTs."""
    for case in _speed_dirs(root):
        for parent in (case, case/'Dynamisch'):
            if not parent.is_dir():
                continue
            for branch in sorted(parent.iterdir()):
                if not branch.is_dir():
                    continue
                if branch.name == 'Mit_Daempfung':
                    for damped in sorted(branch.iterdir()):
                        if damped.is_dir() and SERIES_RE.fullmatch(damped.name):
                            yield damped.name, damped
                elif SERIES_RE.fullmatch(branch.name):
                    yield ('Ohne_Daempfung' if branch.name == 'Statisch' else branch.name), branch


def pending_case_hierarchy(base: str | Path):
    """Old speed-first branches that can be moved intact under Dynamisch."""
    root = project_result_root(base)
    for case in _speed_dirs(root):
        for child in sorted(case.iterdir()):
            if child.is_dir() and child.name.startswith('Ohne_Daempfung') and SERIES_RE.fullmatch(child.name):
                yield child, case/'Dynamisch'/child.name
            elif child.is_dir() and child.name == 'Mit_Daempfung':
                for branch in sorted(child.iterdir()):
                    if branch.is_dir() and branch.name.startswith('Rayleigh_') and SERIES_RE.fullmatch(branch.name):
                        yield branch, case/'Dynamisch'/'Mit_Daempfung'/branch.name


def _move_case_hierarchy(base: str | Path):
    """Move complete bundles without mixing results or convergence histories."""
    moves = []
    for source, target in list(pending_case_hierarchy(base)):
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            incoming = list(_direct_cases(source, False))
            current = list(_direct_cases(target, False))
            # Same rule as legacy migration: only promote a clearly finer,
            # evaluated bundle if the existing convergence history is absent.
            promote = False
            if len(incoming) == len(current) == 1 and case_key(incoming[0]) == case_key(current[0]):
                a,b = _case_rank(incoming[0]), _case_rank(current[0])
                promote = (a[0] and b[0] and a[1] > b[1]
                           and not list(target.glob('*_dt_Konvergenz.xlsx'))
                           and not (target/'dt_Konvergenz.xlsx').exists()
                           and not (target/'_dt_convergence_cache').exists())
            if promote:
                archived = _archive_target(target)
                target.rename(archived)
                try:
                    source.rename(target)
                except OSError:
                    archived.rename(target)
                    raise
                moves.append((target,archived))
                moves.append((source,target))
            else:
                target = _archive_target(target)
                source.rename(target)
                moves.append((source,target))
        else:
            source.rename(target)
            moves.append((source,target))
        if source.parent.name == 'Mit_Daempfung':
            try: source.parent.rmdir()
            except OSError: pass
    return moves


def discover_series(base: str | Path) -> list[ResultSeries]:
    root = project_result_root(base)
    ids = {ident for ident, _ in _physical_dirs(root)}
    found = []
    for ident in sorted(ids, key=lambda x:(x!='Ohne_Daempfung',x)):
        index = root/'_series'/ident
        meta = _json(index/'rayleigh_settings.json')
        if not meta and ident.startswith('Rayleigh_'):
            meta = next((_json(p/'rayleigh_settings.json') for sid,p in _physical_dirs(root) if sid==ident and (p/'rayleigh_settings.json').is_file()), {})
        found.append(ResultSeries(index, _label(ident,meta),ident,meta))
    for path, ident, meta in legacy_series_roots(root):
        # No empty legacy entry after successful integration.
        source = ResultSeries(path, _label(ident.removesuffix('@extern'),meta) + (' · extern' if ident.endswith('@extern') else ' · Altstruktur' if ident!='legacy' else ''), ident,meta)
        if not any(any(_direct_cases(d,False)) for d in iter_legacy_case_dirs(path)):
            continue
        found.append(source)
    # No visible hashes, including in the comparison dialog. If rounded
    # calibration values coincide, a stable variant suffix disambiguates.
    labels = [item.label for item in found]
    seen = {}
    result = []
    for item in found:
        seen[item.label] = seen.get(item.label, 0) + 1
        label = f"{item.label} · Variante {seen[item.label]}" if labels.count(item.label) > 1 else item.label
        result.append(ResultSeries(item.root, label, item.series_id, item.damping))
    return result


def owns_case(root: Path, path: Path) -> bool:
    from .result_paths import analysis_root
    return analysis_root(path.parent) == root.resolve()


def case_key(path: Path):
    m = CASE_RE.fullmatch(path.stem)
    if not m:
        return None
    from .result_paths import LEGACY
    legacy=LEGACY.fullmatch(path.parent.name)
    return (m['train'].upper(), float(m['speed'].replace('_','.')), m['track'].lower(), (m['analysis'] or (legacy['analysis'] if legacy else 'transient')).lower())


def _direct_cases(directory: Path, require_rst: bool):
    if not directory.is_dir():
        return
    candidates = set(directory.glob('*.rst'))
    if not require_rst:
        candidates.update(p.with_name(p.name[:-len('_results.json')]+'.rst') for p in directory.glob('*_results.json'))
        candidates.update(p.with_name(p.name[:-len('.bridgetool_cache.json')]+'.rst') for p in directory.glob('*.bridgetool_cache.json'))
        candidates.update(p.with_name(p.name[4:-len('_transient.json')]+'.rst') for p in directory.glob('run_*_transient.json'))
        candidates.update(p.with_name(p.name[4:-len('_static.json')]+'_static.rst') for p in directory.glob('run_*_static.json'))
        candidates.update(p.with_name(p.name[:-len('_history.csv')]+'.rst') for p in directory.glob('*_history.csv'))
        candidates.update(p.with_name(re.sub(r'(?<=\d)p(?=\d)', '_', p.name[:-len('_dt_Konvergenz.xlsx')])+'.rst') for p in directory.glob('*_dt_Konvergenz.xlsx'))
    for p in sorted(candidates):
        if case_key(p) and (not require_rst or p.is_file()):
            yield p


def iter_legacy_case_dirs(root: Path):
    """Enumerate historical case folders without recursive RST/cache traversal."""
    from .result_paths import LEGACY, SPEED_TRACK
    if root.is_dir():
        for p in root.iterdir():
            if not p.is_dir():
                continue
            if LEGACY.fullmatch(p.name):
                yield p
            elif re.fullmatch(r'HSLM-[AB]\d*|CUSTOM',p.name,re.I):
                for d in p.iterdir():
                    if not d.is_dir() or SPEED_TRACK.fullmatch(d.name):
                        continue
                    if d.name.endswith('_kmh'):
                        yield d
                    elif d.name.lower() in ('schnellscan','standard','fein'):
                        yield from (x for x in d.iterdir() if x.is_dir() and x.name.endswith('_kmh'))
    if root.parent.is_dir() and not SERIES_RE.fullmatch(root.parent.name):
        yield from (p for p in root.parent.iterdir() if p.is_dir() and LEGACY.fullmatch(p.name))


def sources_for_root(root: Path, *, require_rst=False, include_static=True):
    """Physical sources for a logical series, or old directory; no duplicates."""
    root=Path(root).resolve()
    if root.parent.name=='_series':
        for ident,directory in _physical_dirs(root.parent.parent):
            if ident == root.name or (include_static and directory.name=='Statisch' and not root.name.startswith('Statisch')):
                yield from _direct_cases(directory, require_rst)
        return
    for directory in iter_legacy_case_dirs(root):
        yield from _direct_cases(directory, require_rst)


def _case_rank(path: Path):
    from .results_aggregator import case_metadata, find_summary
    meta = case_metadata(path.parent,path)
    try:
        dt=float(meta.get('dt_s'))
        if not math.isfinite(dt) or dt <= 0: dt=math.inf
    except (TypeError,ValueError):
        dt=math.inf
    summary,_=find_summary(path)
    try:
        if dt == math.inf:
            times=summary.get('result_times_s',[])
            if len(times)>1 and float(times[1])>float(times[0]): dt=float(times[1])-float(times[0])
    except (TypeError,ValueError): pass
    # Prefer evaluated cases, then actual time resolution. Stage is only a fallback.
    legacy_stage=next((x.lower() for x in path.parts if x.lower() in {'schnellscan','standard','fein'}),'')
    priority={'schnellscan':1,'standard':2,'fein':3,'':0}.get(legacy_stage,0)
    try: mtime=path.stat().st_mtime_ns
    except OSError: mtime=0
    return bool(summary), -dt, priority, mtime


def series_cases(series: ResultSeries, *, require_rst: bool = True) -> dict[tuple, Path]:
    found={}; ranks={}
    for p in sources_for_root(series.root,require_rst=require_rst):
        k=case_key(p)
        if not k: continue
        if k not in found:
            found[k]=p
            continue
        rank=_case_rank(p)
        previous_rank=ranks.get(k)
        if previous_rank is None: previous_rank=_case_rank(found[k]);ranks[k]=previous_rank
        if rank>previous_rank:
            found[k],ranks[k]=p,rank
    return found


def browser_cases(series_list: list[ResultSeries]) -> dict[str, list[dict]]:
    """All selectable RSTs grouped by train; shared static files appear once.

    Source identities are kept internally so equal visible damping labels never
    cause collisions. This function only inspects paths/summary metadata.
    """
    grouped = {}
    seen = set()
    for source in series_list:
        for (train, speed, track, analysis), path in series_cases(source).items():
            canonical = path.resolve()
            if canonical in seen:
                continue
            seen.add(canonical)
            if analysis == 'static':
                label = 'Statisch'
                # Shared static results may be enumerated through any series.
                root = analysis_root_for_browser(path)
                if 'Archiv' in path.parent.name:
                    label += ' · ' + path.parent.name.split('Statisch_',1)[-1].replace('_',' ')
            else:
                label = ('Mit Dämpfung · ' if source.series_id.startswith('Rayleigh_') else '') + source.label
                root = source.root
            grouped.setdefault(train, []).append(dict(train=train, speed=speed, track=track,
                analysis=analysis, rst_file=path, series_root=root,
                series_id=source.series_id if analysis != 'static' else 'Statisch',
                damping_label=label))
    # Convergence histories are a separate selectable branch, never a speed-scan source.
    from .result_paths import DT_DIRECTORY
    for source in series_list:
        if source.root.parent.name == '_series':
            directories = [d for ident, d in _physical_dirs(source.root.parent.parent) if ident == source.series_id and not d.name.startswith('Statisch')]
        else:
            directories = list(iter_legacy_case_dirs(source.root))
        for directory in directories:
            child = directory / DT_DIRECTORY
            def has_history(folder):
                return folder.is_dir() and (any(folder.glob('*_dt_Konvergenz.xlsx')) or (folder/'dt_Konvergenz.xlsx').is_file())
            # Old histories remain readable; their parent RST is never assumed to be a convergence RST.
            archive = child if has_history(child) else directory if has_history(directory) else None
            if archive is None:
                continue
            from .result_paths import physical_case_info
            info = physical_case_info(directory)
            if info:
                _, train_name, speed, track, _ = info
                train = train_name.upper().removeprefix('HSLM-')
                stem = f'{train}_{speed:g}kmh_{track}'.replace('.', '_')
                formal_path = directory / (stem + '.rst')
            else:
                candidates = [r for r in _direct_cases(directory, False) if case_key(r)[3] == 'transient']
                if len(candidates) != 1:
                    continue
                formal_path = candidates[0]
                train, speed, track, _ = case_key(formal_path)
            records = grouped.setdefault(train, [])
            matches = [r for r in records if r['analysis']=='transient' and r['speed']==speed and r['track']==track and r['series_root']==source.root]
            if matches:
                record = matches[0]
                if record.get('convergence_directory') and archive == directory:
                    continue
            else:
                record = dict(train=train,speed=speed,track=track,analysis='transient',rst_file=formal_path,
                    series_root=source.root,series_id=source.series_id,
                    damping_label=('Mit Dämpfung · ' if source.series_id.startswith('Rayleigh_') else '')+source.label)
                records.append(record)
            record['convergence_directory'] = archive
            record['convergence_rst'] = child / formal_path.name if archive == child and (child/formal_path.name).is_file() else None
    for records in grouped.values():
        records.sort(key=lambda x:(x['speed'], x['track'], x['analysis']!='static',
            x['series_id']!='Ohne_Daempfung', x['damping_label'], str(x['rst_file'])))
    return grouped


def analysis_root_for_browser(path: Path) -> Path:
    from .result_paths import analysis_root
    return analysis_root(path.parent)


def browser_case_choices(records: list[dict], speed: float, track: str, analysis: str | None = None):
    return [r for r in records if r['speed'] == speed and r['track'] == track
            and (analysis is None or r['analysis'] == analysis)]


def browser_choice_labels(records: list[dict]) -> list[str]:
    """Disambiguate equal rounded calibrations without displaying hash IDs."""
    labels = [r['damping_label'] for r in records]
    seen = {}
    result = []
    for label in labels:
        seen[label] = seen.get(label, 0) + 1
        result.append(f"{label} · Variante {seen[label]}" if labels.count(label) > 1 else label)
    return result


def speed_curves(series: ResultSeries, train: str, track: str, quantity: str) -> dict[str, list[tuple[float,float,str]]]:
    from .results_aggregator import find_summary
    curves = {}
    for (t,s,tr,kind), path in series_cases(series, require_rst=False).items():
        if (t,tr,kind) != (train,track,'transient'):
            continue
        data,_ = find_summary(path)
        if quantity == 'uz':
            v = (data.get('displacement_peaks') or {}).get('Z',{}).get('maximum_mm')
            if v is None and data.get('displacement_mode') == 'Z':
                v = data.get('maximum_displacement_mm')
            source = 'Uz'
        else:
            v = data.get('maximum_acceleration_m_s2')
            source = str(data.get('acceleration_source') or 'Quelle unbekannt')
        try:
            value = abs(float(v))
            if not math.isfinite(value): continue
        except (TypeError, ValueError):
            continue
        curves.setdefault(source,[]).append((s,value,str(path)))
    return {k: sorted(v) for k,v in curves.items()}


def _archive_target(target: Path) -> Path:
    stem=target.name.split('_Archiv',1)[0]
    path=target.with_name(stem+'_Archiv')
    i=1
    while path.exists():
        i+=1; path=target.with_name(stem+f'_Archiv_{i}')
    return path


def _move_group(files: list[Path], target: Path):
    """Rename only; roll back this group on failure. Never overwrite."""
    target.mkdir(parents=True,exist_ok=False)
    moved=[]
    try:
        for p in files:
            dst=target/p.name
            if dst.exists(): raise FileExistsError(str(dst))
            p.rename(dst); moved.append((p,dst))
    except OSError:
        for p,dst in reversed(moved): dst.rename(p)
        target.rmdir()
        raise
    return moved


def _group_files(directory: Path, keys: list[tuple]):
    """Split exact job families, keeping unknown/ambiguous auxiliaries intact.

    One transient track can safely own the historical _dt caches. If there are
    multiple transient tracks, generic caches stay at the old location; the
    migration is deliberately deferred for that directory (no mixing).
    """
    groups={k:[] for k in keys}
    transient=[k for k in keys if k[-1]=='transient']
    for p in directory.iterdir():
        if p.is_dir():
            if len(transient)==1 and (p.name.startswith('_dt_') or p.name=='_postprocessing_archive'):
                groups[transient[0]].append(p)
            elif len(keys)==1:
                groups[keys[0]].append(p)
            elif p.name.startswith('_dt_') or p.name=='_postprocessing_archive':
                return None
            continue
        if p.name=='dt_Konvergenz.xlsx' and len(transient)==1:
            groups[transient[0]].append(p);continue
        matching=[]
        for k in keys:
            train,speed,track,kind=k
            stem=f'{train}_{speed:g}kmh_{track}'.replace('.','_')
            name=re.sub(r'(?<=\d)p(?=\d)', '_',p.name.lower()) if p.name.endswith('_dt_Konvergenz.xlsx') else p.name.lower()
            job=stem.lower()+('_static' if kind=='static' else '')
            run='run_'+stem.lower()+'_'+kind
            if name.startswith(run+'.') or name.startswith(run+'_') or name.startswith(job+'.') or name.startswith(job+'_'):
                if kind=='transient' and (name.startswith(stem.lower()+'_static') or name.startswith('run_'+stem.lower()+'_static')):
                    continue
                matching.append(k)
        if len(matching)==1:
            groups[matching[0]].append(p)
        elif len(keys)==1:
            groups[keys[0]].append(p)
    return groups


def migrate_series(base: str | Path) -> list[tuple[Path, Path]]:
    """Integrate legacy roots and already imported archives into speed folders.

    The canonical result is the best documented time resolution. Conflicting
    bundles remain intact as archive branches. Never merge individual RST/JSON
    files from different runs. Shared LM71, modal and old caches are retained.
    """
    from .result_paths import new_case_directory
    root=project_result_root(base);root.mkdir(parents=True,exist_ok=True)
    hierarchy_moves = _move_case_hierarchy(root)
    plans=[];seen=set(); old_dirs=set()
    for old,ident,meta in list(legacy_series_roots(root)):
        series=ident.removesuffix('@extern').split('_Archiv',1)[0]
        if series=='legacy':series='Ohne_Daempfung'
        if meta:
            index=root/'_series'/series; index.mkdir(parents=True,exist_ok=True)
            settings=index/'rayleigh_settings.json'
            if not settings.exists():settings.write_text(json.dumps(meta,indent=2),encoding='utf-8')
        for directory in list(iter_legacy_case_dirs(old)):
            if directory in seen:continue
            seen.add(directory);old_dirs.add(directory)
            paths={case_key(p):p for p in _direct_cases(directory,False)}
            # Include historical APDL-only/unfinished cases, do not lose input.
            for p in directory.glob('run_*.apdl'):
                stem=p.stem[4:]; k=case_key(Path(stem+'.rst'))
                if k:paths.setdefault(k,directory/(stem.removesuffix('_transient')+'.rst'))
            if not paths:continue
            # Very old flat static RSTs without _static are kept readable in place.
            if any(k[-1]=="static" and not p.stem.endswith("_static") for k,p in paths.items()):continue
            groups=_group_files(directory,list(paths))
            if groups is None:continue
            for k,files in groups.items():
                if not files:continue
                train,speed,track,kind=k
                target=new_case_directory(dict(output_dir=root,train=train,speed_kmh=speed,track=track,analysis_type=kind,result_series_id=series))
                plans.append((target,_case_rank(paths[k]),paths[k],files,meta))
    # Finest documented bundle first for each target; no overwrite during migration.
    plans.sort(key=lambda x:(str(x[0]),x[1]),reverse=True)
    moves=list(hierarchy_moves)
    for target,rank,rst,files,meta in plans:
        files=[p for p in files if p.exists()]
        if not files:continue
        target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists():
            # A canonical result may have been produced before migration. Only
            # promote a finer, evaluated RST if it is clearly better; preserve
            # both bundles. Keep existing convergence archive in place if any.
            old_rst=target/rst.name
            old_rank=_case_rank(old_rst)
            can_promote=(rank[0] and rank[1]>old_rank[1] and old_rank[0]
                         and not list(target.glob('*_dt_Konvergenz.xlsx'))
                         and not (target/'_dt_convergence_cache').exists())
            if can_promote:
                archived=_archive_target(target);target.rename(archived)
                try: group_moves=_move_group(files,target)
                except OSError:
                    archived.rename(target);raise
                moves.append((target,archived))
            else:
                target=_archive_target(target); group_moves=_move_group(files,target)
        else:
            group_moves=_move_group(files,target)
        moves.extend(group_moves)
        if meta and target.name.startswith('Rayleigh_') and not (target/'rayleigh_settings.json').exists():
            (target/'rayleigh_settings.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
        # Preserve calibration metadata for archived branches too.
        if meta and target.name.startswith('Rayleigh_'):
            idx=root/'_series'/target.name;idx.mkdir(parents=True,exist_ok=True)
            if not (idx/'rayleigh_settings.json').exists(): (idx/'rayleigh_settings.json').write_text(json.dumps(meta,indent=2),encoding='utf-8')
    # Remove only empty source folders, not unrelated project content.
    for d in sorted(old_dirs,key=lambda p:len(p.parts),reverse=True):
        try:d.rmdir()
        except OSError:pass
    # Former series may still contain reports, caches or unclassified files.
    # Keep these in a migration backup instead of leaving a second top-level
    # Rayleigh folder. Any series with unresolved cases remains visible in BERICHT.
    def backup_path(name):
        base=root/'_series'/'_migration_backup';base.mkdir(parents=True,exist_ok=True)
        target=base/name; i=1
        while target.exists():
            i+=1; target=base/f'{name}_{i}'
        return target
    for old,ident,_ in list(legacy_series_roots(root)):
        if ident=='legacy' or not old.parent.exists(): continue
        if any(any(_direct_cases(d,False)) or any(d.glob('run_*.apdl')) for d in iter_legacy_case_dirs(old)):
            continue
        src=old.parent; dst=backup_path(src.name)
        src.rename(dst); moves.append((src,dst))
    # The original root master only described the former flat structure. Save
    # it under a backup, and let the normal summary-only aggregation rebuild
    # each new series. LM71, modal_analysis and shared rail caches stay in place.
    if moves and not any(any(_direct_cases(d,False)) or any(d.glob('run_*.apdl')) for d in iter_legacy_case_dirs(root)):
        old_reports=[p for p in root.iterdir() if p.name.startswith(('results_master','.results_master_index')) or p.name=='selected_trains_batch_summary.json']
        if old_reports:
            backup=backup_path('Bestand_Berichte')
            moves.extend(_move_group(old_reports,backup))
    return moves
