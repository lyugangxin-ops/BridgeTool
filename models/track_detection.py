"""Conservative, read-only track candidates for straight X-aligned APDL line models.

Explicit K/L and numeric LSEL/LATT statements only. No APDL execution or
inference of FE node IDs. The solver still checks the real meshed rail nodes.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import tempfile

GEOM_TOL = 1e-5
# The beam centreline distance can differ from the nominal rail gauge.
GAUGE_MIN, GAUGE_MAX = 1.40, 1.60
REFERENCE_SHA = 'f4503726bb271888f4246ddec0ecf3e63aaeaef3326f0d608088e50bd734e34a'


class TrackDetectionError(ValueError):
    pass


@dataclass(frozen=True)
class RailCandidate:
    y: float
    z: float
    stations: tuple[float, ...]
    sections: tuple[int, ...]
    named: bool
    keys: tuple

    @property
    def coordinate(self):
        return self.y, self.z


@dataclass(frozen=True)
class TrackCandidate:
    left: RailCandidate
    right: RailCandidate

    @property
    def coordinates(self):
        return [self.left.coordinate, self.right.coordinate]

    @property
    def named(self):
        return self.left.named and self.right.named

    @property
    def gauge(self):
        return self.right.y - self.left.y

    @property
    def label(self):
        a,b = self.left,self.right
        secs = ', '.join(map(str, sorted(set(a.sections+b.sections)))) or 'unbekannt'
        return (f'Y = {a.y:g} / {b.y:g} m  ·  Z = {a.z:g} m  ·  '
                f'Abstand {self.gauge:g} m  ·  Sektion {secs}')


def _commands(raw):
    for line in raw.decode('utf-8-sig', errors='replace').splitlines():
        # This is deliberately not an APDL interpreter.
        for command in line.split('!', 1)[0].split('$'):
            fields = [f.strip() for f in command.split(',')]
            if fields[0]:
                yield fields


def _integer(value):
    x = float(value)
    if not math.isfinite(x) or x != int(x):
        raise ValueError(value)
    return int(x)


@lru_cache(maxsize=12)
def _detect(raw: bytes):
    points, lines, sections, labels = {}, {}, {}, {}
    selected = None  # None means ALL
    next_line = 1
    current_section = None
    # Supported model family: explicit global Cartesian keypoints and straight
    # line commands, without geometry generation or non-Cartesian systems.
    unsupported = {'KGEN','KSYMM','LGEN','LSYMM','LARC','LDELE','LCOMB','LDIV',
                   'LSTR','LROTAT','LSSCALE','KMODIF','KDELE','NUMCMP','NUMMRG'}
    for f in _commands(raw):
        cmd = f[0].upper()
        try:
            if cmd in unsupported:
                # The supplied bridge uses NUMMRG after mesh; merging nodes
                # does not change the explicitly defined geometry.
                if cmd == 'NUMMRG' and len(f)>1 and f[1].upper() == 'NODE':
                    continue
                raise TrackDetectionError(f'Automatische Gleiserkennung: {cmd} wird nicht als explizite Geometrie unterstützt.')
            if cmd == 'CSYS' and len(f)>1 and f[1] not in ('','0','0.0'):
                raise TrackDetectionError('Gleiserkennung benötigt globale kartesische Koordinaten (CSYS,0).')
            if cmd == 'K':
                xyz = tuple(float(v or 0) for v in f[2:5])
                if len(xyz)!=3 or not all(math.isfinite(v) for v in xyz):
                    raise ValueError('K')
                points[_integer(f[1])] = xyz
            elif cmd == 'NUMSTR' and len(f)>2 and f[1].upper() == 'LINE':
                next_line = _integer(f[2])
            elif cmd == 'SECTYPE':
                sec = _integer(f[1])
                labels[sec] = f[4] if len(f)>4 else ''
            elif cmd == 'SECNUM':
                current_section = _integer(f[1])
            elif cmd == 'L':
                lines[next_line] = (_integer(f[1]), _integer(f[2]))
                if current_section is not None:
                    sections[next_line] = current_section
                next_line += 1
            elif cmd == 'ALLSEL':
                selected = None
            elif cmd == 'LSEL':
                mode = f[1].upper()
                if mode == 'ALL':
                    selected = None
                elif mode == 'NONE':
                    selected = set()
                elif mode in ('S','A','R','U') and (len(f)>2 and f[2].upper() in ('','LINE')):
                    lo = _integer(f[4])
                    hi = _integer(f[5]) if len(f)>5 and f[5] else lo
                    step = _integer(f[6]) if len(f)>6 and f[6] else 1
                    target = {i for i in lines if lo<=i<=hi and (i-lo)%step==0} if step>0 else set()
                    old = set(lines) if selected is None else selected
                    selected = {'S':target, 'A':old|target, 'R':old&target, 'U':old-target}[mode]
                else:
                    # Do not assign named/numbered sections to unknown selection.
                    selected = set()
            elif cmd == 'LATT' and len(f)>7 and f[7]:
                sec = _integer(f[7])
                for i in (set(lines) if selected is None else selected):
                    sections[i] = sec
        except TrackDetectionError:
            raise
        except (ValueError, IndexError, OverflowError):
            if cmd in {'K','L','NUMSTR'}:
                raise TrackDetectionError('Gleiserkennung benötigt numerische, explizite K- und L-Befehle.')
            if cmd == 'LSEL':
                selected = set()
    if not points or not lines:
        raise TrackDetectionError('Keine expliziten K-/L-Geometrien gefunden. Nur gerade Gleise in globaler X-Richtung werden unterstützt.')
    span = max(p[0] for p in points.values())-min(p[0] for p in points.values())
    if span <= GEOM_TOL:
        raise TrackDetectionError('Keine Brückenlänge in X-Richtung gefunden.')
    groups = {}
    for i,(a,b) in lines.items():
        if a not in points or b not in points:
            continue
        p,q = points[a],points[b]
        if abs(p[0]-q[0]) <= GEOM_TOL or any(abs(p[j]-q[j])>GEOM_TOL for j in (1,2)):
            continue
        yz = tuple(round(v, 6) for v in p[1:])
        groups.setdefault(yz, []).append((i,a,b))
    candidates = []
    for (y,z), edges in groups.items():
        adjacency = {}
        for i,a,b in edges:
            adjacency.setdefault(a,[]).append((b,i))
            adjacency.setdefault(b,[]).append((a,i))
        seen = set()
        for start in adjacency:
            if start in seen: continue
            todo = [start]; chain = set(); ids=set()
            while todo:
                a = todo.pop()
                if a in chain: continue
                chain.add(a); seen.add(a)
                for b,i in adjacency[a]:
                    todo.append(b); ids.add(i)
            ordered = sorted(chain, key=lambda a: points[a][0])
            xs = tuple(round(points[a][0],9) for a in ordered)
            if (len(xs)<2 or xs[-1]-xs[0]<0.7*span or len(ids)!=len(xs)-1
                    or any(b-a<=GEOM_TOL for a,b in zip(xs,xs[1:]))
                    or any(not any(b==q for b,i in adjacency[p]) for p,q in zip(ordered, ordered[1:]))):
                continue
            # The existing FE exporter uses all nodes on this Y/Z. Reject
            # competing/disconnected keypoints outside the continuous chain.
            geometry_x = tuple(sorted({round(p[0],9) for p in points.values()
                  if abs(p[1]-y)<=GEOM_TOL and abs(p[2]-z)<=GEOM_TOL}))
            if geometry_x != xs:
                continue
            sec = tuple(sorted({sections.get(i,0) for i in ids}))
            named = (0 not in sec and all(re.search(r'rail|schien',labels.get(s,''),re.I) for s in sec))
            keys = tuple(tuple(sorted(tuple(round(v,4) for v in points[k]) for k in lines[i])) for i in ids)
            candidates.append(RailCandidate(y,z,xs,sec,named,keys))
    result = []
    for a in candidates:
        for b in candidates:
            if not GAUGE_MIN <= b.y-a.y <= GAUGE_MAX or abs(a.z-b.z)>GEOM_TOL:
                continue
            if a.stations != b.stations:
                continue
            result.append(TrackCandidate(a,b))
    if not result:
        raise TrackDetectionError('Keine durchgehenden, parallelen Schienenpaare mit gleichen X-Stationen und 1,40–1,60 m Abstand erkannt.')
    return tuple(sorted(result, key=lambda p:(p.left.y,p.left.z,p.right.y)))


def candidates(path):
    return _detect(Path(path).read_bytes())


def recommended(pairs):
    named = [p for p in pairs if p.named]
    pool = named or list(pairs)
    # Accept a geometric proposal only when every rail belongs to exactly
    # one candidate pair. Overlapping pairs need a manual decision.
    counts = {}
    for p in pool:
        for c in p.coordinates:
            counts[c] = counts.get(c,0)+1
    return tuple(p for p in pool if all(counts[c]==1 for c in p.coordinates))


def _sidecar(path):
    path = Path(path)
    return path.with_name(path.name + '.bridgetool-tracks.json')


def _validated_selection(pairs, coords):
    by_coords = {tuple(p.coordinates):p for p in pairs}
    found, used = [], set()
    for entry in coords:
        key = tuple(tuple(float(v) for v in row) for row in entry)
        if key not in by_coords or any(c in used for c in key):
            raise TrackDetectionError('Gleisauswahl ungültig oder Schienen mehrfach zugeordnet.')
        used.update(key)
        found.append(by_coords[key])
    if not found:
        raise TrackDetectionError('Bitte mindestens ein Gleis bestätigen.')
    return tuple(sorted(found, key=lambda p:(p.left.y,p.left.z,p.right.y)))


def selection(path):
    """Return (selected/proposed pairs, confirmed). No file writes."""
    path = Path(path)
    raw = path.read_bytes()
    pairs = _detect(raw)
    digest = hashlib.sha256(raw).hexdigest()
    if _sidecar(path).is_file():
        try:
            data = json.loads(_sidecar(path).read_text(encoding='utf-8'))
            if data.get('model_sha256') == digest:
                return _validated_selection(pairs,data['tracks']), True
        except (OSError,ValueError,KeyError,TypeError):
            pass
    if digest == REFERENCE_SHA:
        # The supplied thesis model has four independently verified rails.
        # This exception preserves established track numbering and old projects.
        reference = recommended(pairs)
        if len(reference)==2:
            return reference, True
    return recommended(pairs), False


def confirm(path, pairs):
    path = Path(path)
    raw = path.read_bytes()
    selected = _validated_selection(_detect(raw),[p.coordinates for p in pairs])
    data = {'model_sha256':hashlib.sha256(raw).hexdigest(),
            'tracks':[p.coordinates for p in selected]}
    # Atomic write, no modification of the original APDL.
    target = _sidecar(path)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent,
                                     prefix=target.name, suffix='.tmp', delete=False) as f:
        temp = Path(f.name)
        json.dump(data,f,indent=2)
    try:
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return selected


def track_coordinates(path, track, *, require_confirmed=False):
    pairs, confirmed = selection(path)
    if require_confirmed and not confirmed:
        raise TrackDetectionError('Gleise zuerst unter „Gleise erkennen / prüfen“ bestätigen.')
    m = re.fullmatch(r'track([1-9][0-9]*)', str(track))
    n = int(m.group(1)) if m else 0
    if not 1<=n<=len(pairs):
        raise TrackDetectionError('Kein eindeutiges Gleis ausgewählt. Bitte Gleise erkennen / prüfen.')
    return pairs[n-1].coordinates


def track_items(path):
    pairs, _ = selection(path)
    return [(f'Gleis {i}',f'track{i}',p.label) for i,p in enumerate(pairs,1)]
