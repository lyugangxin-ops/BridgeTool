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


def lm71_preview(rails, first_axle):
    rails = tuple(rails)
    if not rails or len(rails[0].stations) < 2:
        raise ValueError('Keine gültigen Schienenstationen.')
    state = placement(first_axle, rails[0].stations[0], rails[0].stations[-1])
    # Temporary unique IDs only for the existing integration routine. Never
    # expose these as solver node IDs; the preview uses coordinates instead.
    count = len(rails[0].stations)
    numbered = tuple(replace(r, node_ids=tuple(range(i*count+1,(i+1)*count+1))) for i,r in enumerate(rails))
    forces = nodal_loads(numbered, state)
    nodes = tuple(NodeLoad(i+1,j+1,x,r.y,r.z,forces[node])
                  for i,r in enumerate(numbered)
                  for j,(x,node) in enumerate(zip(r.stations,r.node_ids)) if node in forces)
    return LM71Preview(rails, state, nodes)
