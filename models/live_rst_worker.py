"""Isolated process: never writes to the original RST or runs MAPDL."""
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
from .live_report import _signature


def read_curve(spec):
    original = Path(spec['rst'])
    marker = Path(spec['marker'])
    def unchanged():
        if (list(_signature(original)) != spec['signature'] or
                list(_signature(marker)) != spec['marker_signature']):
            raise ValueError('Original-RST wurde während der Auswertung verändert.')
    unchanged()
    with tempfile.TemporaryDirectory(prefix='BridgeTool_live_rst_') as folder:
        copied = Path(folder) / original.name
        shutil.copyfile(original, copied)
        unchanged()
        from .result_reader import read_node_component_history_with_source, DIRECT_ACCELERATION
        q = spec['quantity']
        times, values, source = read_node_component_history_with_source(copied, spec['node'], quantity='displacement' if q=='uz' else 'acceleration')
        if q=='az' and source != DIRECT_ACCELERATION:
            raise ValueError('Keine direkte ANSYS-Beschleunigung verfügbar.')
        if len(times) != spec['count'] or len(values) != len(times) or not all(math.isfinite(x) for x in times+values) or any(b<=a for a,b in zip(times,times[1:])):
            raise ValueError('Zeitverlauf unvollständig oder ungültig.')
        unchanged()
        key = 'Uz' if q=='uz' else 'Az'
        unit = 'mm' if q=='uz' else 'm/s²'
        if q=='uz': values = [v*1000 for v in values]
        label = f"Node {spec['node']}"
        meta = dict(quantity=key, unit=unit, node_id=spec['node'], source_file=str(original), acceleration_source=source)
        return dict(title=f'{original.stem} · {key}', y_label=f'{key} [{unit}]', x_label='Zeit [s]', times=times, values=values, label=label, info_lines=[label, source], metadata=meta, series_metadata=meta)


if __name__ == '__main__':
    try:
        result = {'curve': read_curve(json.loads(sys.argv[1]))}
        status = 0
    except Exception as error:
        result = {'error': str(error)}
        status = 1
    print('BRIDGETOOL_LIVE_RESULT=' + json.dumps(result, ensure_ascii=True), flush=True)
    sys.exit(status)
