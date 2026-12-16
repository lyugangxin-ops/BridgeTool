"""One read-only export queue for transient/static contours and modal images."""
from dataclasses import dataclass, replace
from pathlib import Path
import csv
import re
import shutil

from . import grafikstudio as g


@dataclass(frozen=True)
class BatchItem:
    case: object
    settings: g.PlotSettings


@dataclass
class BatchResult:
    images: list
    errors: list
    summary: Path | None


def parse_modes(text):
    tokens = re.split(r'[,;\s]+', text.strip()) if text.strip() else []
    if not tokens or any(not t.isascii() or not t.isdecimal() for t in tokens):
        raise ValueError('Eigenformen als positive Nummern eingeben, z. B. 5, 9.')
    modes = tuple(dict.fromkeys(map(int, tokens)))
    if any(not 1 <= mode <= 10000 for mode in modes):
        raise ValueError('Eigenformnummer muss zwischen 1 und 10000 liegen.')
    return modes


def build_items(cases, quantities, modes, dynamic, modal):
    """No Cartesian product between modal RSTs and physical quantities."""
    quantities = tuple(dict.fromkeys(quantities))
    modes = tuple(dict.fromkeys(modes))
    if any(q not in g.QUANTITIES or q == 'Eigenform' for q in quantities):
        raise ValueError('Ungültige Ergebnisgröße für Lastfälle.')
    items = []
    for case in cases:
        if case.modal:
            if not modes:
                raise ValueError('Bitte Eigenform(en) auswählen.')
            for mode in modes:
                if not isinstance(mode, int) or not 1 <= mode <= 10000:
                    raise ValueError('Ungültige Eigenformnummer.')
                s = replace(modal, modal=True, mode=mode, quantity='Eigenform', peak_kind='abs', animation=False)
                items.append(BatchItem(case, s.validate()))
        else:
            if not quantities:
                raise ValueError('Bitte Ergebnisgröße(n) auswählen.')
            for q in quantities:
                s = replace(dynamic, modal=False, quantity=q, animation=False)
                items.append(BatchItem(case, s.validate()))
    if not items:
        raise ValueError('Keine Grafiken ausgewählt.')
    return items


def common_ranges(plans):
    """Use actual signed extrema of exported snapshots, not nodal envelopes.

    Return native-unit ranges (m or m/s²), separately for each quantity.
    Normalized eigenvectors must never be compared on a physical color scale.
    """
    ranges = {}
    for item, plan in plans:
        s = item.settings
        if s.modal:
            continue
        frames = plan[0]
        lo, hi = min(f.low for f in frames), max(f.high for f in frames)
        old = ranges.get(s.quantity, (lo, hi))
        ranges[s.quantity] = min(old[0], lo), max(old[1], hi)
    for q, (lo, hi) in ranges.items():
        if hi <= lo:
            delta = max(abs(lo)*1e-6, 1e-12)
            ranges[q] = lo-delta, hi+delta
    return ranges


def shared_settings(s, bounds):
    lo, hi = bounds
    if s.color == 'symmetric':
        hi = max(abs(lo), abs(hi)); lo = -hi
    factor = 1000 if s.quantity.startswith('U') else 1
    return replace(s, color='fixed', cmin=lo*factor, cmax=hi*factor).validate()


def unique_path(folder, stem, suffix):
    path = folder / (stem + suffix)
    index = 2
    while path.exists():
        path = folder / f'{stem}_{index}{suffix}'
        index += 1
    return path


def image_stem(item, index):
    label = re.sub(r'[^\w.-]+', '_', item.case.label, flags=re.UNICODE).strip('._')[:100]
    s = item.settings
    detail = f'Eigenform_{s.mode:02d}' if s.modal else s.quantity
    return f'{index:03d}_{label}_{detail}'


_COLUMNS = ('Lastfall', 'RST', 'Ergebnisgröße', 'Mode', 'SET', 'Zeit_s', 'Frequenz_Hz',
            'Node', 'Extremwert', 'Minimum_SET', 'Maximum_SET', 'Einheit',
            'Extremum', 'Farbskala', 'Farbminimum', 'Farbmaximum', 'PNG', 'Status', 'Fehler')


def summary_row(item, result=None, image=None, error=''):
    s = item.settings
    row = dict(zip(_COLUMNS, ['']*len(_COLUMNS)))
    row.update(Lastfall=item.case.label, RST=str(item.case.rst), Ergebnisgröße=s.quantity,
               Mode=s.mode if s.modal else '', Status='Fehler' if error else 'OK', Fehler=error)
    if result is None:
        return row
    s = result.settings
    f = result.frames[0]
    factor = 1000 if s.quantity.startswith('U') and not s.modal else 1
    row.update(SET=f.set_id, Zeit_s='' if s.modal else f.time,
               Frequenz_Hz=f.time if s.modal else '', Node=f.node,
               Extremwert=f.value*factor, Minimum_SET=f.low*factor, Maximum_SET=f.high*factor,
               Einheit='normiert' if s.modal else ('mm' if factor==1000 else 'm/s²'),
               Extremum=s.peak_kind, Farbskala=s.color,
               Farbminimum=s.cmin if s.color=='fixed' else '',
               Farbmaximum=s.cmax if s.color=='fixed' else '', PNG=image.name)
    return row


