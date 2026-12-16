"""Reproducible tests without MAPDL, Qt or DPF."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from models.track_detection import (candidates, selection, confirm, track_coordinates,
                                     TrackDetectionError, track_items)
from models.apdl_generator import (APDLGenerator, APDLGenerationRequest, APDLGeneratorError,
    resolve_rail_coordinates, parse_apdl_keypoints, build_rails, read_rail_nodes,
    write_rail_node_export_apdl)
from models.load_visualization import build_load_case
from models.time_step_preview import preview_stations

ROOT = Path(__file__).resolve().parents[1]


class TrackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def model(self,name='Testbruecke_30m_Z0.apdl'):
        target=self.dir/name
        target.write_bytes((ROOT/name).read_bytes())
        return target

    def test_reference(self):
        path=ROOT/'bruecke_voll.apdl'
        if not path.is_file():
            self.skipTest('IBB-Referenzmodell ist nicht im Repository enthalten.')
        self.assertTrue(selection(path)[1])
        self.assertEqual(track_coordinates(path,'track1',require_confirmed=True),[(2.05,10.05),(3.55,10.05)])
        self.assertEqual(track_coordinates(path,'track2'),[(6.65,10.05),(8.15,10.05)])
        self.assertEqual(len(build_rails(parse_apdl_keypoints(path),track_coordinates(path,'track1'))[0].stations),121)

    def test_named_rail_section_and_shift(self):
        path=self.model('Testbruecke_30m_Verschoben.apdl')
        pairs, verified = selection(path)
        self.assertFalse(verified)
        self.assertEqual(len(pairs),2)
        self.assertEqual(pairs[0].left.sections,(27,))
        self.assertEqual(pairs[0].coordinates,[(22.05,-4.0),(23.55,-4.0)])
        self.assertEqual(pairs[1].coordinates,[(26.65,-4.0),(28.15,-4.0)])
        with self.assertRaises(APDLGeneratorError):
            resolve_rail_coordinates(path,'track1',require_confirmed=True)
        confirm(path,pairs)
        self.assertEqual(track_coordinates(path,'track2',require_confirmed=True),pairs[1].coordinates)
        # Changing the model revokes the approval.
        path.write_text(path.read_text()+'\n! changed\n')
        self.assertFalse(selection(path)[1])
        with self.assertRaises(TrackDetectionError):
            track_coordinates(path,'track1',require_confirmed=True)

    def test_unambiguous_single_track(self):
        path=self.dir/'single.apdl'
        path.write_text('K,1,100,21,-4\nK,2,120,21,-4\nK,3,100,22.435,-4\nK,4,120,22.435,-4\nL,1,2\nL,3,4\n')
        pairs,approved=selection(path)
        self.assertEqual(len(pairs),1)
        confirm(path,pairs)
        self.assertEqual(len(track_items(path)),1)
        with self.assertRaises(TrackDetectionError):
            track_coordinates(path,'track2')

    def test_ambiguity_and_disconnected(self):
        path=self.dir/'ambiguous.apdl'
        path.write_text('K,1,0,0,0\nK,2,30,0,0\nK,3,0,1.5,0\nK,4,30,1.5,0\nK,5,0,3,0\nK,6,30,3,0\nL,1,2\nL,3,4\nL,5,6\n')
        self.assertEqual(len(candidates(path)),2)
        self.assertEqual(selection(path)[0],())
        with self.assertRaises(TrackDetectionError):
            confirm(path,candidates(path))
        confirm(path,[candidates(path)[1]])
        self.assertEqual(track_coordinates(path,'track1',require_confirmed=True),[(1.5,0.),(3.,0.)])
        path.write_text('K,1,0,0,0\nK,2,10,0,0\nK,3,20,0,0\nK,4,30,0,0\nK,5,0,1.5,0\nK,6,30,1.5,0\nL,1,2\nL,3,4\nL,5,6\n')
        with self.assertRaises(TrackDetectionError):
            candidates(path)

    def test_previews_and_solver_share_coordinates(self):
        path=self.model('Testbruecke_30m_Verschoben.apdl')
        confirm(path,selection(path)[0])
        coords=track_coordinates(path,'track1',require_confirmed=True)
        rails=build_rails(parse_apdl_keypoints(path),coords)
        stations,source,estimated=preview_stations(str(path),str(self.dir),'track1')
        self.assertEqual(stations,rails[0].stations)
        case=build_load_case(dict(bridge_model=str(path),track='track1',train='HSLM-A1',
            speed_kmh=300,time_step_mode='manual',manual_dt_s=.02))
        self.assertEqual(case.rails[0].z,-4.0)
        # Synthetic mesh export tests the real production parser and writer,
        # not actual MAPDL execution.
        csv=self.dir/'nodes.csv'
        csv.write_text('\n'.join(f'{i},{1000*i+j+1},{x},{y},{z}'
            for i,(y,z) in enumerate(coords,1) for j,x in enumerate(stations))+'\n')
        export=self.dir/'export.apdl'
        write_rail_node_export_apdl(path,export,csv,coords,1e-4)
        self.assertIn('NSEL,S,LOC,Y,22.049900000,22.050100000',export.read_text())
        self.assertIn('NSEL,R,LOC,Z,-4.000100000,-3.999900000',export.read_text())
        self.assertEqual(read_rail_nodes(csv,coords,1e-4)[0].stations,stations)
        req=APDLGenerationRequest(path,self.dir/'run.apdl','HSLM-A1',300,manual_dt_s=.05)
        with patch('models.apdl_generator.ensure_rail_node_file',return_value=csv):
            result=APDLGenerator().generate(req)
        self.assertEqual(result.rail_coordinates,coords)
        self.assertEqual(result.bridge_length_m,30)
        payload=json.loads(Path(result.summary_file).read_text())
        self.assertEqual(payload['model_sha256'],hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(payload['vertical_load_sign'],1)
        self.assertIn('FZ,',Path(result.generated_apdl).read_text())
        from models.lm71 import LM71Request, validate
        validate(LM71Request(path,self.dir,track='track1',nodes=(1001,)))

if __name__=='__main__':
    unittest.main()
