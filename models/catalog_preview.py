"""Read-only LM71 preview on APDL-derived rail stations; no solver or task writes."""
from dataclasses import dataclass, replace
from models.apdl_generator import Rail
from models.lm71 import Placement, placement, nodal_loads
from models.load_visualization import NodeLoad

@dataclass(frozen=True)
class LM71Preview:
    rails: tuple[Rail, ...]
    placement: Placement
    node_loads: tuple[NodeLoad, ...]
    node_source: str = "APDL-Vorschau"


def lm71_preview(rails, first_axle, *, fe_nodes=(), node_source="MAPDL"):
    rails = tuple(rails)
    if not rails or len(rails[0].stations) < 2:
        raise ValueError('Keine gültigen Schienenstationen.')
    state = placement(first_axle, rails[0].stations[0], rails[0].stations[-1])
    # Temporary unique IDs only for the existing integration routine. Never
    # expose these as solver node IDs; the preview uses coordinates instead.
    count = len(rails[0].stations)
    real = all(len(r.node_ids) == count for r in rails)
    numbered = rails if real else tuple(replace(r, node_ids=tuple(range(i*count+1,(i+1)*count+1))) for i,r in enumerate(rails))
    forces = nodal_loads(numbered, state)
    coords = {nid: (x, y, z) for nid, x, y, z in fe_nodes}
    nodes = tuple(NodeLoad(i+1, j+1, *coords.get(node, (x, r.y, r.z)), forces[node], node if real else None)
                  for i,r in enumerate(numbered)
                  for j,(x,node) in enumerate(zip(r.stations,r.node_ids)) if node in forces)
    return LM71Preview(rails, state, nodes, node_source if real else "APDL-Vorschau")
