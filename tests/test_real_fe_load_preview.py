"""Regression: the preview must use the solver's actual FE rail stations."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from models.apdl_generator import APDLGeneratorError, Rail, read_rail_nodes, rails_from_fe_nodes
from models.load_visualization import build_load_case

ROOT = Path(__file__).resolve().parents[1]
COORDS = ((-.7175, 0.), (.7175, 0.))
NODES = ((10,0.,-.7175,0.), (500,.25,-.7175,0.), (11,.5,-.7175,0.),
         (20,0.,.7175,0.), (580,.25,.7175,0.), (21,.5,.7175,0.),
         (999,.25,0.,0.))
PARAMETERS = dict(bridge_model=str(ROOT / "examples/06_Rahmen_12m_1Gleis.apdl"),
                  train="HSLM-A1", speed_kmh=36., track="track1",
                  time_step_mode="manual", manual_dt_s=.0125)


class RealFEPreviewTests(unittest.TestCase):
    def build(self, nodes=NODES, **params):
        with patch("models.load_visualization.resolve_rail_coordinates", return_value=COORDS):
            return build_load_case({**PARAMETERS, **params}, fe_nodes=nodes)

    def test_solver_and_preview_same_rails(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv = Path(tmp)/"rail_nodes.csv"
            csv.write_text("\n".join(f"{i},{nid},{x},{y},{z}"
                for i,(ry,rz) in enumerate(COORDS,1)
                for nid,x,y,z in NODES if y == ry and z == rz))
            self.assertEqual(read_rail_nodes(csv, COORDS, 1e-4), rails_from_fe_nodes(NODES,COORDS))

    def test_actual_adjacent_midpoint_nodes_and_exact_node(self):
        case = self.build()
        self.assertEqual(case.node_source,"MAPDL")
        # Lead axle at x = 0.375; midway between FE nodes at .25 and .5.
        state = case.snapshot(3)
        self.assertEqual({n.mapdl_node_id for n in state.node_loads}, {500,580,11,21})
        for n in state.node_loads:
            self.assertAlmostEqual(n.fz_kN,42.5)
        self.assertAlmostEqual(sum(n.fz_kN for n in state.node_loads),170.)
        # Lead axle at x=.25: no zero-force connection to the previous node.
        at_node = case.snapshot(2)
        self.assertEqual({n.mapdl_node_id for n in at_node.node_loads},{500,580})
        self.assertEqual(len(at_node.axles[0].station_shares),1)
        self.assertAlmostEqual(sum(n.fz_kN for n in at_node.node_loads),170.)

    def test_real_spacing_used_for_automatic_time_step(self):
        case = self.build(time_step_mode="auto", spatial_substeps=2, max_dt_s=1.)
        self.assertAlmostEqual(case.dt_s,.0125)
        coarse = tuple(n for n in NODES if n[0] not in {500,580})
        case2 = self.build(coarse,time_step_mode="auto",spatial_substeps=2,max_dt_s=1.)
        self.assertAlmostEqual(case2.dt_s,.025)
        self.assertNotIn(500,{n.mapdl_node_id for n in case2.snapshot(1).node_loads})

    def test_invalid_real_nodes_rejected_and_fallback_labeled(self):
        with self.assertRaises(APDLGeneratorError):
            self.build(tuple(n for n in NODES if n[0]!=580))
        with patch("models.load_visualization.resolve_rail_coordinates",return_value=COORDS), \
             patch("models.load_visualization.build_rails",return_value=[Rail(y,z,(0.,.5)) for y,z in COORDS]):
            case=build_load_case(PARAMETERS)
        self.assertEqual(case.node_source,"APDL-Vorschau")
        self.assertTrue(all(n.mapdl_node_id is None for n in case.snapshot(1).node_loads))

    def test_lm71_actual_ids(self):
        from models.catalog_preview import lm71_preview
        state = lm71_preview(rails_from_fe_nodes(NODES,COORDS), .25, fe_nodes=NODES)
        self.assertEqual(state.node_source,"MAPDL")
        self.assertEqual({n.mapdl_node_id for n in state.node_loads},{500,580})
        self.assertAlmostEqual(sum(n.fz_kN for n in state.node_loads),250.)


    def test_force_hover_priority(self):
        import ast
        from types import SimpleNamespace
        tree = ast.parse((ROOT / "gui.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ModelGeometryPreview")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "mouseMoveEvent")
        ns={}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "<hover>", "exec"), ns)
        pt=SimpleNamespace(x=lambda:10.,y=lambda:10.)
        owner=SimpleNamespace(_drag_position=None, _hovered_load_label=None,
            _load_hover_items=[(pt,7.,"Node 500")],
            _force_hover_items=[(pt,12.,"Node 500 | FZ = +42.50 kN")], update=lambda:None)
        ns["mouseMoveEvent"](owner,SimpleNamespace(position=lambda:pt))
        self.assertIn("FZ = +42.50 kN", owner._hovered_load_label[1])