def export_batch(items, dest, executable, progress, cancel, *, session=None,
                 overview=True, shared_scale=True):
    """Keep successful files and flushed CSV rows on cancellation or case failure."""
    dest = Path(dest)
    items = list(items)
    if not items:
        raise ValueError('Keine Grafiken ausgewählt.')
    if shared_scale and any(not item.settings.modal and any(
            cmd.upper().split(',')[0].strip() in {'/CONTOUR', '/CVAL'}
            for cmd in g.safe_commands(item.settings.advanced)) for item in items):
        raise ValueError('Gemeinsame Farbskala: /CONTOUR und /CVAL im Expertenmodus vorher entfernen.')
    images, errors, prepared = [], [], {}
    csv_path = unique_path(dest, 'Ergebnisuebersicht', '.csv') if overview else None
    stream = csv_path.open('x', encoding='utf-8-sig', newline='') if csv_path else None
    writer = csv.DictWriter(stream, fieldnames=_COLUMNS, delimiter=';') if stream else None
    def write(row):
        if writer:
            # German Excel decimal convention; no rounding or absolute-value conversion.
            writer.writerow({k: str(v).replace('.', ',') if isinstance(v, float) else v for k,v in row.items()})
            stream.flush()
    def fail(item, exc):
        message = f'{item.case.label} · {item.settings.quantity}: {exc}'
        errors.append(message); progress(message)
        write(summary_row(item, error=str(exc)))
    def report(completed, text):
        progress(f'Stapel: {completed}/{len(items)} · {text}')
    try:
        if writer:
            writer.writeheader(); stream.flush()
        if shared_scale:
            # Prepare once; pass the exact frame plan into the native renderer.
            # Cache identities guard against a source changing between passes.
            for i, item in enumerate(items):
                g.cancel_check(cancel)
                if item.settings.modal:
                    continue
                try:
                    db = g.paired_db(item.case.rst)
                    if db is None: raise ValueError('Passende DB fehlt.')
                    identity = (g._rst_identity(item.case.rst), g._rst_identity(db))
                    report(0, f'Farbskala vorbereiten {i+1}/{len(items)} · {item.case.label} · {item.settings.quantity}')
                    s = replace(item.settings, color='auto')
                    read = session.get_plan if session is not None else g.read_plan
                    plan = read(item.case.rst, s, lambda msg: report(0, msg), cancel)
                    if identity != (g._rst_identity(item.case.rst), g._rst_identity(db)):
                        raise RuntimeError('RST/DB wurde während der Vorbereitung geändert.')
                    prepared[i] = (db, identity, plan)
                except InterruptedError:
                    raise
                except Exception as exc:
                    prepared[i] = None; fail(item, exc)
            ranges = common_ranges((items[i], entry[2]) for i, entry in prepared.items() if entry is not None)
        for i, item in enumerate(items):
            g.cancel_check(cancel)
            s = item.settings
            if i in prepared and prepared[i] is None:
                report(i+1, 'Fehler – übersprungen'); continue
            result = None
            try:
                report(i, f'{item.case.label} · {s.quantity}' + (f' {s.mode}' if s.modal else ''))
                db = g.paired_db(item.case.rst)
                if db is None: raise ValueError('Passende DB fehlt.')
                kwargs = {}
                if i in prepared:
                    old_db, identity, plan = prepared[i]
                    if db != old_db: raise RuntimeError('Begleit-DB hat sich geändert.')
                    s = shared_settings(s, ranges[s.quantity])
                    kwargs['prepared_plan'] = (identity, plan[0], plan[1])
                result = g.render(item.case.rst, db, executable, s,
                                  lambda msg: report(i, msg), cancel, session=session, **kwargs)
                out = unique_path(dest, image_stem(item, i+1), '.png')
                g.export_rendered(result, out, cancel=cancel)
                images.append(out); write(summary_row(item, result, out))
            except InterruptedError:
                raise
            except Exception as exc:
                fail(item, exc)
            finally:
                if result is not None:
                    shutil.rmtree(result.root, ignore_errors=True)
            report(i+1, 'Bearbeitet')
    finally:
        if stream: stream.close()
    return BatchResult(images, errors, csv_path)
